#!/usr/bin/env python3
"""
Copilot – bot de signaux Telegram (or/USD et or/EUR).

Règle, la même que l'indicateur TradingView / MetaTrader :
  ACHAT = l'EMA 20 croise au-dessus de l'EMA 50 ET le prix est au-dessus de l'EMA 200
  VENTE = l'EMA 20 croise sous l'EMA 50 ET le prix est sous l'EMA 200
  Stop = 1,5 x ATR 14, objectif = 2 x le risque. Bougies d'1 heure CLÔTURÉES uniquement.

Le bot envoie des messages ; il ne passe AUCUN ordre, ne prévoit pas le marché
et n'est pas un conseil en investissement.

Utilisation :
  python signal_bot.py            calcule les signaux et envoie les nouveaux sur Telegram
  python signal_bot.py --test     envoie un message de test avec l'état actuel de chaque marché
  python signal_bot.py --history  affiche les derniers signaux et les statistiques (rien n'est envoyé)

Sans les variables TELEGRAM_TOKEN et TELEGRAM_CHAT_ID, les messages sont affichés au lieu d'être envoyés.
Aucune dépendance : seulement la bibliothèque standard de Python.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# ───── Réglages ──────────────────────────────────────────────────────────────
MARKETS = {
    # clé : (nom affiché, décimales)
    "xauusd": ("OR/USD (XAU/USD)", 2),
    "xaueur": ("OR/EUR (XAU/EUR)", 2),
}
# Yahoo ne fournit pas l'or au comptant : l'or/USD vient du contrat à terme GC=F
# (quelques dollars au-dessus du prix au comptant) et l'or/EUR = or/USD ÷ EUR/USD.
GOLD_NOTE = ("Or : prix du contrat à terme, un peu au-dessus du prix de ton courtier. "
             "Utilise les écarts (−/+) du stop et de l'objectif sur le prix de ton courtier.")
FAST, SLOW, TREND = 20, 50, 200
ATR_LEN = 14
SL_ATR = 1.5        # stop = 1,5 x ATR
RR = 2.0            # objectif = 2 x le risque
BAR_SECONDS = 3600  # bougies d'1 heure
MAX_CATCHUP = 6     # au plus 6 bougies rattrapées si le bot a raté des passages

STATE_FILE = Path(__file__).with_name("state.json")


# ───── Données ───────────────────────────────────────────────────────────────
def fetch_bars(symbol):
    """Bougies d'1 h CLÔTURÉES des 60 derniers jours : liste de (temps, open, high, low, close)."""
    last_err = None
    for host in ("query1", "query2"):
        url = (f"https://{host}.finance.yahoo.com/v8/finance/chart/"
               f"{urllib.parse.quote(symbol)}?interval=60m&range=60d")
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.load(r)
                res = data["chart"]["result"][0]
                q = res["indicators"]["quote"][0]
                bars = [
                    (t, o, h, l, c)
                    for t, o, h, l, c in zip(res["timestamp"], q["open"], q["high"], q["low"], q["close"])
                    if None not in (o, h, l, c)
                ]
                now = time.time()
                return [b for b in bars if b[0] + BAR_SECONDS <= now]
            except (urllib.error.URLError, KeyError, IndexError, TypeError, ValueError) as e:
                last_err = e
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Prix indisponibles pour {symbol} : {last_err}")


def get_market(key, cache):
    """Bougies d'un marché ; chaque symbole Yahoo n'est téléchargé qu'une fois par passage."""
    def yahoo(sym):
        if sym not in cache:
            cache[sym] = fetch_bars(sym)
        return cache[sym]

    if key == "xauusd":
        return yahoo("GC=F")
    if key == "xaueur":
        fx = {b[0]: b for b in yahoo("EURUSD=X")}
        out = []
        for t, o, h, l, c in yahoo("GC=F"):
            e = fx.get(t)
            if e is None:
                continue
            o2, c2 = o / e[1], c / e[4]
            out.append((t, o2, max(o2, c2, h / e[4]), min(o2, c2, l / e[4]), c2))
        return out
    raise KeyError(key)


# ───── Indicateurs ───────────────────────────────────────────────────────────
def ema(values, length):
    out = [None] * len(values)
    if len(values) < length:
        return out
    k = 2 / (length + 1)
    out[length - 1] = sum(values[:length]) / length
    for i in range(length, len(values)):
        out[i] = values[i] * k + out[i - 1] * (1 - k)
    return out


