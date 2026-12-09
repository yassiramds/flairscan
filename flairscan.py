#!/usr/bin/env python3
"""
FlairScan — repère les paris « qui sentent l'info privilégiée » sur Polymarket et Kalshi.

Signaux détectés
  1. WALLET_FRAIS   Polymarket : un portefeuille récent / peu actif mise gros sur une issue improbable
                    (le schéma Maduro, Ballon d'Or, Nobel…).
  2. GROS_PARI      Polymarket : une grosse mise sur une issue à faible probabilité, hors sport/crypto court terme.
  3. ENVOLEE        Polymarket : une cote qui bondit brutalement (ex. Satoshi : 4 % -> 48 % en 30 min).
  4. KALSHI_FLUX    Kalshi : flux d'achats concentré sur une issue improbable, hors sport/crypto court terme.

Aucune dépendance : Python 3.9+ standard. Données publiques uniquement, aucun compte requis.

Usage
  python3 flairscan.py                 # scan depuis le dernier passage (ou 2 h au premier)
  python3 flairscan.py --hours 24      # rescanner les 24 dernières heures
  python3 flairscan.py --no-notify     # pas de notification macOS
"""
import argparse, json, os, re, subprocess, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = {
    # Seuils (en dollars / probabilités)
    "min_trade_usd": 5000,         # taille minimale d'un pari Polymarket examiné
    "big_bet_usd": 25000,          # GROS_PARI : mise cumulée minimale
    "max_price": 0.35,             # issue considérée « improbable » si achetée à ≤ 35 %
    "fresh_days": 21,              # WALLET_FRAIS : portefeuille créé il y a moins de N jours…
    "fresh_max_trades": 25,        # …ou ayant fait moins de N trades au total
    "fresh_min_usd": 3000,         # WALLET_FRAIS : mise cumulée minimale
    "jump_1h": 0.15,               # ENVOLEE : +15 points en 1 h
    "jump_24h": 0.25,              # ENVOLEE : +25 points en 24 h
    "jump_min_vol24h": 25000,      # ENVOLEE : volume 24 h minimal du marché
    "kalshi_min_usd": 5000,        # KALSHI_FLUX : achats cumulés minimaux sur une issue
    "first_run_hours": 2,
    "max_pages": 80,
    "kalshi_every_min": 110,       # scan Kalshi (lourd) au plus toutes les ~2 h
}
NOISE = re.compile(
    r"\b(vs\.?|v\.|o/u|over/under|spread|map \d|game \d|set \d|up or down|"
    r"nba|nfl|nhl|mlb|ncaa|epl|ufc|atp|wta|premier league|la liga|serie a|bundesliga|"
    r"champions league|counter-strike|cs2|dota|valorant|league of legends|lol:|pgl|esl|blast|iem|major|"
    r"(bitcoin|btc|ethereum|eth|solana|xrp|dogecoin) (dip|reach|above|below|hit)|points|rebounds|assists|touchdowns?|goals?|win on 20\d\d|price of|highest temperature)\b",
    re.I)
KALSHI_NOISE_CATS = {"Sports", "Crypto", "Commodities", "Financials", "Climate and Weather"}
KALSHI_NOISE_PREFIX = ("KXMVE",)  # parlays multi-sports
# séries « donnée publiée chaque jour » : la cote bouge quand le chiffre tombe, pas par délit d'initié
KALSHI_DATA = re.compile(r"gas prices|diesel|daily views|netflix|spotify|billboard|temperature|rainfall|snow|"
                         r"transit calls|tsa|box office|streams|mentions?|say .* during", re.I)

STATE_FILE = os.path.join(HERE, "flairscan_state.json")
ALERTS_FILE = os.path.join(HERE, "alertes.jsonl")
REPORT_FILE = os.path.join(HERE, "alertes.md")


def get(url, params=None, retries=3):
    if params:
        url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "flairscan/1.0", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 429:
                time.sleep(int(e.headers.get("Retry-After", 3)) + 1)
                continue
            if e.code == 404:
                return None
            if i == retries - 1:
                raise
        except Exception:
            if i == retries - 1:
                raise
        time.sleep(2 * (i + 1))


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"seen": {}, "wallets": {}, "kseries": {}}


