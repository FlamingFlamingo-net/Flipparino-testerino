"""Tests for the trade desk's money logic (stdlib unittest, no network).

  python -m unittest discover -s tests -v        (from the repo root)

Every test runs against a throwaway ledger in a temp dir; the real ledger is never touched.
The market and history APIs are replaced by small fixtures, so results are deterministic.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import io
import json
import math
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import desk  # noqa: E402
import machines as mc  # noqa: E402
import rsmarket as rm  # noqa: E402

RATE = 0.02


# ---------------- fixtures ----------------
def item(i, name, low, high, limit, vol=50_000):
    now = int(time.time())
    return {"id": i, "name": name, "limit": limit, "members": True, "highalch": 0,
            "low": low, "high": high, "lowTime": now - 60, "highTime": now - 60,
            "l1": low, "h1": high, "l24": low, "h24": high, "lv24": vol, "hv24": vol}


def market(*items):
    its = {it["id"]: it for it in items}
    return {"items": its, "by_name": {it["name"]: it for it in its.values()}, "fetched": int(time.time())}


def hourly(low, high, hours=168, vol=2_000):
    t0 = int(time.time()) // 3600 * 3600 - hours * 3600
    return [{"timestamp": t0 + h * 3600, "avgLowPrice": low, "avgHighPrice": high,
             "lowPriceVolume": vol, "highPriceVolume": vol} for h in range(hours)]


FAKE_FILL = {"items": [{"item": "Speedy whirligig shell", "qty": 8_000, "p10": 900, "median": 1_000,
                        "buy_at": 20_001, "timing": None}], "filled": 8_000, "need": 8_400,
             "worst_week": 7_200_000, "typical_week": 8_000_000, "cash": 160_008_000, "score": 4_000_000}
FAKE_MACHINE_REPORT = {
    "at": "2026-10-28T09:00", "dc_each": 68_000, "nature": 380, "missing_history": 0, "setups": {},
    "machines": {"alch": {**mc.MACHINES["alch"], "per_week": 4_200, "items": [], "current": [],
                          "fill": {1: FAKE_FILL, 2: FAKE_FILL}},
                 "disasm": {**mc.MACHINES["disasm"], "per_week": 10_080, "items": [], "current": [],
                            "fill": {1: {**FAKE_FILL, "items": []}}}},
}


class LedgerCase(unittest.TestCase):
    """Points desk.py at a temp ledger and fakes the price APIs."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self._saved = (desk.LEDGER, desk.STATE, rm.load_market, rm.load_series, rm.load_series30,
                       rm.get_json, desk._item_ids, mc.analyse, desk.now)
        desk.LEDGER = self.tmp / "ledger"
        desk.STATE = desk.LEDGER / "state.json"
        self._min_profit = desk.DEFAULT_CFG["min_profit"]
        desk.DEFAULT_CFG["min_profit"] = 50_000  # ledger-mechanics tests use tiny toy markets; the real 250k has its own test
        self.mk = market(
            item(1, "Bones", 1_000, 1_100, 10_000),
            item(2, "Speedy whirligig shell", 20_000, 21_000, 5_000),
            item(3, "Powder of burials", 380_000, 400_000, 100),
            item(4, "Slayer Wildcard", 100_000, 110_000, 100),
        )
        series = {1: hourly(1_000, 1_100), 2: hourly(20_000, 21_000), 3: hourly(380_000, 400_000),
                  4: hourly(100_000, 110_000)}
        rm.load_market = lambda: self.mk
        rm.load_series = lambda ids, workers=6: {i: series.get(i) for i in ids}
        rm.load_series30 = lambda ids, workers=6: {i: None for i in ids}
        desk._item_ids = lambda: {it["name"]: i for i, it in self.mk["items"].items()}
        # machines: no network; a fixed weekly shopping list (Speedy whirligig shell stands in for an input)
        mc.analyse = lambda *a, **k: FAKE_MACHINE_REPORT
        self._alch = dict(mc.MACHINES["alch"])  # machine rules under test: two 25/h, 5,000-item alchemisers (pre-patch);
        mc.MACHINES["alch"].update(per_h=25, mc_h=150, cap=5_000, max=2)  # the live numbers have their own test
        self._sched = mc.DEFAULT_SCHEDULE  # no machines in the generic ledger tests
        mc.DEFAULT_SCHEDULE = {**self._sched, "setup": {}}
        # default clock: a Wednesday morning, outside the machine buy window
        self.clock = dt.datetime(2026, 10, 28, 9, 0).astimezone()
        desk.now = lambda: self.clock

    def tearDown(self):
        (desk.LEDGER, desk.STATE, rm.load_market, rm.load_series, rm.load_series30,
         rm.get_json, desk._item_ids, mc.analyse, desk.now) = self._saved
        mc.DEFAULT_SCHEDULE = self._sched
        desk.DEFAULT_CFG["min_profit"] = self._min_profit
        mc.MACHINES["alch"].update(self._alch)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_cmd(self, fn, **kw) -> str:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            fn(argparse.Namespace(**kw))
        return buf.getvalue()

    def plan(self, **kw):
        args = {"dry_run": False, "review_all": False, "away": None, "next": None, **kw}
        return self.run_cmd(desk.cmd_plan, **args)

    def fill(self, n, qty=None, to=None, price=None, close=False, no_sell=False):
        return self.run_cmd(desk.cmd_fill, n=n, qty=qty, to=to, price=price, close=close, no_sell=no_sell)

    def age(self, hours):
        """Pretend `hours` passed: shift every timestamp in the ledger back."""
        s = desk.load_state()
        back = lambda iso: (dt.datetime.fromisoformat(iso) - dt.timedelta(hours=hours)).isoformat()  # noqa: E731
        for o in s["orders"]:
            o["placed"] = back(o["placed"])
            for f in o["fills"]:
                f["at"] = back(f["at"])
        for h in s["holdings"].values():
            if h.get("since"):
                h["since"] = back(h["since"])
        s["limit_resets"] = {k: back(v) for k, v in s.get("limit_resets", {}).items()}
        desk.save_state(s)


# ---------------- pure maths ----------------
class TaxTests(unittest.TestCase):
    def test_wiki_example(self):
        # Wiki: seller sets 4,992 each, buyer pays 4,992, seller receives 4,893 (99 tax)
        self.assertEqual(rm.ge_tax(4_992, RATE), 99)
        self.assertEqual(rm.net_sell(4_992, RATE), 4_893)

    def test_exemptions(self):
        self.assertEqual(rm.ge_tax(49, RATE), 0)
        self.assertEqual(rm.ge_tax(50, RATE), 1)
        self.assertEqual(rm.ge_tax(138_000_000, RATE, "Bond"), 0)

    def test_ge_screen_total_matches_game(self):
        # Seen in game: selling 6 x 3,679,973 shows 21,638,242 (tax on the whole total, floored)
        self.assertEqual(rm.ge_screen_total("sell", 6, 3_679_973, RATE), 21_638_242)
        self.assertEqual(rm.ge_screen_total("sell", 2, 3_679_973, RATE), 7_212_748)  # "received 7,212,748"
        self.assertEqual(rm.ge_screen_total("buy", 6, 3_511_462, RATE), 21_068_772)
        self.assertEqual(rm.ge_screen_total("sell", 1_000, 40, RATE), 40_000)  # under 50 gp: no tax

    def test_lumpy_market_is_jumpy(self):
        steady = hourly(1_000, 1_100)
        self.assertFalse(rm.lumpiness(steady)["jumpy"])
        # Black stone arrows: a few big orders, prices all over the place, most hours empty on one side
        lumpy = [dict(p, avgHighPrice=(3_000 if i % 3 else 13_000) if i % 2 else None) for i, p in enumerate(steady)]
        lp = rm.lumpiness(lumpy)
        self.assertTrue(lp["jumpy"] and lp["gaps"] > 0.4 and lp["swing"] > 1.6)

    def test_break_even_is_minimal(self):
        for buy in (51, 999, 4_537, 15_300, 764_716, 3_272_192):
            be = rm.break_even_sell(buy, RATE)
            self.assertGreater(rm.net_sell(be, RATE), buy)
            self.assertLessEqual(rm.net_sell(be - 1, RATE), buy)
        self.assertEqual(rm.break_even_sell(15_300, RATE), 15_613)  # the Marmaros ore case


