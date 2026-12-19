#!/usr/bin/env python3
"""RS3 trade desk: twice-daily GE plan + ledger for feedback (stdlib only).

  python tools/desk.py plan [--dry-run] [--review-all]
        build the next plan (max 8 GE slots) from LIVE GE prices, save it, print markdown.
        --review-all re-checks every open offer now instead of waiting until it is stale.
  python tools/desk.py status                 cash, holdings, open offers (numbered as in the latest plan)
  python tools/desk.py fill N [--qty Q | --to T] [--price P] [--close]
        record fills for trade N of the latest plan. Default: the whole remaining qty at the offer price.
        --qty = newly filled amount, --to = total filled so far, --close = offer aborted after this.
  python tools/desk.py cancel N               offer N was aborted / never placed (frees the slot)
  python tools/desk.py set --cash X | --capital X | --tax PCT
  python tools/desk.py holding NAME QTY COST_EACH    add items you already own
  python tools/desk.py watch [add|rm NAME]    the always-analysed watchlist

Plans are assumed to be executed exactly as written; feedback corrects the ledger.
Every write keeps a backup in ledger/backups/.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import shutil
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rsmarket as rm  # noqa: E402
import machines as mc  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LEDGER = ROOT / "ledger"
STATE = LEDGER / "state.json"
SLOTS = 8
RECIPE_BY_INPUT = {r[0]: r for r in rm.RECIPES}

DEFAULT_CFG = {
    "tax_rate": 0.02, "members": True,
    "capture": 0.10,          # share of each side's daily flow we expect to get filled
    "hold_hours": 12,         # time between check-ins: an offer gets this long to fill
    "dip_z": 1.5,
    "min_price": 100, "min_flow": 500, "candidates": 80,
    "max_item_share": 0.25,   # never put more than 25 % of capital in one item
    "min_conf": 0.5, "min_profit": 250_000, "max_dips": 2,
    "min_roi": 0.005,         # ≥ 0.5 % after tax: thinner margins vanish with any price move
    "min_slot_hours": 6,      # ranking = profit per slot-hour; faster than this doesn't free a slot sooner
    "stale_hours": 10,        # an offer older than this gets re-priced or aborted
    "watchlist": rm.DEFAULT_WATCHLIST,
    "blacklist": [],          # items the user won't trade (e.g. being removed from the game)
    "max_price": 50_000_000,  # user: no high-value items / combat gear unless very safe
    "cheap_price": 1_000,     # items under this price (gp each) ...
    "cheap_min_roi": 0.04,    # ... need this margin after tax (Blood rune 262 -> 277 became 1 gp after a tick)
    "deep_gp": 500_000_000,   # watching mode: an unflagged market trading this much gold a day ...
    "deep_mult": 2.0,         # ... is sized for a window this many times longer (bigger trades)
}
DEFAULT_STATE = {
    "version": 3, "capital": 100_000_000, "cash": 100_000_000, "cfg": DEFAULT_CFG,
    "orders": [], "holdings": {}, "realized": [], "plans": [], "next_id": 1,
}


# ---------------- state ----------------
def now() -> dt.datetime:
    return dt.datetime.now().astimezone()


def load_state() -> dict:
    if not STATE.exists():
        LEDGER.mkdir(parents=True, exist_ok=True)
        return json.loads(json.dumps(DEFAULT_STATE))
    s = json.loads(STATE.read_text(encoding="utf-8"))
    if s.get("version", 1) < 3:  # v3 = live prices: new keys and retuned thresholds
        for k in ("band_k", "min_volume"):
            s["cfg"].pop(k, None)
        for k in ("capture", "min_price", "candidates", "dip_z"):
            s["cfg"][k] = DEFAULT_CFG[k]
        s["version"] = 3
    for k, v in DEFAULT_CFG.items():
        s["cfg"].setdefault(k, v)
    return s


def save_state(s: dict) -> None:
    LEDGER.mkdir(parents=True, exist_ok=True)
    if STATE.exists():
        (LEDGER / "backups").mkdir(exist_ok=True)
        shutil.copy2(STATE, LEDGER / "backups" / f"state-{now():%Y%m%d-%H%M%S-%f}.json")
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s, indent=1), encoding="utf-8")
    tmp.replace(STATE)
    if s.get("plans"):  # keep the side-panel board in step with every ledger change
        try:
            write_widget(s, s["plans"][-1], live=True)
        except Exception as e:  # a display problem must never block recording a trade
            print(f"(board not updated: {e})", file=sys.stderr)


filled = lambda o: sum(f["qty"] for f in o["fills"])  # noqa: E731
remaining = lambda o: o["qty"] - filled(o)  # noqa: E731
gp = lambda n: f"{round(n):,}"  # noqa: E731


def gpc(n: float) -> str:
    n = float(n)
    for div, suf in ((1e9, "b"), (1e6, "m"), (1e3, "k")):
        if abs(n) >= div:
            return f"{n / div:.1f}{suf}".replace(".0", "")
    return str(round(n))


def open_orders(s):
    return [o for o in s["orders"] if o["status"] == "open"]


def reserved_cash(s):
    """Cash tied in flipping buy offers. Machine inputs are paid from the separate machine pot."""
    return sum(remaining(o) * o["price"] for o in open_orders(s) if o["side"] == "buy" and o.get("strategy") != "machine")


# ---------------- invention machines ----------------
def machine_state(s) -> dict:
    m = s.setdefault("machines", {})
    for k, v in mc.DEFAULT_SCHEDULE.items():
        m.setdefault(k, json.loads(json.dumps(v)))
    return m


def bought_targets(m, week) -> list:
    """The week's shopping-list rows, minus kinds the user loads from their own supply (never bought)."""
    own = m.get("own", [])
    return [t for t in week.get("targets", []) if t.get("kind") not in own]


def machine_week(s, t, force=False) -> dict:
    """This week's shopping list (computed once per week, the first time it's needed)."""
    m = machine_state(s)
    refill = mc.next_refill(t, m).isoformat()
    w = m.get("week")
    if force or not w or w["refill"] != refill:
        if w and w.get("bought") is not None:  # keep the finished week for the weekly report
            m.setdefault("history", []).append({k: w.get(k) for k in ("refill", "made", "targets", "bought", "spent", "bank")})
            m["history"] = m["history"][-26:]
        rep = mc.analyse()
        (LEDGER / "machines.json").write_text(json.dumps(rep, indent=1), encoding="utf-8")
        w = {"refill": refill, "made": t.isoformat(), "targets": mc.shopping_list(rep, m["setup"]),
             "bought": {}, "spent": 0, "report": mc.render(rep)}
        m["week"] = w
    ensure_supplies(s, w)
    return w


def machine_cap(s, kind) -> int:
    return mc.MACHINES[kind]["cap"] * machine_state(s)["setup"].get(kind, 1)


SUPPLY = "supply"  # machine running supplies (nature runes, divine charges), bought like inputs


def supply_use(s) -> dict:
    """Weekly use of the running supplies for the built machines: 1 nature rune per alch, and
    divine charges (3,000 machine charge each) for every machine's charge per hour."""
    setup = machine_state(s)["setup"]
    nat = mc.MACHINES["alch"]["per_h"] * setup.get("alch", 0) * mc.WEEK_H
    charge = sum(mc.MACHINES[k]["mc_h"] * n for k, n in setup.items() if n and k in mc.MACHINES) * mc.WEEK_H
    return {"Nature rune": nat, mc.DC: math.ceil(charge / 3000)}


def ensure_supplies(s, w) -> None:
    """Put the running supplies on the week's list once the user has set a reserve for them."""
    res = machine_state(s).get("reserve", {})
    names = {"Nature rune": "Alchemiser mk. II", mc.DC: "Generator"}
    for item, use in supply_use(s).items():
        if item in res and not any(x["item"] == item for x in w["targets"]):
            w["targets"].append({"machine": names[item], "kind": SUPPLY, "item": item, "qty": use,
                                 "buy_at": None, "timing": None, "p10": None})


def machine_left(s, w, name) -> int:
    """Still to buy for the next Tuesday load. With a stock target (the user's amount to HAVE when
    loading the machines): target - stock left after the last load - bought this week. Without one:
    capacity - what's still inside at the refill - bank - bought (keeps the machines capped).
    Exact amounts: no rounding to hundreds."""
    x = next((x for x in w["targets"] if x["item"] == name), None)
    if not x:
        return 0
    kind = x["kind"]
    if kind in machine_state(s).get("own", []):  # the user loads their own supply (woodcutting logs): never buy it
        return 0
    res = machine_state(s).get("reserve", {})
    target = res.get(name if kind == SUPPLY else kind)
    bank = w.get("bank", {}).get(kind, {})
    have = bank.get(name, 0) if kind == SUPPLY else sum(bank.values())
    if target is not None:  # exact: the user wants precisely the target on hand when loading
        return max(0, target - have - w["bought"].get(name, 0))
    elif kind == SUPPLY:
        return 0
    else:
        inside = project_loaded(s, w).get(kind)
        if inside is None:  # nothing recorded: plan the week's usage
            need = x["qty"]
        else:
            need = machine_cap(s, kind) - inside["at_refill"]
        need += machine_state(s).get("keep", {}).get(kind, 0)  # stock to keep in the bank AFTER loading
        need -= have + w["bought"].get(name, 0)
    return max(0, need)  # machine amounts are exact (no rounding to hundreds)


def project_loaded(s, w) -> dict:
    """{kind: {item, qty, runs_out, at_refill, idle_h}} for what's inside the machines.
    After each Tuesday refill the machines are assumed topped up to capacity again."""
    m = machine_state(s)
    refill = dt.datetime.fromisoformat(w["refill"])
    last_refill = refill - dt.timedelta(days=7)
    out = {}
    for kind, x in m.get("loaded", {}).items():
        if m["setup"].get(kind, 1) <= 0:  # machine type removed: nothing runs, nothing to project
            continue
        rate = mc.MACHINES[kind]["per_h"] * m["setup"].get(kind, 1)  # inputs used per hour, all copies
        at, qty, item = dt.datetime.fromisoformat(x["at"]), x["qty"], x["item"]
        if at < last_refill <= now():  # a refill happened since: the user capped them again
            at, qty = last_refill, machine_cap(s, kind)
            item = next((y["item"] for y in w["targets"] if y["kind"] == kind), item)
        left_now = max(0, qty - rate * max(0, (now() - at).total_seconds() / 3600))
        runs_out = now() + dt.timedelta(hours=left_now / rate)
        to_refill = (refill - now()).total_seconds() / 3600
        out[kind] = {"item": item, "qty": round(left_now), "runs_out": runs_out.isoformat(),
                     "at_refill": round(max(0, left_now - rate * to_refill)),
                     "idle_h": round(max(0, to_refill - left_now / rate), 1),
                     "idle_units": round(max(0, to_refill - left_now / rate) * rate)}
    return out


def machine_note(s, w) -> str:
    refill = dt.datetime.fromisoformat(w["refill"])
    parts = [f"{x['item']} bought {gp(w['bought'].get(x['item'], 0))}, still to buy {gp(machine_left(s, w, x['item']))}"
             for x in w["targets"]]
    return f"Machines (refill {refill:%a %d %b %H:%M}): " + (", ".join(parts) or "nothing to buy") + \
        f" · spent {gpc(w['spent'])} from the machine pot"


