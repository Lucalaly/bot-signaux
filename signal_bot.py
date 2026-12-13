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
  python signal_bot.py --test     envoie un message de test, avec le graphique et l'analyse de chaque marché
  python signal_bot.py --matin    envoie tout de suite le point du matin
  python signal_bot.py --history  affiche les derniers signaux et les statistiques (rien n'est envoyé)

Sans les variables TELEGRAM_TOKEN et TELEGRAM_CHAT_ID, les messages sont affichés au lieu d'être envoyés.
Aucune dépendance : seulement la bibliothèque standard de Python.
"""
import io
import json
import os
import subprocess
import uuid
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone, timedelta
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
CHART_BARS = 72     # le graphique montre les 72 dernières bougies d'1 h (3 jours), format téléphone
RECAP_HOUR = 8      # point du matin à 8 h, heure de Paris, du lundi au vendredi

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

    state = {"pos": pos, "entry": entry, "stop": stop, "target": target, "close": c[-1], "time": t[-1],
             "entry_time": t[entry_i] if entry_i >= 0 else None}
    return events, state, {"wins": wins, "losses": losses}


# ───── Analyse (boussole 1 h) ────────────────────────────────────────────────
def rsi(values, length=14):
    out = [None] * len(values)
    if len(values) <= length:
        return out
    gains = [max(values[i] - values[i - 1], 0) for i in range(1, len(values))]
    losses = [max(values[i - 1] - values[i], 0) for i in range(1, len(values))]
    ag, al = sum(gains[:length]) / length, sum(losses[:length]) / length
    for i in range(length, len(values)):
        if i > length:
            ag = (ag * (length - 1) + gains[i - 1]) / length
            al = (al * (length - 1) + losses[i - 1]) / length
        out[i] = 100.0 if al == 0 else 100 - 100 / (1 + ag / al)
    return out


def swing_levels(bars, price, look=120, k=5):
    """Résistance la plus proche au-dessus du prix et support le plus proche en dessous (sommets/creux récents)."""
    b = bars[-look:]
    highs = [b[i][2] for i in range(k, len(b) - k) if b[i][2] == max(x[2] for x in b[i - k:i + k + 1])]
    lows = [b[i][3] for i in range(k, len(b) - k) if b[i][3] == min(x[3] for x in b[i - k:i + k + 1])]
    above = [h for h in highs if h > price]
    below = [l for l in lows if l < price]
    return (min(above) if above else None), (max(below) if below else None)


def analyze(bars):
    c = [b[4] for b in bars]
    ef, es, et = ema(c, FAST), ema(c, SLOW), ema(c, TREND)
    rs = rsi(c)
    r = rs[-1]
    price = c[-1]
    if price > et[-1] and es[-1] > et[-1]:
        bias, arrow, side = "HAUSSIÈRE", "⬆️", "achats seulement"
        trend = "prix et EMA 50 au-dessus de l'EMA 200"
    elif price < et[-1] and es[-1] < et[-1]:
        bias, arrow, side = "BAISSIÈRE", "⬇️", "ventes seulement"
        trend = "prix et EMA 50 sous l'EMA 200"
    else:
        bias, arrow, side = "NEUTRE", "↔️", "pas de sens clair, prudence"
        trend = "prix et moyennes mélangés autour de l'EMA 200"
    if r >= 70:
        mom = "surachat, risque de repli"
    elif r >= 55:
        mom = "haussier"
    elif r <= 30:
        mom = "survente, risque de rebond"
    elif r <= 45:
        mom = "baissier"
    else:
        mom = "neutre"
    res, sup = swing_levels(bars, price)
    ch24 = (price / c[-25] - 1) * 100 if len(c) > 25 else 0.0
    return {"bias": bias, "arrow": arrow, "side": side, "trend": trend, "rsi": r, "mom": mom,
            "res": res, "sup": sup, "ch24": ch24, "price": price, "ema": (ef, es, et),
            "rsi_serie": rs, "time": bars[-1][0]}


def analysis_text(name, dec, an, st, stats):
    p = lambda x: f"{x:.{dec}f}"
    if st["pos"] == 1:
        now = f"ACHAT depuis {p(st['entry'])} (stop {p(st['stop'])}, objectif {p(st['target'])})"
    elif st["pos"] == -1:
        now = f"VENTE depuis {p(st['entry'])} (stop {p(st['stop'])}, objectif {p(st['target'])})"
    else:
        now = "aucun"
    total = stats["wins"] + stats["losses"]
    rate = f"{100 * stats['wins'] / total:.0f} % sur {total} signaux" if total else "pas encore de signal terminé"
    lv = []
    if an["res"] is not None:
        lv.append(f"Résistance {p(an['res'])}")
    if an["sup"] is not None:
        lv.append(f"Support {p(an['sup'])}")
    return (f"🧭 {name} — boussole 1 h : {an['bias']} {an['arrow']}\n"
            f"Bougie 1 h clôturée le {fmt_time(an['time'])} (la même que sur le graphique)\n"
            f"Sens des scalps selon la règle : {an['side']}\n"
            f"Prix {p(an['price'])} ({an['ch24']:+.2f} % sur 24 h)\n"
            f"Tendance : {an['trend']}\n"
            f"Élan : RSI {an['rsi']:.0f} ({an['mom']})\n"
            + (" · ".join(lv) + "\n" if lv else "")
            + f"Signal en cours : {now}\n"
            f"Réussite 60 j : {rate} (seuil {100 / (1 + RR):.0f} %)")


DISCLAIMER = "⚠️ Lecture calculée par des règles fixes : pas une prévision ni un conseil en investissement."


# ───── Graphique ─────────────────────────────────────────────────────────────
def load_pyplot():
    """matplotlib s'installe tout seul sur GitHub la première fois. Sans lui, le bot envoie du texte seul."""
    try:
        import matplotlib
    except ImportError:
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "matplotlib"], check=False)
        try:
            import matplotlib
        except ImportError:
            return None
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    return plt