class QtyRoundingTests(unittest.TestCase):
    def test_hundreds(self):
        self.assertEqual(desk.round_qty(6_038, 10_000, 1e9, 2_070), 6_000)
        self.assertEqual(desk.round_qty(1_026, 10_000, 1e9, 12_174), 1_000)

    def test_caps_round_down(self):
        # nearest is 3,500 but cash only covers 3,487 -> 3,400 (not near a 1/2/5 number, so no snapping)
        self.assertEqual(desk.round_qty(3_487, 0, 13_950_000, 4_000), 3_400)
        self.assertEqual(desk.round_qty(2_187, 0, 12_500_000, 5_715), 2_100)  # 3 clicks, 2,000 would save only 1
        self.assertEqual(desk.round_qty(150, 100, 1e9, 1), 100)  # never above the buy limit

    def test_small_kept_exact(self):
        self.assertEqual(desk.round_qty(7, 1_000, 1e9, 722_347), 7)     # under 10: exact
        self.assertEqual(desk.round_qty(17, 1_000, 1e9, 722_347), 17)   # 15% from 20: typed as it is

    def test_process_step(self):
        self.assertEqual(desk.round_qty(1_390, 5_000, 1e9, 20_000, step=300), 1_500)


class RefPriceTests(unittest.TestCase):
    def test_one_gp_inside_the_spread(self):
        it = item(1, "X", 1_000, 1_100, 100)
        self.assertEqual(rm.ref_prices(it), (1_001, 1_099))

    def test_outlier_latest_trade_ignored(self):
        it = item(1, "X", 1_000, 1_100, 100)
        it["high"] = 9_999  # one silly instant-buy
        self.assertEqual(rm.ref_prices(it)[1], 1_099)


class AwayAnalysisTests(unittest.TestCase):
    def series(self, f, n=120):
        t0 = int(time.time()) - n * 21_600
        return [{"timestamp": t0 + k * 21_600, "avgLowPrice": f(k) * 0.99, "avgHighPrice": f(k) * 1.01,
                 "lowPriceVolume": 1_000, "highPriceVolume": 1_000} for k in range(n)]

    def test_regular_cycle_finds_target(self):
        pts = self.series(lambda k: 1_000 * (1 + 0.06 * math.sin(k * 2 * math.pi / 8)))  # 2-day cycle, ±6 %
        a = rm.away_analysis(pts, 960, RATE, "X", 3)
        self.assertIsNotNone(a)
        self.assertGreaterEqual(a["hit"], 0.6)
        self.assertGreater(a["net"], 0)

    def test_flat_market_has_no_target(self):
        self.assertIsNone(rm.away_analysis(self.series(lambda k: 1_000), 1_000, RATE, "X", 3))


