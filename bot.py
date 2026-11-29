"""
Bot di AVVISI per meme coin su Solana.
NON compra nulla e NON usa chiavi private: ti manda un messaggio su Telegram
quando un token supera i filtri, e acquisti tu a mano da Phantom.

Uso:  python bot.py        -> scansione normale
      python bot.py test   -> invia solo un messaggio di prova
"""
import html
import json
import math
import os
import sys
import time
import urllib.request
from pathlib import Path

# ============== IMPOSTAZIONI (modificale come vuoi) ==============
TOTAL_BUDGET_USD = 20        # il massimo TOTALE che accetti di perdere
MAX_PER_TRADE_PCT = 5        # % del budget per singolo acquisto
STOP_LOSS_PCT = 30           # stop-loss suggerito (lo imposti tu a mano)

MIN_LIQUIDITY_USD = 15000    # liquidità minima del pool
MIN_VOLUME_H1_USD = 10000    # volume minimo ultima ora
MIN_AGE_MIN = 30             # evita i token appena nati (troppo rischiosi)
MAX_AGE_HOURS = 72           # ignora token troppo vecchi
MIN_CHANGE_H1 = 0            # variazione prezzo 1h minima (%)
MAX_CHANGE_H1 = 150          # evita di inseguire pump già verticali (%)
MIN_BUY_SELL_RATIO = 1.1     # acquisti/vendite nell'ultima ora

MAX_ALERTS_PER_RUN = 3       # massimo avvisi per ogni scansione
SEEN_FILE = Path("seen.json")
SEEN_TTL_DAYS = 3
# =================================================================

UA = {"User-Agent": "Mozilla/5.0 (alert-bot)"}


def get_json(url):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def send_telegram(text):
    token = os.environ["TELEGRAM_TOKEN"]
    chat_id = os.environ["TELEGRAM_CHAT_ID"]
    body = json.dumps({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }).encode()
    req = urllib.request.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=20).read()


def load_seen():
    if SEEN_FILE.exists():
        try:
            data = json.loads(SEEN_FILE.read_text())
        except Exception:
            data = {}
    else:
        data = {}
    cutoff = time.time() - SEEN_TTL_DAYS * 86400
    return {k: v for k, v in data.items() if v > cutoff}


def save_seen(seen):
    SEEN_FILE.write_text(json.dumps(seen))


def get_candidates():
    """Token Solana da DexScreener (profili recenti + boost)."""
    cands = {}
    sources = [
        ("https://api.dexscreener.com/token-profiles/latest/v1", "profilo recente"),
        ("https://api.dexscreener.com/token-boosts/top/v1", "boost a pagamento"),
    ]
    for url, label in sources:
        try:
            items = get_json(url)
        except Exception as e:
            print("Errore fonte", url, e)
            continue
        for it in items:
            if it.get("chainId") != "solana":
                continue
            c = cands.setdefault(it["tokenAddress"], {"sources": set(), "links": []})
            c["sources"].add(label)
            if it.get("links"):
                c["links"] = it["links"]
    return cands


def get_pairs(addresses):
    """Restituisce {indirizzo: coppia con più liquidità}."""
    best = {}
    addresses = list(addresses)
    for i in range(0, len(addresses), 30):
        chunk = addresses[i:i + 30]
        try:
            data = get_json(
                "https://api.dexscreener.com/latest/dex/tokens/" + ",".join(chunk)
            )
        except Exception as e:
            print("Errore pairs", e)
            continue
        for p in data.get("pairs") or []:
            if p.get("chainId") != "solana":
                continue
            addr = (p.get("baseToken") or {}).get("address")
            liq = (p.get("liquidity") or {}).get("usd") or 0
            cur = best.get(addr)
            if cur is None or liq > ((cur.get("liquidity") or {}).get("usd") or 0):
                best[addr] = p
    return best


def age_minutes(p):
    created = p.get("pairCreatedAt")
    if not created:
        return None
    return (time.time() * 1000 - created) / 60000


def passes_filters(p):
    liq = (p.get("liquidity") or {}).get("usd") or 0
    vol1 = (p.get("volume") or {}).get("h1") or 0
    ch1 = (p.get("priceChange") or {}).get("h1")
    tx = (p.get("txns") or {}).get("h1") or {}
    buys, sells = tx.get("buys", 0), tx.get("sells", 0)
    age = age_minutes(p)
    if age is None or ch1 is None:
        return False
    if liq < MIN_LIQUIDITY_USD or vol1 < MIN_VOLUME_H1_USD:
        return False
    if age < MIN_AGE_MIN or age > MAX_AGE_HOURS * 60:
        return False
    if not (MIN_CHANGE_H1 <= ch1 <= MAX_CHANGE_H1):
        return False
    if buys / max(sells, 1) < MIN_BUY_SELL_RATIO:
        return False
    return True


def rugcheck(mint):
    """Controllo completo via RugCheck. Ritorna (pericoli, avvisi) o None."""
    for suffix in ("report/summary", "report"):
        try:
            d = get_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/{suffix}")
        except Exception as e:
            print("RugCheck", suffix, "non disponibile:", e)
            continue
        risks = d.get("risks")
        if risks is None:
            print("RugCheck", suffix, "risposta senza campo 'risks'")
            continue
        danger = [r.get("name", "?") for r in risks if r.get("level") == "danger"]
        warn = [r.get("name", "?") for r in risks if r.get("level") == "warn"]
        return danger, warn
    return None