def make_chart(name, dec, bars, events, st, an):
    """Image PNG verticale (format téléphone) : bougies d'1 h, EMA 20/50/200, signaux, zone du trade
    (entrée / stop / objectif), support / résistance, et RSI en dessous. Tout est calculé sur la même
    dernière bougie que l'analyse."""
    plt = load_pyplot()
    if plt is None:
        return None
    from matplotlib.patches import Rectangle

    off = max(0, len(bars) - CHART_BARS)
    b = bars[off:]
    n = len(b)
    right = n + 16  # place à droite pour les étiquettes de prix
    bg, fg, grid = "#131722", "#d1d4dc", "#2a2e39"
    up, dn = "#26a69a", "#ef5350"
    p = lambda x: f"{x:.{dec}f}"

    fig, (ax, ax2) = plt.subplots(2, 1, figsize=(7.2, 12.8), dpi=150, sharex=True,
                                  gridspec_kw={"height_ratios": [4.2, 1], "hspace": 0.05})
    fig.patch.set_facecolor(bg)
    for a in (ax, ax2):
        a.set_facecolor(bg)
        a.grid(color=grid, linewidth=0.6)
        a.tick_params(colors=fg, labelsize=11)
        a.yaxis.tick_right()
        for sp in a.spines.values():
            sp.set_color(grid)

    # Bougies
    for i, (_, o, h, l, c) in enumerate(b):
        col = up if c >= o else dn
        ax.vlines(i, l, h, color=col, linewidth=1.1, zorder=3)
        ax.add_patch(Rectangle((i - 0.33, min(o, c)), 0.66, max(abs(c - o), (h - l) * 0.02 or 1e-9),
                               facecolor=col, edgecolor=col, zorder=3))

    # Moyennes mobiles
    ef, es, et = an["ema"]
    for serie, col, lab, lw in ((ef, "#26a69a", "EMA 20", 1.3), (es, "#ef9a9a", "EMA 50", 1.3),
                                (et, "#2962ff", "EMA 200", 2.4)):
        ys = serie[off:]
        xs = [i for i, y in enumerate(ys) if y is not None]
        ax.plot(xs, [ys[i] for i in xs], color=col, linewidth=lw, label=lab, zorder=2)

    lo = min(x[3] for x in b)
    hi = max(x[2] for x in b)
    idx = {x[0]: i for i, x in enumerate(b)}

    # Flèches des signaux
    for ts, kind, d in events:
        if ts in idx and kind in ("achat", "vente"):
            i = idx[ts]
            if kind == "achat":
                ax.scatter(i, b[i][3] - (hi - lo) * 0.03, marker="^", s=260, color="#00e676", zorder=6)
            else:
                ax.scatter(i, b[i][2] + (hi - lo) * 0.03, marker="v", s=260, color="#ff1744", zorder=6)

    # Trade en cours : zones et lignes à partir de la bougie du signal
    levels = []
    ei = 0
    if st["pos"] != 0:
        buy = st["pos"] == 1
        e, sl, tp = st["entry"], st["stop"], st["target"]
        ei = idx.get(st.get("entry_time"), 0)
        ax.add_patch(Rectangle((ei, min(e, tp)), right - ei, abs(tp - e), facecolor="#00e676", alpha=0.14, zorder=1))
        ax.add_patch(Rectangle((ei, min(e, sl)), right - ei, abs(e - sl), facecolor="#ff1744", alpha=0.14, zorder=1))
        levels += [(tp, "#00e676", "--", "Objectif", True), (sl, "#ff1744", "--", "Stop", True),
                   (e, "#ffffff", "-", "Entrée", True)]
        tag = "#00c853" if buy else "#d50000"
        sg = lambda x: ("+" if x >= 0 else "-") + p(abs(x))
        banner = (f"{'ACHAT (BUY)' if buy else 'VENTE (SELL)'}  {p(e)}\n"
                  f"Stop {p(sl)} ({sg(sl - e)})\nObjectif {p(tp)} ({sg(tp - e)})  ·  1:{RR:g}")
    else:
        tag = "#455a64"
        banner = f"PAS DE SIGNAL EN COURS\nBoussole {an['bias']} : {an['side']}"
    if an["res"] is not None:
        levels.append((an["res"], "#b0bec5", ":", "Résistance", False))
    if an["sup"] is not None:
        levels.append((an["sup"], "#b0bec5", ":", "Support", False))

    levels.sort(key=lambda x: x[0])
    ymin = min([lo] + [x[0] for x in levels])
    ymax = max([hi] + [x[0] for x in levels])
    span = ymax - ymin
    ax.set_ylim(ymin - span * 0.06, ymax + span * 0.30)  # place en haut pour le bandeau
    gap = span * 0.045
    last_y = None
    for y, col, style, text, trade in levels:
        if trade:
            ax.hlines(y, ei, right, color=col, linestyle=style, linewidth=1.6, zorder=4)
        else:
            ax.axhline(y, color=col, linestyle=style, linewidth=1.2, zorder=1)
        ty = y if last_y is None else max(y, last_y + gap)
        ax.text(right - 0.3, ty, f"{text} {p(y)}", color=col, va="center", ha="right", fontsize=11,
                fontweight="bold" if trade else "normal", zorder=7,
                bbox=dict(facecolor=bg, edgecolor="none", pad=1.5))
        last_y = ty

    ax.text(0.02, 0.985, banner, transform=ax.transAxes, va="top", ha="left", color="white",
            fontsize=15, fontweight="bold", linespacing=1.35, zorder=8,
            bbox=dict(boxstyle="round,pad=0.5", facecolor=tag, edgecolor="none"))
    ax.legend(loc="lower left", fontsize=10, facecolor=bg, edgecolor=grid, labelcolor=fg)
    ax.set_title(f"{name}  ·  1 h  ·  {p(an['price'])}\nClôture {fmt_time(an['time'])}  ·  boussole {an['bias']}",
                 color=fg, fontsize=14, loc="left", fontweight="bold")

    # RSI : le même que dans l'analyse
    rs = an["rsi_serie"][off:]
    xs = [i for i, y in enumerate(rs) if y is not None]
    ax2.plot(xs, [rs[i] for i in xs], color="#ab47bc", linewidth=1.6)
    ax2.axhline(70, color="#ef5350", linestyle="--", linewidth=0.9)
    ax2.axhline(30, color="#26a69a", linestyle="--", linewidth=0.9)
    ax2.axhline(50, color=grid, linewidth=0.9)
    ax2.set_ylim(10, 90)
    ax2.set_yticks([30, 50, 70])
    ax2.text(0.02, 0.88, f"RSI 14 : {an['rsi']:.0f} ({an['mom']})", transform=ax2.transAxes,
             color=fg, fontsize=12, va="top", fontweight="bold")

    # Axe du temps, heure de Paris
    ticks, labels = [], []
    for i, x in enumerate(b):
        d = to_paris(x[0])
        if d.hour in (0, 12) and (not ticks or i - ticks[-1] >= 8):
            ticks.append(i)
            labels.append(d.strftime("%d/%m") if d.hour == 0 else "12h")
    ax2.set_xticks(ticks)
    ax2.set_xticklabels(labels)
    ax2.set_xlim(-1, right)

    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight", facecolor=bg)
    plt.close(fig)
    return buf.getvalue()