# ---------------- ledger flows ----------------
class FillTests(LedgerCase):
    def setUp(self):
        super().setUp()
        self.plan()
        self.s = desk.load_state()

    def num(self, name, side="buy"):
        s = desk.load_state()
        for n, oid in s["plans"][-1]["map"].items():
            o = next(x for x in s["orders"] if x["id"] == oid)
            if o["name"] == name and o["side"] == side and o["status"] == "open":
                return int(n), o
        self.fail(f"{side} {name} not in plan")

    def test_plan_respects_slots_and_cash(self):
        open_o = desk.open_orders(self.s)
        self.assertLessEqual(len(open_o), desk.SLOTS)
        self.assertLessEqual(desk.reserved_cash(self.s), self.s["cash"])

    def test_full_buy_then_sell_books_profit_after_tax(self):
        n, o = self.num("Bones")
        out = self.fill(n)
        self.assertIn("Sell offer recorded", out)  # user's workflow: list at the plan price straight away
        s = desk.load_state()
        self.assertEqual(s["holdings"]["1"]["qty"], o["qty"])
        n_sell, sell = self.num("Bones", "sell")
        self.assertEqual(sell["price"], o["target_sell"])
        self.fill(n_sell)
        s = desk.load_state()
        r = s["realized"][-1]
        expect = (sell["price"] - rm.ge_tax(sell["price"], RATE)) * o["qty"] - o["price"] * o["qty"]
        self.assertEqual(r["profit"], expect)
        self.assertEqual(s["cash"], 100_000_000 + expect)
        self.assertEqual(s["holdings"]["1"]["qty"], 0)

    def test_partial_fill_and_overfill_guard(self):
        n, o = self.num("Bones")
        self.fill(n, to=100, price=999, no_sell=True)
        s = desk.load_state()
        self.assertEqual(s["holdings"]["1"]["cost"], 100 * 999)
        with self.assertRaises(SystemExit):
            self.fill(n, to=o["qty"] + 1)

    def test_buy_limit_window(self):
        n, o = self.num("Bones")
        part = o["qty"] // 2
        self.fill(n, to=part, no_sell=True)
        left, wait, clock = desk.limit_state(desk.load_state(), self.mk["items"][1])
        self.assertEqual(left, 10_000 - part)
        self.assertAlmostEqual(wait, 4, delta=0.05)

    def test_widget_change_row_shows_latest_price(self):
        """Two re-prices in the same half-day: the panel must show the newest price, not the first."""
        n, o = self.num("Bones")
        self.age(12)
        self.mk["items"][1].update(low=1_050, l1=1_050, l24=1_050, high=1_150, h1=1_150, h24=1_150)
        self.plan(review_all=True)
        self.age(1)
        self.mk["items"][1].update(low=1_060, l1=1_060, l24=1_060, high=1_160, h1=1_160, h24=1_160)
        self.plan(review_all=True)
        s = desk.load_state()
        ids = [p["id"] for p in s["plans"]]
        self.assertEqual(len(ids), len(set(ids)), "plan ids must be unique")
        live = next(x for x in s["orders"] if x["id"] == o["id"])
        self.assertEqual(live["price"], 1_061)  # re-priced twice
        row = next(r for r in desk.plan_rows(s, s["plans"][-1]) if r["item"] == "Bones")
        self.assertEqual((row["verb"], row["price"]), ("CHANGE", 1_061))
        self.assertIsNotNone(row["was_price"])  # the board shows what it's listed at now, crossed out

    def test_repriced_buy_is_resized_for_the_gap(self):
        # A small leftover buy (nothing filled) that gets re-priced is re-placed from scratch, so it
        # is sized for the gap like a new buy, up to the buy limit. It never shrinks.
        n, o = self.num("Bones")
        s = desk.load_state()
        small = next(x for x in s["orders"] if x["id"] == o["id"])
        small["qty"] = 50
        desk.save_state(s)
        self.age(12)
        self.mk["items"][1].update(low=1_050, l1=1_050, l24=1_050, high=1_150, h1=1_150, h24=1_150)
        self.plan(review_all=True, next="07:00")
        s = desk.load_state()
        row = next(r for r in desk.plan_rows(s, s["plans"][-1]) if r["item"] == "Bones")
        self.assertEqual(row["verb"], "CHANGE")
        grown = next(x for x in s["orders"] if x["id"] == o["id"])
        self.assertGreater(grown["qty"], 50)
        self.assertLessEqual(grown["qty"], 10_000)  # never past the 4h buy limit
        self.assertGreater(grown["est_profit"], 0)

    def test_repriced_buy_with_fills_keeps_its_quantity(self):
        n, o = self.num("Bones")
        self.fill(n, to=10)
        self.age(12)
        self.mk["items"][1].update(low=1_050, l1=1_050, l24=1_050, high=1_150, h1=1_150, h24=1_150)
        self.plan(review_all=True, next="07:00")
        grown = next(x for x in desk.load_state()["orders"] if x["id"] == o["id"])
        self.assertEqual(grown["qty"], o["qty"])  # partly bought: re-place the remainder, don't grow

    def test_next_checkin_sizes_for_the_gap_and_is_not_saved(self):
        self.assertAlmostEqual(desk.hours_until(self.clock, "07:00"), 22.0)  # Wed 09:00 -> Thu 07:00
        out = self.plan(next="07:00")
        self.assertIn("next check-in at **07:00** (~22h)", out)
        s = desk.load_state()
        self.assertEqual((s["cfg"]["hold_hours"], s["cfg"]["min_slot_hours"]), (12, 6))  # one plan only
        self.assertTrue(s["next_checkin"].startswith("2026-10-29T07:00"))

    def test_changes_vs_last_report_are_flagged(self):
        self.plan()
        s = desk.load_state()
        n, o = self.num("Bones")
        self.run_cmd(desk.cmd_edit, n=n, price=1_005, qty=9_000, pin=True, slot=None)  # user placed it differently
        self.age(1)
        self.plan()  # pinned offer is kept, but it deviates from the last report
        s = desk.load_state()
        rows = desk.plan_rows(s, s["plans"][-1])
        desk.mark_changes(s, s["plans"][-1], rows)
        row = next(r for r in rows if r["item"] == "Bones")
        got = {c["what"]: (c["from"], c["to"]) for c in row["changes"]}
        self.assertEqual(got["price"], (o["price"], 1_005))
        self.assertEqual(got["qty"], (o["qty"], 9_000))
        self.assertTrue(all("changes" not in r for r in rows if r["item"] != "Bones" and r["verb"] == "KEEP"))

        html = (desk.LEDGER / desk.BOARD).read_text(encoding="utf-8")
        self.assertIn('"what": "price"', html)

    def test_planned_sell_after_buy_is_not_a_change(self):
        self.plan()
        n, o = self.num("Bones")
        self.fill(n)  # buy done -> the "then sell" offer goes into the same slot
        self.age(1)
        self.plan()
        s = desk.load_state()
        rows = desk.plan_rows(s, s["plans"][-1])
        desk.mark_changes(s, s["plans"][-1], rows)
        sell = next(r for r in rows if r["item"] == "Bones" and r.get("side") == "sell")
        self.assertNotIn("changes", sell)  # not "BUY Bones -> SELL Bones" in yellow

    def test_watching_mode(self):
        out = self.plan(next="0")
        self.assertIn("Watching mode", out)
        s = desk.load_state()
        self.assertEqual((s["next_checkin"], s["cfg"]["hold_hours"], s["cfg"]["min_slot_hours"]), ("watching", 12, 6))

    def test_kept_buy_still_shows_its_sell_price(self):
        n, o = self.num("Bones")
        self.age(1)  # not stale: the next plan keeps it
        out = self.plan()
        self.assertIn(f"when bought, sell @ {o['target_sell']:,}", out)
        s = desk.load_state()
        row = next(r for r in desk.plan_rows(s, s["plans"][-1]) if r["item"] == "Bones")
        self.assertEqual((row["verb"], row["then_sell"]), ("KEEP", o["target_sell"]))

    def test_board_follows_every_ledger_change(self):
        board = desk.LEDGER / desk.BOARD
        self.assertTrue(board.exists(), "a plan writes the side-panel board")
        n, o = self.num("Bones")
        self.fill(n, to=7, no_sell=True)
        html = board.read_text(encoding="utf-8")
        self.assertIn('"filled": 7', html)
        self.assertIn('"live": true', html)

    def test_slots_stable_and_inherited(self):
        s = desk.load_state()
        slots = [o["slot"] for o in desk.open_orders(s)]
        self.assertEqual(len(slots), len(set(slots)), "each GE slot holds one offer")
        self.assertTrue(all(1 <= k <= desk.SLOTS for k in slots))
        n, o = self.num("Bones")
        out = self.fill(n)  # finished buy -> collected and relisted in the same slot
        self.assertIn(f"(slot {o['slot']})", out)
        self.age(1)
        self.plan()
        s = desk.load_state()
        bones_sell = next(x for x in s["orders"] if x["side"] == "sell" and x["name"] == "Bones")
        self.assertEqual(bones_sell["slot"], o["slot"])
        slots = [x["slot"] for x in desk.open_orders(s)]
        self.assertEqual(len(slots), len(set(slots)))

    def test_pinned_offer_survives_review(self):
        n, o = self.num("Bones")
        self.run_cmd(desk.cmd_edit, n=n, price=1, qty=None, pin=True)  # absurd price on purpose
        self.age(12)
        self.plan(review_all=True)
        s = desk.load_state()
        kept = next(x for x in s["orders"] if x["id"] == o["id"])
        self.assertEqual((kept["status"], kept["price"]), ("open", 1))


class ProcessTests(LedgerCase):
    def test_shells_are_ground_then_sold(self):
        self.plan()
        s = desk.load_state()
        n, o = next((int(k), x) for k, v in s["plans"][-1]["map"].items()
                    for x in s["orders"] if x["id"] == v and x["strategy"] == "process")
        self.assertEqual(o["qty"] % 15, 0)
        self.fill(n)  # grind-first orders must NOT auto-list the shells for sale
        self.assertFalse(any(x["side"] == "sell" and x["name"] == "Speedy whirligig shell"
                             for x in desk.load_state()["orders"]))
        self.age(1)
        out = self.plan()
        self.assertIn("first grind", out)
        s = desk.load_state()
        powders = s["holdings"]["3"]
        self.assertEqual(powders["qty"], o["qty"] // 15)
        self.assertAlmostEqual(powders["cost"], o["qty"] * o["price"], delta=1)
        self.assertEqual(s["holdings"]["2"]["qty"], 0)

    def test_ground_powder_is_sold_once(self):
        # An empty powder holding from an earlier grind sits AFTER the shells in the ledger: the planner must not
        # list the same powder twice (once from the grind, once as a plain holding).
        self.plan()
        s = desk.load_state()
        n, o = next((int(k), x) for k, v in s["plans"][-1]["map"].items()
                    for x in s["orders"] if x["id"] == v and x["strategy"] == "process")
        self.fill(n)
        s = desk.load_state()
        s["holdings"] = {**{k: v for k, v in s["holdings"].items() if k != "3"}, "3": {"name": "Old powder", "qty": 0, "cost": 0}}
        desk.save_state(s)
        self.age(1)
        self.plan()
        s = desk.load_state()
        sells = [x for x in s["orders"] if x["side"] == "sell" and x["status"] == "open" and x["item_id"] == 3]
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0]["qty"], o["qty"] // 15)