def save_state(s):
    now = time.time()
    s["seen"] = {k: v for k, v in s["seen"].items() if now - v < 7 * 86400}
    s["wallets"] = {k: v for k, v in s["wallets"].items() if now - v.get("_t", 0) < 3 * 86400}
    s.setdefault("watch", {})
    with open(STATE_FILE, "w") as f:
        json.dump(s, f)


# ---------------------------------------------------------------- Polymarket
PM = "https://data-api.polymarket.com/v2"


def pm_trades(since):
    out, cursor = [], None
    for _ in range(CONFIG["max_pages"]):
        d = get(f"{PM}/trades", {"limit": 500, "filter_type": "CASH",
                                 "filter_amount": CONFIG["min_trade_usd"] // 5, "cursor": cursor})
        rows = (d or {}).get("data") or []
        out += [t for t in rows if t["timestamp"] >= since]
        cursor = ((d or {}).get("pagination") or {}).get("next_cursor")
        if not rows or rows[-1]["timestamp"] < since or not cursor:
            break
    return out


def wallet_profile(state, w):
    c = state["wallets"].get(w)
    if c:
        return c
    st = (get(f"{PM}/user-stats", {"user": w}) or {}).get("data") or {}
    prof = {"join": st.get("join_date"), "trades": st.get("trades"),
            "pnl": ((st.get("all_time_pnl") or {}).get("economic_pnl")), "_t": time.time()}
    state["wallets"][w] = prof
    return prof


def scan_polymarket(since, state):
    alerts = []
    trades = [t for t in pm_trades(since)
              if t["side"] == "BUY" and not NOISE.search(t["title"]) and not NOISE.search(t.get("slug", ""))]
    # agrège par (portefeuille, marché, issue)
    agg = {}
    for t in trades:
        k = (t["proxy_wallet"], t["condition_id"], t["outcome"])
        a = agg.setdefault(k, {"usd": 0.0, "shares": 0.0, "first": t["timestamp"], "last": t["timestamp"], "t": t, "n": 0})
        a["usd"] += t["size"] * t["price"]
        a["shares"] += t["size"]
        a["n"] += 1
        a["first"] = min(a["first"], t["timestamp"])
        a["last"] = max(a["last"], t["timestamp"])
    now = time.time()
    for (w, cond, outcome), a in agg.items():
        avg = a["usd"] / a["shares"] if a["shares"] else 1
        if avg > CONFIG["max_price"] or a["usd"] < min(CONFIG["fresh_min_usd"], CONFIG["big_bet_usd"]):
            continue
        t = a["t"]
        prof = wallet_profile(state, w)
        age_days = (now - prof["join"]) / 86400 if prof.get("join") else None
        fresh = (age_days is not None and age_days < CONFIG["fresh_days"]) or \
                (prof.get("trades") is not None and prof["trades"] < CONFIG["fresh_max_trades"])
        kind = None
        if fresh and a["usd"] >= CONFIG["fresh_min_usd"]:
            kind = "WALLET_FRAIS"
        elif a["usd"] >= CONFIG["big_bet_usd"]:
            kind = "GROS_PARI"
        if not kind:
            continue
        payout = a["shares"]  # 1 $ par part si l'issue gagne
        score = min(100, int(30 * (a["usd"] / 10000) ** 0.5 + 40 * (1 - avg / CONFIG["max_price"])
                             + (30 if kind == "WALLET_FRAIS" else 0)))
        who = (t.get("name") or t.get("pseudonym") or w)[:24]
        alerts.append({
            "id": f"pm:{kind}:{w}:{cond}:{outcome}", "kind": kind, "platform": "Polymarket", "score": score,
            "title": t["title"], "outcome": outcome, "usd": round(a["usd"]), "price": round(avg, 3),
            "payout": round(payout), "n_trades": a["n"], "ts": a["last"],
            "wallet": w, "who": who, "wallet_age_days": None if age_days is None else round(age_days, 1),
            "wallet_trades": prof.get("trades"),
            "url": f"https://polymarket.com/market/{t.get('slug','')}",
            "wallet_url": f"https://polymarket.com/profile/{w}",
        })
    return alerts, len(trades)


def scan_jumps():
    alerts = []
    ms = []
    for off in (0, 500):
        ms += get("https://gamma-api.polymarket.com/markets",
                  {"active": "true", "closed": "false", "order": "volume24hr", "ascending": "false",
                   "limit": 500, "offset": off}) or []
    for m in ms:
        q = m.get("question", "")
        if NOISE.search(q) or NOISE.search(m.get("slug", "")) or (m.get("volume24hr") or 0) < CONFIG["jump_min_vol24h"]:
            continue
        h1, d1 = m.get("oneHourPriceChange") or 0, m.get("oneDayPriceChange") or 0
        try:
            p = float(json.loads(m.get("outcomePrices") or "[]")[0])
        except Exception:
            p = m.get("lastTradePrice") or 0
        if abs(h1) >= CONFIG["jump_1h"] or abs(d1) >= CONFIG["jump_24h"]:
            big = h1 if abs(h1) >= CONFIG["jump_1h"] else d1
            window = "1 h" if big is h1 else "24 h"
            prev = p - big
            # un saut depuis une base faible (< 20 %) est le plus intéressant
            score = min(100, int(abs(big) * 120 + (25 if min(prev, p) < 0.2 else 0)))
            ev = (m.get("events") or [{}])[0]
            alerts.append({
                "id": f"pm:ENVOLEE:{m['conditionId']}:{datetime.now(timezone.utc):%Y%m%d}",
                "kind": "ENVOLEE", "platform": "Polymarket", "score": score,
                "title": q, "outcome": "Yes", "price": round(p, 3), "prev": round(prev, 3),
                "window": window, "vol24h": round(m.get("volume24hr") or 0), "ts": int(time.time()),
                "url": f"https://polymarket.com/event/{ev.get('slug', m.get('slug',''))}",
            })
    return alerts


# ---------------------------------------------------------------- Kalshi
KS = "https://api.elections.kalshi.com/trade-api/v2"


def kalshi_category(state, series):
    if series in state["kseries"]:
        return state["kseries"][series]
    d = get(f"{KS}/series/{series}") or {}
    cat = (d.get("series") or {}).get("category") or "?"
    state["kseries"][series] = cat
    return cat


def scan_kalshi(state, force=False):
    """Kalshi ne publie pas l'identité des parieurs et son flux global fait ~250 trades/s
    (bots crypto/sport). On photographie donc les marchés ouverts hors sport/crypto et on
    repère : (a) les cotes qui bougent fort sur 24 h, (b) les issues improbables dont presque
    tout le volume est arrivé dans les dernières 24 h. Lancé au plus toutes les ~2 h."""
    now = time.time()
    if not force and now - state.get("k_last", 0) < 45 * 60:
        return [], "sauté (passage récent)"
    alerts, cursor, n = [], None, 0
    for _ in range(150):
        d = get(f"{KS}/events", {"status": "open", "with_nested_markets": "true", "limit": 200, "cursor": cursor}) or {}
        for e in d.get("events") or []:
            cat = e.get("category") or "?"
            if cat in KALSHI_NOISE_CATS or e.get("series_ticker", "").startswith(KALSHI_NOISE_PREFIX):
                continue
            for m in e.get("markets") or []:
                n += 1
                last = float(m.get("last_price_dollars") or 0)
                prev = float(m.get("previous_price_dollars") or 0)
                v24 = float(m.get("volume_24h_fp") or 0)
                vtot = float(m.get("volume_fp") or 0)
                title = m.get("title") or e.get("title", "")
                if NOISE.search(title) or KALSHI_DATA.search(title) or v24 <= 0 or prev <= 0.005:
                    continue
                sub = m.get("yes_sub_title") or ""
                url = f"https://kalshi.com/markets/{e.get('series_ticker', '').lower()}"
                day = datetime.now(timezone.utc).strftime("%Y%m%d")
                notional = v24 * max(last, prev, 0.01)
                if abs(last - prev) >= CONFIG["jump_24h"] - 0.05 and notional >= CONFIG["kalshi_min_usd"]:
                    score = min(100, int(abs(last - prev) * 120 + (25 if min(prev, last) < 0.2 else 0)))
                    alerts.append({"id": f"ks:ENVOLEE:{m['ticker']}:{day}", "kind": "ENVOLEE", "platform": "Kalshi",
                                   "score": score, "category": cat, "title": title + (f" — {sub}" if sub and sub not in title else ""),
                                   "outcome": "Yes", "price": round(last, 3), "prev": round(prev, 3), "window": "24 h",
                                   "vol24h": round(notional), "ts": int(now), "url": url})
                elif (last <= CONFIG["max_price"] and notional >= CONFIG["kalshi_min_usd"]
                      and vtot > 0 and v24 / vtot >= 0.4 and vtot > v24 * 1.2):
                    # gros afflux récent sur une issue improbable d'un marché qui existait déjà
                    score = min(100, int(30 * (notional / 10000) ** 0.5 + 40 * (1 - last / CONFIG["max_price"])
                                         + 20 * (v24 / vtot)))
                    alerts.append({"id": f"ks:FLUX:{m['ticker']}:{day}", "kind": "KALSHI_FLUX", "platform": "Kalshi",
                                   "score": score, "category": cat, "title": title,
                                   "outcome": "YES" + (f" — {sub}" if sub else ""), "usd": round(notional),
                                   "price": round(last, 3), "payout": round(v24), "n_trades": None,
                                   "share24": round(v24 / vtot, 2), "ts": int(now), "url": url})
        cursor = d.get("cursor")
        if not cursor:
            break
    state["k_last"] = now
    return alerts, n


# ---------------------------------------------------------------- sortie
LABEL = {"WALLET_FRAIS": "🕵️ Wallet frais", "GROS_PARI": "💰 Gros pari improbable",
         "ENVOLEE": "🚀 Envolée de cote", "KALSHI_FLUX": "🎯 Flux Kalshi"}


def fmt(a):
    when = datetime.fromtimestamp(a["ts"]).strftime("%d/%m %H:%M")
    if a["kind"] == "ENVOLEE":
        body = f"{a['prev']*100:.0f} % → {a['price']*100:.0f} % en {a['window']} · volume 24 h {a['vol24h']:,} $"
    else:
        body = (f"{a['usd']:,} $ sur « {a['outcome']} » à {a['price']*100:.0f} % "
                f"→ gain potentiel {a['payout']:,} $" + (f" ({a['n_trades']} ordre(s))" if a.get("n_trades") else ""))
        if a.get("share24"):
            body = (f"{a['usd']:,} $ échangés en 24 h sur « {a['outcome']} » à {a['price']*100:.0f} % "
                    f"— {a['share24']*100:.0f} % de tout le volume historique du marché [{a.get('category')}]")
        if a["kind"] in ("WALLET_FRAIS", "GROS_PARI"):
            age = f"{a['wallet_age_days']} j" if a.get("wallet_age_days") is not None else "?"
            body += f"\n   Portefeuille {a['who']} — créé il y a {age}, {a.get('wallet_trades','?')} trades au total"
    return f"[{a['score']:>3}] {LABEL[a['kind']]} · {a['platform']} · {when}\n   {a['title']}\n   {body}\n   {a['url']}"


def push(title, msg, url=None, priority=3, tags=None):
    """Envoie une notification : sur le téléphone via ntfy si NTFY_TOPIC est défini, sinon sur le Mac."""
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        body = {"topic": topic, "title": title, "message": msg, "priority": priority}
        if url:
            body["click"] = url
        if tags:
            body["tags"] = tags
        req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=20).read()
        except Exception as e:
            print(f"⚠️  notification non envoyée : {e}", file=sys.stderr)
    elif sys.platform == "darwin":
        esc = lambda x: x.replace("\\", "\\\\").replace('"', '\\"')
        subprocess.run(["osascript", "-e", f'display notification "{esc(msg)}" with title "{esc(title)}" sound name "Glass"'],
                       capture_output=True)


def notify(a):
    title = f"{LABEL[a['kind']]} ({a['score']}) · {a['platform']}"
    if "usd" in a:
        msg = f"{a['title']}\n{a['usd']:,} $ sur « {a['outcome']} » à {a['price']*100:.1f} %"
        if a.get("payout"):
            msg += f" → gain potentiel {a['payout']:,} $"
        if a["kind"] in ("WALLET_FRAIS", "GROS_PARI"):
            msg += f"\nPortefeuille {a['who']} : créé il y a {a.get('wallet_age_days','?')} j, {a.get('wallet_trades','?')} trades"
    else:
        msg = f"{a['title']}\n{a['prev']*100:.0f} % → {a['price']*100:.0f} % en {a['window']}"
    push(title, msg, a.get("url"), priority=3 if a["score"] >= 75 else 2)  # 3 = son normal, 2 = discret


# ---------------------------------------------------------------- suivi des paris jusqu'au résultat
def watch_add(state, key, item):
    state.setdefault("watch", {}).setdefault(key, item)


def watch_wallet(state, wallet, label=None):
    """Met sous surveillance toutes les positions ouvertes d'un portefeuille Polymarket."""
    d = get(f"{PM}/activity", {"user": wallet, "limit": 1000, "type": "TRADE", "start": 1}) or {}
    pos = {}
    for t in d.get("data") or []:
        k = (t["condition_id"], t.get("outcome"))
        p = pos.setdefault(k, {"usd": 0.0, "shares": 0.0, "title": t.get("title", "")})
        sign = 1 if t.get("side") == "BUY" else -1
        p["usd"] += sign * (t.get("usdc_size") or 0)
        p["shares"] += sign * (t.get("size") or 0)
    n = 0
    for (cond, outcome), p in pos.items():
        if p["shares"] > 1:
            watch_add(state, f"{wallet}:{cond}:{outcome}", {
                "wallet": wallet, "who": label or wallet[:10], "cond": cond, "outcome": outcome,
                "title": p["title"], "usd": round(p["usd"]), "shares": round(p["shares"])})
            n += 1
    return n


def check_watch(state, notify_on=True):
    """Vérifie si les paris suivis sont tranchés ; prévient avec le résultat."""
    w = state.get("watch") or {}
    if not w:
        return []
    conds = sorted({v["cond"] for v in w.values()})
    resolved = {}
    for i in range(0, len(conds), 20):
        for r in (get(f"{PM}/resolutions", {"condition": ",".join(conds[i:i + 20])}) or {}).get("data") or []:
            if r.get("status") == "resolved" and r.get("payouts"):
                resolved[r["condition_id"]] = r["payouts"]
    outcomes = {}
    done = {}
    for key, v in list(w.items()):
        pay = resolved.get(v["cond"])
        if not pay:
            continue
        if v["cond"] not in outcomes:
            ms = get("https://gamma-api.polymarket.com/markets", {"condition_ids": v["cond"]}) or []
            outcomes[v["cond"]] = json.loads(ms[0]["outcomes"]) if ms else ["Yes", "No"]
        try:
            share = pay[outcomes[v["cond"]].index(v["outcome"])] / max(sum(pay), 1)
        except ValueError:
            continue
        won, lost = share >= 0.99, share <= 0.01
        if not (won or lost):
            continue
        v["won"] = won
        v["pnl"] = (v["shares"] - v["usd"]) if won else -v["usd"]
        done.setdefault(v["wallet"], []).append(v)
        del w[key]
    lines_out = []
    for wallet, items in done.items():
        tot = sum(i["pnl"] for i in items)
        lines = [("✅ " if i["won"] else "❌ ") + f"{i['title'][:70]} — « {i['outcome']} » "
                 f"({i['usd']:,} $ misés) → {'+' if i['pnl'] >= 0 else ''}{round(i['pnl']):,} $" for i in items]
        title = f"🏁 Résultat : {items[0]['who']} {'GAGNE' if tot >= 0 else 'PERD'} {abs(round(tot)):,} $"
        msg = "\n".join(lines)
        rest = sum(1 for v in w.values() if v["wallet"] == wallet)
        if rest:
            msg += f"\n({rest} pari(s) encore en attente)"
        lines_out.append(title + "\n" + msg)
        if notify_on:
            push(title, msg, f"https://polymarket.com/profile/{wallet}", priority=3, tags=["checkered_flag"])
    return lines_out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float)
    ap.add_argument("--no-notify", action="store_true")
    ap.add_argument("--min-score", type=int, default=45, help="score minimal pour notifier")
    ap.add_argument("--suivre", metavar="WALLET", help="suivre toutes les positions d'un portefeuille jusqu'au résultat")
    ap.add_argument("--nom", help="surnom du portefeuille suivi")
    ap.add_argument("--test-notif", action="store_true")
    args = ap.parse_args()

    state = load_state()
    if args.test_notif:
        push("✅ FlairScan est connecté", "Tu recevras ici les paris suspects et les résultats des paris suivis.",
             tags=["white_check_mark"])
        return
    if args.suivre:
        n = watch_wallet(state, args.suivre.lower(), args.nom)
        save_state(state)
        print(f"{n} position(s) de {args.nom or args.suivre} mises sous surveillance.")
        return

    now = time.time()
    since = now - args.hours * 3600 if args.hours else state.get("last_run", now - CONFIG["first_run_hours"] * 3600)
    since = max(since, now - 48 * 3600)

    alerts, errors, stats = [], [], {}
    for name, fn in (("polymarket", lambda: scan_polymarket(since, state)),
                     ("envolees", lambda: (scan_jumps(), None)),
                     ("kalshi", lambda: scan_kalshi(state, force=bool(args.hours)))):
        try:
            res, n = fn()
            alerts += res
            stats[name] = n
        except Exception as e:
            errors.append(f"{name}: {e}")

    new = [a for a in alerts if a["id"] not in state["seen"]]
    new.sort(key=lambda a: -a["score"])
    for a in new:
        state["seen"][a["id"]] = now
        if a["kind"] in ("WALLET_FRAIS", "GROS_PARI") and a["score"] >= args.min_score:
            cond = a["id"].split(":")[3]
            watch_add(state, f"{a['wallet']}:{cond}:{a['outcome']}", {
                "wallet": a["wallet"], "who": a["who"], "cond": cond, "outcome": a["outcome"],
                "title": a["title"], "usd": a["usd"], "shares": a["payout"]})
    try:
        results = check_watch(state, notify_on=not args.no_notify)
    except Exception as e:
        results = []
        errors.append(f"suivi: {e}")
    state["last_run"] = now
    save_state(state)

    with open(ALERTS_FILE, "a") as f:
        for a in new:
            f.write(json.dumps(a, ensure_ascii=False) + "\n")
    if new or results:
        with open(REPORT_FILE, "a") as f:
            f.write(f"\n## Scan du {datetime.now():%d/%m/%Y %H:%M}\n\n```\n"
                    + "\n\n".join(results + [fmt(a) for a in new]) + "\n```\n")

    span = (now - since) / 3600
    print(f"FlairScan — {datetime.now():%d/%m/%Y %H:%M} — fenêtre {span:.1f} h — "
          f"trades Polymarket examinés : {stats.get('polymarket','?')} · marchés Kalshi : {stats.get('kalshi','?')}")
    print(f"{len(new)} nouvelle(s) alerte(s)" + (f" ({len(alerts)-len(new)} déjà vues)" if len(alerts) > len(new) else "")
          + f" · {len(state.get('watch', {}))} pari(s) suivi(s)")
    for r in results:
        print("\n" + r)
    for a in new:
        print("\n" + fmt(a))
    for e in errors:
        print(f"\n⚠️  erreur {e}", file=sys.stderr)
    if not args.no_notify:
        for a in [a for a in new if a["score"] >= args.min_score][:5]:
            notify(a)


if __name__ == "__main__":
    main()