def atr(highs, lows, closes, length):
    tr = [highs[0] - lows[0]] + [
        max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1]))
        for i in range(1, len(closes))
    ]
    out = [None] * len(tr)
    if len(tr) < length:
        return out
    out[length - 1] = sum(tr[:length]) / length
    for i in range(length, len(tr)):
        out[i] = (out[i - 1] * (length - 1) + tr[i]) / length
    return out


# ───── Signaux ───────────────────────────────────────────────────────────────
def run_signals(bars):
    """Rejoue la règle sur tout l'historique. Retourne (événements, état final, stats)."""
    t = [b[0] for b in bars]
    h = [b[2] for b in bars]
    l = [b[3] for b in bars]
    c = [b[4] for b in bars]
    ef, es, et, a = ema(c, FAST), ema(c, SLOW), ema(c, TREND), atr(h, l, c, ATR_LEN)

    pos, entry, stop, target, entry_i = 0, 0.0, 0.0, 0.0, -1
    wins = losses = 0
    events = []  # (temps de la bougie, type, détails)

    for i in range(TREND, len(c)):
        # 1. Le signal en cours a-t-il touché son stop ou son objectif ?
        if pos != 0 and i > entry_i:
            hit_t = h[i] >= target if pos == 1 else l[i] <= target
            hit_s = l[i] <= stop if pos == 1 else h[i] >= stop
            if hit_t or hit_s:
                win = hit_t and not hit_s  # les deux dans la même bougie : compté comme perte (prudent)
                wins += win
                losses += not win
                events.append((t[i], "objectif" if win else "stop", {"prix": target if win else stop}))
                pos = 0

        # 2. Nouveau signal
        cross_up = ef[i] > es[i] and ef[i - 1] <= es[i - 1]
        cross_dn = ef[i] < es[i] and ef[i - 1] >= es[i - 1]
        new_buy = cross_up and c[i] > et[i] and pos != 1
        new_sell = cross_dn and c[i] < et[i] and pos != -1

        if (new_buy or new_sell) and pos != 0:  # un signal contraire clôture le précédent
            pnl = c[i] - entry if pos == 1 else entry - c[i]
            wins += pnl > 0
            losses += pnl <= 0
            events.append((t[i], "inverse", {"prix": c[i]}))
            pos = 0

        if new_buy or new_sell:
            pos = 1 if new_buy else -1
            entry = c[i]
            risk = SL_ATR * a[i]
            stop = entry - pos * risk
            target = entry + pos * RR * risk
            entry_i = i
            events.append((t[i], "achat" if new_buy else "vente",
                           {"prix": entry, "stop": stop, "objectif": target}))

    state = {"pos": pos, "entry": entry, "stop": stop, "target": target, "close": c[-1], "time": t[-1]}
    return events, state, {"wins": wins, "losses": losses}


# ───── Messages ──────────────────────────────────────────────────────────────
def fmt_time(ts):
    return time.strftime("%d/%m %H:%M UTC", time.gmtime(ts + BAR_SECONDS))


def event_message(name, dec, ev):
    ts, kind, d = ev
    p = lambda x: f"{x:.{dec}f}"
    sg = lambda x: ("+" if x >= 0 else "−") + p(abs(x))
    if kind in ("achat", "vente"):
        head = "🟢 ACHAT" if kind == "achat" else "🔴 VENTE"
        e = d["prix"]
        return (f"{head} {name} à {p(e)}\n"
                f"Stop {p(d['stop'])} ({sg(d['stop'] - e)}) | Objectif {p(d['objectif'])} ({sg(d['objectif'] - e)})\n"
                f"({fmt_time(ts)})")
    if kind == "objectif":
        return f"✅ {name} : objectif atteint à {p(d['prix'])} ({fmt_time(ts)})"
    if kind == "stop":
        return f"❌ {name} : stop touché à {p(d['prix'])} ({fmt_time(ts)})"
    return f"↩️ {name} : signal précédent clôturé à {p(d['prix'])}, un signal contraire arrive ({fmt_time(ts)})"


def state_line(name, dec, st, stats):
    p = lambda x: f"{x:.{dec}f}"
    if st["pos"] == 1:
        now = f"ACHAT en cours depuis {p(st['entry'])} (stop {p(st['stop'])}, objectif {p(st['target'])})"
    elif st["pos"] == -1:
        now = f"VENTE en cours depuis {p(st['entry'])} (stop {p(st['stop'])}, objectif {p(st['target'])})"
    else:
        now = "pas de signal en cours"
    total = stats["wins"] + stats["losses"]
    rate = f"{100 * stats['wins'] / total:.0f} %" if total else "-"
    return (f"{name} : {p(st['close'])} — {now}\n"
            f"   60 derniers jours : {total} signaux terminés, réussite {rate} "
            f"(seuil de rentabilité {100 / (1 + RR):.0f} % hors spread)")