class BlockAndRecordTests(LedgerCase):
    def test_blocked_item_never_planned(self):
        self.run_cmd(desk.cmd_block, action="add", name="Slayer Wildcard")
        self.plan()
        self.assertFalse(any(o["name"] == "Slayer Wildcard" for o in desk.load_state()["orders"]))

    def test_track_record_scales_wins_by_return(self):
        s = desk.load_state()
        now = desk.now().isoformat()
        s["realized"] = [
            {"at": now, "name": "Big", "qty": 1, "buy_each": 100, "sell_each": 110, "tax": 2, "profit": 8},
            {"at": now, "name": "Scrape", "qty": 1, "buy_each": 10_000, "sell_each": 10_210, "tax": 204, "profit": 6},
            {"at": now, "name": "Loser", "qty": 1, "buy_each": 100, "sell_each": 90, "tax": 1, "profit": -11},
        ]
        rec = desk.track_record(s)
        self.assertAlmostEqual(rec["Big"]["mult"], 1.25)
        self.assertLess(rec["Scrape"]["mult"], 1.05)
        self.assertLess(rec["Loser"]["mult"], 1.0)


if __name__ == "__main__":
    unittest.main()


# ---------------- invention machines ----------------
class MachineScheduleTests(unittest.TestCase):
    def test_one_item_per_machine_type(self):
        rows = [{"item": "A", "per_week_max": 3_000, "p10": 1_500, "median": 1_600, "buy_at": 7_000, "adj": 1_360, "timing": None},
                {"item": "B", "per_week_max": 40_000, "p10": 1_200, "median": 1_400, "buy_at": 7_000, "adj": 1_060, "timing": None}]
        f = mc.fill_plan(rows, 8_400, 1)
        self.assertEqual([(p["item"], p["qty"]) for p in f["items"]], [("B", 8_400)])  # fills the machine beats 3,000 of A

    def test_next_refill_is_tuesday_18(self):
        sch = mc.DEFAULT_SCHEDULE
        wed = dt.datetime(2026, 10, 28, 9, 0).astimezone()
        self.assertEqual(mc.next_refill(wed, sch).strftime("%a %d %H:%M"), "Tue 03 18:00")
        tue_late = dt.datetime(2026, 11, 3, 18, 30).astimezone()  # just after a refill: next week's
        self.assertEqual(mc.next_refill(tue_late, sch).strftime("%a %d %H:%M"), "Tue 10 18:00")

    def test_buy_window_is_the_days_before_refill(self):
        self.assertEqual(mc.DEFAULT_SCHEDULE["buy_days"], 7)  # default: reset to reset, buy all week
        sch = {**mc.DEFAULT_SCHEDULE, "buy_days": 3.5}  # a shorter window still works: from Saturday 06:00
        self.assertFalse(mc.in_buy_window(dt.datetime(2026, 10, 31, 5, 0).astimezone(), sch))
        self.assertTrue(mc.in_buy_window(dt.datetime(2026, 10, 31, 7, 0).astimezone(), sch))
        self.assertTrue(mc.in_buy_window(dt.datetime(2026, 11, 3, 17, 0).astimezone(), sch))

    def test_volume_cap_uses_a_slow_day(self):
        # 90 days: most days 10,000 sellers, but a quarter of days only 2,000 -> plan around the slow days
        day = 86_400
        pts = [(i * day, 100, 110, 2_000 if i % 4 == 0 else 10_000, 500) for i in range(90)]
        it = {"limit": 100_000}
        share = 1 / (1 + mc.COMPETITORS)  # we + the other buyers after the same item
        self.assertEqual(mc.obtainable(it, pts, None, 1), int(mc.pctl([p[3] for p in pts], 0.25) * 7 * share))
        self.assertLess(mc.obtainable(it, pts, None, 1), 10_000 * 7 * share)  # less than a fair share of a normal week
        it["limit"] = 1
        self.assertEqual(mc.obtainable(it, pts, None, 1), mc.BUY_WINDOWS)  # buy limit binds
        # machines that make things: we must also be able to SELL our share of the output
        self.assertEqual(mc.obtainable({"limit": 100_000}, pts, [(p[0], 1, 1, 0, 50) for p in pts], 1),
                         int(50 * 7 * share))

    def test_fill_plan_prefers_consistency_and_skips_crumbs(self):
        rows = [{"item": "A", "per_week_max": 3_050, "p10": 1_500, "median": 1_600, "buy_at": 7_000, "adj": 1_360, "timing": None},
                {"item": "B", "per_week_max": 40_000, "p10": 1_200, "median": 1_400, "buy_at": 7_000, "adj": 1_060, "timing": None}]
        f = mc.fill_plan(rows, 4_200, 3)
        self.assertEqual([(p["item"], p["qty"]) for p in f["items"]], [("A", 3_000), ("B", 1_200)])
        rows[0]["per_week_max"] = 4_000  # B would only add 200 x 1,200 = 240k a week: not worth a slot
        f = mc.fill_plan(rows, 4_200, 3)
        self.assertEqual([p["item"] for p in f["items"]], ["A"])