# ───── Messages ──────────────────────────────────────────────────────────────
def to_paris(ts):
    try:
        from zoneinfo import ZoneInfo
        return datetime.fromtimestamp(ts, ZoneInfo("Europe/Paris"))
    except Exception:  # pas de base de fuseaux horaires : heure d'hiver de Paris
        return datetime.fromtimestamp(ts, timezone.utc) + timedelta(hours=1)


def fmt_time(ts):
    """Heure de CLÔTURE de la bougie d'1 h, heure de Paris."""
    return to_paris(ts + BAR_SECONDS).strftime("%d/%m %H:%M") + " heure de Paris"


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


PREVIEW_DIR = os.environ.get("PREVIEW_DIR", "")  # en local : dossier où enregistrer les images au lieu de les envoyer


def send(text, photo=None):
    token = os.environ.get("TELEGRAM_TOKEN", "").strip()
    chat = CHAT_ID
    if not token or not chat:
        if photo and PREVIEW_DIR:
            path = Path(PREVIEW_DIR) / f"graphique_{uuid.uuid4().hex[:6]}.png"
            path.write_bytes(photo)
            print(f"[image enregistrée : {path}]")
        print("[pas de Telegram configuré, message affiché]\n" + text + "\n")
        return
    try:
        if photo:
            if len(text) > 1024:  # limite Telegram pour le texte sous une image
                text = text[:1020] + "…"
            boundary = uuid.uuid4().hex
            body = b""
            for k, v in (("chat_id", chat), ("caption", text)):
                body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n").encode()
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"graphique.png\"\r\n"
                     "Content-Type: image/png\r\n\r\n").encode() + photo + f"\r\n--{boundary}--\r\n".encode()
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendPhoto", data=body,
                                         headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
            urllib.request.urlopen(req, timeout=60)
        else:
            data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
            urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=30)
    except urllib.error.HTTPError as e:
        # On n'affiche jamais le token : seulement le code d'erreur de Telegram
        raise RuntimeError(f"Telegram a refusé le message (erreur {e.code}). "
                           "Vérifie le secret TELEGRAM_TOKEN, et que tu as écrit « salut » à ton bot.") from None