def onchain_check(mint):
    """Controllo di riserva direttamente sulla blockchain Solana:
    verifica che mint authority e freeze authority siano state revocate."""
    body = json.dumps({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getAccountInfo",
        "params": [mint, {"encoding": "jsonParsed"}],
    }).encode()
    req = urllib.request.Request(
        "https://api.mainnet-beta.solana.com",
        data=body,
        headers={"Content-Type": "application/json", **UA},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.loads(r.read().decode())
        info = d["result"]["value"]["data"]["parsed"]["info"]
    except Exception as e:
        print("Controllo on-chain non disponibile:", e)
        return None
    danger = []
    if info.get("mintAuthority"):
        danger.append("Mint authority attiva (possono creare nuovi token)")
    if info.get("freezeAuthority"):
        danger.append("Freeze authority attiva (possono bloccare i tuoi token)")
    return danger, []


def safety_check(mint):
    """Ritorna (pericoli, avvisi, completo) oppure None se nessun controllo funziona."""
    res = rugcheck(mint)
    if res is not None:
        return res[0], res[1], True
    res = onchain_check(mint)
    if res is not None:
        return res[0], res[1], False
    return None


def fmt_price(x):
    """Prezzo leggibile anche per numeri molto piccoli (niente notazione scientifica)."""
    if x >= 1:
        return f"{x:,.4f}"
    if x <= 0:
        return "0"
    decimals = min(12, max(4, -int(math.floor(math.log10(x))) + 3))
    return f"{x:.{decimals}f}"


def fmt_age(minutes):
    if minutes < 120:
        return f"{minutes:.0f} min"
    if minutes < 2880:
        return f"{minutes / 60:.1f} ore"
    return f"{minutes / 1440:.1f} giorni"


def build_message(p, info, rug):
    base = p.get("baseToken") or {}
    name = html.escape(base.get("name", "?"))
    symbol = html.escape(base.get("symbol", "?"))
    price = float(p.get("priceUsd") or 0)
    liq = (p.get("liquidity") or {}).get("usd") or 0
    vol1 = (p.get("volume") or {}).get("h1") or 0
    ch = p.get("priceChange") or {}
    tx = (p.get("txns") or {}).get("h1") or {}
    max_trade = TOTAL_BUDGET_USD * MAX_PER_TRADE_PCT / 100
    stop_price = price * (1 - STOP_LOSS_PCT / 100)

    danger, warn, full = rug
    if full:
        rug_line = "✅ RugCheck: nessun rischio grave rilevato"
    else:
        rug_line = (
            "⚠️ Controllo PARZIALE (RugCheck non disponibile): ok solo su "
            "mint/freeze authority. Verifica a mano i wallet principali su rugcheck.xyz"
        )
    if warn:
        rug_line += "\n⚠️ Avvisi: " + html.escape(", ".join(warn[:4]))

    socials = [
        f'<a href="{html.escape(l.get("url", ""))}">{html.escape(l.get("type") or l.get("label") or "link")}</a>'
        for l in info.get("links", [])[:4]
    ]
    social_line = " · ".join(socials) if socials else "nessuno trovato"

    return (
        f"🔔 <b>{name}</b> (${symbol})\n"
        f"Prezzo: ${fmt_price(price)}\n"
        f"Liquidità: ${liq:,.0f} | Volume 1h: ${vol1:,.0f}\n"
        f"Variazione: 5m {ch.get('m5', 0)}% · 1h {ch.get('h1', 0)}%\n"
        f"Acquisti/vendite 1h: {tx.get('buys', 0)}/{tx.get('sells', 0)}\n"
        f"Età: {fmt_age(age_minutes(p))}\n"
        f"Fonte: {', '.join(sorted(info['sources']))}\n"
        f"Social: {social_line}\n\n"
        f"{rug_line}\n\n"
        f"💰 Se decidi di comprare: max ${max_trade:.2f}\n"
        f"🛑 Stop-loss suggerito: ${fmt_price(stop_price)} (-{STOP_LOSS_PCT}%), da impostare tu\n"
        f'<a href="{html.escape(p.get("url", ""))}">Apri su DexScreener</a>\n\n'
        f"Non è un consiglio finanziario. Può andare a zero."
    )


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "test":
        send_telegram("✅ Bot attivo: la connessione con Telegram funziona.")
        return

    seen = load_seen()
    cands = get_candidates()
    new = [a for a in cands if a not in seen]
    pairs = get_pairs(new)

    hits = []
    for addr, p in pairs.items():
        if passes_filters(p):
            hits.append((addr, p))
    hits.sort(key=lambda x: (x[1].get("volume") or {}).get("h1") or 0, reverse=True)

    sent = 0
    for addr, p in hits:
        if sent >= MAX_ALERTS_PER_RUN:
            break
        rug = safety_check(addr)
        if rug is None:
            print("Nessun controllo di sicurezza disponibile, salto:", addr)
            continue  # riproverà alla prossima scansione
        seen[addr] = time.time()  # non rivalutarlo più
        if rug[0]:
            print("Scartato per rischi gravi:", addr, rug[0])
            continue
        send_telegram(build_message(p, cands[addr], rug))
        sent += 1

    save_seen(seen)
    print(f"Candidati: {len(cands)}, nuovi: {len(new)}, superano filtri: {len(hits)}, inviati: {sent}")


if __name__ == "__main__":
    main()