class MachineDeskTests(LedgerCase):
    def setUp(self):
        super().setUp()
        # two-alchemiser rules (pre-patch) and the window edge too
        mc.DEFAULT_SCHEDULE = {**self._sched, "buy_days": 3.5, "setup": {"alch": 2, "disasm": 1}}
        self.clock = dt.datetime(2026, 10, 31, 8, 0).astimezone()  # Saturday morning: buy window open

    def test_outside_window_no_machine_buys(self):
        self.clock = dt.datetime(2026, 10, 28, 9, 0).astimezone()
        self.plan()
        s = desk.load_state()
        self.assertFalse([o for o in s["orders"] if o.get("strategy") == "machine"])

    def test_machine_buy_planned_first_and_paid_from_machine_pot(self):
        out = self.plan()
        self.assertIn("⚙ for the Alchemiser mk. II", out)
        s = desk.load_state()
        mo = [o for o in s["orders"] if o.get("strategy") == "machine"]
        self.assertEqual(len(mo), 1)
        o = mo[0]
        self.assertEqual(o["qty"], 5_000)  # 8,000 on this week's list, capped by the 5,000 buy limit
        self.assertEqual(o["price"], 20_001)
        cash = s["cash"]
        self.assertEqual(desk.reserved_cash(s), sum(desk.remaining(x) * x["price"] for x in s["orders"]
                                                    if x["status"] == "open" and x["side"] == "buy"
                                                    and x.get("strategy") != "machine"))
        n = next(k for k, v in s["plans"][-1]["map"].items() if v == o["id"])
        self.fill(int(n))
        s = desk.load_state()
        self.assertEqual(s["cash"], cash, "machine inputs don't touch flipping cash")
        self.assertNotIn(str(o["item_id"]), {k for k, h in s["holdings"].items() if h["qty"] > 0})
        self.assertFalse([x for x in s["orders"] if x["side"] == "sell" and x["name"] == o["name"]], "no auto-sell")
        w = s["machines"]["week"]
        self.assertEqual((w["bought"]["Speedy whirligig shell"], w["spent"]), (5_000, 5_000 * 20_001))
        # 4 h later: the limit has reset, the rest of the week's list is planned
        self.clock += dt.timedelta(hours=4, minutes=5)
        self.plan()
        s = desk.load_state()
        nxt = [x for x in s["orders"] if x.get("strategy") == "machine" and x["status"] == "open"]
        self.assertEqual([x["qty"] for x in nxt], [3_000])
        self.assertEqual(desk.machine_left(s, s["machines"]["week"], "Speedy whirligig shell"), 3_000)

    def test_pick_the_weeks_item(self):
        self.plan()  # builds this week's list
        (desk.LEDGER / "machines.json").write_text(json.dumps({"machines": {"alch": {
            **FAKE_MACHINE_REPORT["machines"]["alch"],
            "items": [{"item": "Bones", "per_week_max": 6_050, "buy_at": 1_001, "p10": 50, "timing": None}]}}}),
            encoding="utf-8")
        self.run_cmd(desk.cmd_machines, refresh=False, setup=None, pick=["alch=Bones"], loaded=None, bank=None)
        w = desk.load_state()["machines"]["week"]
        self.assertEqual([(x["item"], x["qty"]) for x in w["targets"] if x["kind"] == "alch"], [("Bones", 6_000)])

    def test_keep_machines_capped(self):
        # Saturday 08:00. Both alchemisers (cap 2 x 5,000) were filled at last Tuesday's reset and eat 50/h;
        # 5,200 more sit in the bank. Next refill Tuesday 18:00 is 82 h away.
        self.plan()
        out = self.run_cmd(desk.cmd_machines, refresh=False, setup=None, pick=None,
                           loaded=['alch="Speedy whirligig shell=10000@2026-10-27T18:00"'],
                           bank=['alch="Speedy whirligig shell=5200"'])
        s = desk.load_state()
        w = s["machines"]["week"]
        p = desk.project_loaded(s, w)["alch"]
        self.assertEqual((p["qty"], p["at_refill"], p["idle_h"]), (10_000 - 50 * 86, 1_600, 0))  # Tue 18:00 -> Sat 08:00 = 86 h
        # top back up to 10,000 at the refill: 10,000 - 1,600 inside - 5,200 in the bank = 3,200 to buy
        self.assertEqual(desk.machine_left(s, w, "Speedy whirligig shell"), 3_200)
        self.assertIn("topping up to the 10,000 cap takes 8,400", out)
        # after the next refill they're assumed capped again, a fresh week
        self.clock = dt.datetime(2026, 11, 4, 9, 0).astimezone()
        s = desk.load_state()
        w = desk.machine_week(s, self.clock)
        self.assertEqual(desk.project_loaded(s, w)["alch"]["qty"], 10_000 - 50 * 15)

    def test_stock_target_when_loading(self):
        # User: when I load the machines I want 10k of the alch input, 100k nature runes and 1k divine
        # charges on hand. After loading I report what's left; the desk buys the gap back.
        self.plan()
        self.run_cmd(desk.cmd_machines, refresh=False, setup=None, pick=None,
                     loaded=['alch="Speedy whirligig shell=10000@2026-10-27T18:00"'],
                     bank=['alch="Speedy whirligig shell=5200"', 'supply="Nature rune=92350"',
                           'supply="Divine charge=962"'],
                     reserve=["alch=10000", "nature=100k", "charges=1000"])
        s = desk.load_state()
        w = s["machines"]["week"]
        self.assertEqual(desk.machine_left(s, w, "Speedy whirligig shell"), 4_800)  # 10,000 - 5,200 left
        self.assertEqual(desk.machine_left(s, w, "Nature rune"), 7_650)               # exact: lands on 100k
        self.assertEqual(desk.machine_left(s, w, "Divine charge"), 38)                # under 100 stays exact
        w["bought"]["Speedy whirligig shell"] = 4_800
        self.assertEqual(desk.machine_left(s, w, "Speedy whirligig shell"), 0)
        self.assertEqual({x["item"] for x in w["targets"] if x["kind"] == desk.SUPPLY}, {"Nature rune", "Divine charge"})

    def test_machine_items_not_flipped(self):
        self.plan()
        s = desk.load_state()
        flips = [o for o in s["orders"] if o["name"] == "Speedy whirligig shell" and o.get("strategy") != "machine"]
        self.assertFalse(flips)



class ConsoleTests(unittest.TestCase):
    """The desk console turns clicks into the same desk.py commands used in chat."""

    def setUp(self):
        import console
        self.c = console

    def test_actions_map_to_desk_commands(self):
        buy = {"n": 3, "side": "buy", "filled": 0, "was_price": 100}
        cf = self.c.commands_for
        self.assertEqual(cf(buy, {"kind": "same"}), [])
        self.assertEqual(cf(buy, {"kind": "done"}), [["fill", "3"]])
        self.assertEqual(cf(buy, {"kind": "done", "price": 95}), [["fill", "3", "--price", "95"]])
        self.assertEqual(cf(buy, {"kind": "unlisted"}), [["fill", "3", "--no-sell"]])
        self.assertEqual(cf(buy, {"kind": "done_sold", "sell_price": 120}),
                         [["fill", "3"], ["@fill-last", "--price", "120"]])
        self.assertEqual(cf(buy, {"kind": "part", "qty": 400}), [["fill", "3", "--to", "400"]])
        self.assertEqual(cf(buy, {"kind": "aborted", "qty": 0}), [["cancel", "3"]])
        self.assertEqual(cf(buy, {"kind": "aborted", "qty": 250}),
                         [["fill", "3", "--to", "250", "--close", "--no-sell"]])
        self.assertEqual(cf(buy, {"kind": "not_placed"}), [["cancel", "3"]])
        self.assertEqual(cf(buy, {"kind": "price", "price": 101}), [["edit", "3", "--price", "101"]])
        self.assertEqual(cf(buy, {"kind": "no_reprice"}), [["edit", "3", "--price", "100"]])
        self.assertEqual(cf(buy, {"kind": "keep"}), [["edit", "3", "--pin"]])

    def test_abort_not_done_or_more_filled(self):
        cf = self.c.commands_for
        ab = {"n": 3, "side": "buy", "filled": 1776, "sell_n": 4}
        self.assertEqual(cf(ab, {"kind": "not_aborted"}), [["reopen", "3"], ["cancel", "4"]])
        self.assertEqual(cf(ab, {"kind": "not_aborted", "qty": 2500}),
                         [["reopen", "3"], ["fill", "3", "--to", "2500", "--no-sell"], ["cancel", "4"]])
        self.assertEqual(cf(ab, {"kind": "more_filled", "qty": 2000}),
                         [["fill", "3", "--to", "2000", "--no-sell"], ["edit", "4", "--qty", "2000"]])
        with self.assertRaises(ValueError):
            cf(ab, {"kind": "more_filled"})

    def test_missing_numbers_are_refused(self):
        row = {"n": 1, "side": "sell", "filled": 0}
        for act in ({"kind": "part"}, {"kind": "price"}, {"kind": "no_reprice"}):
            with self.assertRaises(ValueError):
                self.c.commands_for(row, act)

    def test_next_check_in_flags(self):
        na = self.c.next_arg
        self.assertEqual(na({"mode": "normal"}), [])
        self.assertEqual(na({"mode": "watch"}), ["--next", "0"])
        self.assertEqual(na({"mode": "at", "value": "07:00"}), ["--next", "07:00"])
        self.assertEqual(na({"mode": "away", "value": "3"}), ["--away", "3"])
        self.assertEqual(na({"mode": "hours", "value": "2"})[0], "--next")