def order_by_number(s, n: int) -> dict:
    if not s["plans"]:
        sys.exit("No plan yet.")
    oid = s["plans"][-1]["map"].get(str(n))
    if not oid:
        sys.exit(f"Trade {n} is not in plan {s['plans'][-1]['id']}.")
    return next(o for o in s["orders"] if o["id"] == oid)


def hours_since(iso: str) -> float:
    return (now() - dt.datetime.fromisoformat(iso)).total_seconds() / 3600


def ge_inputs(q: int, limit: int = 0) -> int:
    """Fewest GE inputs to get quantity q into a buy offer (user's screenshot, 30 Nov): buttons +1 +10 +100 +1K
    (one click each), +Lim (sets the 4-hour limit), or typing: click the box, the keys ("23k" works for
    thousands), click away."""
    if limit and q == limit:
        return 1
    clicks = q // 1000 + q % 1000 // 100 + q % 100 // 10 + q % 10
    typed = 2 + len(str(q))
    if q % 1000 == 0:
        typed = min(typed, 2 + len(str(q // 1000)) + 1)
    return min(clicks, typed)


INPUT_WEIGHT = 35  # one GE input is worth a 1/35 (about 3 %) change of the size; keeps the rounding gentle


def round_qty(q: int, limit: int, budget: float, price: float, step: int = 100, soft: bool = False) -> int:
    """Buy quantity that costs the fewest GE inputs without moving the size much. Starts from whole hundreds
    (below 100: the number itself), never above the 4-hour limit or the cash, then looks within 11 % (15 % for
    the limit) for a number that is cheaper to enter: 2,000 (two +1K clicks), 5k, the limit (+Lim), 20 (two +10).
    `step` > 100 is for grind inputs that must stay a multiple of the recipe ratio: plain rounding."""
    cap = min(limit if limit > 0 else math.inf, budget // price)
    if q < step:
        r = q
    else:
        r = round(q / step) * step
        if r > cap:
            r = q // step * step
    if step != 100 or r < 10:
        return int(r)
    lim = int(limit) if limit and limit > 0 else 0
    lo, hi = r / 1.11, r / 0.89
    cands = {int(r)}
    for k in range(1, 7):
        m = 10 ** k
        cands.update(range(-(-int(lo) // m) * m, int(hi) + 1, m))
    cands = [c for c in cands if 1 <= c <= cap]
    # the buy limit is one +Lim click: when the budget is the per-item share (soft=True, not the cash), allow 5 % over it
    if lim and abs(lim - r) <= 0.15 * lim and soft and lim * price <= budget * 1.05:
        cands.append(lim)
    if not cands:
        return int(r)
    return int(min(cands, key=lambda c: (ge_inputs(c, lim) + INPUT_WEIGHT * abs(c - r) / r, abs(c - r))))


# ---------------- away (multi-day, set-and-forget) ----------------
def away_ideas(s, mk, cfg, per, days, banned, used_items, extra_ids) -> list[dict]:
    """Liquid items whose price, over the last 30 days, kept climbing from today's buy level to a
    profitable sell level within `days`. Buy now, list the sell at that level, leave it."""
    items = mk["items"]

    def turnover(it):  # liquid, affordable in bulk (≥ 20 units with this slot's cash)
        rp = rm.ref_prices(it)
        if (not rp or rp[0] < cfg["min_price"] or rp[0] * 20 > per or it["name"] in banned
                or (not cfg["members"] and it["members"]) or min(it["lv24"], it["hv24"]) < 2000):
            return 0
        return min(it["lv24"], it["hv24"]) * rp[0]
    pool = sorted(items.values(), key=turnover, reverse=True)[:120]
    ids = ({it["id"] for it in pool if turnover(it) > 0} | {i for i in extra_ids if i in items}) - used_items
    series = rm.load_series30(ids)
    out = []
    for i in ids:
        it = items[i]
        if it["name"] in banned:
            continue
        rp = rm.ref_prices(it)
        if not rp:
            continue
        # bid at today's instant-sell price so the buy fills soon and the sell can be listed before leaving
        buy = max(rp[0], (it["low"] or 0) + 1)
        a = rm.away_analysis(series.get(i), buy, cfg["tax_rate"], it["name"], days)
        if not a or a["net"] / buy < 0.02 or a["worst_dip"] > 0.10 or a["trend30"] < -0.10:
            continue
        limit = it["limit"] or math.inf
        qty = math.floor(min(limit * 6 * days, cfg["capture"] * it["lv24"] * days,
                             cfg["capture"] * it["hv24"] * days, per / buy))
        if qty < 1:
            continue
        flags = []
        if a["worst_dip"] > 0.05: flags.append(f"can dip {a['worst_dip']:.0%} while waiting")
        if a["pct_rank"] > 0.7: flags.append("already high in its 30-day range")
        if it["limit"] and qty > it["limit"]: flags.append(f"buys over {math.ceil(qty / it['limit'] / 6 * 24)}h (4h limit)")
        conf = 1.0
        for f in flags:
            conf *= 0.6 if not f.startswith("buys over") else 1.0
        total = a["net"] * qty
        out.append({"strategy": "away", "item": it, "buy": buy, "sell": a["target"], "profit": a["net"], "qty": qty,
                    "total": total, "roi": a["net"] / buy, "flags": flags, "confidence": conf, "hit": a["hit"],
                    "worst_dip": a["worst_dip"], "days": days, "watch": i in extra_ids, "hours": days * 24,
                    "score": total * a["hit"] * conf})
    return out


# ---------------- 4-hour buy limits ----------------
def limit_state(s, it) -> tuple[float, float, str | None]:
    """(units left in the current 4h window, hours until it resets, reset clock text).
    The window starts at the first buy fill and lasts 4h; a user-given reset time overrides it."""
    limit = it.get("limit") or 0
    if not limit:
        return math.inf, 0.0, None
    key = str(it["id"])
    reset_iso = s.get("limit_resets", {}).get(key)
    t = now()
    if not reset_iso or dt.datetime.fromisoformat(reset_iso) <= t:
        return limit, 0.0, None
    reset = dt.datetime.fromisoformat(reset_iso)
    start = reset - dt.timedelta(hours=4)
    used = sum(f["qty"] for o in s["orders"] if o["side"] == "buy" and o["item_id"] == it["id"]
               for f in o["fills"] if dt.datetime.fromisoformat(f["at"]) >= start)
    if s.get("limit_used", {}).get(key) is not None:
        used = max(used, s["limit_used"][key])
    return max(0, limit - used), (reset - t).total_seconds() / 3600, f"{reset:%H:%M}"


# ---------------- track record ----------------
HALF_LIFE_DAYS = 14


def cooling_off(s, name, days=14, min_trades=2, floor=0.01) -> str | None:
    """Skip an item whose own recent sales earned (almost) nothing, whatever the planner thinks of today's
    spread. Vital spark: 4 sales in 3 weeks, +40k on 7m spent, yet each new plan promised ~6 %."""
    rows = [r for r in s["realized"] if r["name"] == name and hours_since(r["at"]) <= days * 24]
    if len(rows) < min_trades:
        return None
    cost = sum(r["buy_each"] * r["qty"] for r in rows)
    profit = sum(r["profit"] for r in rows)
    if cost > 0 and profit / cost < floor:
        return f"cooling off: {len(rows)} sales in {days}d earned {profit / cost:+.1%}"
    return None


def track_record(s) -> dict:
    """Per item, from the ledger: time-decayed wins/losses of finished sales and buy offers that
    were aborted without a single fill. Returns {name: {...}} with a ranking multiplier."""
    rec: dict = {}

    def w(iso):
        return 0.5 ** (hours_since(iso) / 24 / HALF_LIFE_DAYS)

    def get(name):
        return rec.setdefault(name, {"wins": 0.0, "losses": 0.0, "dead": 0.0, "profit": 0, "n_win": 0, "n_loss": 0, "n_dead": 0})
    sales: dict = {}
    for r_ in s["realized"]:  # merge partial fills of one sale into one outcome per day
        key = (r_["name"], r_["at"][:10])
        x = sales.setdefault(key, {"profit": 0, "cost": 0, "at": r_["at"]})
        x["profit"] += r_["profit"]
        x["cost"] += r_["buy_each"] * r_["qty"]
    for (name, _), x in sales.items():
        g = get(name)
        g["profit"] += x["profit"]
        if x["profit"] > 0:
            # a win counts fully from 1 % return on cost; a 0.1 % scrape barely counts
            g["wins"] += w(x["at"]) * min(1.0, x["profit"] / max(1, x["cost"]) / 0.01); g["n_win"] += 1
        else:
            g["losses"] += w(x["at"]); g["n_loss"] += 1
    for o in s["orders"]:
        if o["side"] == "buy" and o["status"] == "cancelled" and filled(o) == 0 and any(
                e.get("action") == "abort" and "no fills" in (e.get("note") or "") for e in o.get("log", [])):
            g = get(o["name"]); g["dead"] += w(o.get("closed") or o["placed"]); g["n_dead"] += 1
    for g in rec.values():
        g["mult"] = min(1.75, max(0.5, 1 + 0.25 * g["wins"] - 0.35 * g["losses"] - 0.1 * g["dead"]))
        parts = []
        if g["n_win"]: parts.append(f"{g['n_win']} win{'s' * (g['n_win'] > 1)}")
        if g["n_loss"]: parts.append(f"{g['n_loss']} loss{'es' * (g['n_loss'] > 1)}")
        if g["n_dead"]: parts.append(f"{g['n_dead']} unfilled")
        g["label"] = f"↻ {', '.join(parts)}" + (f", {'+' if g['profit'] >= 0 else ''}{gpc(g['profit'])}" if g["n_win"] + g["n_loss"] else "")
    return rec


# ---------------- planning ----------------
def sell_target(s, it, hold, planned=None, st=None):
    """Price for selling a holding: profit first, then break-even, then cut the loss."""
    rate = s["cfg"]["tax_rate"]
    cost_each = hold["cost"] / hold["qty"]
    be = rm.break_even_sell(cost_each, rate, it["name"])
    rp = rm.ref_prices(it, st)
    base = rp[1] if rp else (planned or be)
    days = hours_since(hold["since"]) / 24
    # flips: profit target for a day, the market (never below break-even) until day 2, then cut the loss (user, 27 Nov:
    # Magic frame, Dragonkin bones and Vital spark sat for 5-6 days while the price fell)
    patience = {"dip": 5, "away": hold.get("hold_days", 3) + 1}.get(hold.get("strategy"), 1)
    if days < patience:
        # dips aim for the planned recovery price; flips follow the live market
        return max(planned or 0 if hold.get("strategy") in ("dip", "away") else 0, base, be), None
    if days < patience * 2:
        return max(base, be), f"held {days:.0f}d: target lowered to the market"
    if base < be:
        return base, f"held {days:.0f}d: cutting the loss"
    return base, None


def hours_until(t: dt.datetime, hhmm: str) -> float:
    """Hours from t to the next HH:MM (today if still ahead, else tomorrow)."""
    h, m = map(int, hhmm.split(":"))
    nxt = t.replace(hour=h, minute=m, second=0, microsecond=0)
    if nxt <= t:
        nxt += dt.timedelta(days=1)
    return (nxt - t).total_seconds() / 3600


def cmd_plan(args):
    s = load_state()
    fp_start = ledger_fp(s)
    cfg = s["cfg"]
    t = now()
    saved_cfg = None
    watching = getattr(args, "next", None) in ("0", "now")  # "refresh 0": user watches the GE, acts within minutes
    if getattr(args, "next", None):  # the user's next check-in: size and rank for that gap
        gap = 0.0 if watching else hours_until(t, args.next)
        saved_cfg = {k: cfg.get(k) for k in ("hold_hours", "min_slot_hours", "checkin_gap")}
        if watching:  # a finished slot gets reused right away: favour fast fills, profit per real hour
            cfg["hold_hours"], cfg["min_slot_hours"], cfg["checkin_gap"] = 2, 1, None
        else:
            cfg["hold_hours"] = min(max(gap, 2), 36)       # an offer gets until then to fill
            cfg["min_slot_hours"] = max(saved_cfg["min_slot_hours"], min(gap, 36))  # a slot can't be reused sooner
            # away for hours: buy fills in one period, sell is listed on return and fills in the next
            cfg["checkin_gap"] = min(gap, 36) if gap > 4 else None
        s["next_checkin"] = "watching" if watching else (t + dt.timedelta(hours=gap)).isoformat()
    mk = rm.load_market()
    items = mk["items"]
    watch_ids = {mk["by_name"][n]["id"] for n in cfg["watchlist"] if n in mk["by_name"]}

    merge_notes = merge_duplicate_sells(s)
    open_o = open_orders(s)
    used_items = {o["item_id"] for o in open_o} | {int(k) for k, h in s["holdings"].items() if h["qty"] > 0}
    available = s["cash"] - reserved_cash(s)
    budget_each = min(s["capital"] * cfg["max_item_share"], max(available, 0) / SLOTS * 2)

    # pre-rank on bulk data only, then fetch 7-day hourly history for the best + watchlist
    def potential(it):
        rp = rm.ref_prices(it)
        if not rp or rp[0] < cfg["min_price"] or rp[0] > cfg["max_price"] or (not cfg["members"] and it["members"]):
            return 0
        flow = min(it["lv24"], it["hv24"])
        if flow < cfg["min_flow"]:
            return 0
        profit = rm.net_sell(rp[1], cfg["tax_rate"], it["name"]) - rp[0]
        q = min(it["limit"] or math.inf, budget_each / rp[0], cfg["capture"] * flow * cfg["hold_hours"] / 24)
        return profit * q if profit > 0 and q >= 1 else 0
    banned = set(cfg.get("blacklist", [])) | {"Bond"}
    ranked = sorted((it for it in items.values() if it["name"] not in banned), key=potential, reverse=True)
    cand_ids = {it["id"] for it in ranked[: cfg["candidates"]] if potential(it) > 0}
    record = track_record(s)
    proven_ids = {mk["by_name"][n]["id"] for n, g in record.items() if g["n_win"] and n in mk["by_name"]}
    want = cand_ids | watch_ids | proven_ids | used_items | {
        h["process"]["into_id"] for h in s["holdings"].values() if h["qty"] > 0 and h.get("process")}
    series = rm.load_series(want)
    failed = sorted(i for i, p in series.items() if p is None)
    if len(failed) > 0.2 * len(series):
        sys.exit(f"Price history API failed for {len(failed)}/{len(series)} items; no plan saved. Try again later.")
    stats = {i: rm.series_stats(p, cfg["tax_rate"], items[i]["name"]) for i, p in series.items() if i in items}
    STATS.update(stats)

    actions = []  # (kind, order, note)

    def best_for(it, budget, strategy=None):
        if it["name"] in RECIPE_BY_INPUT and strategy in (None, "process"):
            x = rm.suggest_process(RECIPE_BY_INPUT[it["name"]], mk, stats, cfg, budget)
            if x and x["confidence"] >= cfg["min_conf"]:
                return x
        xs = [x for x in rm.suggest(it, stats.get(it["id"]), cfg, budget, it["id"] in watch_ids)
              if x["confidence"] >= cfg["min_conf"] and strategy in (None, x["strategy"])]
        return max(xs, key=lambda x: x["score"]) if xs else None

    def grow_buy(o, it, x) -> float:
        """A buy that is re-placed with nothing filled starts from scratch, so size it for this plan's
        gap like a new buy (a 3-page grimoire offer left over from a nearly used buy limit stayed
        at 3 overnight). Only ever grows it. Returns the extra cash it now needs."""
        if (filled(o) or args.away or o.get("strategy") in ("machine", "process", "away")
                or x["strategy"] in ("process", "away")):
            return 0
        old = remaining(o)
        per = min(s["capital"] * cfg["max_item_share"], available + old * o["price"])
        big = best_for(it, per, x["strategy"])
        if not big:
            return 0
        left = limit_state(s, it)[0]
        qty = round_qty(int(min(big["qty"], left)), it["limit"], per, x["buy"], soft=per >= s["capital"] * cfg["max_item_share"] - 1)
        if qty <= old:
            return 0
        o["qty"] = qty
        o["est_profit"] = round(big["profit"] * qty)
        return (qty - old) * x["buy"]

    # 1) existing offers: keep, re-price, or abort
    for o in open_o:
        it = items.get(o["item_id"])
        stale = args.review_all or hours_since(o["placed"]) >= cfg["stale_hours"]
        if not it or not stale or o.get("pinned"):
            actions.append(("keep", o, None))
            continue
        if o.get("strategy") == "machine":  # machine inputs: just keep the bid at the market's sell side
            bid = math.ceil(mc.robust_low(it)) + 1
            if abs(bid - o["price"]) / o["price"] > 0.005:
                actions.append(("reprice", o, (bid, None, "machine input: follow the market", None)))
            else:
                actions.append(("keep", o, None))
            continue
        if o["side"] == "buy":
            budget = remaining(o) * o["price"] * 1.3
            x = best_for(it, budget, o.get("strategy")) or best_for(it, budget)
            if not x:
                actions.append(("abort", o, "no longer profitable at live prices"))
            elif o.get("tightened") and filled(o) == 0 and not args.review_all:
                actions.append(("abort", o, "still no fills after bidding higher"))
            elif (abs(x["buy"] - o["price"]) / o["price"] > 0.005
                  or (o["price"] > x["buy"] and o["price"] - x["buy"] > 0.5 * x["profit"])):
                actions.append(("reprice", o, (x["buy"], x["sell"], None, x)))
                available -= grow_buy(o, it, x)
            elif filled(o) == 0 and not args.review_all:
                # nothing bought in a whole session at this price: bid a quarter into the margin, once
                tighter = x["buy"] + max(1, (x["sell"] - x["buy"]) // 4)
                per_unit = x["profit_out"] / x["ratio"] if x["strategy"] == "process" else x["profit"]
                if per_unit - (tighter - x["buy"]) > 0:
                    if not args.dry_run:
                        o["tightened"] = True
                    actions.append(("reprice", o, (tighter, x["sell"], "no fills yet: bidding higher", x)))
                else:
                    actions.append(("abort", o, "no fills and no room to bid higher"))
            else:
                actions.append(("keep", o, None))
        else:
            hold = s["holdings"].get(str(o["item_id"]))
            if not hold or hold["qty"] <= 0:
                actions.append(("keep", o, None))
                continue
            price, note = sell_target(s, it, hold, o.get("target_sell"), stats.get(it["id"]))
            if abs(price - o["price"]) / o["price"] > 0.005:
                actions.append(("reprice", o, (price, None, note, None)))
            else:
                actions.append(("keep", o, None))

    nslots = SLOTS - len(reserved_slots(s))  # slots the desk may use
    slots_used = sum(1 for k, *_ in actions if k != "abort")
    live = lambda o: not any(a[0] == "abort" and a[1] is o for a in actions)  # noqa: E731

    # 2) holdings not yet on sale -> new sell offers (sells get slots before buys)
    sold_now = set()  # items given a sell this pass (a grind's output holding must not be sold twice)
    for key, hold in list(s["holdings"].items()):
        if hold["qty"] <= 0 or slots_used >= nslots:
            continue
        iid = int(key)
        if iid in sold_now:
            continue
        if any(o["side"] == "buy" and o["item_id"] == iid and live(o) for o in open_o):
            continue  # sell once the buy offer is finished or aborted; never trade against yourself
        on_sale = sum(remaining(o) for o in open_o if o["side"] == "sell" and o["item_id"] == iid and live(o))
        qty = hold["qty"] - on_sale
        if qty <= 0:
            continue
        note = None
        proc = hold.get("process")
        if proc:  # grind first: convert inputs into the output holding
            n_out = qty // proc["ratio"]
            if n_out < 1:
                continue
            used = n_out * proc["ratio"]
            cost = hold["cost"] / hold["qty"] * used
            hold["qty"] -= used
            hold["cost"] -= cost
            out = s["holdings"].setdefault(str(proc["into_id"]), {"name": proc["into"], "qty": 0, "cost": 0})
            if out["qty"] <= 0:
                out.update(since=hold["since"], strategy="process", qty=0, cost=0)
            out["qty"] += n_out
            out["cost"] += cost
            out["target_sell"] = hold.get("target_sell")
            note = f"first grind {gp(used)} {hold['name']} into {gp(n_out)} {proc['into']} (pestle and mortar)"
            iid, hold, qty = proc["into_id"], out, n_out
        it = items.get(iid)
        if not it:
            continue
        price, why = sell_target(s, it, hold, hold.get("target_sell"), stats.get(iid))
        note = "; ".join(x for x in (note, why) if x) or None
        actions.append(("new", new_order(s, "sell", it, qty, price, hold.get("strategy", "spread")), note))
        sold_now.add(iid)
        slots_used += 1

    # 3a) invention machines: in the days before the weekly refill, their inputs get slots first
    week = None
    if machine_state(s).get("setup") and mc.in_buy_window(t, machine_state(s)):
        week = machine_week(s, t)
        for x in week["targets"]:
            if slots_used >= nslots:
                break
            it = mk["by_name"].get(x["item"])
            if not it or any(o["item_id"] == it["id"] and live(o) for o in open_o):
                continue
            left = machine_left(s, week, x["item"])
            lim_left, _wait, _clock = limit_state(s, it)
            qty = int(min(left, lim_left))  # exact: machine stock must land on the target, not past it
            if qty <= 0:
                continue
            o = new_order(s, "buy", it, qty, math.ceil(mc.robust_low(it)) + 1, "machine")
            o.update(machine=x["machine"], refill=week["refill"], timing=x.get("timing"))
            actions.append(("new", o, None))
            slots_used += 1
        used_items |= {mk["by_name"][x["item"]]["id"] for x in week["targets"] if x["item"] in mk["by_name"]}

    # 3) free slots -> new buys
    available += sum(remaining(a[1]) * a[1]["price"] for a in actions if a[0] == "abort" and a[1]["side"] == "buy")
    available -= sum((a[2][0] - a[1]["price"]) * remaining(a[1]) for a in actions
                     if a[0] == "reprice" and a[1]["side"] == "buy")
    free = nslots - slots_used
    if free > 0 and available > 0:
        per = min(s["capital"] * cfg["max_item_share"], available / free)
        ideas = []
        for i in (cand_ids | watch_ids | proven_ids) - used_items:
            it = items[i]
            if it["name"] in banned or (rm.ref_prices(it) or (0,))[0] > cfg["max_price"]:
                continue
            if it["name"] in RECIPE_BY_INPUT:
                x = rm.suggest_process(RECIPE_BY_INPUT[it["name"]], mk, stats, cfg, per)
                if x: ideas.append(x)
            ideas += rm.suggest(it, stats.get(i), cfg, per, i in watch_ids)
        if args.away:  # away mode: only set-and-forget trades for the free slots
            ideas = away_ideas(s, mk, cfg, per, args.away, banned, used_items, watch_ids | proven_ids)
        ideas = [x for x in ideas if x["confidence"] >= cfg["min_conf"] and x["total"] >= cfg["min_profit"]
                 and "jumpy" not in x.get("flags", [])]  # thin, lumpy markets fake margins (Black stone arrows)
        for x in ideas:  # 4-hour buy limit already partly used?
            left, wait, clock = limit_state(s, x["item"])
            units = x["qty"]
            if left >= units or (x["strategy"] == "away" and clock is None):
                continue  # away buys spread over several limit windows by design
            if left >= max(1, units * 0.25):
                k = left / units
                x["qty"] = int(left) if x["strategy"] != "process" else int(left // x["ratio"] * x["ratio"])
                x["total"] *= k
                x["score"] *= k
                x["flags"] = x["flags"] + [f"limit: {int(left):,} left until {clock}"]
            else:  # slot would sit idle until the window resets
                h = x.get("hours") or 6
                x["score"] *= max(h, 6) / max(h + wait, 6)
                x["flags"] = x["flags"] + [f"buy limit resets {clock}, fills after that"]
        cold = {}
        for x in ideas:
            n_ = x["item"]["name"]
            if n_ not in cold:
                cold[n_] = cooling_off(s, n_)
        ideas = [x for x in ideas if not cold[x["item"]["name"]]]
        for x in ideas:  # learn from our own results: proven items up, failures down
            g = record.get(x["item"]["name"])
            if g:
                x["score"] *= g["mult"]
                x["record"] = g["label"]
        ideas.sort(key=lambda x: x["score"], reverse=True)
        picked, dips, seen = [], 0, set()
        for x in ideas:
            if len(picked) >= free:
                break
            iid = x["item"]["id"]
            out_id = x["out"]["id"] if x["strategy"] == "process" else None
            if iid in seen or out_id in seen or (x["strategy"] == "dip" and dips >= cfg["max_dips"]):
                continue
            if x["strategy"] == "dip" and {"falling", "still dropping"} & set(x["flags"]):
                continue  # don't catch falling knives
            seen |= {iid, out_id} - {None}
            dips += x["strategy"] == "dip"
            picked.append(x)
        for x in picked:
            it = x["item"]
            if x["strategy"] == "process":
                step = math.lcm(100, x["ratio"])
                qty = round_qty(x["qty"], it["limit"], per, x["buy"], step if x["qty"] >= step else x["ratio"])
                est = x["profit_out"] * (qty // x["ratio"])
            else:
                qty = round_qty(x["qty"], it["limit"], per, x["buy"], soft=per >= s["capital"] * cfg["max_item_share"] - 1)
                est = x["profit"] * qty
            if qty < 1 or est < cfg["min_profit"]:
                continue
            o = new_order(s, "buy", it, qty, x["buy"], x["strategy"])
            o.update(target_sell=x["sell"], est_profit=est, flags=x["flags"], watch=x["watch"],
                     est_hours=round(x.get("hours", 0), 1))
            if x["strategy"] == "away":
                o.update(hold_days=x["days"], hit=round(x["hit"], 2), worst_dip=round(x["worst_dip"], 3),
                         est_profit=round(x["profit"] * qty * x["hit"]))
            if x.get("record"):
                o["record"] = x["record"]
            if x["strategy"] == "process":
                o["process"] = {"into_id": x["out"]["id"], "into": x["out"]["name"], "ratio": x["ratio"]}
            actions.append(("new", o, None))

    # 4) number and record
    assign_slots(s, actions, reserved_slots(s))
    rank = {"abort": 0, "reprice": 1, "new": 2, "keep": 3}
    # walk the GE screen slot by slot; inside a slot, abort before the replacement
    actions.sort(key=lambda a: (a[1].get("slot") or 99, rank[a[0]]))
    # unique per run: several plans can happen in one half-day (refresh), and widget rows are
    # rebuilt by matching order logs to this id
    plan_id = f"{t:%Y-%m-%d}-{'am' if t.hour < 12 else 'pm'}-{t:%H%M%S}"
    taken = {p["id"] for p in s["plans"]}
    base_id, k = plan_id, 2
    while plan_id in taken:
        plan_id, k = f"{base_id}-{k}", k + 1
    pmap, lines = {}, []
    for n, (kind, o, note) in enumerate(actions, 1):
        pmap[str(n)] = o["id"]
        line = render_action(n, kind, o, note, items, s)
        if o.get("slot"):
            line = line.replace(f"{n}) ", f"{n}) **[Slot {o['slot']}]** ", 1)
        lines.append(line)

    if not args.dry_run:
        for kind, o, note in actions:
            if kind == "abort":
                o["status"] = "cancelled"
                o["closed"] = t.isoformat()
                o.setdefault("log", []).append({"at": t.isoformat(), "action": "abort", "plan": plan_id, "note": note})
            elif kind == "reprice":
                was = o["price"]
                o["price"] = note[0]
                o["placed"] = t.isoformat()
                o.setdefault("log", []).append({"at": t.isoformat(), "action": "reprice", "price": note[0], "was": was,
                                                "plan": plan_id,
                                                "note": note[2], "then_sell": note[1]})
                x = note[3]
                if o["side"] == "buy" and x:
                    o["target_sell"] = note[1]
                    if x["strategy"] != o.get("strategy"):
                        o["strategy"] = x["strategy"]
                        o.pop("process", None)
                        if x["strategy"] == "process":
                            o["process"] = {"into_id": x["out"]["id"], "into": x["out"]["name"], "ratio": x["ratio"]}
            elif kind == "new":
                o["plan"] = plan_id
                if note:
                    o["note"] = note
                s["orders"].append(o)
        s["plans"].append({"id": plan_id, "at": t.isoformat(), "prices_at": mk["fetched"], "map": pmap})
        s["plans"][-1]["snap"] = plan_snapshot(s, s["plans"][-1])
        s["plans"][-1]["fp"] = ledger_fp(s)
        if len(s["plans"]) >= 2 and s["plans"][-2].get("fp") == fp_start:
            # nothing was recorded since the last plan: this is a re-run. Keep comparing against the plan
            # the user last saw, or every badge turns into KEEP and the CHANGE colours vanish
            prev_ = s["plans"][-2]
            base_ = prev_.get("base") or (s["plans"][-3]["id"] if len(s["plans"]) >= 3 else None)
            if base_:
                s["plans"][-1]["base"] = base_
        if saved_cfg:
            cfg.update(saved_cfg)  # the check-in gap applies to this plan only
        save_state(s)

    if saved_cfg:
        cfg.update(saved_cfg)
    md = render_plan(s, t, mk, lines, args.dry_run, len(failed))
    if merge_notes:
        md = md.replace("\n\n**Do these trades:**", "\n\n" + "\n".join(merge_notes) + "\n\n**Do these trades:**", 1)
    if watching:
        md = md.replace("\n\n**Do these trades:**", "\n**Watching mode**: you're at the GE and refresh as soon as "
                        "something fills, so trades are picked for fast fills (profit per hour), sized to fill in ~2h."
                        "\n\n**Do these trades:**", 1)
    elif getattr(args, "next", None):
        gap = hours_until(t, args.next)
        md = md.replace("\n\n**Do these trades:**", f"\nPlanned for your next check-in at **{args.next}** "
                        f"(~{gap:.0f}h): offers are sized to fill by then; a flip takes about 2 periods "
                        "(buy now, sell when you're back), so ranking counts 2 check-ins per slot."
                        "\n\n**Do these trades:**", 1)
    if not args.dry_run:
        (LEDGER / "plans").mkdir(parents=True, exist_ok=True)
        html = write_widget(s, s["plans"][-1])
        md += f'\n\n::preview{{file="{html.as_posix()}"}}'
        (LEDGER / "plans" / f"{plan_id}.md").write_text(md, encoding="utf-8")
    print(md)


# ---------------- copy-button widget ----------------
def plan_rows(s, plan) -> list[dict]:
    """Rebuild a plan's rows from the ledger (works for any saved plan)."""
    rows = []
    by_id = {o["id"]: o for o in s["orders"]}
    for n, oid in sorted(plan["map"].items(), key=lambda kv: int(kv[0])):
        o = by_id[oid]
        log = next((e for e in reversed(o.get("log", [])) if e.get("plan") == plan["id"]), None)
        rem = o["qty"] - sum(f["qty"] for f in o["fills"] if f["at"] < plan["at"])
        row = {"n": int(n), "item": o["name"], "star": bool(o.get("watch")), "slot": o.get("slot"), "oid": oid,
               "item_id": o["item_id"], "machine": o.get("strategy") == "machine", "pinned": bool(o.get("pinned"))}
        if log and log["action"] == "abort":
            row.update(verb="ABORT", qty=rem, price=o["price"],
                       note=f"abort this {o['side']} offer and collect what filled" + (f": {log['note']}" if log.get("note") else ""))
        elif log and log["action"] == "reprice":
            prior = [e for e in o.get("log", []) if e.get("price") and e["at"] < log["at"]]
            row["was_price"] = log.get("was") or (prior[-1]["price"] if prior else None)
            row.update(verb="CHANGE", qty=rem, price=log["price"], note=f"{o['side']} offer: abort and re-place at the new price"
                       + (f"; {log['note']}" if log.get("note") else ""))
            if o["side"] == "buy" and (log.get("then_sell") or o.get("target_sell")):
                row["then_sell"] = log.get("then_sell") or o.get("target_sell")
        elif o.get("plan") == plan["id"]:
            row.update(verb=o["side"].upper(), qty=o["qty"], price=o["price"])
            if o["side"] == "buy" and o.get("strategy") == "machine":
                row["trait"] = f"⚙ {o['machine']}"
            elif o["side"] == "buy":
                row["then_sell"] = o.get("target_sell")
                row["trait"] = trait(o)
                if o.get("process"):
                    row["grind"] = {"into": o["process"]["into"], "n": o["qty"] // o["process"]["ratio"]}
            note = o.get("note") or ""
            if note.startswith("first grind"):
                row["pre"] = note.split(";")[0].capitalize()
                note = note.split("; ", 1)[1] if "; " in note else ""
            if o.get("record"):
                note = f"{note} · {o['record']}" if note else o["record"]
            if note:
                row["note"] = note
        else:
            row.update(verb="KEEP", qty=rem, price=o["price"], note=f"{o['side']} offer still in the GE, leave it")
            if o["side"] == "buy" and o.get("target_sell") and not o.get("process"):
                row["then_sell"] = o["target_sell"]
        row["filled"] = filled(o)
        row["of"] = o["qty"]
        row["state"] = o["status"]
        est = estimate(s, o, None, row.get("price"))
        if est:
            row["est"] = est
        if row.get("qty") is not None and row.get("price") is not None:
            row["side"] = o["side"]
            row["ge_total"] = rm.ge_screen_total(o["side"], row["qty"], row["price"], s["cfg"]["tax_rate"], o["name"])
        rows.append(row)
    return rows


def fill_totals(s, rows):
    """Every card shows its GE total (qty x price; sells after tax), kept for KEEP/finished rows too,
    plus the total of the sell that follows a buy (`then_total`)."""
    rate = s["cfg"]["tax_rate"]
    for r in rows:
        side = r.get("side") or (r.get("verb") or "").lower()
        if side not in ("buy", "sell"):
            continue
        if r.get("ge_total") is None and r.get("qty") is not None and r.get("price") is not None:
            r["ge_total"] = rm.ge_screen_total(side, r["qty"], r["price"], rate, r.get("item", ""))
        q = r.get("of") or r.get("qty")
        if side == "buy" and r.get("then_sell") and q:
            r["then_total"] = rm.ge_screen_total("sell", q, r["then_sell"], rate, r.get("item", ""))


def estimate(s, o, qty=None, price=None):
    """Estimated profit for an offer card: buys use the plan's estimate (or then-sell minus tax and
    cost), sells use the held cost. Finished sells show what was actually made. None = no estimate."""
    if o.get("strategy") == "machine":
        return None
    if o["side"] == "sell" and o["status"] == "done":
        made = [x["profit"] for x in s["realized"] if x.get("order") == o["id"]]
        return {"value": round(sum(made)), "made": True} if made else None
    qty = remaining(o) if qty is None else qty
    price = o["price"] if price is None else price
    rate = s["cfg"]["tax_rate"]
    if o["side"] == "buy":
        if o.get("est_profit") is not None and price == o["price"]:
            v = o["est_profit"] * (qty + filled(o)) / o["qty"] if o["qty"] else o["est_profit"]
        elif o.get("target_sell"):
            v = (o["target_sell"] - rm.ge_tax(o["target_sell"], rate, o["name"]) - price) * (qty + filled(o))
        else:
            return None
        return {"value": round(v), "made": False}
    hold = s["holdings"].get(str(o["item_id"]), {})
    if not hold.get("qty"):
        return None
    cost_each = hold["cost"] / hold["qty"]
    return {"value": round((price - rm.ge_tax(price, rate, o["name"]) - cost_each) * qty), "made": False}


BOARD = "latest.html"  # stable file for the Hermes side panel


def plan_snapshot(s, plan) -> list[dict]:
    """What a plan told the user, per offer: kept with the plan so the next one can show deviations."""
    if plan.get("snap") is not None:
        return plan["snap"]
    return [{k: r.get(k) for k in ("slot", "oid", "item", "side", "price", "of", "verb")}
            for r in plan_rows(s, plan) if r["verb"] != "ABORT" and r.get("price") is not None]


def ledger_fp(s) -> str:
    """Fingerprint of the records a plan reads: open/closed offers, fills, holdings and cash."""
    import hashlib
    parts = [[o["id"], o["status"], o["price"], o["qty"], filled(o), o.get("slot")] for o in s["orders"]]
    parts.append(sorted([k, h["qty"]] for k, h in s["holdings"].items() if h["qty"] > 0))
    parts.append(round(s["cash"]))
    return hashlib.sha1(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:12]


def mark_changes(s, plan, rows) -> None:
    """Flag every row that deviates from the previous report: price, quantity, cancelled, or a
    different offer in the slot. Adds row["changes"] = [{"what", "from", "to"}]."""
    i = next((k for k, p in enumerate(s["plans"]) if p["id"] == plan["id"]), None)
    if not i:
        return
    base = next((p for p in s["plans"] if p["id"] == plan.get("base")), None)  # re-run: keep the plan the user last saw
    prev = plan_snapshot(s, base or s["plans"][i - 1])
    by_oid = {p["oid"]: p for p in prev}
    for r in rows:
        ch = []
        p = by_oid.get(r.get("oid"))
        if r["verb"] == "ABORT":
            ch.append({"what": "cancel", "from": r.get("price"), "to": None})
        elif p:
            if (r["verb"] != "CHANGE" and r.get("price") is not None and p.get("price") is not None
                    and r["price"] != p["price"]):  # a planned re-price has its own (purple) look
                ch.append({"what": "price", "from": p["price"], "to": r["price"]})
            if r.get("of") and p.get("of") and r["of"] != p["of"]:
                ch.append({"what": "qty", "from": p["of"], "to": r["of"]})
            if r.get("slot") and p.get("slot") and r["slot"] != p["slot"]:
                ch.append({"what": "slot", "from": p["slot"], "to": r["slot"]})
        elif r.get("state", "open") == "open":
            was = [x for x in prev if x.get("slot") == r.get("slot") and r.get("slot")]
            if was and was[-1]["item"] == r["item"]:
                continue  # same item, buy finished -> its planned sell: the expected next step, not a change
            ch.append({"what": "new", "from": f"{was[-1]['side'].upper()} {was[-1]['item']}" if was else None,
                       "to": f"{r.get('side', r['verb']).upper()} {r['item']}"})
        if ch:
            r["changes"] = ch


def board_data(s, plan, live: bool = False) -> dict:
    """Everything a plan panel shows. live=True is the always-current board: fills, finished
    offers, and offers recorded after the plan. Used by the panel file and the desk console."""
    t = dt.datetime.fromisoformat(plan["at"])
    rows = plan_rows(s, plan)
    if live:  # offers recorded after the plan (auto-sells, `add`) also belong on the board
        shown = {plan["map"][k] for k in plan["map"]}
        for o in open_orders(s):
            if o["id"] not in shown:
                rows.append({"n": "+", "item": o["name"], "slot": o.get("slot"), "verb": o["side"].upper(),
                             "oid": o["id"], "item_id": o["item_id"],
                             "qty": remaining(o), "price": o["price"], "filled": filled(o), "of": o["qty"],
                             "state": o["status"], "side": o["side"], "note": "listed since the plan",
                             **({"est": e} if (e := estimate(s, o)) else {}),
                             "ge_total": rm.ge_screen_total(o["side"], remaining(o), o["price"],
                                                            s["cfg"]["tax_rate"], o["name"])})
        for r_ in rows:  # finished offers: the plan's instruction no longer applies
            if r_.get("state") == "done":
                r_["note"] = "finished, collect it"
            elif r_.get("state") == "cancelled":
                r_["note"] = "closed, replaced by the offer below" if r_["verb"] == "CHANGE" else "closed"
        rows.sort(key=lambda r_: (r_.get("slot") or 99, r_["state"] == "open"))
    fill_totals(s, rows)
    mark_changes(s, plan, rows)
    real = sum(x["profit"] for x in s["realized"])
    data = {
        "title": f"{t:%A %d %b} — {'morning' if t.hour < 12 else 'afternoon' if t.hour < 17 else 'evening'} plan",
        "subtitle": (f"Updated {now():%H:%M} · cash {gpc(s['cash'])} · realised P/L {'+' if real >= 0 else ''}{gpc(real)}"
                     if live else ""),
        "live": live,
        "rows": rows,
        "footer": "Copy puts the exact item name on your clipboard for the GE search. Prices can't be pasted: "
                  "type them, then check the GE total matches the line under the offer before confirming.",
        "at": plan["at"], "id": plan["id"], "cash": s["cash"], "realised": real,
    }
    return data


def write_widget(s, plan, live: bool = False) -> Path:
    """Render a plan's panel. live=True writes the always-current board (ledger/latest.html),
    which shows fills and finished offers and reloads itself."""
    data = board_data(s, plan, live)
    tpl = (Path(__file__).with_name("plan_widget.html")).read_text(encoding="utf-8")
    blob = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    out = (LEDGER / (BOARD if live else f"plans/{plan['id']}.html")).resolve()
    out.write_text(tpl.replace("/*DATA*/null", blob), encoding="utf-8")
    return out


def cmd_widget(_a):
    s = load_state()
    if not s["plans"]:
        sys.exit("No plan yet.")
    print(f'::preview{{file="{write_widget(s, s["plans"][-1]).as_posix()}"}}')


def merge_duplicate_sells(s) -> list[str]:
    """Two open sell offers for the same item at the same price waste a slot: fold the later one
    into the lower slot (qty added, fills stay with their own order). Returns notes for the plan."""
    notes, seen = [], {}
    for o in sorted(open_orders(s), key=lambda o: (o.get("slot") or 99, o["id"])):
        if o["side"] != "sell":
            continue
        k = (o["item_id"], o["price"])
        keep = seen.get(k)
        if keep is None:
            seen[k] = o
            continue
        extra = remaining(o)
        keep["qty"] += extra
        o["qty"] = filled(o)
        o["status"] = "done" if filled(o) else "cancelled"
        o["closed"] = now().isoformat()
        o.setdefault("log", []).append({"at": now().isoformat(), "action": "merge", "note": f"merged into {keep['id']}"})
        notes.append(f"**Combine** the two {o['name']} sells @ {o['price']:,} into slot {keep.get('slot')}: "
                     f"one offer for **{remaining(keep):,}** (abort the one in slot {o.get('slot')}, collect, and add it).")
    return notes


def reserved_slots(s) -> set[int]:
    """GE slots the user keeps for their own offers (outside the desk): never planned into."""
    return set(s.get("cfg", {}).get("reserved_slots", []))


def free_slots(s, exclude=()) -> list[int]:
    taken = {o.get("slot") for o in open_orders(s) if o["id"] not in exclude} | reserved_slots(s)
    return [k for k in range(1, SLOTS + 1) if k not in taken]


def assign_slots(s, actions, reserved=()):
    """Give every live offer a GE slot (1-8). Kept/changed offers stay where they are; an aborted
    offer frees its slot; new offers take a slot just freed for the same item, else the lowest free."""
    live = [a for a in actions if a[0] != "abort"]
    taken = {a[1]["slot"] for a in live if a[1].get("slot")} | set(reserved)
    freed_by_item = {a[1]["item_id"]: a[1]["slot"] for a in actions if a[0] == "abort" and a[1].get("slot")}
    for kind, o, _ in live:
        if o.get("slot") and o["slot"] in taken and kind != "new":
            continue
        want = freed_by_item.get(o["item_id"])
        if want and want not in taken:
            o["slot"] = want
        else:
            free = [k for k in range(1, SLOTS + 1) if k not in taken]
            o["slot"] = free[0] if free else None
        if o["slot"]:
            taken.add(o["slot"])


def trait(o) -> str:
    """Speed label shown on every buy: ⚡ fast (≤ 8 h in a slot), 🕒 slow, 🧳 away (multi-day)."""
    if o.get("strategy") == "machine":
        return f"⚙ {o.get('machine', 'machine')}"
    if o.get("strategy") == "away":
        return f"🧳 away {o.get('hold_days', 3):g}d"
    if o.get("strategy") == "dip":
        return "🕒 slow (dip, days)"
    h = o.get("est_hours") or 0
    hrs = f" ~{max(1, round(h))}h" if h else ""
    return f"⚡ fast{hrs}" if h and h <= 8 else f"🕒 slow{hrs}"


def new_order(s, side, it, qty, price, strategy):
    oid = f"T{s['next_id']}"
    s["next_id"] += 1
    return {"id": oid, "side": side, "item_id": it["id"], "name": it["name"], "qty": int(qty),
            "price": int(price), "fills": [], "status": "open", "placed": now().isoformat(),
            "strategy": strategy, "told_price": int(price), "told_qty": int(qty)}


def mistakes(o) -> list[str]:
    """What the USER entered in the GE that costs money and differs from what the desk told them: a buy above
    the told price, a sell below it, a bigger size, or the sell price typed into a buy. Shown as red in chat."""
    out = []
    told = {o.get("told_price")} | {e.get(k) for e in o.get("log", []) if e.get("action") == "reprice" for k in ("price", "was")}
    told = {int(p) for p in told if p}
    if not told:
        return out  # older order: we never stored what the user was told
    price, name = o["price"], o["name"]
    if o["side"] == "buy":
        hi = max(told)
        if o.get("target_sell") and price == o["target_sell"] and hi != o["target_sell"]:
            out.append(f"{name}: you BOUGHT at {price:,}, which is the SELL price. Planned {hi:,}.")
        elif price > hi * 1.005:
            out.append(f"{name}: bought at {price:,}, {100 * (price / hi - 1):.1f}% above the planned {hi:,} "
                       f"(costs about {(price - hi) * o['qty']:,.0f} gp).")
    else:
        lo = min(told)
        if price < lo * 0.995:
            out.append(f"{name}: sold at {price:,}, {100 * (1 - price / lo):.1f}% below the planned {lo:,} "
                       f"(costs about {(lo - price) * o['qty']:,.0f} gp).")
    tq = o.get("told_qty")
    if tq and o["qty"] > tq * 1.05:
        out.append(f"{name}: quantity {o['qty']:,} is bigger than the planned {tq:,}.")
    return out


def print_mistakes(o) -> None:
    for m_ in mistakes(o):
        print(f"RED CHECK: {m_}")


STATS: dict = {}


def market(items, iid):
    it = items.get(iid)
    rp = rm.ref_prices(it, STATS.get(iid)) if it else None
    return f" · market {gp(rp[0] - 1)}–{gp(rp[1] + 1)}" if rp else ""


def render_action(n, kind, o, note, items, s):
    rem = remaining(o)
    side = o["side"].upper()
    star = "★ " if o.get("watch") else ""
    mkt = market(items, o["item_id"])
    if kind == "abort":
        return (f"{n}) **ABORT** {o['side']} offer {o['name']} @ {gp(o['price'])} ({gp(rem)} left){mkt}. "
                f"Collect whatever filled. *{note}*")
    if kind == "reprice":
        new_price, _sell, why, x = note
        extra = f" · then sell @ {gp(x['sell'])}" if x else ""
        return (f"{n}) 🟣 **RE-PRICE** {side} {o['name']}: abort and re-place at **{gp(new_price)}** "
                f"for the remaining **{gp(rem)}** (was {gp(o['price'])}){mkt}{extra}" + (f". *{why}*" if why else ""))
    if kind == "new" and o["side"] == "buy":
        flags = f" · ⚑ {', '.join(o['flags'])}" if o.get("flags") else ""
        flags += f" · {o['record']}" if o.get("record") else ""
        head = f"{n}) **BUY** {star}{o['name']} — **{gp(o['qty'])} @ {gp(o['price'])}** (GE total {gp(o['qty'] * o['price'])}){mkt}"
        if o["strategy"] == "machine":
            refill = dt.datetime.fromisoformat(o["refill"])
            tm = o.get("timing")
            tip = f" · usually cheapest {(tm['day'] + ' ' + tm['hours']).strip()}" if tm else ""
            return f"{head} · ⚙ for the {o['machine']}, goes in {refill:%a %H:%M}{tip}"
        if o["strategy"] == "process":
            p = o["process"]
            return (f"{head} → grind into **{gp(o['qty'] // p['ratio'])} {p['into']}** → sell @ {gp(o['target_sell'])}"
                    f"{market(items, p['into_id'])} · est. +{gpc(o['est_profit'])}{flags}")
        kind_txt = trait(o)
        if o["strategy"] == "away":
            kind_txt += (f" · hit that price within {o['hold_days']:g}d in {o['hit']:.0%} of past cases"
                         f" · worst dip −{o['worst_dip']:.0%}")
        return f"{head} · then sell @ {gp(o['target_sell'])} · {kind_txt} · est. +{gpc(o['est_profit'])}{flags}"
    if kind == "new":
        hold = s["holdings"].get(str(o["item_id"]), {})
        cost_each = hold.get("cost", 0) / hold["qty"] if hold.get("qty") else 0
        tax = rm.ge_tax(o["price"], s["cfg"]["tax_rate"], o["name"])
        est = (o["price"] - tax - cost_each) * o["qty"]
        pre = f"*{note.split(';')[0]}*, then " if note and note.startswith("first grind") else ""
        tail = note.split("; ", 1)[1] if note and note.startswith("first grind") and "; " in note else (
            None if note and note.startswith("first grind") else note)
        ge = rm.ge_screen_total("sell", o["qty"], o["price"], s["cfg"]["tax_rate"], o["name"])
        return (f"{n}) {pre}**SELL** {o['name']} — **{gp(o['qty'])} @ {gp(o['price'])}** (GE total {gp(ge)} after tax){mkt} · "
                f"paid {gp(cost_each)} ea · est. {'+' if est >= 0 else ''}{gpc(est)} after tax"
                + (f". *{tail}*" if tail else ""))
    then = (f" · **when bought, sell @ {gp(o['target_sell'])}**" if o["side"] == "buy" and o.get("target_sell")
            and not o.get("process") else "")
    return (f"{n}) keep: {side} {o['name']} {gp(rem)}/{gp(o['qty'])} left @ {gp(o['price'])}{mkt}{then} "
            f"(placed {hours_since(o['placed']):.0f}h ago)")


def render_plan(s, t, mk, lines, dry, failed=0):
    fetched = dt.datetime.fromtimestamp(mk["fetched"]).astimezone()
    real = sum(r["profit"] for r in s["realized"])
    held_cost = sum(h["cost"] for h in s["holdings"].values() if h["qty"] > 0)
    slots = len([ln for ln in lines if "**ABORT**" not in ln])
    out = [
        f"## {t:%A %d %b} — {'morning' if t.hour < 12 else 'afternoon' if t.hour < 17 else 'evening'} plan" + (" (DRY RUN)" if dry else ""),
        f"Live GE prices as of {fetched:%H:%M} · slots after this plan: {slots}/{SLOTS} · ★ = your watchlist",
        "",
        "**Do these trades:**" if lines else "**Nothing to do this round.** No idea cleared the bar.",
        *lines,
        "",
        f"Cash {gpc(s['cash'])} (tied in buy offers {gpc(reserved_cash(s))}) · items held at cost {gpc(held_cost)} · "
        f"realised P/L {'+' if real >= 0 else ''}{gpc(real)} · capital cap {gpc(s['capital'])}",
        *([machine_note(s, s["machines"]["week"])] if s.get("machines", {}).get("week")
          and mc.in_buy_window(t, s["machines"]) else []),
        *([f"_Note: price history unavailable for {failed} items this run; they were skipped._"] if failed else []),
        "",
        "_Reply with feedback per number, e.g. “1 done, 2 bought 3,000 @ 2,065, 3 never placed, "
        "4 sold 50% @ 199k”. Anything you don't mention is assumed still sitting in the GE._",
    ]
    return "\n".join(out)


# ---------------- feedback ----------------
def apply_fill(s, o, q, price):
    rate = s["cfg"]["tax_rate"]
    key = str(o["item_id"])
    t = now().isoformat()
    o["fills"].append({"qty": q, "price": price, "at": t})
    if o["side"] == "buy":
        lr = s.setdefault("limit_resets", {})
        cur = lr.get(key)
        if not cur or dt.datetime.fromisoformat(cur) <= now():  # first fill opens a new 4h window
            # anchor on the fill's own timestamp so this fill counts inside its window
            lr[key] = (dt.datetime.fromisoformat(t) + dt.timedelta(hours=4)).isoformat()
            s.get("limit_used", {}).pop(key, None)
        if o.get("strategy") == "machine":  # goes into the machine on refill day; paid from the machine pot
            w = s.get("machines", {}).get("week")
            if w and w["refill"] == o.get("refill"):
                w["bought"][o["name"]] = w["bought"].get(o["name"], 0) + q
                w["spent"] += q * price
            if remaining(o) <= 0:
                o["status"] = "done"
                o["closed"] = t
            return
        s["cash"] -= q * price
        h = s["holdings"].setdefault(key, {"name": o["name"], "qty": 0, "cost": 0})
        if h["qty"] <= 0:
            h.update(since=t, strategy=o.get("strategy", "spread"), cost=0, qty=0)
        h["qty"] += q
        h["cost"] += q * price
        h["target_sell"] = o.get("target_sell")
        if o.get("hold_days"):
            h["hold_days"] = o["hold_days"]
        if o.get("process"):
            h["process"] = o["process"]
    else:
        h = s["holdings"].get(key)
        if not h or h["qty"] < q:
            sys.exit(f"Ledger only holds {h['qty'] if h else 0} {o['name']}; can't sell {q}.")
        tax = rm.ge_tax(price, rate, o["name"]) * q
        cost_each = h["cost"] / h["qty"]
        s["cash"] += q * price - tax
        h["qty"] -= q
        h["cost"] = h["cost"] - cost_each * q if h["qty"] else 0
        s["realized"].append({"at": t, "name": o["name"], "item_id": o["item_id"], "order": o["id"], "qty": q, "buy_each": round(cost_each, 2),
                              "sell_each": price, "tax": tax, "profit": round(q * price - tax - cost_each * q)})
    if remaining(o) <= 0:
        o["status"] = "done"
        o["closed"] = t


def cmd_fill(a):
    s = load_state()
    o = order_by_number(s, a.n)
    if a.to is not None:
        q = a.to - filled(o)
    else:
        q = a.qty if a.qty is not None else remaining(o)
    if q < 0 or q > remaining(o):
        sys.exit(f"Bad quantity {q}: {gp(filled(o))}/{gp(o['qty'])} already filled.")
    if q:
        apply_fill(s, o, q, a.price if a.price is not None else o["price"])
        if a.price is not None:
            tmp = dict(o, price=a.price)
            print_mistakes(tmp)
    if a.close and o["status"] == "open":
        o["status"] = "cancelled"
        o["closed"] = now().isoformat()
    msg = ""
    # The plan's "then sell @" is the agreed next step: once a buy is finished, the user lists it
    # right away, so record that sell offer now (unless --no-sell or it's a grind-first order).
    if (o["side"] == "buy" and o["status"] != "open" and o.get("target_sell") and not o.get("process")
            and not a.no_sell and filled(o) > 0):
        sell = new_order(s, "sell", {"id": o["item_id"], "name": o["name"]}, filled(o), o["target_sell"],
                         o.get("strategy", "spread"))
        sell.update(plan=s["plans"][-1]["id"], note="listed at the plan's sell price", watch=o.get("watch", False),
                    slot=o.get("slot"))
        s["orders"].append(sell)
        m = s["plans"][-1]["map"]
        n = max(map(int, m)) + 1
        m[str(n)] = sell["id"]
        msg = (f" Sell offer recorded as trade {n}: {gp(filled(o))} @ {gp(o['target_sell'])}"
               + (f" (slot {sell['slot']})." if sell.get("slot") else "."))
    save_state(s)
    print(f"{o['id']} {o['side']} {o['name']}: +{gp(q)} @ {gp(a.price or o['price'])} → "
          f"{gp(filled(o))}/{gp(o['qty'])} filled, status {o['status']}. Cash {gp(s['cash'])}.{msg}")


def cmd_edit(a):
    """The offer sits in the GE at a different price/qty than the ledger says (e.g. a CHANGE not done)."""
    s = load_state()
    o = order_by_number(s, a.n)
    if a.price is not None:
        o["price"] = a.price
    if getattr(a, "slot", None):
        o["slot"] = a.slot
    if a.pin:
        o["pinned"] = True  # user's decision: plans keep this offer as-is, never re-price it
    if a.qty is not None:
        if a.qty < filled(o):
            sys.exit(f"{gp(filled(o))} already filled; qty can't go below that.")
        o["qty"] = a.qty
    o.setdefault("log", []).append({"at": now().isoformat(), "action": "edit", "price": o["price"], "qty": o["qty"]})
    save_state(s)
    print(f"{o['id']} {o['side']} {o['name']}: now {gp(o['qty'])} @ {gp(o['price'])} ({gp(filled(o))} filled).")
    print_mistakes(o)


def cmd_cancel(a):
    s = load_state()
    o = order_by_number(s, a.n)
    o["status"] = "cancelled"
    o["closed"] = now().isoformat()
    save_state(s)
    print(f"{o['id']} {o['side']} {o['name']} cancelled ({gp(filled(o))}/{gp(o['qty'])} had filled).")


def cmd_reopen(a):
    """An offer the plan aborted (or that was cancelled) is actually still in the GE."""
    s = load_state()
    o = order_by_number(s, a.n)
    if o["status"] == "open":
        sys.exit(f"{o['id']} is already open.")
    o["status"] = "open"
    o.pop("closed", None)
    o.setdefault("log", []).append({"at": now().isoformat(), "action": "edit", "note": "reopened: still in the GE"})
    save_state(s)
    print(f"{o['id']} {o['side']} {o['name']} reopened ({gp(filled(o))}/{gp(o['qty'])} filled).")


def cmd_set(a):
    s = load_state()
    if a.cash is not None: s["cash"] = a.cash
    if a.capital is not None: s["capital"] = a.capital
    if a.tax is not None: s["cfg"]["tax_rate"] = a.tax / 100
    if a.reserve_slots is not None:  # slots you use yourself, e.g. --reserve-slots 2 (none: --reserve-slots "")
        s["cfg"]["reserved_slots"] = sorted({int(x) for x in a.reserve_slots.replace(",", " ").split()})
    save_state(s)
    print(f"cash {gp(s['cash'])} · capital {gp(s['capital'])} · tax {s['cfg']['tax_rate']:.1%}")


def _item_ids():
    return {m["name"]: m["id"] for m in rm.get_json(f"{rm.RT}/mapping")}


def cmd_holding(a):
    s = load_state()
    ids = _item_ids()
    if a.name not in ids:
        sys.exit(f"Unknown GE item name: {a.name!r} (case-sensitive, as on the wiki)")
    h = s["holdings"].setdefault(str(ids[a.name]), {"name": a.name, "qty": 0, "cost": 0})
    if h["qty"] <= 0:
        h.update(since=now().isoformat(), strategy="spread")
    h["qty"] += a.qty
    h["cost"] += a.qty * a.cost_each
    if a.name in RECIPE_BY_INPUT:
        r = RECIPE_BY_INPUT[a.name]
        h["process"] = {"into_id": ids[r[2]], "into": r[2], "ratio": r[1]}
    save_state(s)
    print(f"Holding {a.name}: {gp(h['qty'])} at {gp(h['cost'] / h['qty'])} ea")


def cmd_add(a):
    """Record an offer the user placed outside a plan; it gets the next number in the latest plan."""
    s = load_state()
    ids = _item_ids()
    if a.name not in ids:
        sys.exit(f"Unknown GE item name: {a.name!r} (case-sensitive, as on the wiki)")
    iid = ids[a.name]
    h = None
    if a.side == "sell":
        h = s["holdings"].get(str(iid))
        on_sale = sum(remaining(o) for o in open_orders(s) if o["side"] == "sell" and o["item_id"] == iid)
        if not h or h["qty"] - on_sale < a.qty:
            sys.exit(f"Ledger holds {h['qty'] if h else 0} {a.name} ({on_sale} already on sale); can't list {a.qty}.")
    o = new_order(s, a.side, {"id": iid, "name": a.name}, a.qty, a.price, (h or {}).get("strategy", "spread") if a.side == "sell" else "spread")
    if a.side == "buy":
        o["target_sell"] = None
    o["plan"] = s["plans"][-1]["id"] if s["plans"] else "manual"
    o["note"] = "placed by you"
    o["slot"] = a.slot or (free_slots(s) or [None])[0]
    s["orders"].append(o)
    if s["plans"]:
        m = s["plans"][-1]["map"]
        n = max(map(int, m)) + 1 if m else 1
        m[str(n)] = o["id"]
    save_state(s)
    print(f"Added trade {n if s['plans'] else '?'}: {o['id']} {a.side} {gp(a.qty)} {a.name} @ {gp(a.price)}")


def cmd_limit(a):
    """User says when an item's 4h buy limit resets (and optionally how much was used)."""
    s = load_state()
    ids = _item_ids()
    if a.name not in ids:
        sys.exit(f"Unknown GE item name: {a.name!r}")
    hh, mm = map(int, a.resets.split(":"))
    t = now()
    reset = t.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if reset <= t:
        reset += dt.timedelta(days=1)
    s.setdefault("limit_resets", {})[str(ids[a.name])] = reset.isoformat()
    if a.used is not None:
        s.setdefault("limit_used", {})[str(ids[a.name])] = a.used
    save_state(s)
    print(f"{a.name}: buy limit resets at {reset:%H:%M}" + (f", {gp(a.used)} used" if a.used is not None else ""))


def cmd_deposit(a):
    """Add (or with a negative amount, withdraw) money; raises the capital cap by the same amount."""
    s = load_state()
    s["cash"] += a.amount
    s["capital"] += a.amount
    s.setdefault("deposits", []).append({"at": now().isoformat(), "amount": a.amount, "note": a.note or ""})
    save_state(s)
    print(f"{'Added' if a.amount >= 0 else 'Withdrew'} {gp(abs(a.amount))} · cash {gp(s['cash'])} · capital {gp(s['capital'])}")


def cmd_machines(a):
    """Weekly machine report + this week's shopping list. --setup alch=2,disasm=1 changes what's built."""
    s = load_state()
    m = machine_state(s)
    if a.setup:
        m["setup"] = {k: int(v) for k, v in (p.split("=") for p in a.setup.split(","))}
        a.refresh = True
    w = machine_week(s, now(), force=a.refresh)
    for spec in a.loaded or []:  # inside the machines: --loaded alch="Water battlestaff=10000@2026-10-27T18:00"
        kind, rest = spec.split("=", 1)
        rest, _, when = rest.strip('"').partition("@")
        name, q = rest.rsplit("=", 1)
        at = dt.datetime.fromisoformat(when).astimezone() if when else now()
        m.setdefault("loaded", {})[kind] = {"item": name, "qty": gp_arg(q), "at": at.isoformat()}
    for spec in getattr(a, "reserve", None) or []:  # stock to HAVE when loading the machines: --reserve alch=10000
        kind, q = spec.split("=", 1)
        kind = {"nature": "Nature rune", "charges": mc.DC}.get(kind, kind)
        m.setdefault("reserve", {})[kind] = gp_arg(q)
    for kind in getattr(a, "own", None) or []:  # the user supplies this kind themselves: --own plank (--own -plank to undo)
        own = m.setdefault("own", [])
        if kind.startswith("-"):
            if kind[1:] in own: own.remove(kind[1:])
        elif kind not in own:
            own.append(kind)
    for spec in getattr(a, "keep", None) or []:  # stock to KEEP in the bank after loading: --keep plank=15000
        kind, q = spec.split("=", 1)
        m.setdefault("keep", {})[kind] = gp_arg(q)
    ensure_supplies(s, w)
    for spec in a.bank or []:  # held in the bank for the next load: --bank disasm="Yak-hide=1626"
        kind, rest = spec.split("=", 1)
        name, q = rest.strip('"').rsplit("=", 1)
        w.setdefault("bank", {}).setdefault(kind, {})[name] = gp_arg(q)
    for pick in a.pick or []:  # the user decides the week's item: --pick alch="Water battlestaff"
        kind, name = pick.split("=", 1)
        rep = json.loads((LEDGER / "machines.json").read_text(encoding="utf-8"))
        d = rep["machines"][kind]
        row = next((x for x in d["items"] + d.get("current", []) if x["item"].lower() == name.strip('"').lower()), None)
        if not row:
            sys.exit(f"{name} isn't an analysed input for {kind}; options: {', '.join(x['item'] for x in d['items'])}")
        k = m["setup"].get(kind, 1)
        qty = min(d["per_week"] * k, row["per_week_max"])
        qty = qty // 100 * 100 if qty >= 100 else qty
        w["targets"] = [x for x in w["targets"] if x["kind"] != kind] + [{
            "machine": mc.MACHINES[kind]["name"], "kind": kind, "item": row["item"], "qty": qty,
            "buy_at": row["buy_at"], "timing": row.get("timing"), "p10": row["p10"], "picked": True}]
    save_state(s)
    print(w["report"])
    refill = dt.datetime.fromisoformat(w["refill"])
    print(f"\n## Shopping list for {refill:%A %d %b %H:%M} (machines: "
          + ", ".join(f"{k}× {mc.MACHINES[x]['name']}" for x, k in m["setup"].items() if k) + ")")
    for x in w["targets"]:
        tm = x.get("timing")
        what = (f"{x['item']} (a week's use is {x['qty']:,}) for the {x['machine']}" if x["kind"] == SUPPLY
                else f"{x['qty']:,} {x['item']} for the {x['machine']} @ about {x['buy_at']:,}")
        print(f"- {what}"
              + (f" · usually cheapest {(tm['day'] + ' ' + tm['hours']).strip()}" if tm else "")
              + f" · bought {w['bought'].get(x['item'], 0):,} · **still to buy {machine_left(s, w, x['item']):,}**")
    for kind, items in w.get("bank", {}).items():
        where = "machine supplies" if kind == SUPPLY else f"the {mc.MACHINES[kind]['name']}"
        print(f"- In the bank for {where}: " + ", ".join(f"{q:,} {n}" for n, q in items.items()))
    if m.get("reserve"):
        print("- Stock to have when you load the machines: " + ", ".join(
            f"{q:,} {'whatever the ' + mc.MACHINES[k]['name'] + ' uses' if k in mc.MACHINES else k}"
            for k, q in m["reserve"].items()))
    for kind, p in project_loaded(s, w).items():
        name = mc.MACHINES[kind]["name"]
        print(f"- Inside the {name}(s): {p['qty']:,} {p['item']}, empty by "
              f"{dt.datetime.fromisoformat(p['runs_out']):%a %d %b %H:%M}"
              + (f" → idle {p['idle_h']:.0f}h before the refill" if p["idle_h"] > 0
                 else f"; {p['at_refill']:,} still inside at the refill, so topping up to the "
                      f"{machine_cap(s, kind):,} cap takes {machine_cap(s, kind) - p['at_refill']:,}"))
    start = refill - dt.timedelta(days=m["buy_days"])
    print(f"\nPlans add these buys automatically from {start:%a %d %b %H:%M}. Cost so far {gpc(w['spent'])} "
          "(machine pot, separate from flipping cash).")


def cmd_block(a):
    s = load_state()
    bl = s["cfg"].setdefault("blacklist", [])
    if a.action == "add" and a.name not in bl:
        bl.append(a.name)
    elif a.action == "rm" and a.name in bl:
        bl.remove(a.name)
    save_state(s)
    print(f"Never trade ({len(bl)}): " + (", ".join(sorted(bl)) or "—"))


def cmd_watch(a):
    s = load_state()
    wl = s["cfg"]["watchlist"]
    if a.action == "add":
        if a.name not in _item_ids():
            sys.exit(f"Unknown GE item name: {a.name!r}")
        if a.name not in wl:
            wl.append(a.name)
        save_state(s)
    elif a.action == "rm":
        if a.name in wl:
            wl.remove(a.name)
        save_state(s)
    print(f"Watchlist ({len(wl)}): " + ", ".join(sorted(wl)))


def cmd_totals(_a):
    """Short performance summary ("Totals")."""
    s = load_state()
    start_cap = s.get("start_capital", 100_000_000) + sum(x["amount"] for x in s.get("deposits", []))
    # one trade = one sell offer (partial fills of the same offer merged)
    trades: dict = {}
    for r_ in s["realized"]:
        key = r_.get("order") or f"{r_['name']}@{r_['sell_each']}"
        t_ = trades.setdefault(key, {"name": r_["name"], "profit": 0, "cost": 0, "last": r_["at"], "item_id": r_.get("item_id")})
        t_["profit"] += r_["profit"]
        t_["cost"] += r_["buy_each"] * r_["qty"]
        t_["last"] = max(t_["last"], r_["at"])
    # trade duration: from the first buy fill of that item before the sale to the last sell fill
    buys = [(f["at"], o["name"]) for o in s["orders"] if o["side"] == "buy" for f in o["fills"]]
    durs = []
    for t_ in trades.values():
        prior = [at for at, n in buys if n == t_["name"] and at <= t_["last"]]
        if prior:
            durs.append((dt.datetime.fromisoformat(t_["last"]) - dt.datetime.fromisoformat(max(prior))).total_seconds() / 3600)
    realised = sum(t_["profit"] for t_ in trades.values())
    held_cost = sum(h["cost"] for h in s["holdings"].values() if h["qty"] > 0)
    total = s["cash"] + held_cost
    n = len(trades)
    wins = [t_ for t_ in trades.values() if t_["profit"] > 0]
    # unrealised: holdings marked at what they'd fetch now (live instant-buy side, after tax)
    unreal = None
    try:
        mk = rm.load_market()
        unreal = 0
        for k, h in s["holdings"].items():
            if h["qty"] <= 0:
                continue
            it = mk["items"].get(int(k))
            rp = rm.ref_prices(it) if it else None
            if rp:
                unreal += (rm.net_sell(rp[1], s["cfg"]["tax_rate"], h["name"]) * h["qty"]) - h["cost"]
    except Exception:
        pass
    first = s["plans"][0]["at"] if s["plans"] else None  # desk start = first plan
    days = max(hours_since(first) / 24, 1 / 24) if first else None
    sign = lambda v: ("+" if v >= 0 else "") + gpc(v)  # noqa: E731
    print(f"Total profit: {sign(realised)} realised" + (f" · {sign(unreal)} unrealised (items still held, if sold at today's prices)" if unreal is not None else ""))
    dep = sum(x["amount"] for x in s.get("deposits", []))
    started = f"put in {gpc(start_cap)}" + (f" = {gpc(start_cap - dep)} start + {gpc(dep)} added" if dep else "")
    print(f"Total money: {gpc(total)} ({started}, {sign(total - start_cap)}, {(total / start_cap - 1) * 100:+.1f}%) "
          f"= {gpc(s['cash'])} cash + {gpc(held_cost)} in items at cost")
    print(f"Trades completed: {n} · {len(wins)} won, {n - len(wins)} lost" + (f" · win rate {len(wins) / n:.0%}" if n else ""))
    if durs:
        print(f"Average trade time: {statistics.fmean(durs):.1f} h (buy filled → sold, by report times)")
    if n:
        avg = realised / n
        roi = realised / sum(t_["cost"] for t_ in trades.values())
        best = max(trades.values(), key=lambda t_: t_["profit"])
        worst = min(trades.values(), key=lambda t_: t_["profit"])
        print(f"Average profit per trade: {sign(avg)} · average return {roi:.1%} per trade")
        print(f"Best: {best['name']} {sign(best['profit'])} · Worst: {worst['name']} {sign(worst['profit'])}")
    if days:
        print(f"Pace: {sign(realised / days)} per day over {days:.1f} days")
    open_o = open_orders(s)
    print(f"In the GE now: {len(open_o)}/{SLOTS} slots ({sum(o['side'] == 'buy' for o in open_o)} buys, "
          f"{sum(o['side'] == 'sell' for o in open_o)} sells)")


def cmd_status(_a):
    s = load_state()
    rec = track_record(s)
    if rec:
        print("Track record (ranking multiplier):")
        for name, g in sorted(rec.items(), key=lambda kv: -kv[1]["mult"]):
            print(f"  {name}: ×{g['mult']:.2f}  {g['label']}")
    print(f"Cash {gp(s['cash'])} · in buy offers {gp(reserved_cash(s))} · capital cap {gp(s['capital'])}")
    real = s["realized"]
    print(f"Realised P/L {gp(sum(r['profit'] for r in real))} over {len(real)} sales")
    print("Holdings:")
    for k, h in s["holdings"].items():
        if h["qty"] > 0:
            print(f"  {h['name']}: {gp(h['qty'])} @ {gp(h['cost'] / h['qty'])} ea (since {h['since'][:16]})")
    if s["plans"]:
        p = s["plans"][-1]
        print(f"Latest plan {p['id']}:")
        for n, oid in p["map"].items():
            o = next(x for x in s["orders"] if x["id"] == oid)
            print(f"  {n}) {o['id']} {o['side']} {o['name']} {gp(filled(o))}/{gp(o['qty'])} @ {gp(o['price'])} [{o['status']}]")


def cmd_prep(a):
    """Start of a refresh: back up the ledger, then print the time, status and the open orders by id and slot."""
    LEDGER.mkdir(exist_ok=True)
    (LEDGER / "backups").mkdir(exist_ok=True)
    stamp = now().strftime("%H%M%S")
    if STATE.exists():
        shutil.copy(STATE, LEDGER / "backups" / f"state-before-{a.tag}-{stamp}.json")
    print(now().strftime("%a %H:%M"))
    cmd_status(a)
    s = load_state()
    print("Open orders (id, slot, side, item, filled/qty, price):")
    for o in open_orders(s):
        print(f"  {o['id']} slot {o.get('slot')} {o['side']} {o['name']} {gp(filled(o))}/{gp(o['qty'])} @ {gp(o['price'])}")


def cmd_wrap(_a):
    """End of a refresh: the totals lines and the Mahogany plank price (the 1,200+ sell signal)."""
    cmd_totals(_a)
    it = (rm.load_market()["by_name"]).get("Mahogany plank")
    if it:
        print(f"plank {it['low']} {it['high']}")


def gp_arg(v: str) -> int:
    v = v.lower().replace(",", "").replace("_", "")
    mult = {"k": 1e3, "m": 1e6, "b": 1e9}.get(v[-1], 1)
    return round(float(v[:-1] if v[-1] in "kmb" else v) * mult)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan"); p.add_argument("--dry-run", action="store_true")
    p.add_argument("--review-all", action="store_true")
    p.add_argument("--away", type=float, metavar="DAYS", help="fill free slots with set-and-forget trades for DAYS away")
    p.add_argument("--next", metavar="HH:MM", help="your next check-in (local time): size and rank trades for that gap")
    p.set_defaults(fn=cmd_plan)
    sub.add_parser("status").set_defaults(fn=cmd_status)
    p = sub.add_parser("fill"); p.add_argument("n", type=int)
    g = p.add_mutually_exclusive_group(); g.add_argument("--qty", type=gp_arg); g.add_argument("--to", type=gp_arg)
    p.add_argument("--price", type=gp_arg); p.add_argument("--close", action="store_true")
    p.add_argument("--no-sell", action="store_true", help="don't auto-record the follow-up sell offer")
    p.set_defaults(fn=cmd_fill)
    p = sub.add_parser("cancel"); p.add_argument("n", type=int); p.set_defaults(fn=cmd_cancel)
    p = sub.add_parser("reopen", help="an offer the plan aborted is still in the GE")
    p.add_argument("n", type=int); p.set_defaults(fn=cmd_reopen)
    p = sub.add_parser("set"); p.add_argument("--cash", type=gp_arg); p.add_argument("--capital", type=gp_arg)
    p.add_argument("--tax", type=float)
    p.add_argument("--reserve-slots", help="GE slots you use yourself; the desk never plans into them, e.g. 2")
    p.set_defaults(fn=cmd_set)
    p = sub.add_parser("holding"); p.add_argument("name"); p.add_argument("qty", type=gp_arg)
    p.add_argument("cost_each", type=gp_arg); p.set_defaults(fn=cmd_holding)
    sub.add_parser("widget").set_defaults(fn=cmd_widget)
    sub.add_parser("totals").set_defaults(fn=cmd_totals)
    p = sub.add_parser("prep", help="start of a refresh: back up the ledger and print status + open orders")
    p.add_argument("--tag", default="refresh"); p.set_defaults(fn=cmd_prep)
    sub.add_parser("wrap", help="end of a refresh: totals and the plank price").set_defaults(fn=cmd_wrap)
    p = sub.add_parser("machines"); p.add_argument("--refresh", action="store_true"); p.add_argument("--setup")
    p.add_argument("--loaded", action="append",
                   help='inside the machines, e.g. --loaded alch="Water battlestaff=10000@2026-10-27T18:00"')
    p.add_argument("--bank", action="append", help='in the bank for the next load, e.g. --bank disasm="Yak-hide=1626"')
    p.add_argument("--pick", action="append", help='choose the week\'s item, e.g. --pick alch="Water battlestaff"')
    p.add_argument("--reserve", action="append",
                   help="stock to have when loading the machines, e.g. --reserve alch=10000 / nature=100k / charges=1000")
    p.add_argument("--own", action="append",
                   help="the machine kind is loaded from your own supply, so the planner never buys it, e.g. --own plank")
    p.add_argument("--keep", action="append",
                   help="stock to keep in the bank AFTER loading (on top of what the machines take), e.g. --keep plank=15000")
    p.set_defaults(fn=cmd_machines)
    p = sub.add_parser("deposit"); p.add_argument("amount", type=gp_arg); p.add_argument("--note")
    p.set_defaults(fn=cmd_deposit)
    p = sub.add_parser("limit"); p.add_argument("name"); p.add_argument("--resets", required=True)
    p.add_argument("--used", type=gp_arg); p.set_defaults(fn=cmd_limit)
    p = sub.add_parser("block"); p.add_argument("action", nargs="?", choices=["add", "rm"])
    p.add_argument("name", nargs="?"); p.set_defaults(fn=cmd_block)
    p = sub.add_parser("edit"); p.add_argument("n", type=int); p.add_argument("--price", type=gp_arg)
    p.add_argument("--qty", type=gp_arg); p.add_argument("--pin", action="store_true")
    p.add_argument("--slot", type=int, choices=range(1, SLOTS + 1)); p.set_defaults(fn=cmd_edit)
    p = sub.add_parser("add"); p.add_argument("side", choices=["buy", "sell"]); p.add_argument("name")
    p.add_argument("qty", type=gp_arg); p.add_argument("price", type=gp_arg)
    p.add_argument("--slot", type=int, choices=range(1, SLOTS + 1)); p.set_defaults(fn=cmd_add)
    p = sub.add_parser("watch"); p.add_argument("action", nargs="?", choices=["add", "rm"])
    p.add_argument("name", nargs="?"); p.set_defaults(fn=cmd_watch)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    main()