CHAT_ID = ""  # rempli par find_chat_id()


def find_chat_id(saved):
    """Id de la conversation Telegram : le secret TELEGRAM_CHAT_ID s'il existe, sinon celui déjà
    trouvé (state.json), sinon la personne qui a écrit au bot en dernier (il suffit de lui écrire « salut »)."""
    cid = os.environ.get("TELEGRAM_CHAT_ID", "").strip() or str(saved.get("_chat_id", "") or "")
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    if cid or not token:
        return cid
    try:
        with urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getUpdates", timeout=30) as r:
            updates = json.load(r).get("result", [])
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Telegram refuse la clé (erreur {e.code}) : vérifie le secret TELEGRAM_TOKEN.") from None
    for u in reversed(updates):
        msg = u.get("message") or u.get("edited_message") or {}
        if msg.get("chat", {}).get("id"):
            return str(msg["chat"]["id"])
    return ""


def send(text):
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    chat = CHAT_ID
    if not token or not chat:
        print("[pas de Telegram configuré, message affiché]\n" + text + "\n")
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=30)
    except urllib.error.HTTPError as e:
        # On n'affiche jamais le token : seulement le code d'erreur de Telegram
        raise RuntimeError(f"Telegram a refusé le message (erreur {e.code}). "
                           "Vérifie le secret TELEGRAM_TOKEN, et que tu as écrit « salut » à ton bot.") from None


# ───── Programme principal ───────────────────────────────────────────────────
def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else ""
    saved = json.loads(STATE_FILE.read_text()) if STATE_FILE.exists() else {}
    new_saved = dict(saved)
    lines, errors = [], []

    global CHAT_ID
    if mode != "--history":
        CHAT_ID = find_chat_id(saved)
        if os.environ.get("TELEGRAM_TOKEN", "").strip() and not CHAT_ID:
            print("ERREUR : ouvre ton bot dans Telegram, appuie sur Démarrer et envoie-lui « salut », "
                  "puis relance.", file=sys.stderr)
            sys.exit(1)
        if CHAT_ID and not os.environ.get("TELEGRAM_CHAT_ID", "").strip():
            new_saved["_chat_id"] = CHAT_ID

    cache = {}
    for symbol, (name, dec) in MARKETS.items():
        try:
            bars = get_market(symbol, cache)
        except RuntimeError as e:
            errors.append(str(e))
            continue
        if len(bars) < TREND + 2:
            errors.append(f"{name} : pas assez d'historique ({len(bars)} bougies)")
            continue

        events, st, stats = run_signals(bars)
        lines.append(state_line(name, dec, st, stats))

        if mode == "--history":
            print(f"\n=== {name} : 10 derniers événements")
            for ev in events[-10:]:
                print(event_message(name, dec, ev).replace("\n", " | "))
            continue

        if mode == "--test":
            continue  # le test n'avance pas l'état : aucun signal n'est sauté
        last_seen = saved.get(symbol)
        new_saved[symbol] = st["time"]
        if last_seen is None:
            continue  # premier lancement : on note où on en est, sans renvoyer tout l'historique
        min_time = max(last_seen, st["time"] - (MAX_CATCHUP - 1) * BAR_SECONDS - 1)
        for ev in events:
            if ev[0] > min_time:
                send(event_message(name, dec, ev))

    if mode == "--history":
        print("\n" + "\n".join(lines))
    elif mode == "--test" or all(k not in saved for k in MARKETS):
        head = "✅ Bot de signaux connecté.\n\n" if mode == "--test" else "🚀 Bot de signaux démarré.\n\n"
        send(head + "\n".join(lines) + "\n\n" + GOLD_NOTE + "\n\nSignaux sur bougies d'1 h. Outil d'analyse : pas un conseil en investissement.")

    if mode != "--history":
        STATE_FILE.write_text(json.dumps(new_saved, indent=2) + "\n")
    for e in errors:
        print("ERREUR :", e, file=sys.stderr)
    if errors and len(errors) == len(MARKETS):
        sys.exit(1)


if __name__ == "__main__":
    main()