class EstimateTests(LedgerCase):
    num = FillTests.num

    def test_cards_show_estimated_and_made_profit(self):
        self.plan()
        s = desk.load_state()
        rows = desk.plan_rows(s, s["plans"][-1])
        buys = [r for r in rows if r.get("side") == "buy" and r["verb"] == "BUY"]
        self.assertTrue(buys and all(r.get("est") and not r["est"]["made"] for r in buys))
        n, o = self.num("Bones")
        self.assertEqual(desk.estimate(s, o)["value"], round(o["est_profit"]))
        self.fill(n)                       # bought -> auto-listed sell
        s = desk.load_state()
        sell = next(x for x in s["orders"] if x["side"] == "sell" and x["name"] == "Bones")
        tax = rm.ge_tax(sell["price"], RATE, "Bones")
        self.assertEqual(desk.estimate(s, sell)["value"], round((sell["price"] - tax - o["price"]) * sell["qty"]))
        desk.apply_fill(s, sell, sell["qty"], sell["price"])
        made = desk.estimate(s, sell)
        self.assertTrue(made["made"])
        self.assertEqual(made["value"], round(s["realized"][-1]["profit"]))


class ReservedSlotTests(LedgerCase):
    def test_reserved_slot_is_never_planned_into(self):
        self.run_cmd(desk.cmd_set, cash=None, capital=None, tax=None, reserve_slots="2")
        self.plan()
        s = desk.load_state()
        slots = [o["slot"] for o in desk.open_orders(s)]
        self.assertNotIn(2, slots)
        self.assertLessEqual(len(slots), 7)
        self.assertEqual(desk.free_slots(s), [k for k in range(1, 9) if k not in slots and k != 2])


class CheckinGapTests(unittest.TestCase):
    def test_away_flip_counts_two_periods(self):
        import rsmarket as rm
        cfg = {"min_slot_hours": 8, "checkin_gap": 8}
        self.assertEqual(rm.busy_hours(1, [], cfg), (16, 1.0))        # fast fill still needs buy + sell visits
        self.assertEqual(rm.busy_hours(10, [], cfg), (16, 1.0))
        self.assertEqual(rm.busy_hours(20, [], cfg), (24, 1.0))
        self.assertEqual(rm.busy_hours(3, ["falling"], cfg), (16, 0.7))  # falling market: two periods of risk
        self.assertEqual(rm.busy_hours(1, [], {"min_slot_hours": 6}), (6, 1.0))  # no gap: unchanged


class RoundNumberTests(unittest.TestCase):
    def test_close_to_a_round_number_snaps_to_it(self):
        self.assertEqual(desk.round_qty(9_900, 10_000, 1e9, 1_425), 10_000)
        self.assertEqual(desk.round_qty(4_900, 5_000, 1e9, 1_425), 5_000)
        self.assertEqual(desk.round_qty(2_000, 10_000, 1e9, 11_180), 2_000)

    def test_snap_never_passes_limit_or_cash(self):
        self.assertEqual(desk.round_qty(9_900, 9_900, 1e9, 1_425), 9_900)
        self.assertEqual(desk.round_qty(9_900, 10_000, 14_200_000, 1_425), 9_900)

    def test_far_from_round_number_stays_in_hundreds(self):
        self.assertEqual(desk.round_qty(6_038, 10_000, 1e9, 2_070), 6_000)
        self.assertEqual(desk.round_qty(7_400, 10_000, 1e9, 2_070), 7_000)  # "7k" is 4 inputs, 7,400 is 6


class MergeSellsTests(unittest.TestCase):
    def test_same_item_same_price_sells_become_one_offer(self):
        mk = lambda i, slot, qty, price, fills=(): {"id": i, "side": "sell", "item_id": 7, "name": "Powder", "slot": slot,
                                                      "qty": qty, "price": price, "status": "open", "fills": list(fills)}
        s = {"orders": [mk("T1", 3, 19, 412_026), mk("T2", 8, 17, 412_026, [{"qty": 1, "price": 412_026}]),
                        mk("T3", 5, 4, 400_000)]}
        notes = desk.merge_duplicate_sells(s)
        a, b, c = s["orders"]
        self.assertEqual((a["qty"], a["status"]), (35, "open"))
        self.assertEqual((b["qty"], b["status"]), (1, "done"))    # its one sold unit stays booked on it
        self.assertEqual(c["status"], "open")                     # different price: untouched
        self.assertEqual(len(notes), 1)


class AlchemiserPatchTests(unittest.TestCase):
    def test_one_alchemiser_15_per_hour_3000_items(self):
        # Patch notes 22 Nov: max one Alchemiser, Mk.2 = 15 items/h, holds 3,000, charge 120/h
        a = mc.MACHINES["alch"]
        self.assertEqual((a["max"], a["per_h"], a["cap"], a["mc_h"]), (1, 15, 3_000, 120))
        self.assertEqual((mc.DEFAULT_SCHEDULE["setup"].get("alch"), mc.DEFAULT_SCHEDULE["setup"].get("disasm")), (1, 2))
        self.assertEqual(a["per_h"] * mc.WEEK_H, 2_520)           # a week's inputs fit in the 3,000 cap
        self.assertEqual(a["mc_h"] / a["per_h"], 8)               # charge per item: 8 (was 6)


    def test_plank_maker_knows_all_eleven_recipes(self):
        names = {a for a, _ in mc.LOGS}
        self.assertEqual(len(mc.LOGS), 11)
        self.assertTrue({"Willow logs", "Acadia logs", "Eternal magic logs", "Elder logs"} <= names)


class WeeklyReportTests(unittest.TestCase):
    def test_week_runs_tuesday_1800_to_tuesday_1800(self):
        import weekly
        tz = dt.datetime(2026, 1, 1).astimezone().tzinfo
        d = lambda *a: dt.datetime(*a, tzinfo=tz)  # noqa: E731
        self.assertEqual(weekly.week_end(d(2026, 11, 24, 23, 45)), d(2026, 11, 24, 18, 0))   # Tue after 18:00
        self.assertEqual(weekly.week_end(d(2026, 11, 24, 17, 59)), d(2026, 11, 17, 18, 0))   # Tue before 18:00
        self.assertEqual(weekly.week_end(d(2026, 11, 22, 9, 0)), d(2026, 11, 17, 18, 0))     # Sunday


class RemovedMachineTests(LedgerCase):
    def test_removed_machine_type_does_not_break_projection(self):
        s = desk.load_state() if (desk.STATE).exists() else None
        self.plan()
        s = desk.load_state()
        m = s["machines"]
        m["setup"] = {"alch": 1, "disasm": 0}
        m["loaded"] = {"disasm": {"item": "Tempered fungal shaft", "qty": 10_000, "at": self.clock.isoformat()}}
        w = desk.machine_week(s, self.clock)
        self.assertEqual(desk.project_loaded(s, w), {})   # was a ZeroDivisionError