def now_paris():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Paris"))
    except Exception:  # pas de base de fuseaux horaires : heure d'hiver de Paris
        return datetime.now(timezone.utc) + timedelta(hours=1)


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
    results = []  # (clé, nom, décimales, bougies, événements, état, stats, analyse)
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
        an = analyze(bars)
        results.append((symbol, name, dec, bars, events, st, stats, an))
        lines.append(state_line(name, dec, st, stats))

    def report(header):
        """Un message d'en-tête, puis le graphique et l'analyse de chaque marché."""
        send(header + "\n\n" + GOLD_NOTE + "\n\n" + DISCLAIMER)
        for symbol, name, dec, bars, events, st, stats, an in results:
            send(analysis_text(name, dec, an, st, stats), make_chart(name, dec, bars, events, st, an))

    if mode == "--history":
        for symbol, name, dec, bars, events, st, stats, an in results:
            print(f"\n=== {name} : 10 derniers événements")
            for ev in events[-10:]:
                print(event_message(name, dec, ev).replace("\n", " | "))
        print("\n" + "\n".join(lines))
    elif mode == "--test":
        report("✅ Bot de signaux connecté. Voici à quoi ressemblent les messages :")
    elif mode == "--matin":
        report("☀️ Point du matin — boussole 1 h")
    else:
        first_run = all(k not in saved for k in MARKETS)
        for symbol, name, dec, bars, events, st, stats, an in results:
            last_seen = saved.get(symbol)
            new_saved[symbol] = st["time"]
            if last_seen is None:
                continue  # premier lancement : on note où on en est, sans renvoyer tout l'historique
            min_time = max(last_seen, st["time"] - (MAX_CATCHUP - 1) * BAR_SECONDS - 1)
            for ev in events:
                if ev[0] > min_time:
                    msg = event_message(name, dec, ev)
                    if ev[1] in ("achat", "vente"):
                        # Signal : graphique + analyse calculés tous les deux sur la bougie du signal
                        sub = bars[:[x[0] for x in bars].index(ev[0]) + 1]
                        ev_s, st_s, stats_s = run_signals(sub)
                        an_s = analyze(sub)
                        send(msg + "\n\n" + analysis_text(name, dec, an_s, st_s, stats_s),
                             make_chart(name, dec, sub, ev_s, st_s, an_s))
                    else:
                        send(msg)

        paris = now_paris()
        today = paris.date().isoformat()
        if first_run and results:
            report("🚀 Bot de signaux démarré.")
            if paris.hour >= RECAP_HOUR:
                new_saved["_recap_date"] = today
        elif (results and paris.weekday() < 5 and paris.hour >= RECAP_HOUR
              and saved.get("_recap_date") != today):
            report("☀️ Point du matin — boussole 1 h")
            new_saved["_recap_date"] = today

    if mode != "--history":
        STATE_FILE.write_text(json.dumps(new_saved, indent=2) + "\n")
    for e in errors:
        print("ERREUR :", e, file=sys.stderr)
    if errors and len(errors) == len(MARKETS):
        sys.exit(1)


if __name__ == "__main__":
    main()