class KeepAfterLoadingTests(LedgerCase):
    def test_keep_adds_to_what_the_machines_take(self):
        self.plan()
        s = desk.load_state()
        m = s["machines"]
        m["setup"] = {"alch": 1, "disasm": 0}
        m["keep"] = {"alch": 3_000}
        m["loaded"] = {"alch": {"item": "Speedy whirligig shell", "qty": 0, "at": self.clock.isoformat()}}
        m["reserve"] = {}
        w = desk.machine_week(s, self.clock)
        # empty machine: it takes its cap (5,000 under the test rules), plus 3,000 kept after loading, minus 500 in the bank
        w["bank"] = {"alch": {"Speedy whirligig shell": 500}}
        self.assertEqual(desk.machine_left(s, w, "Speedy whirligig shell"), 5_000 + 3_000 - 500)


    def test_1900_and_4800_snap_to_2000_and_5000(self):
        self.assertEqual(desk.round_qty(1_900, 10_000, 1e9, 2_499), 2_000)
        self.assertEqual(desk.round_qty(4_800, 10_000, 1e9, 1_223), 5_000)
        self.assertEqual(desk.round_qty(1_800, 10_000, 1e9, 2_453), 2_000)  # user: 1,800 should be 2k
        self.assertEqual(desk.round_qty(4_500, 10_000, 1e9, 1_223), 4_500)  # 11 % away saves nothing: stays
        self.assertEqual(desk.round_qty(1_900, 1_900, 1e9, 2_499), 1_900)   # buy limit still wins
        self.assertEqual(desk.round_qty(3_300, 10_000, 1e9, 1_222), 3_300)  # not near 1/2/5: unchanged


class SizeUpAndCutTests(unittest.TestCase):
    def test_deep_unflagged_markets_get_bigger_in_watching_mode(self):
        watching = {"hold_hours": 2}
        self.assertEqual(rm.deep_mult(watching, 3_000_000, 425, []), 2.0)           # grimoire page: 1.3bn a day
        self.assertEqual(rm.deep_mult(watching, 3_000_000, 425, ["falling"]), 1.0)  # flagged: unchanged
        self.assertEqual(rm.deep_mult(watching, 347_000, 627, []), 1.0)             # 218m a day: not deep
        self.assertEqual(rm.deep_mult({"hold_hours": 12}, 3_000_000, 425, []), 1.0)  # away/overnight: already long window

    def test_flips_are_cut_after_two_days(self):
        s = {"cfg": {"tax_rate": 0.02}}
        it = {"name": "X", "high": 900, "low": 880, "h1": 900, "h24": 900, "l1": 880, "l24": 880, "lowTime": 1, "highTime": 1}
        def hold(h):
            since = (desk.now() - dt.timedelta(hours=h)).isoformat()
            return {"qty": 10, "cost": 10_000, "since": since, "strategy": "spread"}
        p, note = desk.sell_target(s, it, hold(30))
        self.assertGreaterEqual(p, 1_021)                     # day 1-2: never below break-even
        p, note = desk.sell_target(s, it, hold(50))
        self.assertEqual(p, 899)                              # day 2+: cut to the market (robust high - 1)
        self.assertIn("cutting the loss", note)


class CoolingOffTests(unittest.TestCase):
    def _s(self, rows):
        at = desk.now().isoformat()
        return {"realized": [{"name": "Vital spark", "qty": q, "buy_each": b, "sell_each": b, "tax": 0, "profit": p, "at": at}
                             for q, b, p in rows]}

    def test_flat_recent_sales_cool_the_item_off(self):
        s = self._s([(1, 73_246, -1_465), (85, 73_246, 85), (10, 67_001, 42_000)])
        self.assertIn("cooling off", desk.cooling_off(s, "Vital spark"))

    def test_good_recent_sales_do_not(self):
        s = self._s([(100, 65_000, 1_000_000), (50, 65_000, 400_000)])
        self.assertIsNone(desk.cooling_off(s, "Vital spark"))

    def test_one_sale_is_not_enough_and_old_sales_do_not_count(self):
        self.assertIsNone(desk.cooling_off(self._s([(85, 73_246, 85)]), "Vital spark"))
        s = self._s([(85, 73_246, 85), (85, 73_246, 85)])
        for r in s["realized"]:
            r["at"] = (desk.now() - dt.timedelta(days=30)).isoformat()
        self.assertIsNone(desk.cooling_off(s, "Vital spark"))


class RerunKeepsChangesTests(unittest.TestCase):
    def _state(self):
        o = {"id": "T1", "status": "open", "price": 100, "qty": 5, "fills": [], "slot": 1}
        return {"orders": [o], "holdings": {"1": {"qty": 3, "cost": 300}}, "cash": 1_000.4}

    def test_fingerprint_changes_only_when_records_change(self):
        s = self._state()
        a = desk.ledger_fp(s)
        self.assertEqual(a, desk.ledger_fp(self._state()))
        s["orders"][0]["fills"].append({"qty": 1, "price": 100})
        self.assertNotEqual(a, desk.ledger_fp(s))

    def test_rerun_compares_against_the_plan_the_user_saw(self):
        s = self._state()
        rows = [{"slot": 2, "oid": "T9", "item": "X", "side": "buy", "verb": "BUY", "price": 5, "of": 1, "state": "open"}]
        s["plans"] = [{"id": "p0", "snap": []}, {"id": "p1", "snap": [{"slot": 1, "oid": "T1", "item": "Y", "side": "sell",
                      "price": 100, "of": 5, "verb": "KEEP"}]}, {"id": "p2", "snap": [], "base": "p0"}]
        desk.mark_changes(s, s["plans"][2], rows)
        self.assertEqual(rows[0]["changes"][0]["what"], "new")        # still flagged against p0
        rows2 = [dict(rows[0])]
        rows2[0].pop("changes", None)
        s["plans"][2].pop("base")
        s["plans"][1]["snap"] = [{"slot": 2, "oid": "T9", "item": "X", "side": "buy", "price": 5, "of": 1, "verb": "BUY"}]
        desk.mark_changes(s, s["plans"][2], rows2)
        self.assertNotIn("changes", rows2[0])                            # without the base, it all looks like KEEP


    def test_close_to_the_buy_limit_snaps_to_the_limit(self):
        self.assertEqual(desk.round_qty(23_100, 25_000, 1e9, 941), 25_000)   # user: one click on "buy limit"
        self.assertEqual(desk.round_qty(9_500, 10_000, 1e9, 1_243), 10_000)
        self.assertEqual(desk.round_qty(9_000, 10_000, 1e9, 1_243), 9_000)   # "9k" is 4 inputs, 11 % up is not worth it
        self.assertEqual(desk.round_qty(23_100, 25_000, 21_800_000, 941), 23_000)  # cash can't cover the limit: type "23k"
        self.assertEqual(desk.round_qty(15_000, 25_000, 1e9, 941), 15_000)         # not close: unchanged

    def test_small_quantities_go_in_tens(self):
        self.assertEqual(desk.round_qty(19, 300, 1e9, 330_220), 20)    # user: +10 twice, not typing
        self.assertEqual(desk.round_qty(31, 300, 1e9, 330_220), 31)    # 3 clicks vs 4 typed: not worth moving
        self.assertEqual(desk.round_qty(43, 100, 1e9, 109_710), 43)    # 4 clicks of +10 is no better than typing
        self.assertEqual(desk.round_qty(68, 100, 1e9, 109_710), 68)    # 70 would be 7 clicks: type it, keep exact
        self.assertEqual(desk.round_qty(8, 100, 1e9, 1_000_000), 8)    # under 10 stays exact
        self.assertEqual(desk.round_qty(19, 300, 6_400_000, 330_220), 19)  # cash covers 19, not 20: never above the cash


class GeInputsTests(unittest.TestCase):
    def test_input_counts_follow_the_ge_buttons(self):
        self.assertEqual(desk.ge_inputs(25_000, 25_000), 1)    # +Lim
        self.assertEqual(desk.ge_inputs(2_000, 10_000), 2)     # +1K, +1K
        self.assertEqual(desk.ge_inputs(5_000, 10_000), 4)     # type "5k" beats five +1K clicks
        self.assertEqual(desk.ge_inputs(23_100, 25_000), 7)    # click box, 5 keys, click away
        self.assertEqual(desk.ge_inputs(20), 2)                # +10, +10
        self.assertEqual(desk.ge_inputs(70), 4)                # typing beats 7 clicks


class MistakeCheckTests(unittest.TestCase):
    def _o(self, side, price, qty=7, told=3_401_798, tq=7, sell=3_497_809):
        return {"side": side, "name": "Torn grimoire page", "price": price, "qty": qty, "told_price": told,
                "told_qty": tq, "target_sell": sell, "log": []}

    def test_buy_at_the_sell_price_is_flagged(self):
        m = desk.mistakes(self._o("buy", 3_497_809))
        self.assertEqual(len(m), 1)
        self.assertIn("SELL price", m[0])

    def test_a_better_price_or_a_smaller_size_is_not_a_mistake(self):
        self.assertEqual(desk.mistakes(self._o("buy", 3_390_000)), [])
        self.assertEqual(desk.mistakes(self._o("buy", 3_401_798, qty=3)), [])

    def test_sell_below_the_plan_and_a_bigger_size_are_flagged(self):
        self.assertEqual(len(desk.mistakes(self._o("sell", 3_300_000, told=3_497_809))), 1)
        self.assertEqual(len(desk.mistakes(self._o("buy", 3_401_798, qty=20))), 1)

    def test_a_planned_reprice_counts_as_told(self):
        o = self._o("sell", 3_480_000, told=3_497_809)
        o["log"] = [{"action": "reprice", "price": 3_480_000, "was": 3_497_809}]
        self.assertEqual(desk.mistakes(o), [])

    def test_old_orders_without_told_values_are_skipped(self):
        o = self._o("buy", 3_497_809); o.pop("told_price")
        self.assertEqual(desk.mistakes(o), [])


_REAL_MIN_PROFIT = desk.DEFAULT_CFG["min_profit"]


class ThinPlanTests(unittest.TestCase):
    _min_profit_default = _REAL_MIN_PROFIT

    def _suggest(self, buy_low, high, high6, **cfg_over):
        cfg = {"tax_rate": 0.02, "hold_hours": 2, "capture": 0.1, "min_roi": 0.005, "dip_z": 9, "min_slot_hours": 1}
        cfg.update(cfg_over)
        it = {"id": 1, "name": "Blood rune", "low": buy_low, "l1": buy_low, "l24": buy_low, "high": high, "h1": high,
              "h24": high, "limit": 25_000, "lv24": 500_000, "hv24": 500_000, "lowTime": 2_000_000_000, "highTime": 2_000_000_000}
        st = {"vw_low24": buy_low, "vw_high24": high, "lowflow": 500_000, "highflow": 500_000, "cons": 1.0, "ch24": 0.0,
              "mean7": buy_low, "sd7": 0, "avg_high7": high, "ch6h": 0.0, "jumpy": False, "high6": high6}
        return rm.suggest(it, st, cfg, 5_000_000)

    def test_sell_is_planned_from_the_calm_level(self):
        a = self._suggest(1_000, 1_100, 1_100)
        b = self._suggest(1_000, 1_100, 1_050)
        self.assertGreater(a[0]["sell"], b[0]["sell"])
        self.assertLessEqual(b[0]["sell"], 1_049)

    def test_cheap_items_need_a_real_margin(self):
        self.assertEqual(self._suggest(261, 278, 270), [])          # Blood rune: +3 gp after tax is not enough
        self.assertTrue(self._suggest(200, 230, 230))                # 15 % gap passes

    def test_min_profit_is_250k(self):
        self.assertEqual(self._min_profit_default, 250_000)


class OwnSupplyTests(unittest.TestCase):
    def test_own_supply_is_never_bought(self):
        s = {"machines": {"setup": {"plank": 2}, "own": ["plank"], "reserve": {}, "keep": {"plank": 15000}}}
        w = {"targets": [{"machine": "High capacity plank maker", "kind": "plank", "item": "Mahogany logs", "qty": 13400}],
             "bank": {"plank": {"Mahogany logs": 100}}, "bought": {}, "refill": "2026-12-15T18:00:00-06:00"}
        self.assertEqual(desk.machine_left(s, w, "Mahogany logs"), 0)
        s["machines"]["own"] = []
        self.assertGreater(desk.machine_left(s, w, "Mahogany logs"), 0)


class WeeklyOwnSupplyTests(unittest.TestCase):
    def test_report_table_skips_own_supply_rows(self):
        m = {"own": ["plank"]}
        w = {"targets": [{"kind": "plank", "item": "Eternal magic logs", "qty": 13400},
                         {"kind": "supply", "item": "Nature rune", "qty": 2520}]}
        self.assertEqual([t["item"] for t in desk.bought_targets(m, w)], ["Nature rune"])
        self.assertEqual(len(desk.bought_targets({}, w)), 2)


class RefreshHelperTests(LedgerCase):
    def test_prep_backs_up_the_ledger_and_wrap_prints_totals(self):
        import io, contextlib, argparse
        s = desk.load_state(); desk.save_state(s)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            desk.cmd_prep(argparse.Namespace(tag="x"))
        self.assertTrue(list((desk.LEDGER / "backups").glob("state-before-x-*.json")))
        self.assertIn("Open orders", buf.getvalue())
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            desk.cmd_wrap(argparse.Namespace())
        self.assertIn("Total profit", buf.getvalue())


class CardTotalTests(unittest.TestCase):
    def test_every_card_gets_a_total_and_buys_get_the_follow_up_sell_total(self):
        s = {"cfg": {"tax_rate": 0.02}}
        rows = [{"verb": "KEEP", "side": "buy", "item": "Bones", "qty": 1000, "price": 1000, "then_sell": 1100, "of": 1000},
                {"verb": "KEEP", "side": "sell", "item": "Bones", "qty": 500, "price": 1100}]
        desk.fill_totals(s, rows)
        self.assertEqual(rows[0]["ge_total"], 1_000_000)
        self.assertEqual(rows[0]["then_total"], 1_100_000 - 22_000)
        self.assertEqual(rows[1]["ge_total"], 550_000 - 11_000)
        self.assertNotIn("then_total", rows[1])


class LimitSnapTests(unittest.TestCase):
    def test_buy_limit_snaps_even_when_a_hair_over_the_item_budget(self):
        # Uncut dragonstone: limit 10,000 @ 5,179 = 51.8m vs a 50m share: 9,600 became 10,000 by hand
        self.assertEqual(desk.round_qty(9_600, 10_000, 50_000_000, 5_179, soft=True), 10_000)
        self.assertEqual(desk.round_qty(9_600, 10_000, 50_000_000, 5_179), 9_600)  # cash-bound: never over
        # but not when it is clearly over (more than 5 %)
        self.assertLess(desk.round_qty(9_000, 10_000, 45_000_000, 5_179, soft=True), 10_000)
