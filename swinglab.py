"""
SWING LAB - five paper accounts that trade the researched strategies by themselves. Paper money only, no real orders.

  acd        A/C/D intraday: A = gap + opening drive, C = 15-min opening-range breakout on the day after an NR7 day,
             D = wild-open fade. First signal of the day only. Buys a weekly option about 100 pts in the money.
  c          Option C: P1 pullback in a strong trend (1 day), P2 bounce in a correction (3 days), P3 turn of the month.
             Monthly call spread: buy the call 300 below spot, sell the call 300 above.
  cplus      Option C+: like C, but P1 and P2 use a WEEKLY 300/300 spread (expiry at least 2 days after the exit).
  c_acd      Option C and A/C/D sharing one account.
  cplus_acd  Option C+ and A/C/D sharing one account.
  trust      TRUST: Core without P3 = P1 + P2 weekly spreads + L1 + Q, 20% of the account per swing trade (P3 had no edge in the tests).
  freq       Frequent: A/C/D intraday + the overnight call (15:20 buy a call ~1% in the money if Nifty is above its 09:15 open, sell at the next 09:16), 1 lot per Rs 1 lakh.

Rules are frozen copies of the backtests in Desktop/Nifty-research (swing/*.py, obt/buy_signals.py, r6/cplus.py).
Each account starts with CFG["start_cash"]. Its own files live in spread_data/swing/ (saved to the data repo like the rest).

Hooks in nify_1.py: init(globals()), feed_keys(), register_routes(app), inject(html). Everything runs in its own threads,
and every error is caught, so the main app carries on whatever happens here.
"""
import os, json, csv, time, threading, queue, math, shutil
from decimal import Decimal, ROUND_HALF_UP
from collections import deque
import bisect
from datetime import datetime, timedelta, timezone, date
from urllib.parse import quote as urlq

try:
    import requests
except Exception:                       # pragma: no cover
    requests = None
try:
    import numpy as np, pandas as pd
except Exception:                       # pragma: no cover
    pd = None

IST = timezone(timedelta(hours=5, minutes=30))
API = "https://api.upstox.com"

CFG = dict(
    start_cash=100000.0,     # each account starts with this
    short_margin=25000.0,    # extra money a broker blocks for the sold leg of one spread lot (approx.)
    size_frac=0.30,          # swing: premium per trade = 30% of the account
    size_max_frac=0.45,      # ...but at least 1 lot when one lot's premium is at most 45% of the account
    acd_per_lot=100000.0,    # A/C/D: 1 lot per Rs 1 lakh of account
    stop_pct=2.0,            # swing: exit when Nifty falls this much below the entry level
    spread_pts=300,          # swing spread strikes: spot -300 (buy) and spot +300 (sell)
    acd_itm=100,             # A/C/D: option 100 pts in the money
    liquid_rate=0.06,        # idle cash earns this a year (a liquid fund), as in the backtest
    fresh_s=5.0,             # a quote older than this is not used for fills (was 15 s: too kind on fast days)
    swing_from="09:16", swing_until="09:45",   # swing entries/exits happen at the open (first minute skipped for sane quotes)
    acd_one_per_day=False,   # False: A, C and D each trade when they fire (up to 3 a day). True: only the first signal of the day, like the original research
    acd_late_s=180,          # an A/C/D entry more than 3 minutes late is skipped
    eod_at="15:31", preview_at="15:36")

ACCTS = [("acd", "A/C/D", {"ACD"}), ("c", "Option C", {"SW_M"}), ("cplus", "Option C+", {"SW_CP"}),
         ("c_acd", "Option C + A/C/D", {"SW_M", "ACD"}), ("cplus_acd", "Option C+ + A/C/D", {"SW_CP", "ACD"}),
         ("target8", "8% target", {"SW_CP", "ACD"}), ("core", "Core: C+ + L1 + Q", {"SW_CP", "L1", "Q"}),
         ("trust", "TRUST: Core without P3", {"TR_W", "L1", "Q"}), ("freq", "Frequent: A/C/D + overnight call", {"ACD", "ON"}),
         ("p2ac", "P2 + A + C", {"P2W", "AC"}), ("p12ac", "P1 + P2 + A + C", {"P12W", "AC"}),
         ("combo", "Combined: P1 + P2 ATM + L1 + Q + A + C", {"P1W", "P2ATM", "L1", "Q", "AC"})]   # weekly spreads only; A and C without D
MIX_DEFAULT = 70   # % of the money that follows Core in the split view; the rest follows the 8% target account. Changeable on the page.
# real-price backtest of each split, Oct 2024 - Oct 2026 (25 month-ends, never rebalanced): Rs 1L became / compound a month / median month / worst month / worst month-end fall / months up
MIX_BT = {0: (453529, 6.2, 7.5, -26, -45, 17), 10: (425789, 6.0, 7.4, -24, -43, 17), 20: (398049, 5.7, 6.1, -23, -41, 17), 30: (370310, 5.4, 5.1, -22, -39, 16),
          40: (342570, 5.0, 4.9, -20, -37, 16), 50: (314830, 4.7, 3.2, -19, -35, 15), 60: (287090, 4.3, 1.5, -17, -32, 15), 70: (259350, 3.9, 1.0, -18, -29, 14),
          80: (231611, 3.4, 1.4, -20, -26, 15), 90: (203871, 2.9, 1.8, -21, -24, 15), 100: (176131, 2.3, 1.6, -23, -23, 15)}
# accounts that size differently from CFG: fraction of the account put into each trade's premium (at least 1 lot while one lot is under `max`)
ACCT_SIZE = {"target8": dict(swing_frac=0.15, swing_max=0.225, acd_frac=0.15, acd_max=0.225),
             "core": dict(swing_frac=0.20, swing_max=0.30, acd_frac=0.20, acd_max=0.30),
             "trust": dict(swing_frac=0.20, swing_max=0.30),                        # same sizing as Core; Q is 1 lot per Rs 1L as everywhere
             "p2ac": dict(swing_frac=0.20, swing_max=0.30, acd_per_lot=100000.0),      # as the independent check: P2 at 20%, A/C 1 lot per Rs 1L
             "p12ac": dict(swing_frac=0.20, swing_max=0.30, acd_per_lot=100000.0),
             "combo": dict(swing_frac=0.20, swing_max=0.30, acd_per_lot=100000.0)}
Q_PER_LOT = 100000.0      # Q put spread: 1 lot per Rs 1 lakh of account, the full possible loss set aside
HIGH_CAPITAL = (1, 5, 10, 20, 100)     # crore rupees per strategy book
CAPITAL_DELAY_MS = 250
CAPITAL_LIMIT_BPS = 100                # one percent from the first usable touch per IOC
CAPITAL_SLICE_NS = 125_000_000
CAPITAL_PARENT_NS = 12_000_000_000
NIFTY_FREEZE_DEFAULT = 1800           # NSE/FAOP/77683, effective 2026-12-01


def _exchange_event(**fields):
    try:
        g("record_exchange_event", lambda _event: None)(fields)
    except Exception:
        # The blotter observes results and can never block the trading simulator.
        pass
ANAME = {a: n for a, n, _ in ACCTS}
STRICT = "core_strict"
STRICT_HISTORY = 252
STRICT_OPEN_LIMIT = 16
BACKTEST = {   # reference results from the research (Rs 1 lakh, compounded) - shown beside the live numbers
    "acd": dict(month=3.6, period="Oct 2024 - Oct 2026, real option prices", dd=-20, note="about 7 trades a month; 43% winners; +9.1 pts a trade after costs"),
    "c": dict(month=2.3, period="Feb 2010 - Oct 2026, real NSE prices", dd=-53, note="about 24 trades a year; 55% winners; losing years 2011, 2018, 2021 and 2025"),
    "cplus": dict(month=3.4, period="Mar 2019 - Oct 2026, real NSE prices", dd=-42, note="weekly spreads for the 1-3 day signals; 56% winners; before 2019 weekly options did not exist"),
    "c_acd": dict(month=5.3, period="Oct 2024 - Oct 2026", dd=-37, note="the two halves often offset each other"),
    "cplus_acd": dict(month=8.1, period="Oct 2024 - Oct 2026", dd=-44, note="two good years; expect less over the long run"),
    "target8": dict(month=6.2, period="Oct 2024 - Oct 2026, real prices (median month +6.1%)", dd=-48,
                    note="Option C+ and A/C/D, 15% of the account in each trade. Real-price backtest: Rs 1L to Rs 4.5L in 25 months, 12 of 26 months at +8% or more, worst month -26%, lost 9% in 2025. Most of the gain came in 2026."),
    "core": dict(month=3.5, period="Mar 2019 - Oct 2026, real NSE prices (median month +2.6%)", dd=-42,
                 note="The recommended book: Option C+ + the 20-day trade (L1) + the put spread after a dip (Q), 20% of the account per swing trade, Q 1 lot per Rs 1L. Backtest: Rs 1L to Rs 23.1L, 69% of months up, never more than 2 losing months in a row, worst month -36% (Mar 2020)."),
    "trust": dict(month=3.9, period="Mar 2019 - Oct 2026, real NSE prices (rebuilt from the verifier engine)", dd=-39,
                  note="TRUST = Core with P3 (turn of the month) removed: P1 and P2 on weekly 300/300 call spreads + L1 (20-day monthly spread) + Q (put spread after a dip), 20% of the account per swing trade, Q 1 lot per Rs 1L. P3 had no edge (t = 0). Rebuilt backtest: about 61%/yr (Core with P3: 57%), worst fall -39% (Core: -51%). In-sample, so expect less live; planning range 35-50%/yr with 40-50% falls possible."),
    "freq": dict(month=3.0, period="Sep 2024 - Oct 2026, real 1-minute option prices, 1 lot (as tested about +6%/month on Rs 1L, about +3% if the edge is half as good)", dd=-87,
                 note="A/C/D (about 85 trades a year) + the overnight call (about 115 a year), 1 lot per Rs 1L, about 3.4 trades a week. 366 trades: +6.6 pts (Rs 429) a trade, t = 1.5 (not proven), win 46%. Worst historical drop Rs 87k = 87% of Rs 1L, so this account is thin at Rs 1L. The profit rests on a few big winners: without the best 5% of trades it loses. The overnight call fails if the timing slips a few minutes."),
    "p2ac": dict(month=3.8, period="Mar 2019 - Oct 2026 (P2 on real NSE prices; A/C real option prices from Oct 2024 only)", dd=-24,
                 note="P2 on weekly call spreads at 20% of the account + A and C (no D), 1 lot per Rs 1L. Independent check: Rs 1L to Rs 32.1L (57%/yr), worst fall -24%, 2024 -4%. Out-of-sample: P2 held up on unseen data; A/C did not pass on foreign markets - this account is the live test."),
    "combo": dict(month=3.0, period="Feb 2010 - Oct 2026, real NSE prices, lot caps applied (A/C real from Oct 2024)", dd=-47,
                  note="The combined book: P1 weekly 300/300 spread, P2 weekly spread bought AT THE MONEY and sold 600 above, L1 monthly, Q put spread, A and C (no D). 20% per swing trade, Q and A/C 1 lot per Rs 1L. Backtest: Rs 10L to Rs 36 Cr (42%/yr), 2010-19 only 18.5%/yr, losing years 2011 (-34%) and 2016 (-18%), worst fall -47%. Before tax."),
    "p12ac": dict(month=None, period="not backtested as one book", dd=None,
                  note="P1 and P2 on weekly call spreads at 20% of the account + A and C (no D), 1 lot per Rs 1L. Each part was tested on its own; the combination was not. Compare it with P2 + A + C to see whether P1 adds anything."),
}
RULE_NAME = {"ON": "Overnight call after an up day", "P1": "Pullback in a strong trend", "P2": "Bounce in a correction", "P3": "Turn of the month",
             "L1": "20-day trade: dip in a hot market", "Q": "Put spread after a dip",
             "A": "A: gap + opening drive", "C": "C: breakout after an NR7 day", "D": "D: wild-open fade"}
TRADE_COLS = ["acct", "intent", "rule", "kind", "struct", "label", "lots", "qty", "entry_time", "exit_time", "entry_spot", "exit_spot",
              "entry_pts", "exit_pts", "gross", "fees", "net", "reason", "blocked", "days_held", "notes"]
EQ_COLS = ["day", "acct", "book", "mtm", "cash", "interest", "open_positions"]
FILL_COLS = ["t", "intent", "kind", "rule", "stage", "spot", "unit_pts", "legs"]          # every fill with the bid/ask/last of each leg (to compare with the research later)
SIG_COLS = ["day", "source", "last_close", "ret10_rank", "close_pos", "rsi14", "below_52w_high", "gap", "P1", "P2", "P3", "L1", "Q", "entries"]

G = {}; S = None; LOCK = threading.RLock(); READY = False; DIR = ""
JOBS = queue.Queue(); DATA = dict(daily=[], daily_day=None, hol=set(), hol_ok=False, hol_day=None, fail=0.0, msg="")
EVENTS = []          # recent events for the page
FILL_JOB = threading.local()
FILL_QUOTE_COLS = ("t_ist", "intent", "model", "rule", "stage", "target_seconds",
                   "actual_seconds", "legs", "signed_touch_total_pts")


class ExecutionReplay:
    AUDIT_VERSION = "swing-fresh-capture-v2"
    DELAYS_MS = (50, 100, 250, 500)
    WINDOW_NS = 5_000_000_000
    WAIT_NS = 2_000_000_000
    MAX_AGE_NS = 500_000_000
    MAX_KEYS = 128
    MAX_TICKS = 512
    MAX_WINDOW_UPDATES = 2048
    MAX_PENDING = 128
    COLUMNS = ("time_ist", "intent", "model", "rule", "stage", "accounts", "units",
               "delay_ms", "status", "paper_cash_cost", "replay_cash_cost", "extra_cost_inr",
               "residuals", "unwind_cash_cost", "missed_cost_at_2s_inr", "legs",
               "received_updates", "max_quote_gap_ms", "capture_overflow", "registration_ms",
               "initial_books", "selection_mid_cash_cost", "replay_vs_mid_inr",
               "paper_fees", "replay_fees", "fees_included", "policy")

    def __init__(self, emit, clock=time.perf_counter_ns):
        self.emit = emit
        self.clock = clock
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.books = {}
        self.pending = []
        self.windows = {}
        self.capture_refs = {}
        self.tracked_since = {}
        self.dropped_through = {}
        self.worker = None
        self.metrics = dict(completed_fills=0, replay_rows=0, audit_bytes=0,
                            capacity_skips=0, failed_reports=0, processing_ms=0.0)

    @staticmethod
    def number(value):
        try:
            value = float(value)
            return value if value == value and abs(value) != float("inf") else None
        except (TypeError, ValueError):
            return None

    @classmethod
    def snapshot(cls, quote, epoch, mono, levels=None):
        def depth(side):
            rows = levels if levels is not None else quote.get("audit_depth")
            if rows is not None:
                pairs = [(cls.number(row.get(side + "P")), cls.number(row.get(side + "Q")))
                         for row in rows[:30]]
            else:
                pairs = [(cls.number(quote.get(side)), cls.number(quote.get(side + "q")))]
            return tuple((price, qty) for price, qty in pairs if price and price > 0 and qty and qty > 0)
        source = quote.get("quote_source", "unknown")
        if source == "websocket":
            received = quote.get("book_t")
        else:
            received = quote.get("quote_received_t")
        known_at = mono - int(max(0, epoch - received) * 1e9) if received is not None else None
        feed_ms = cls.number(quote.get("feed_tick_ms"))
        transport_ms = received*1000-feed_ms if received is not None and feed_ms and feed_ms > 1e12 else None
        clock_skew = transport_ms is not None and transport_ms < -1000
        # Delayed websocket packets cannot become fresh merely by arriving at the app.
        if known_at is not None and transport_ms is not None and transport_ms > 0:
            known_at -= int(transport_ms*1e6)
        return dict(ns=mono, known_at=known_at, source=source, transport_ms=transport_ms, clock_skew=clock_skew,
                    received_epoch=received, feed_tick_ms=feed_ms,
                    request_t=quote.get("request_t"), bid=cls.number(quote.get("bid")),
                    ask=cls.number(quote.get("ask")), bids=depth("bid"), asks=depth("ask"))

    def track(self, keys):
        keys = list(dict.fromkeys(keys))
        with self.lock:
            required = {leg["key"] for job in (*self.pending, *self.windows.values()) for leg in job["legs"]}
            keep = required | set(keys)
            for key in list(self.books):
                if key not in keep:
                    del self.books[key]
                    self.tracked_since.pop(key, None)
                    self.dropped_through.pop(key, None)
            for key in keys:
                self._track(key)

    def _track(self, key):
        if key not in self.books and len(self.books) < self.MAX_KEYS:
            self.books[key] = deque(maxlen=self.MAX_TICKS)
            self.tracked_since[key] = self.clock()

    def capture(self, ref, stage, rule, legs, selected_epoch):
        now = self.clock()
        start = now - int(max(0, time.time() - selected_epoch) * 1e9)
        with self.lock:
            if ref in self.windows:
                return ref
            if len(self.windows) >= self.MAX_PENDING:
                self.metrics["capacity_skips"] += 1
                return None
            for leg in legs:
                self._track(leg["key"])
            keys = dict.fromkeys(l["key"] for l in legs)
            left = start-self.WINDOW_NS
            samples, pre_complete = {}, {}
            for key in keys:
                history = list(self.books.get(key, ()))
                prior = self.asof(history, left)
                samples[key] = [q for q in history if left <= q["ns"] <= start+self.WINDOW_NS]
                if prior is not None and prior["ns"] < left:
                    samples[key].insert(0, prior)
                since = self.tracked_since.get(key)
                pre_complete[key] = (since is not None and since <= left and prior is not None
                                     and self.dropped_through.get(key, -1) < left)
                self.capture_refs.setdefault(key, set()).add(ref)
            self.windows[ref] = dict(ref=ref, stage=stage, rule=rule, registered=now,
                legs=[{k: l.get(k) for k in ("key", "side", "type", "typ", "expiry", "strike")} for l in legs],
                epoch=selected_epoch, start=start, end=start+self.WINDOW_NS,
                tracked_since={key: self.tracked_since.get(key) for key in keys},
                samples=samples, pre_complete=pre_complete, overflow=set())
        self.wake.set()
        return ref

    def pending_keys(self):
        with self.lock:
            return list(dict.fromkeys(l["key"] for job in (*self.pending, *self.windows.values()) for l in job["legs"]))

    def extend_capture(self, ref, until):
        with self.lock:
            window = self.windows.get(ref)
            if window is not None:
                window["end"] = max(window["end"], min(until, window["start"]+CAPITAL_PARENT_NS+self.WINDOW_NS))

    def quote(self, key, quote, levels=None):
        # This callback never performs file I/O or execution replay on the feed thread.
        with self.lock:
            if key not in self.books or quote.get("quote_source") != "websocket":
                return
            received = quote.get("book_t") or time.time()
            snapshot = self.snapshot(quote, received, quote.get("book_mono_ns") or self.clock(), levels)
            ring = self.books[key]
            if ring and snapshot["ns"] < ring[-1]["ns"]:
                return
            if ring and snapshot["feed_tick_ms"] and ring[-1]["feed_tick_ms"]:
                previous = ring[-1]
                if snapshot["feed_tick_ms"] < previous["feed_tick_ms"]:
                    self.metrics["out_of_order_quotes"] = self.metrics.get("out_of_order_quotes", 0) + 1
                    return
                if snapshot["feed_tick_ms"] == previous["feed_tick_ms"]:
                    if (snapshot["bids"], snapshot["asks"]) == (previous["bids"], previous["asks"]):
                        return
            if len(ring) == self.MAX_TICKS:
                self.dropped_through[key] = ring[0]["ns"]
            ring.append(snapshot)
            for ref in self.capture_refs.get(key, ()):
                window = self.windows[ref]
                if snapshot["ns"] > window["end"]:
                    continue
                samples = window["samples"][key]
                if len(samples) < self.MAX_WINDOW_UPDATES:
                    samples.append(snapshot)
                else:
                    window["overflow"].add(key)
            cutoff = snapshot["ns"] - 2 * self.WINDOW_NS - 1_000_000_000
            while len(ring) > 1 and ring[1]["ns"] < cutoff:
                ring.popleft()

    def submit(self, intent, stage, quotes, prices, selected_epoch):
        if all(q.get("quote_source") == "settlement" for q in quotes):
            return
        now = self.clock()
        registration_ms = max(0, (time.time() - selected_epoch) * 1000)
        start = now - int(registration_ms * 1e6)
        with self.lock:
            window = self.windows.get(intent["id"]+"-"+stage)
        if window:
            start = window["start"]
            registration_ms = max(0, (window["registered"]-start)/1e6)
        legs = [dict(key=leg["key"], side=leg["side"], strike=leg.get("strike"),
                     expiry=leg.get("expiry"), typ=leg.get("typ")) for leg in intent["legs"]]
        groups = {}
        for account, position in intent["pos"].items():
            groups.setdefault(position["qty"], []).append(account)
        initial = []
        for quote in quotes:
            snap = self.snapshot(quote, time.time(), now)
            # Chain payloads were available when selected. Raw exchange age is unknown.
            # A missing receipt time stays unknown and is never an executable quote.
            if snap["known_at"] is not None:
                snap["ns"] = min(snap["known_at"], start)
            initial.append(snap)
        job = dict(intent=intent["id"], model="strict" if intent.get("strict") else "current",
                   rule=intent["rule"], stage=stage, legs=legs, prices=list(prices), groups=groups,
                   start=start, end=start + self.WINDOW_NS, initial=initial,
                   registered=now, registration_ms=round(registration_ms, 3),
                   epoch=selected_epoch, capacity=False)
        with self.lock:
            needed = {leg["key"] for leg in legs}
            missing = needed - set(self.books)
            if len(self.pending) >= self.MAX_PENDING or len(self.books) + len(missing) > self.MAX_KEYS:
                self.metrics["capacity_skips"] += 1
                return
            job["tracked_before_decision"] = all(
                self.tracked_since.get(key, now+1) <= start for key in needed)
            for key in missing:
                self._track(key)
            self.pending.append(job)
        self.wake.set()

    @staticmethod
    def asof(sequence, at):
        pos = bisect.bisect_right([q["ns"] for q in sequence], at) - 1
        return sequence[pos] if pos >= 0 else None

    def execute(self, sequence, at, action, quantity, limit=None):
        quote = self.asof(sequence, at)
        result = dict(requested=quantity, filled=0, vwap=None, cash_cost=0.0,
                      quote_age_ms=None, source=None, status="no_quote", arrival_offset_ms=None)
        if quantity <= 0:
            result["status"] = "not_attempted"
            return result
        if quote is None:
            return result
        result["source"] = quote["source"]
        result["quote_received_epoch"] = quote["received_epoch"]
        result["feed_tick_ms"] = quote["feed_tick_ms"]
        result["transport_ms"] = quote.get("transport_ms")
        if quote.get("clock_skew"):
            result["status"] = "feed_clock_skew"
            return result
        received = quote["known_at"]
        if received is None:
            result["status"] = "unknown_quote_age"
            return result
        age = at - received
        result["quote_age_ms"] = round(age / 1e6, 3)
        if age < 0 or age > self.MAX_AGE_NS:
            result["status"] = "stale_quote"
            return result
        if not quote["bid"] or not quote["ask"] or quote["bid"] > quote["ask"]:
            result["status"] = "invalid_book"
            return result
        levels = sorted(quote["asks"] if action > 0 else quote["bids"], reverse=action < 0)
        if not levels:
            result["status"] = "missing_size"
            return result
        spent = 0.0
        remaining = quantity
        executions = []
        limited = False
        for price, available in levels:
            if limit is not None and (price > limit if action > 0 else price < limit):
                limited = True
                break
            fill = min(remaining, int(available))
            if fill:
                executions.append((price, fill))
            spent += price * fill
            remaining -= fill
            if remaining <= 0:
                break
        filled = quantity - remaining
        result.update(filled=filled, vwap=round(spent / filled, 6) if filled else None,
                      cash_cost=action * spent, executions=executions,
                      liquidity_reason=("price_limit" if limited else "displayed_depth") if remaining else None,
                      status="filled" if not remaining else "partial" if filled else "unfilled")
        return result

    def next_execution(self, sequence, at, deadline, action, quantity, limit=None):
        """Wait for a usable live quote; a usable but thin book is an IOC result."""
        if quantity <= 0:
            return dict(self.execute([], at, action, quantity, limit), wait_ms=0, executed_ns=at)
        live = [q for q in sequence if q["source"] == "websocket"]
        if at > deadline:
            fill = self.execute([], at, action, quantity, limit)
            return dict(fill, wait_ms=0, last_quote_status="arrival_after_deadline",
                        status="no_fresh_quote_before_deadline", executed_ns=deadline)
        candidates = [at] + list(dict.fromkeys(q["ns"] for q in live if at < q["ns"] <= deadline))
        for when in candidates:
            fill = self.execute(live, when, action, quantity, limit)
            if fill["status"] in ("filled", "partial", "unfilled", "not_attempted"):
                return dict(fill, wait_ms=round((when-at)/1e6, 3), executed_ns=when,
                            audit_reason=("fresh_quote_after_wait" if when>at else "fresh_quote_at_arrival"))
        reason = ("no_streamed_quote_captured" if not live else
                  "streamed_quote_too_old" if fill["status"]=="stale_quote" else
                  "streamed_book_missing_size" if fill["status"]=="missing_size" else
                  "streamed_book_invalid" if fill["status"]=="invalid_book" else
                  "streamed_clock_invalid" if fill["status"]=="feed_clock_skew" else
                  "no_usable_streamed_quote")
        return dict(fill, wait_ms=round(max(0, deadline-at)/1e6, 3),
                    last_quote_status=fill["status"], status="no_fresh_quote_before_deadline",
                    audit_reason=reason, executed_ns=deadline)

    def replay(self, job, captured, overflow, delay_ms, units, accounts, mode="visible_ioc"):
        action = [leg["side"] * (1 if job["stage"] == "entry" else -1) for leg in job["legs"]]
        # Buy protection first at entry, buy back the short first at exit.
        order = sorted(range(len(action)), key=lambda i: -action[i])
        at = job["start"] + delay_ms * 1_000_000
        fills = [None] * len(action)
        allowed = units
        for index in order:
            limit = job["prices"][index] if mode == "paper_price_limit_ioc" else None
            fill = self.next_execution(captured[index], at, min(at+self.WAIT_NS, job["end"]),
                                       action[index], allowed, limit)
            fill.update(leg=index, action="buy" if action[index] > 0 else "sell",
                        arrival_offset_ms=round((at - job["start"]) / 1e6, 3))
            fills[index] = fill
            allowed = fill["filled"]
            at = fill["executed_ns"] + delay_ms * 1_000_000
        complete = min(fill["filled"] for fill in fills)
        residuals = [fill["filled"] - complete for fill in fills]
        paper_cost = sum(sign * price * units for sign, price in zip(action, job["prices"]))
        cost = sum(fill["cash_cost"] for fill in fills)
        extra = cost - paper_cost if complete == units else None
        unwinds = []
        for i, residual in enumerate(residuals):
            if residual:
                unwind = self.execute(captured[i], job["end"], -action[i], residual)
                unwind["leg"] = i
                unwinds.append(unwind)
        unwind_cost = sum(fill["cash_cost"] for fill in unwinds) if all(
            fill["status"] == "filled" for fill in unwinds) else None
        # Fixed 2-second mark on missing units. This is not whole-strategy opportunity cost.
        missed_cost = 0.0
        for i, fill in enumerate(fills):
            missing = units - fill["filled"]
            if not missing:
                continue
            end_fill = self.execute(captured[i], job["start"] + self.WAIT_NS, action[i], missing)
            if end_fill["status"] != "filled":
                missed_cost = None
                break
            missed_cost += end_fill["cash_cost"] - action[i] * job["prices"][i] * missing
        times = sorted({quote["ns"] for sequence in captured for quote in sequence
                        if job["start"] <= quote["ns"] <= job["end"]})
        gaps = [b-a for a, b in zip(times, times[1:])]
        status = "filled" if complete == units else "partial" if any(f["filled"] for f in fills) else "unfilled"
        if overflow:
            status = "insufficient_capture"
            extra = None
        elif (not job.get("tracked_before_decision", True)
              and any(f["requested"] and f.get("executed_ns", job["registered"]) < job["registered"]
                      for f in fills)):
            status = "insufficient_capture"
            extra = None
            for f in fills:
                if f["requested"]:
                    f["capture_warning"] = "tracking_started_after_decision; earlier stream changes unknown"
        elif any(fill["requested"] and fill["status"] in
                 ("no_quote", "unknown_quote_age", "stale_quote", "invalid_book", "missing_size",
                  "no_fresh_quote_before_deadline")
                 for fill in fills):
            status = "insufficient_market_data"
            extra = None
        elif any(fill["requested"] and fill["source"] != "websocket" for fill in fills):
            status = "snapshot_estimate"
            extra = None
        if len(job["legs"]) > 1 and len({leg["key"] for leg in job["legs"]}) != len(job["legs"]):
            status = "duplicate_contract_unsupported"
            extra = None
        mids = [(q["bid"]+q["ask"])/2 if q["bid"] and q["ask"] and q["bid"] <= q["ask"]
                else None for q in job["initial"]]
        mid_cost = sum(sign * mid * units for sign, mid in zip(action, mids)) if all(
            mid is not None for mid in mids) else None
        return dict(intent=job["intent"], model=job["model"], rule=job["rule"], stage=job["stage"],
                    accounts=json.dumps(accounts), units=units, delay_ms=delay_ms, status=status,
                    paper_cash_cost=round(paper_cost, 4), replay_cash_cost=round(cost, 4),
                    extra_cost_inr=round(extra, 4) if extra is not None else None,
                    residuals=json.dumps(dict(units=residuals, unwind=unwinds)),
                    unwind_cash_cost=round(unwind_cost, 4) if unwind_cost is not None else None,
                    missed_cost_at_2s_inr=round(missed_cost, 4) if missed_cost is not None else None,
                    legs=json.dumps(fills, separators=(",", ":")), received_updates=len(times),
                    max_quote_gap_ms=round(max(gaps)/1e6, 3) if gaps else None,
                    capture_overflow=overflow, registration_ms=job["registration_ms"],
                    initial_books=json.dumps(job["initial"], separators=(",", ":")),
                    selection_mid_cash_cost=round(mid_cost, 4) if mid_cost is not None else None,
                    replay_vs_mid_inr=round(cost-mid_cost, 4) if mid_cost is not None and status == "filled" else None,
                    paper_fees=None, replay_fees=None,
                    fees_included=False, policy=mode)

    def drain(self, now=None):
        now = self.clock() if now is None else now
        done = []
        captures = []
        with self.lock:
            archived = {}
            for ref, window in list(self.windows.items()):
                if now < window["end"]:
                    continue
                start = window["start"]
                left = start-self.WINDOW_NS
                legs = []
                for leg in window["legs"]:
                    key = leg["key"]
                    since = window["tracked_since"].get(key)
                    samples = {q["ns"]: q for q in window["samples"][key]}
                    # Include any quotes already queued at registration or preserved in the ring.
                    samples.update({q["ns"]: q for q in self.books.get(key, ())
                                    if left <= q["ns"] <= window["end"]})
                    updates = [samples[ns] for ns in sorted(samples)]
                    overflow = key in window["overflow"]
                    archived.setdefault(ref, {})[key] = (updates, overflow)
                    legs.append(dict(leg, tracked_from_offset_ms=(since-start)/1e6 if since is not None else None,
                        five_second_buffer_available=window["pre_complete"][key],
                        overflow=overflow, updates=updates))
                for key in window["samples"]:
                    refs = self.capture_refs[key]
                    refs.discard(ref)
                    if not refs: del self.capture_refs[key]
                captures.append((start, dict(ref=ref, stage=window["stage"], rule=window["rule"],
                                            decision_epoch=window["epoch"], legs=legs)))
                del self.windows[ref]
            waiting = []
            for job in self.pending:
                if now < job["end"]:
                    waiting.append(job)
                    continue
                captured = []
                overflow = False
                for leg, initial in zip(job["legs"], job["initial"]):
                    key = leg["key"]
                    saved = archived.get(job["intent"]+"-"+job["stage"], {}).get(key)
                    history, truncated = saved if saved is not None else (
                        list(self.books.get(key, ())), self.dropped_through.get(key, -1) >= job["start"])
                    overflow |= truncated
                    sequence = [initial] + [q for q in history if q["ns"] <= job["end"]]
                    sequence.sort(key=lambda q: q["ns"])
                    captured.append(sequence)
                done.append((job, captured, overflow))
            self.pending = waiting
        if captures:
            try:
                with open(_p("swing_execution_windows.log"), "a", encoding="utf-8") as fh:
                    for start, row in captures:
                        for leg in row["legs"]:
                            leg["updates"] = [dict(q, offset_ms=round((q["ns"]-start)/1e6, 3))
                                              for q in leg["updates"]]
                        fh.write(json.dumps(row, separators=(",", ":"))+"\n")
                        del row["legs"]  # the replay uses archived quotes, not this export payload
                with self.lock:
                    self.metrics["capture_windows"] = self.metrics.get("capture_windows", 0) + len(captures)
            except Exception as exc:
                with self.lock:
                    self.metrics["failed_reports"] += len(captures)
                _err("execution window export", exc)
        for job, captured, overflow in done:
            start = time.perf_counter()
            rows = []
            for units, accounts in job["groups"].items():
                for delay in self.DELAYS_MS:
                    for mode in ("visible_ioc", "paper_price_limit_ioc"):
                        rows.append(self.replay(job, captured, overflow, delay, units, accounts, mode))
            try:
                size = self.emit(job, rows)
                with self.lock:
                    self.metrics["completed_fills"] += 1
                    self.metrics["replay_rows"] += len(rows)
                    self.metrics["audit_bytes"] += size
            except Exception:
                with self.lock:
                    self.metrics["failed_reports"] += 1
            with self.lock:
                self.metrics["processing_ms"] += (time.perf_counter()-start)*1000

    def start(self):
        if self.worker is not None:
            return
        def work():
            while True:
                self.wake.wait(0.25)
                self.wake.clear()
                self.drain()
        self.worker = threading.Thread(target=work, name="fill-replay", daemon=True)
        self.worker.start()

    def summary(self):
        with self.lock:
            return dict(self.metrics, pending=len(self.pending)+len(self.windows), tracked_contracts=len(self.books),
                        max_contracts=self.MAX_KEYS, max_quotes_per_contract=self.MAX_TICKS,
                        max_pending=self.MAX_PENDING)

EXECUTION_AUDIT = None


class ExecutionPortfolio:
    """One independent paper wallet. All mutations run under the Swing state lock.

    Uses the existing bounded received-book ring; no REST calls or tick files.
    Quotes describe a hypothetical IOC, not an exchange-confirmed execution.
    """
    MAX_POSITIONS = 16
    HISTORY = 252
    ORDER_COLS = ("time_ist", "position", "rule", "stage", "instrument", "action",
                  "requested", "filled", "price", "fee", "status", "quote_age_ms",
                  "arrival_epoch", "delay_ms", "cash", "detail")
    CAPITAL_COLS = ("time_ist", "capital_cr", "book", "position", "signal", "capture",
                    "rule", "stage", "instrument", "expiry", "strike", "action", "lot_size",
                    "requested", "filled", "remaining", "price", "fee", "status", "last_quote_status", "liquidity_reason",
                    "arrival_epoch", "decision_epoch", "execution_epoch", "wait_ms", "quote_age_ms",
                    "quote_received_epoch", "feed_tick_ms", "limit", "levels_filled", "cash",
                    "free_cash", "leg_inventory", "realized", "detail")
    EQUITY_COLS = ("day", "capital_cr", "book", "equity", "cash", "free_cash",
                   "realized", "interest", "fees", "open_positions", "stale_marks")

    def __init__(self, engine, book="core", capital=None):
        self.engine = engine
        self.book = book
        self.capital = capital
        self.account_id = f"{capital}:{book}" if capital is not None else None
        self.wake = threading.Event()
        self.subscriptions_dirty = False
        self.consumed = {}
        self.active_orders = False
        self.dirty = False
        self.sent_orders = deque()

    def _persist(self):
        if self.account_id:
            self.dirty = True
        else:
            _save()

    @property
    def state(self):
        if self.account_id:
            return S["high_capital"][self.account_id]
        return (S or {}).get("execution_account")

    def new_account(self, cash, delay):
        return dict(version=1, since=_ts(), start=cash, cash=cash,
            delay_ms=delay, seq=0, positions={}, fees=0., realized=0., interest=0.,
            n=0, wins=0, gw=0., gl=0., filled_entries=0, partial_entries=0,
            missed_entries=0, delayed_exits=0, data_failures=0, audit_failures=0, restart_gaps=0,
            last_issue="", last_int_day=str(_now().date()), history=[], trades=[],
            peak=cash, maxdd=0., baseline_peak=cash, baseline_dd=0.,
            baseline_fees=S["accts"]["core"]["fees"], baseline_n=S["accts"]["core"]["n"],
            last_checkpoint=0.)

    def start_account(self, delay):
        if self.state: return True, ""
        if delay not in self.engine.DELAYS_MS: return False, "Choose 50, 100, 250 or 500 ms"
        if any("core" in it.get("pos", {}) for it in S["intents"].values()):
            return False, "Start when Core has no open or closing positions"
        cash = S["accts"]["core"]["cash"]
        if cash <= 0: return False, "Core needs a positive balance"
        S["execution_account"] = self.new_account(cash, delay)
        _save()
        self.wake.set()
        return True, ""

    def recover(self):
        a = self.state
        if not a: return
        for p in list(a["positions"].values()):
            p.pop("last_execution_ns", None)
            for parent in p.pop("parent_orders", {}).values():
                self._blotter(p, parent, "parent_cancelled", reason="simulator_restarted",
                              quantity=parent["target"], filled=parent["filled"])
            if p["phase"] != "open":
                a["restart_gaps"] += 1
                a["last_issue"] = "Restart interrupted a simulated order; no offline fills assumed"
                if not any(l["qty"] for l in p["legs"]):
                    a["missed_entries"] += 1
                    del a["positions"][p["id"]]
                else:
                    p.update(phase="open", reserved=0., exit_reason="recover interrupted execution", retry_at=0.)
        self.subscriptions_dirty = bool(a["positions"])

    def keys(self):
        return [leg["key"] for p in (self.state or {}).get("positions", {}).values()
                for leg in p["legs"] if leg["qty"] or p["phase"] == "entry"]

    def _margin(self, exclude_reservation=None):
        total = 0.
        for p in self.state["positions"].values():
            if p["id"] != exclude_reservation: total += p.get("reserved", 0.)
            shorts = sum(max(0, -l["qty"]) for l in p["legs"])
            longs = sum(max(0, l["qty"]) for l in p["legs"])
            if p["kind"] == "credit":
                total += p["width"] * shorts
            else:
                total += CFG["short_margin"] * shorts / p["lot"]
            # Conservatively flag/reserve extra for an exposed short. This is
            # an approximation, not a broker/SPAN margin calculation.
            total += max(0, shorts-longs) * p["spot_in"] * .2
        return total

    def valuation(self, update_marks=False):
        a = self.state
        value, stale = a["cash"], 0
        for p in a["positions"].values():
            for leg in p["legs"]:
                if not leg["qty"]: continue
                q = _quote(leg["key"])
                age = time.time() - (q.get("book_t") or 0)
                buying = leg["qty"] < 0
                fresh = not _live_book_failure(q, buying) and 0 <= age <= .5
                if fresh:
                    mark = q["ask" if buying else "bid"]
                    if update_marks: leg.update(mark=mark, mark_t=q["book_t"])
                else:
                    mark = leg.get("mark", leg["avg"])
                    stale += 1
                value += leg["qty"] * mark
        return value, stale

    @staticmethod
    def _baseline():
        # The original book helper excludes QUEUED/CLOSING collateral. Keep it
        # here until the original exit actually books, avoiding a false dip.
        return S["accts"]["core"]["cash"] + sum(
            it["pos"]["core"]["blocked"] for it in S["intents"].values()
            if "core" in it.get("pos", {}) and it["status"] in ("OPEN", "QUEUED", "CLOSING")
        ) + _unreal("core")

    def signal(self, kind, rule, struct, legs, spot, label, exit_due, extra, signal=None, observed=None):
        a = self.state
        if not a: return
        # The signal is independent of whether the normal account can afford it.
        if len(a["positions"]) >= self.MAX_POSITIONS:
            self._missed_signal(rule, signal, observed, "position_limit")
            return
        lot = int(g("LOT", 65) or 65)
        if self.account_id:
            specs = [g("option_order_spec", lambda _key: {})(leg["key"]) for leg in legs]
            lots = {spec.get("lot_size") or lot for spec in specs}
            if len(lots) != 1:
                self._missed_signal(rule, signal, observed, "incompatible_leg_lot_sizes")
                return
            lot = lots.pop()
        px = [l["px"] for l in legs]  # signal-time sizing references; never execution prices
        net = sum(l["side"] * price for l, price in zip(legs, px))
        eq, _ = self.valuation()
        free = max(0, a["cash"] - self._margin())
        width = (extra or {}).get("width", 0.)
        if kind == "credit":
            per_lot = width * lot if self.account_id else (width + net) * lot
            lots = max(1, int(eq // Q_PER_LOT)) if eq > 0 else 0
        elif kind == "swing":
            size = ACCT_SIZE.get(self.book, {})
            premium = net * lot
            if premium <= 0: lots = 0
            else: lots = max(int(eq * size.get("swing_frac", CFG["size_frac"]) // premium),
                             1 if premium <= size.get("swing_max", CFG["size_max_frac"]) * eq else 0)
            per_lot = net * lot + CFG["short_margin"]
        else:
            size = ACCT_SIZE.get(self.book, {})
            per_lot = net * lot
            lots = (max(int(eq * size["acd_frac"] // per_lot),
                        int(per_lot <= size["acd_max"] * eq)) if "acd_frac" in size
                    else max(1, int(eq // size.get("acd_per_lot", CFG["acd_per_lot"])))) if per_lot > 0 else 0
        fee1 = sum(self._order_fee("B" if l["side"] > 0 else "S", price, lot)
                   for l, price in zip(legs, px))
        # Protection is bought first: both the temporary cash requirement and
        # the eventual spread collateral must be affordable, including fees.
        temporary = sum(price * lot for l, price in zip(legs, px) if l["side"] > 0)
        if self.account_id:
            collateral = (width*lot if kind == "credit" else CFG["short_margin"]
                          if kind == "swing" and any(l["side"] < 0 for l in legs) else 0)
            reserve = temporary * (1+CAPITAL_LIMIT_BPS/10000) + collateral + fee1
        else:
            reserve = max(per_lot, temporary) + fee1
        desired = lots
        lots = min(lots, int(free // reserve) if reserve > 0 else 0)
        if not self.account_id:
            lots = min(lots, 200)
        if lots < 1:
            self._missed_signal(rule, signal, observed, "insufficient_cash_or_invalid_price", desired*lot)
            return
        a["seq"] += 1
        pid = f"{self.account_id or 'EXEC'}-{a['seq']}"
        now, mono = time.time(), self.engine.clock()
        delay = a["delay_ms"] / 1000
        observed = observed if observed is not None else now
        arrival = observed + delay
        due = mono + int((arrival-now)*1e9)
        p = dict(id=pid, kind=kind, rule=rule, struct=struct, label=label,
            exit_due=exit_due, width=width, spot_in=spot,
            stop_spot=(extra or {}).get("stop_spot", spot*(1-CFG["stop_pct"]/100)) if kind == "swing" else None,
            legs=[dict(key=l["key"], side=l["side"], typ=l["typ"], expiry=l["expiry"],
                       strike=l["strike"], qty=0, avg=0., mark=0.) for l in legs],
            target=lots*lot, lot=lot, reserved=lots*reserve, phase="entry", order_index=0, started=observed,
            due=due, due_epoch=arrival, entry_time=_ts(), desired=desired*lot,
            signal=signal, capture=(signal+"-entry") if signal else None,
            decision_epoch=observed, day_in=str(_now().date()),
            rules=dict(extra or {}), signal_side=1 if legs[0]["typ"] == "CE" else -1,
            entry_filled=[0 for l in legs], realized=0., fees=0., ever_filled=False,
            exit_reason="", retry_at=0., delayed=False)
        a["positions"][pid] = p
        self.subscriptions_dirty = True
        self.active_orders = True
        # Capture before the simulated arrival, not after the normal fill log.
        if self.account_id:
            self._write_order(p, "decision", {}, 0, desired*lot,
                dict(filled=0, status="cash_limited" if lots < desired else "accepted"), 0, arrival,
                f"Admitted {lots} of {desired} lots; estimated reserve {p['reserved']:.2f}")
            _exchange_event(event="desk_intent", order_id=pid, book=self.book, capital_cr=self.capital,
                            signal=signal, rule=rule, stage="entry", quantity=desired*lot,
                            admitted=lots*lot, decision_epoch=observed)
        else:
            self.engine.track(list(dict.fromkeys(feed_keys() + self.keys())))
            self.wake.set()
            self._persist()

    def _missed_signal(self, rule, signal, observed, reason, requested=0):
        self.state["missed_entries"] += 1
        self.state["last_issue"] = reason
        if self.account_id:
            self._write_order(dict(id="", rule=rule, signal=signal, decision_epoch=observed,
                capture=signal+"-entry" if signal else None, legs=[], lot=int(g("LOT", 65) or 65)),
                "decision", {}, 0, requested, dict(filled=0, status=reason), 0, observed)
            _exchange_event(event="desk_rejected", order_id=f"{signal or 'signal'}:{self.account_id}",
                            book=self.book, capital_cr=self.capital, signal=signal, rule=rule,
                            stage="entry", quantity=requested, reason=reason, decision_epoch=observed)
        else:
            _save()

    def _write_order(self, p, stage, leg, action, requested, fill, fee, arrival, detail=""):
        a = self.state
        token = stage + ":" + leg.get("key", "")
        failures = p.setdefault("last_failures", {})
        # Repeated missing-book exit retries do not produce an endless CSV.
        if not self.account_id and not fill["filled"] and failures.get(token) == fill["status"]: return
        if fill["filled"]: failures.pop(token, None)
        else: failures[token] = fill["status"]
        row = dict(
            time_ist=_ts(), position=p["id"], rule=p["rule"], stage=stage,
            instrument=leg.get("key", ""), action={1: "buy", -1: "sell"}.get(action, ""),
            requested=requested, filled=fill["filled"], price=fill.get("vwap"), fee=fee,
            status=fill["status"], quote_age_ms=fill.get("quote_age_ms"),
            arrival_epoch=arrival, delay_ms=a["delay_ms"], cash=round(a["cash"], 4),
            detail=detail or p.get("exit_reason", ""))
        try:
            if self.account_id:
                row.update(capital_cr=self.capital, book=self.book, signal=p.get("signal"),
                    capture=p.get("capture"), expiry=leg.get("expiry"), strike=leg.get("strike"),
                    lot_size=p["lot"], remaining=requested-fill["filled"],
                    last_quote_status=fill.get("last_quote_status"), decision_epoch=p.get("decision_epoch"),
                    liquidity_reason=fill.get("liquidity_reason"),
                    execution_epoch=fill.get("execution_epoch"), wait_ms=fill.get("wait_ms"),
                    quote_received_epoch=fill.get("quote_received_epoch"), feed_tick_ms=fill.get("feed_tick_ms"),
                    limit=fill.get("limit"), levels_filled=json.dumps(fill.get("executions", [])),
                    free_cash=round(a["cash"]-self._margin(), 4),
                    leg_inventory=json.dumps({l["key"]: l["qty"] for l in p["legs"]}),
                    realized=round(p.get("realized", 0.), 4))
                _append(_p("swing_capital_orders.csv"), self.CAPITAL_COLS, row)
            else:
                _append(_p("swing_execution_account.csv"), self.ORDER_COLS, row)
        except Exception as exc:
            # Logging failure must not make the scheduler repeat an applied fill.
            a["audit_failures"] += 1
            a["last_issue"] = "Execution order audit write failed: " + str(exc)
            _save()

    def _apply(self, p, leg, action, quantity, price, fee):
        a = self.state
        old = leg["qty"]
        delta = action * quantity
        if old and old * delta < 0:
            gross = min(abs(old), quantity) * (price-leg["avg"]) * (1 if old > 0 else -1)
        else:
            gross = 0.
            leg["avg"] = (abs(old)*leg["avg"] + quantity*price) / (abs(old)+quantity)
        leg["qty"] += delta
        if bool(old) != bool(leg["qty"]): self.subscriptions_dirty = True
        leg["mark"] = price
        a["cash"] -= delta * price + fee
        a["fees"] += fee; p["fees"] += fee
        a["realized"] += gross-fee; p["realized"] += gross-fee
        p["ever_filled"] = True
        self._persist()

    def _blotter(self, p, order, event, **extra):
        fields = dict(order_id=order["id"], parent=order.get("parent"), book=self.book,
                      capital_cr=self.capital, signal=p.get("signal"), rule=p["rule"],
                      position=p["id"], capture=p.get("capture"), stage=order["stage"],
                      instrument=order["instrument"], expiry=order.get("expiry"), strike=order.get("strike"),
                      side=order["side"], quantity=order["target"], lot_size=p["lot"],
                      decision_epoch=p.get("decision_epoch"), arrival_epoch=order.get("arrival_epoch"),
                      limit=order.get("limit"), freeze=order.get("freeze"))
        _exchange_event(event=event, **dict(fields, **extra))

    def _rate_ready(self, now):
        second = 1_000_000_000
        while self.sent_orders and self.sent_orders[0] <= now-1800*second:
            self.sent_orders.popleft()
        return all(len(self.sent_orders) < count or self.sent_orders[-count] <= now-span*second
                   for count, span in ((10, 1), (500, 60), (2000, 1800)))

    def _execute(self, p, index, action, requested, at, arrival, stage):
        if not self.account_id or requested <= 0:
            return self._execute_one(p, index, action, requested, at, arrival, stage)
        leg = p["legs"][index]
        orders = p.setdefault("parent_orders", {})
        key = f"{stage}:{index}"
        parent = orders.get(key)
        now = self.engine.clock()
        if parent is None:
            spec = g("option_order_spec", lambda _key: {})(leg["key"])
            lot = p["lot"]
            freeze = int(spec.get("freeze") or g("NIFTY_QUANTITY_FREEZE", NIFTY_FREEZE_DEFAULT))
            slice_units = freeze//lot*lot
            p["order_seq"] = p.get("order_seq", 0) + 1
            parent = dict(id=f"{p['id']}/{p['order_seq']}", stage=stage, target=int(requested), filled=0,
                          instrument=leg["key"], expiry=leg.get("expiry"), strike=leg.get("strike"),
                          side="buy" if action > 0 else "sell", at=at, arrival_epoch=arrival, child_seq=0,
                          deadline=at+CAPITAL_PARENT_NS, slice_units=slice_units, freeze=freeze,
                          tick_size=spec.get("tick_size") or .05, limit=None)
            if slice_units < lot or requested % lot:
                self._blotter(p, parent, "rejected", reason="invalid_lot_or_exchange_freeze")
                self._write_order(p, stage, leg, action, requested,
                                  dict(filled=0, status="invalid_lot_or_exchange_freeze"), 0., arrival)
                return 0
            orders[key] = parent
            self._blotter(p, parent, "parent_received", time_in_force="paced_limit_ioc", filled=0)
            self.engine.extend_capture(p.get("capture"), parent["deadline"])
            self._persist()
        left = parent["target"]-parent["filled"]
        if "child" not in parent:
            if not g("market_open", lambda _nw: True)(_now()):
                self._blotter(p, parent, "parent_cancelled", filled=parent["filled"], remaining=left,
                              reason="session_closed")
                del orders[key]
                self._persist()
                return parent["filled"]
            if now >= parent["deadline"]:
                reason = ("rate_limit_deadline" if parent.get("rate_wait") else
                          "no_additional_executable_quote" if parent.get("wait_for_update") else "parent_deadline")
                self._blotter(p, parent, "parent_cancelled", filled=parent["filled"], remaining=left,
                              reason=reason)
                del orders[key]
                self._persist()
                return parent["filled"]
            if now < parent["at"]:
                return None
            if parent.get("wait_for_update"):
                with self.engine.lock:
                    history = self.engine.books.get(leg["key"])
                    latest = history[-1] if history else None
                if not latest or latest["ns"] <= parent["after_quote"]:
                    return None
                market = self.engine.execute([latest], now, action, p["lot"], parent["limit"])
                if market["filled"] < p["lot"]:
                    parent["after_quote"] = latest["ns"]
                    return None
                parent["wait_for_update"] = False
            if not self._rate_ready(now):
                parent["rate_wait"] = True
                return None
            parent["rate_wait"] = False
            parent["child_seq"] += 1
            parent["child"] = dict(id=f"{parent['id']}/{parent['child_seq']}", parent=parent["id"],
                stage=stage, instrument=parent["instrument"], expiry=parent["expiry"], strike=parent["strike"],
                side=parent["side"], target=min(left, parent["slice_units"]), freeze=parent["freeze"],
                tick_size=parent["tick_size"],
                at=now, arrival_epoch=time.time())
            self.sent_orders.append(now)
            self._blotter(p, parent["child"], "received", time_in_force="IOC", filled=0)
            self._persist()
        child = parent["child"]
        filled = self._execute_one(p, index, action, child["target"], child["at"],
                                   child["arrival_epoch"], stage, parent, child)
        if filled is None:
            return None
        parent["filled"] += filled
        del parent["child"]
        left = parent["target"]-parent["filled"]
        if left and filled == child["target"]:
            parent["at"] = max(now, p.get("last_execution_ns", now))+CAPITAL_SLICE_NS
            self._persist()
            return None
        if left and stage in ("exit", "entry_unwind") and child.get("result") not in ("margin_rejected", "insufficient_cash"):
            parent.update(at=max(now, p.get("last_execution_ns", now))+CAPITAL_SLICE_NS,
                          wait_for_update=True, after_quote=child.get("quote_ns", child["at"]))
            self._persist()
            return None
        self._blotter(p, parent, "parent_cancelled" if left else "parent_filled",
                      filled=parent["filled"], remaining=left,
                      reason="child_left_remainder" if left else "")
        del orders[key]
        self._persist()
        return parent["filled"]

    def _execute_one(self, p, index, action, requested, at, arrival, stage, parent=None, child=None):
        leg = p["legs"][index]
        requested = int(requested)
        with self.engine.lock:
            history = list(self.engine.books.get(leg["key"], ()))
        if not requested:
            self._write_order(p, stage, leg, action, 0, dict(filled=0, status="not_attempted"), 0., arrival,
                              "Previous leg did not fill or protection must stay in place")
            return 0
        now = self.engine.clock()
        deadline = min(at+self.engine.WAIT_NS, parent["deadline"]) if parent else at+self.engine.WAIT_NS
        # Never spend depth at a time earlier than this wallet already used it.
        prior = p.get("last_execution_ns", at)
        start = max(at, prior)
        observed = self.engine.next_execution(history, start, min(now, deadline), action, requested)
        if observed["status"] == "no_fresh_quote_before_deadline":
            if now < deadline:
                return None
            self._write_order(p, stage, leg, action, requested, observed, 0., arrival)
            if child:
                child["result"] = "no_fresh_quote"
                self._blotter(p, child, "expired", filled=0, remaining=requested,
                              wait_ms=observed["wait_ms"], reason=observed["last_quote_status"])
            self.state["last_issue"] = stage + ": no fresh quote before deadline"
            self.state["data_failures"] += 1
            return 0
        when = observed["executed_ns"]
        quote = self.engine.asof(history, when)
        sequence = []
        token = None
        limit = None
        if quote:
            if child:
                child["quote_ns"] = quote["ns"]
            side = "asks" if action > 0 else "bids"
            token = (leg["key"], action)
            previous_ns, previous_sizes, previous_remaining = self.consumed.get(token, (-1, {}, {}))
            if quote["ns"]-previous_ns > 10_000_000_000:
                previous_sizes, previous_remaining = {}, {}
            if quote["ns"] < previous_ns:
                self._write_order(p, stage, leg, action, requested,
                    dict(observed, filled=0, status="book_already_advanced"), 0., arrival)
                if child:
                    self._blotter(p, child, "cancelled", filled=0, remaining=requested,
                                  reason="book_already_advanced")
                return 0
            sizes, remaining = {}, {}
            levels = []
            for price, size in sorted(quote[side], reverse=action < 0):
                available = min(size, previous_remaining.get(price, 0) + max(0, size-previous_sizes.get(price, 0)))
                sizes[price], remaining[price] = size, available
                if available > 0: levels.append((price, available))
            shadow = dict(quote); shadow[side] = tuple(levels)
            sequence = [shadow]
            self.consumed[token] = (quote["ns"], sizes, remaining)
            if self.account_id:
                touch = quote["ask" if action > 0 else "bid"]
                if parent:
                    if parent["limit"] is None:
                        ticks = touch*(1+action*CAPITAL_LIMIT_BPS/10000)/parent["tick_size"]
                        grid = math.floor(ticks+1e-9) if action > 0 else math.ceil(ticks-1e-9)
                        parent["limit"] = round(grid*parent["tick_size"], 8)
                    limit = parent["limit"]
                    child["limit"] = limit
                    side_name = "B" if action > 0 else "S"
                    buy_cost = limit*requested if action > 0 else 0.
                    margin = 0.
                    if stage == "entry":
                        if action < 0:
                            margin_per_unit = p["width"] if p["kind"] == "credit" else CFG["short_margin"]/p["lot"]
                            margin = margin_per_unit*requested
                        available = self.state["cash"] - self._margin(exclude_reservation=p["id"])
                    else:
                        available = self.state["cash"] if action > 0 else float("inf")
                    if buy_cost+margin+self._order_fee(side_name, limit, requested) > available:
                        child["result"] = "margin_rejected"
                        result = dict(filled=0, status="broker_margin_rejected", limit=limit,
                                      quote_received_epoch=quote["received_epoch"], liquidity_reason="margin_limit")
                        self._write_order(p, stage, leg, action, requested, result, 0., arrival)
                        self._blotter(p, child, "rejected", filled=0, remaining=requested,
                                      reason="estimated_margin", available=round(available, 2),
                                      premium=round(buy_cost, 2), margin=round(margin, 2))
                        return 0
                    self._blotter(p, child, "accepted", quote_received_epoch=quote["received_epoch"],
                                  quote_age_ms=observed.get("quote_age_ms"),
                                  transport_ms=observed.get("transport_ms"), tick_size=child["tick_size"],
                                  admitted_epoch=arrival+(when-at)/1e9)
                else:
                    limit = touch * (1+action*CAPITAL_LIMIT_BPS/10000)
        fill = self.engine.execute(sequence, when, action, requested, limit)
        if fill["status"] == "missing_size":
            fill["status"] = "displayed_depth_exhausted"
            fill["liquidity_reason"] = "already_consumed_in_this_book"
        # NSE option orders use whole lots; displayed depth may show odd units.
        lot = p["lot"]
        rounded = int(fill["filled"] // lot) * lot
        if rounded != fill["filled"]:
            liquidity_reason = fill.get("liquidity_reason") or "whole_lots_only"
            fill = self.engine.execute(sequence, when, action, rounded, limit) if rounded else dict(
                fill, filled=0, cash_cost=0., vwap=None, executions=[], status="less_than_one_lot")
            fill["liquidity_reason"] = liquidity_reason
        if fill["filled"]:
            fee = self._order_fee("B" if action > 0 else "S", fill["vwap"], fill["filled"])
            if action > 0 and stage == "entry":
                # Protect existing positions' approximate collateral too.
                budget = max(0., self.state["cash"] - self._margin(exclude_reservation=p["id"]))
                if fill["cash_cost"] + fee > budget:
                    fill, fee = self._affordable_fill(fill, sequence, when, limit, lot, budget)
                    fill["liquidity_reason"] = "cash_limit"
            elif action > 0 and fill["cash_cost"] + fee > self.state["cash"]:
                fill, fee = self._affordable_fill(fill, sequence, when, limit, lot, self.state["cash"])
                fill["liquidity_reason"] = "cash_limit"
        else: fee = 0.
        fill["requested"] = requested
        if fill["filled"]:
            fill["status"] = "filled" if fill["filled"] == requested else "partial"
            for price, quantity in fill["executions"]:
                remaining[price] -= quantity
            self._apply(p, leg, action, fill["filled"], fill["vwap"], fee)
        elif fill["status"] == "filled": fill["status"] = "unfilled"
        fill.update(limit=limit, wait_ms=round((when-at)/1e6, 3), execution_epoch=arrival+(when-at)/1e9)
        p["last_execution_ns"] = when
        self._write_order(p, stage, leg, action, requested, fill, fee, arrival,
                          f"Child {child['id']}" if child else "")
        if child:
            child["result"] = fill["status"]
            if fill["filled"]:
                self._blotter(p, child, "fill", filled=fill["filled"], remaining=requested-fill["filled"],
                              price=fill["vwap"], levels=fill["executions"], fees=fee,
                              quote_age_ms=fill.get("quote_age_ms"), quote_received_epoch=fill.get("quote_received_epoch"),
                              feed_tick_ms=fill.get("feed_tick_ms"), transport_ms=fill.get("transport_ms"),
                              tick_size=child["tick_size"], simulated_fill_epoch=fill["execution_epoch"])
            if fill["filled"] < requested:
                reason = fill.get("liquidity_reason") or fill["status"]
                event = "rejected" if fill["status"] == "insufficient_cash" else "cancelled"
                self._blotter(p, child, event, filled=fill["filled"], remaining=requested-fill["filled"], reason=reason)
        if not fill["filled"] and requested:
            self.state["last_issue"] = stage + ": " + fill["status"]
            if fill["status"] in ("no_quote", "stale_quote", "unknown_quote_age", "invalid_book", "missing_size"):
                self.state["data_failures"] += 1
        return fill["filled"]

    def _order_fee(self, side, price, quantity):
        calc = g("paper_option_charges") if self.account_id else None
        return calc(side, price, quantity, _now().date()) if calc else _fees([(side, price, quantity)])

    def _affordable_fill(self, fill, sequence, at, limit, lot, budget):
        low, high = 1, fill["filled"] // lot
        best = dict(fill, filled=0, cash_cost=0., vwap=None, executions=[], status="insufficient_cash")
        fee = 0.
        while low <= high:
            middle = (low+high)//2
            candidate = self.engine.execute(sequence, at, 1, middle*lot, limit)
            cost = self._order_fee("B", candidate["vwap"], candidate["filled"])
            if candidate["cash_cost"] + cost <= budget:
                best, fee = candidate, cost
                low = middle+1
            else:
                high = middle-1
        return best, fee

    def _finish(self, p, reason):
        a = self.state
        if p["ever_filled"]:
            net = p["realized"]
            a["n"] += 1; a["wins"] += int(net > 0)
            a["gw"] += max(net, 0); a["gl"] += max(-net, 0)
            a["trades"] = (a["trades"] + [dict(id=p["id"], rule=p["rule"], label=p["label"],
                entry=p["entry_time"], exit=_ts(), net=round(net, 2), fees=round(p["fees"], 2), reason=reason)])[-50:]
        if self.account_id:
            self._write_order(p, "position_done", {}, 0, 0,
                dict(filled=0, status="closed" if p["ever_filled"] else "cancelled"),
                p["fees"], None, reason)
        del a["positions"][p["id"]]
        self.subscriptions_dirty = True
        self._persist()

    def _entry_done(self, p):
        a = self.state
        p["reserved"] = 0.
        counts = p["entry_filled"]
        if min(counts) == p["target"]: a["filled_entries"] += 1
        elif any(counts): a["partial_entries"] += 1
        else:
            a["missed_entries"] += 1; self._finish(p, "entry not executed"); return
        balanced = min(counts)
        if self.account_id:
            self._write_order(p, "entry_done", {}, 0, p["target"],
                dict(filled=balanced, status="filled" if balanced == p["target"] else "partial",
                     liquidity_reason="unmatched_legs" if balanced < max(counts) else None),
                p["fees"], None)
        if any(abs(l["qty"]) > balanced for l in p["legs"]):
            p.update(phase="entry_unwind", balanced=balanced,
                due=self.engine.clock()+int(max(0, p["started"]+2-time.time())*1e9),
                due_epoch=max(time.time(), p["started"]+2))
        else: p["phase"] = "open"
        self._persist()

    def _close_reason(self, p, nw, spot):
        if p["exit_reason"]: return p["exit_reason"]
        day, hm = str(nw.date()), nw.strftime("%H:%M")
        if p["kind"] == "credit":
            if day > p["exit_due"] or (day == p["exit_due"] and hm >= "15:15"): return "expiry exit"
        elif p["kind"] == "swing":
            if day >= p["exit_due"] and hm >= CFG["swing_from"]: return "planned exit at the open"
            if spot and p.get("stop_spot") and spot <= p["stop_spot"]: return "2% spot stop"
        elif p["kind"] == "overnight":
            if day >= p["exit_due"] and hm >= "09:16": return "next-day open"
        elif p["kind"] == "acd":
            rules = p["rules"]
            if day != p["day_in"] or hm >= "15:20": return "15:20 close"
            if rules.get("exit_rule") == "HOLD60":
                if nw.strftime("%H:%M:%S") >= rules["hold_until"]: return "60 minutes"
            elif spot:
                advance = (spot-rules["e_spot"])*p["signal_side"]
                if advance <= rules["stop_lvl"]: return "spot trailing stop"
                rules["best"] = max(rules["best"], advance)
                rules["stop_lvl"] = max(rules["stop_lvl"], rules["best"]-rules["trail"])
        return ""

    def _settle(self, p, nw):
        expiry = p["legs"][0]["expiry"]
        if str(nw.date()) <= expiry: return False
        official = None
        if self.account_id:
            official = next((r for r in _read(_p("nifty_settlement_prices.csv"))
                             if r.get("expiry") == expiry and (_f(r.get("settlement")) or 0) > 0), None)
        rows = [row for row in DATA["daily"] if row[0] == expiry]
        spot = _f(official["settlement"] if official else rows[0][4] if rows else None)
        if spot is None or not math.isfinite(spot) or spot <= 0:
            return False
        source = "settlement_file" if official else "nifty_daily_close_proxy"
        for leg in p["legs"]:
            if not leg["qty"]: continue
            px = max(0, spot-leg["strike"]) if leg["typ"] == "CE" else max(0, leg["strike"]-spot)
            qty, action = abs(leg["qty"]), -1 if leg["qty"] > 0 else 1
            fee = 0.
            if self.account_id and leg["qty"] > 0:
                stt_rate = Decimal("0.0015" if expiry >= "2026-04-01" else "0.00125")
                fee = float((Decimal(str(px))*qty*stt_rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            self._apply(p, leg, action, qty, px, fee)
            self._write_order(p, "settlement", leg, action, qty,
                dict(filled=qty, vwap=px, status=source), fee, time.time(),
                f"Cash settlement at underlying {spot:.2f}; source {source}")
            if self.account_id:
                _exchange_event(event="settlement", order_id=f"{p['id']}/expiry/{leg['key']}",
                    book=self.book, capital_cr=self.capital, signal=p.get("signal"), rule=p["rule"],
                    stage="settlement", instrument=leg["key"], strike=leg["strike"], expiry=expiry,
                    side="exercise" if action < 0 else "assignment", quantity=qty, filled=qty, price=px,
                    fees=fee, settlement_source=source, underlying_settlement=spot, reason=source)
        self._finish(p, "expiry settlement")
        return True

    def step(self):
        a = self.state
        if not a: return
        now, mono, nw = time.time(), self.engine.clock(), _now()
        spot = _spot()
        for p in list(a["positions"].values()):
            if self._settle(p, nw): continue
            if str(nw.date()) > p["legs"][0]["expiry"]:
                continue
            if p["phase"] == "open":
                reason = p["exit_reason"] or (self._close_reason(p, nw, spot) if S["enabled"] else "")
                if reason and now >= p["retry_at"] and g("market_open", lambda _nw: True)(nw):
                    capture = None
                    if self.account_id:
                        ref = f"{p['signal']}-exit-{int(now)}"
                        capture = self.engine.capture(ref, "exit", p["rule"], p["legs"], now)
                    p.update(exit_reason=reason, phase="exit", order_index=0,
                             due=mono+a["delay_ms"]*1_000_000,
                             due_epoch=now+a["delay_ms"]/1000, decision_epoch=now, capture=capture)
                    self._persist()
                continue
            if mono < p["due"]: continue
            if p["phase"] == "entry_unwind":
                if not g("market_open", lambda _nw: True)(nw):
                    p.update(phase="open", exit_reason="unwind interrupted outside market hours", retry_at=now+1)
                    self._persist()
                    continue
                if self.account_id and p.get("unwind_due") != p["due"]:
                    ref = f"{p['signal']}-unwind-{int(now)}"
                    p.update(unwind_due=p["due"], decision_epoch=now,
                             capture=self.engine.capture(ref, "entry_unwind", p["rule"], p["legs"], now))
                waiting = False
                for index, leg in enumerate(p["legs"]):
                    excess = abs(leg["qty"])-p["balanced"]
                    if excess > 0:
                        if self._execute(p, index, -leg["side"], excess, p["due"], p["due_epoch"], "entry_unwind") is None:
                            waiting = True
                if waiting:
                    continue
                if all(abs(l["qty"]) == p["balanced"] for l in p["legs"]):
                    if not p["balanced"]: self._finish(p, "unmatched entry unwound")
                    else: p["phase"] = "open"
                else:
                    retry = 5 if self.account_id else 1
                    p.update(due=mono+retry*1_000_000_000, due_epoch=now+retry)
                self._persist(); continue
            entry = p["phase"] == "entry"
            order = sorted(range(len(p["legs"])), key=lambda i: -p["legs"][i]["side"]*(1 if entry else -1))
            index = order[p["order_index"]]
            leg = p["legs"][index]
            action = leg["side"] if entry else -leg["side"]
            requested = p["target"] if entry else abs(leg["qty"])
            if entry and p["order_index"]: requested = p["entry_filled"][order[p["order_index"]-1]]
            if not entry and action < 0:
                # Keep enough long protection for any short still unfilled.
                other_shorts = sum(max(0, -l["qty"]) for j, l in enumerate(p["legs"]) if j != index)
                requested = max(0, requested-other_shorts)
            filled = self._execute(p, index, action, requested, p["due"], p["due_epoch"], p["phase"])
            if filled is None:
                continue
            if entry: p["entry_filled"][index] = filled
            p["order_index"] += 1
            if p["order_index"] < len(order):
                delay = a["delay_ms"]*1_000_000
                next_due = min(mono, max(p["due"], p.get("last_execution_ns", mono))) + delay
                p["due_epoch"] += (next_due-p["due"])/1e9
                p["due"] = next_due
            elif entry: self._entry_done(p)
            elif not any(l["qty"] for l in p["legs"]): self._finish(p, p["exit_reason"])
            else:
                if not p["delayed"]: a["delayed_exits"] += 1; p["delayed"] = True
                p.update(phase="open", retry_at=now+(5 if self.account_id else 1))
            self._persist()
        # Marking/history runs at one second, rather than on every feed event.
        if now-a.get("last_mark", 0) >= 1:
            a["last_mark"] = now
            self.consumed = {key: value for key, value in self.consumed.items()
                             if value[0] >= mono-10_000_000_000}
            today = str(nw.date())
            days = (nw.date()-date.fromisoformat(a["last_int_day"])).days
            if days > 0 and not self.account_id:
                free = max(0, a["cash"]-self._margin())
                interest = free*((1+CFG["liquid_rate"])**(days/365)-1)
                a["cash"] += interest; a["interest"] += interest; a["last_int_day"] = today
            eq, stale = self.valuation(True)
            baseline = self._baseline() if not self.account_id else a["start"]
            a["peak"] = max(a["peak"], eq)
            a["maxdd"] = min(a["maxdd"], (eq/a["peak"]-1)*100)
            a["baseline_peak"] = max(a["baseline_peak"], baseline)
            a["baseline_dd"] = min(a["baseline_dd"], (baseline/a["baseline_peak"]-1)*100)
            point = [_ts(nw), round(eq, 2), round(baseline, 2)]
            if a["history"] and a["history"][-1][0][:10] == today: a["history"][-1] = point
            else: a["history"] = (a["history"] + [point])[-self.HISTORY:]
            if now-a["last_checkpoint"] >= 60:
                a["last_checkpoint"] = now; self._persist()

    def view(self):
        a = self.state
        if not a: return None
        eq, stale = self.valuation()
        baseline = self._baseline()
        points = [[a["since"], a["start"], a["start"]]] + a["history"]
        current = [_ts(), round(eq, 2), round(baseline, 2)]
        if points[-1][0] == current[0]: points[-1] = current
        else: points.append(current)
        def metrics(value, fees, trades, dd):
            days = max(0, (datetime.now(IST)-datetime.strptime(a["since"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)).total_seconds()/86400)
            return dict(equity=round(value, 2), ret=round((value/a["start"]-1)*100, 2),
                cagr=round(((value/a["start"])**(365.25/days)-1)*100, 2) if days >= 365 and value > 0 else None,
                days=round(days, 2), fees=round(fees, 2), trades=trades, maxdd=round(dd, 2))
        core = S["accts"]["core"]
        return dict(since=a["since"], start=a["start"], delay_ms=a["delay_ms"],
            baseline=metrics(baseline, core["fees"]-a["baseline_fees"], core["n"]-a["baseline_n"], a["baseline_dd"]),
            execution=metrics(eq, a["fees"], a["n"], a["maxdd"]),
            original=[[t, b] for t, e, b in points], simulated=[[t, e] for t, e, b in points],
            cash=round(a["cash"], 2), free_cash=round(a["cash"]-self._margin(), 2),
            realized=round(a["realized"], 2), interest=round(a["interest"], 2),
            win_rate=round(100*a["wins"]/a["n"], 2) if a["n"] else None,
            profit_factor=round(a["gw"]/a["gl"], 2) if a["gl"] else None,
            filled_entries=a["filled_entries"], partial_entries=a["partial_entries"],
            missed_entries=a["missed_entries"], delayed_exits=a["delayed_exits"],
            data_failures=a["data_failures"], audit_failures=a["audit_failures"],
            stale_marks=stale, restart_gaps=a["restart_gaps"], last_issue=a["last_issue"],
            positions=[dict(id=p["id"], rule=p["rule"], label=p["label"], phase=p["phase"],
                target=p["target"], quantities=[l["qty"] for l in p["legs"]], exit_reason=p["exit_reason"])
                for p in a["positions"].values()], trades=list(reversed(a["trades"])))

    def capital_view(self, detail=False):
        a = self.state
        equity, stale = self.valuation()
        result = dict(start=a["start"], equity=round(equity, 2), ret=round((equity/a["start"]-1)*100, 2),
                      cash=round(a["cash"], 2), free_cash=round(a["cash"]-self._margin(), 2),
                      realized=round(a["realized"], 2), fees=round(a["fees"], 2),
                      interest=round(a["interest"], 2), maxdd=round(a["maxdd"], 2),
                      closed=a["n"], open=len(a["positions"]), filled=a["filled_entries"],
                      partial=a["partial_entries"], missed=a["missed_entries"], delayed=a["delayed_exits"],
                      stale=stale, stale_failures=a["data_failures"], audit_failures=a["audit_failures"],
                      restart_gaps=a["restart_gaps"], last_issue=a["last_issue"])
        if detail:
            result.update(positions=[dict(id=p["id"], signal=p.get("signal"), rule=p["rule"], label=p["label"],
                phase=p["phase"], target=p["target"], desired=p.get("desired"), lot=p["lot"],
                legs=[{k: l[k] for k in ("key", "strike", "qty", "avg", "mark")} for l in p["legs"]],
                exit_reason=p.get("exit_reason")) for p in a["positions"].values()],
                trades=list(reversed(a["trades"])))
        return result

    def log_equity(self, day):
        a = self.state
        eq, stale = self.valuation()
        _append(_p("swing_capital_equity.csv"), self.EQUITY_COLS, dict(day=day,
            capital_cr=self.capital, book=self.book, equity=round(eq, 2), cash=round(a["cash"], 2),
            free_cash=round(a["cash"]-self._margin(), 2), realized=round(a["realized"], 2),
            interest=round(a["interest"], 2), fees=round(a["fees"], 2),
            open_positions=len(a["positions"]), stale_marks=stale))

    def start(self):
        def work():
            while True:
                self.wake.wait(.05 if self.active_orders else 1.); self.wake.clear()
                try:
                    if self.subscriptions_dirty:
                        self.subscriptions_dirty = False
                        g("sync_subs", lambda: None)()
                    with LOCK:
                        self.step()
                        self.active_orders = any(p["phase"] != "open"
                            for p in (self.state or {}).get("positions", {}).values())
                except Exception as exc:
                    with LOCK:
                        if self.state: self.state["last_issue"] = "execution worker: " + str(exc)
                    _err("execution account", exc)
                    time.sleep(1)
        threading.Thread(target=work, name="execution-account", daemon=True).start()


EXECUTION_PORTFOLIO = None
CAPITAL_BOOKS = {}
CAPITAL_WAKE = threading.Event()
WARM_KEYS = []


def _start_capital_books():
    CAPITAL_BOOKS.clear()
    saved = S.setdefault("high_capital", {})
    for capital in HIGH_CAPITAL:
        for book, _, _ in ACCTS:
            portfolio = ExecutionPortfolio(EXECUTION_AUDIT, book, capital)
            if portfolio.account_id not in saved:
                saved[portfolio.account_id] = portfolio.new_account(capital*10_000_000, CAPITAL_DELAY_MS)
            CAPITAL_BOOKS[portfolio.account_id] = portfolio
            portfolio.recover()
    _save()

    def work():
        active = False
        while True:
            CAPITAL_WAKE.wait(.05 if active else .5)
            CAPITAL_WAKE.clear()
            try:
                if any(book.subscriptions_dirty for book in CAPITAL_BOOKS.values()):
                    with LOCK:
                        for book in CAPITAL_BOOKS.values():
                            book.subscriptions_dirty = False
                    g("sync_subs", lambda: None)()
                with LOCK:
                    active = False
                    for book in CAPITAL_BOOKS.values():
                        try:
                            book.step()
                        except Exception as exc:
                            book.state["last_issue"] = str(exc)
                            _err(f"execution {book.account_id}", exc)
                        active |= any(p["phase"] != "open" for p in book.state["positions"].values())
                    changed = [book for book in CAPITAL_BOOKS.values() if book.dirty]
                    if changed:
                        _save()
                        for book in changed: book.dirty = False
            except Exception as exc:
                _err("capital worker", exc)
                time.sleep(.5)
    threading.Thread(target=work, name="swing-capital", daemon=True).start()



def _emit_execution_report(job, rows):
    now = datetime.fromtimestamp(job["epoch"], IST).isoformat(timespec="milliseconds")
    path = _p("swing_execution_replay.csv")
    previous_size = os.path.getsize(path) if os.path.exists(path) else 0
    for row in rows:
        row["time_ist"] = now
        action = [leg["side"] * (1 if job["stage"] == "entry" else -1)
                  for leg in job["legs"]]
        paper_orders = [("B" if sign > 0 else "S", price, row["units"])
                        for sign, price in zip(action, job["prices"])]
        fills = json.loads(row["legs"])
        replay_orders = [("B" if action[fill["leg"]] > 0 else "S", fill["vwap"], fill["filled"])
                         for fill in fills if fill["filled"]]
        for unwind in json.loads(row["residuals"])["unwind"]:
            if unwind["filled"]:
                sign = -action[unwind["leg"]]
                replay_orders.append(("B" if sign > 0 else "S", unwind["vwap"], unwind["filled"]))
        row["paper_fees"] = _fees(paper_orders)
        row["replay_fees"] = _fees(replay_orders) if replay_orders else 0.0
        if row["extra_cost_inr"] is not None:
            row["extra_cost_inr"] = round(row["extra_cost_inr"] + row["replay_fees"] - row["paper_fees"], 4)
        if row["replay_vs_mid_inr"] is not None:
            row["replay_vs_mid_inr"] = round(row["replay_vs_mid_inr"] + row["replay_fees"], 4)
        row["fees_included"] = True
        _append(path, ExecutionReplay.COLUMNS, row)
    return os.path.getsize(path) - previous_size


def audit_received_quote(key, quote, levels=None):
    if EXECUTION_AUDIT is not None:
        EXECUTION_AUDIT.quote(key, quote, levels)


# ----------------------------------------------------------------------------- helpers
def g(n, d=None): return G.get(n, d)
def _now(): return datetime.now(IST)
def _ts(nw=None): return (nw or _now()).strftime("%Y-%m-%d %H:%M:%S")
def _hm(s): h, m = s.split(":"); return int(h) * 60 + int(m)
def _mins(nw): return nw.hour * 60 + nw.minute
def _p(n): return os.path.join(DIR, n)
def _f(x):
    try: v = float(x); return v if v == v else None
    except Exception: return None
def _r(x, n=2):
    v = _f(x); return None if v is None else round(v, n)

def _atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh: json.dump(obj, fh, default=str)
    os.replace(tmp, path)

def _append(path, cols, row):
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    with open(path, "a", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        if new: w.writeheader()
        w.writerow({c: ("" if row.get(c) is None else row.get(c)) for c in cols})

def _read(path):
    try:
        with open(path, newline="", encoding="utf-8") as fh: return [r for r in csv.DictReader(fh) if None not in r.values()]
    except Exception: return []

def _event(msg, kind="info"):
    row = dict(t=_ts(), kind=kind, msg=msg)
    EVENTS.append(row); del EVENTS[:-200]
    try:
        with open(_p("swing_events.log"), "a", encoding="utf-8") as fh: fh.write(f"{row['t']}  {kind.upper():5s} {msg}\n")
    except Exception: pass
    if kind in ("trade", "error"):
        try: g("say", lambda *_: None)("Swing: " + msg)
        except Exception: pass

def _err(where, e):
    msg = f"{where}: {e!r}"[:300]; print("[swinglab]", msg, flush=True)
    if S is not None: S["last_err"] = f"{_ts()} {msg}"
    _event(msg, "error")

def _lag_ms(later, earlier):
    return round((later - earlier) * 1000, 2) if earlier is not None else None


def _audit_leg(leg, quote, stage, observed, price=None, qty=0):
    bid, ask = _f(quote.get("bid")), _f(quote.get("ask"))
    valid = bid is not None and ask is not None and 0 < bid <= ask
    direction = 1 if (leg["side"] > 0) == (stage == "entry") else -1
    touch = ask if direction > 0 else bid
    if touch is not None and touch <= 0:
        touch = None
    mid = (bid + ask) / 2 if valid else None
    shown = _f(quote.get("askq" if direction > 0 else "bidq"))
    requested = quote.get("request_t")
    received = quote.get("quote_received_t") or quote.get("book_t")
    source = quote.get("quote_source", "unknown" if quote else "missing")
    # A REST round-trip measures request duration. It cannot tell us the age of
    # the quote at the exchange. A feed tick timestamp is not the last trade time.
    age = _lag_ms(observed, received) if source == "websocket" else None
    feed_tick = _f(quote.get("feed_tick_ms"))
    mid_cost = direction * (price - mid) if price is not None and mid is not None else None
    touch_cost = direction * (price - touch) if price is not None and touch is not None else None
    price_basis = ("settlement" if source == "settlement" else
                   "streamed_ask" if source == "websocket" and direction > 0 and touch is not None else
                   "streamed_bid" if source == "websocket" and touch is not None else
                   "option_chain_ask" if source == "option_chain" and direction > 0 and touch is not None else
                   "option_chain_bid" if source == "option_chain" and touch is not None else
                   "snapshot_touch" if touch is not None else
                   "ltp_plus_0.5" if direction > 0 else "ltp_minus_0.5_floor_0.05")
    return dict(
        instrument=leg.get("key"), strike=leg.get("strike"), typ=leg.get("typ"),
        expiry=leg.get("expiry"), side=leg["side"], action="buy" if direction > 0 else "sell",
        bid=bid, ask=ask, ltp=_f(quote.get("ltp")), px=price, bidq=quote.get("bidq"),
        askq=quote.get("askq"), qty=qty, shown_qty=shown,
        size_status=("unknown" if shown is None else "enough" if shown >= qty else "short") if qty else None,
        source=source, price_basis=price_basis if price is not None else None,
        fallback_used=False if source == "settlement" else quote.get("fallback_used"),
        fallback_reason=quote.get("fallback_reason"), fallback_policy=quote.get("fallback_policy"),
        rejected_live_source=quote.get("rejected_live_source"),
        rejected_live_book_t=quote.get("rejected_live_book_t"),
        book_valid=valid, midpoint=_r(mid, 4), touch=_r(touch, 4),
        full_gap_pts=_r(ask - bid, 4) if valid else None,
        paid_vs_mid_pts=_r(mid_cost, 4), paid_vs_touch_pts=_r(touch_cost, 4),
        paid_vs_mid_inr=_r(mid_cost * qty) if mid_cost is not None else None,
        quote_received_epoch=received, feed_tick_ms=feed_tick,
        websocket_cache_age_ms=age,
        feed_tick_to_receipt_ms=_r(received * 1000 - feed_tick) if received is not None and feed_tick else None,
        request_ms=_lag_ms(received, requested) if received is not None else None,
    )


def _fill_log(it, stage, quotes, px, spot, observed=None):
    try:
        observed = time.time() if observed is None else observed
        booked = time.time()
        qty = max((p["qty"] for p in it["pos"].values()), default=0)
        legs = [_audit_leg(leg, quote or {}, stage, observed, price, qty)
                for leg, quote, price in zip(it["legs"], quotes, px)]
        model = "strict" if it.get("strict") else "current"
        for leg in legs:
            leg.update(model=model, accounts={name: pos["qty"] for name, pos in it["pos"].items()},
                       job_queued_epoch=getattr(FILL_JOB, "queued", None),
                       job_started_epoch=getattr(FILL_JOB, "started", None),
                       queue_wait_ms=_lag_ms(FILL_JOB.started, FILL_JOB.queued)
                       if hasattr(FILL_JOB, "started") else None,
                       price_selected_epoch=observed, fill_logged_epoch=booked,
                       price_to_log_ms=_lag_ms(booked, observed))
        _append(_p("swing_fills.csv"), FILL_COLS, dict(t=_ts(), intent=it["id"], kind=it["kind"],
                rule=it["rule"], stage=stage, spot=_r(spot),
                unit_pts=it["unit_pts"] if stage == "entry" else it.get("exit_value"), legs=json.dumps(legs)))
        for account, position in it["pos"].items():
            for i, leg in enumerate(legs):
                _exchange_event(event="reference_booking", order_id=f"{it['id']}/{stage}/{account}/{i+1}",
                    book=account, stage=stage, signal=it["id"], rule=it["rule"], model=model,
                    instrument=leg["instrument"], strike=leg["strike"], expiry=leg["expiry"],
                    side=leg["action"], quantity=position["qty"], filled=position["qty"], price=leg["px"],
                    decision_epoch=observed, quote_received_epoch=leg["quote_received_epoch"],
                    reason="Original paper booking" if model == "current" else "Strict paper comparison")
    except Exception as e:
        _err("fill log", e)


def _queue(job):
    name, args = job
    JOBS.put((name, args, time.time()))


def _signal_log(plan):
    try:
        fl = plan.get("flags") or {}; rules = {e["rule"]: e for e in plan["entries"]}
        _append(_p("swing_signals.csv"), SIG_COLS, dict(day=plan["day"], source=plan["source"], last_close=fl.get("close"), ret10_rank=fl.get("ret10_rank"),
                close_pos=fl.get("close_pos"), rsi14=fl.get("rsi14"), below_52w_high=fl.get("below_52w_high"), gap=fl.get("gap"),
                **{r: ("skip: " + rules[r]["skip"] if rules[r].get("skip") else "yes") if r in rules else "" for r in ("P1", "P2", "P3", "L1", "Q")},
                entries="; ".join(e["rule"] for e in plan["entries"]) + (" | " + plan["note"] if plan.get("note") else "")))
    except Exception as e: _err("signal log", e)

def _save():
    try: _atomic(_p("swing_state.json"), S)
    except Exception as e: print("[swinglab] save failed", e, flush=True)

def _get(path, timeout=30):
    if requests is None: raise RuntimeError("requests not available")
    r = requests.get(API + path, headers=g("HDR"), timeout=timeout)
    if r.status_code >= 400: raise RuntimeError(f"HTTP {r.status_code} {r.text[:120]}")
    return r.json()

def _quote(key):
    with g("lock"): return dict((g("quotes") or {}).get(key) or {})

def _fresh(q): return bool(q) and q.get("ltp") is not None and q.get("t") and time.time() - q["t"] <= CFG["fresh_s"]

def _spot():
    q = _quote(g("UNDERLYING_KEY")); return q.get("ltp") if _fresh(q) else None


# ----------------------------------------------------------------------------- state
def _new_acct():
    c = CFG["start_cash"]
    return dict(cash=c, start=c, interest=0.0, realized=0.0, fees=0.0, n=0, wins=0, gw=0.0, gl=0.0, eq_hist=[], last_int_day=str(date.today()))

def _new_state():
    return dict(v=1, enabled=True, created=_ts(), accts={a: _new_acct() for a, _, _ in ACCTS}, intents={}, seq=0, plan=None, preview=None,
                done={}, acd=None, d1m={}, last_err=None, mexp_seen=[], mix_ref=dict(day=str(date.today()), t8=CFG["start_cash"]))

def init(globals_dict):
    global G, S, DIR, READY, EXECUTION_AUDIT, EXECUTION_PORTFOLIO
    G = globals_dict
    DIR = os.path.join(g("DATA_DIR"), "swing"); os.makedirs(DIR, exist_ok=True)
    with LOCK:
        S = _new_state()
        try:
            if os.path.exists(_p("swing_state.json")):
                S.update(json.load(open(_p("swing_state.json"), encoding="utf-8")))
                if "core" not in S["accts"] or "mix_ref" not in S:      # Core added later: the 70/30 view starts from the 8% target's value today
                    S["mix_ref"] = dict(day=str(date.today()), t8=round(_equity("target8") if "target8" in S["accts"] else CFG["start_cash"], 2))
                for a, _, _ in ACCTS: S["accts"].setdefault(a, _new_acct())
                S.setdefault("d1m", {}); S.setdefault("mexp_seen", [])
                for it in S["intents"].values():
                    if it.get("strict") and it["status"] in ("QUEUED", "CLOSING"):
                        it.update(status="OPEN", pending_exit=it.get("pending_exit") or "resume interrupted exit")
        except Exception as e: _err("load state", e)
        try: EVENTS[:] = []
        except Exception: pass
        READY = True; _save()
    EXECUTION_AUDIT = ExecutionReplay(_emit_execution_report)
    EXECUTION_AUDIT.start()
    EXECUTION_PORTFOLIO = ExecutionPortfolio(EXECUTION_AUDIT)
    with LOCK:
        EXECUTION_PORTFOLIO.recover()
        _save()
    EXECUTION_PORTFOLIO.start()
    with LOCK:
        _start_capital_books()
    threading.Thread(target=_worker, name="swing-worker", daemon=True).start()
    threading.Thread(target=_loop, name="swing-loop", daemon=True).start()
    _event("Swing Lab ready: " + ", ".join(n for _, n, _ in ACCTS))

def feed_keys():
    """Option legs the lab needs live quotes for (the app subscribes to these)."""
    try:
        if not READY or not S: return []
        with LOCK:
            keys = [l["key"] for it in list(S["intents"].values()) if it["status"] in ("OPEN", "QUEUED", "CLOSING") and not it.get("strict") for l in it["legs"]]
            if EXECUTION_PORTFOLIO is not None:
                keys += EXECUTION_PORTFOLIO.keys()
            for book in CAPITAL_BOOKS.values():
                keys += book.keys()
            keys += WARM_KEYS
        keys = list(dict.fromkeys(keys))
        if EXECUTION_AUDIT is not None:
            keys = list(dict.fromkeys(EXECUTION_AUDIT.pending_keys() + keys))
            EXECUTION_AUDIT.track(keys)
        return keys
    except Exception: return []


# ----------------------------------------------------------------------------- trading calendar
def _is_trading(d):
    return d.weekday() < 5 and str(d) not in DATA["hol"]

def _next_trading(d, n=1):
    x = d
    while n > 0:
        x += timedelta(days=1)
        if _is_trading(x): n -= 1
    return x

def _prev_trading(d):
    x = d - timedelta(days=1)
    while not _is_trading(x): x -= timedelta(days=1)
    return x

def _left_in_month(d):
    """How many trading days are left in d's month, counting d itself."""
    n, x = 0, d
    while x.month == d.month:
        if _is_trading(x): n += 1
        x += timedelta(days=1)
    return n

def _nth_of_next_month(d, nth=4):
    x = (d.replace(day=1) + timedelta(days=32)).replace(day=1)
    k = 0
    while True:
        if _is_trading(x):
            k += 1
            if k == nth: return x
        x += timedelta(days=1)


# ----------------------------------------------------------------------------- market data
def _fetch_daily():
    """Nifty daily candles (official open/high/low/close), oldest first, completed days only."""
    k = urlq(g("UNDERLYING_KEY"), safe=""); to = date.today(); rows = {}
    for a, b in ((to - timedelta(days=1300), to - timedelta(days=650)), (to - timedelta(days=651), to)):
        d = _get(f"/v3/historical-candle/{k}/days/1/{b}/{a}")
        for c in (d.get("data") or {}).get("candles") or []: rows[c[0][:10]] = (c[0][:10], float(c[1]), float(c[2]), float(c[3]), float(c[4]))
    out = [rows[x] for x in sorted(rows) if x < str(to)]
    if len(out) < 600: raise RuntimeError(f"only {len(out)} daily candles")
    return out

def _fetch_holidays():
    d = _get("/v2/market/holidays"); hs = set()
    for x in d.get("data") or []:
        typ = str(x.get("holiday_type", "")).upper(); closed = [str(e).upper() for e in (x.get("closed_exchanges") or [])]
        if "TRADING" in typ and ("NSE" in closed or "NFO" in closed or not closed): hs.add(str(x.get("date"))[:10])
    return hs

def _fetch_1m_days():
    """Per-day facts from 1-minute index candles for the last ~5 weeks (as the research built them from 1-minute data):
    day -> [r30 = 09:15-09:44 range / open, high, low, last close (15:29)]."""
    k = urlq(g("UNDERLYING_KEY"), safe=""); to = date.today() - timedelta(days=1); bars = {}
    for a, b in ((to - timedelta(days=38), to - timedelta(days=20)), (to - timedelta(days=19), to)):
        try:
            d = _get(f"/v3/historical-candle/{k}/minutes/1/{b}/{a}")
            for c in (d.get("data") or {}).get("candles") or []:
                t = c[0]; day, hmv = t[:10], t[11:16]
                if "09:15" <= hmv <= "15:29": bars.setdefault(day, {})[hmv] = (float(c[1]), float(c[2]), float(c[3]), float(c[4]))
        except Exception as e: _err("1-min history for A/C/D", e)
    return {day: _day_facts([b[h] for h in sorted(b)], "09:15" in b) for day, b in bars.items() if len(b) >= 300}

def _day_facts(bl, starts_0915=True):
    """bl: the day's 1-minute bars in time order [o,h,l,c] -> [r30, high, low, close]."""
    r30 = (max(x[1] for x in bl[:30]) - min(x[2] for x in bl[:30])) / bl[0][0] if starts_0915 and len(bl) >= 30 else None
    return [r30, max(x[1] for x in bl), min(x[2] for x in bl), bl[-1][3]]

def _ensure_data():
    today = str(date.today())
    if DATA["hol_day"] != today:
        try: DATA["hol"] = _fetch_holidays(); DATA["hol_ok"] = True
        except Exception as e: DATA["hol_ok"] = False; _err("market holidays (weekends only are used)", e)
        DATA["hol_day"] = today
    if DATA["daily_day"] != today:
        DATA["daily"] = _fetch_daily(); DATA["daily_day"] = today
        _event(f"loaded {len(DATA['daily'])} daily candles (last {DATA['daily'][-1][0]})")
    with LOCK:
        have = [d for d in S["d1m"] if d < today]
        need = len(have) < 15 or str(_prev_trading(date.today())) not in S["d1m"]
    if need:
        got = _fetch_1m_days()
        with LOCK: S["d1m"].update({d: v for d, v in got.items() if d < today}); S["d1m"] = dict(sorted(S["d1m"].items())[-45:]); _save()

def _today_bars():
    """Completed 1-minute bars of the index today: list indexed by minute since 09:15 -> [o,h,l,c] (missing minutes filled)."""
    U, SH = g("UNDERLYING_KEY"), int(g("SHIFT", 19800) or 19800)
    with g("clock"): d = dict((g("CANDLES") or {}).get(U, {}))
    now = time.time(); day0 = (int(now) + SH) // 86400; got = {}
    for m, c in d.items():
        if (m + SH) // 86400 != day0 or m + 60 > now: continue
        k = ((m + SH) % 86400 - 33300) // 60
        if 0 <= k < 375: got[k] = c
    if 0 not in got: return []
    out = []; last = None
    for k in range(0, max(got) + 1):
        c = got.get(k)
        if c is None: c = [last[3]] * 4
        out.append([float(c[0]), float(c[1]), float(c[2]), float(c[3])]); last = out[-1]
    return out


# ----------------------------------------------------------------------------- swing signals (P1, P2) on daily candles
def swing_flags(rows):
    """rows: completed daily candles, oldest first. Returns the P1/P2 signals on the LAST row (same maths as swing/mine_open.py)."""
    df = pd.DataFrame(rows, columns=["day", "open", "high", "low", "close"]); c = df.close
    rn = (c / c.shift(10) - 1) * 100; q = rn.rolling(500, min_periods=250).rank(pct=True)
    ibs = (df.close - df.low) / (df.high - df.low)
    hi250 = c.rolling(250).max(); gap = (df.open / c.shift(1) - 1) * 100
    lr = np.log(c).diff(); up_ = lr.clip(lower=0).rolling(14).mean(); dn_ = (-lr.clip(upper=0)).rolling(14).mean(); rsi = 100 - 100 / (1 + up_ / dn_)   # as r7/candidates.py
    L = len(df) - 1
    v = dict(day=df.day.iloc[L], close=float(c.iloc[L]), ret10=_r(rn.iloc[L]), ret10_rank=_r(q.iloc[L], 3), close_pos=_r(ibs.iloc[L], 3),
             below_52w_high=_r((1 - c.iloc[L] / hi250.iloc[L]) * 100), gap=_r(gap.iloc[L]), up_day=bool(df.close.iloc[L] >= df.open.iloc[L]))
    v["P1"] = bool(q.iloc[L] > 0.8 and ibs.iloc[L] < 0.2)
    v["P2"] = bool(c.iloc[L] <= hi250.iloc[L] * 0.90 and gap.iloc[L] > 0.3 and df.close.iloc[L] < df.open.iloc[L])
    v["rsi14"] = _r(rsi.iloc[L], 1); v["L1"] = bool(rsi.iloc[L] > 70 and ibs.iloc[L] < 0.2)
    v["Q_dip"] = bool(c.iloc[L] <= hi250.iloc[L] * 0.95)
    return v

def _plan_for(day, rows, source):
    """The swing plan for trading day `day` given completed daily candles before it."""
    plan = dict(day=str(day), source=source, made=_ts(), entries=[], exits=[], flags=None, note="")
    if not _is_trading(day): plan["note"] = "not a trading day"; return plan
    if rows and str(_prev_trading(day)) <= rows[-1][0] < str(day):
        fl = swing_flags(rows); plan["flags"] = fl
        for rule in ("P1", "P2"):
            if fl[rule]: plan["entries"].append(dict(rule=rule, exit_due=str(_next_trading(day, 1 if rule == "P1" else 3)), why=_why(rule, fl)))
        if fl["L1"]: plan["entries"].append(dict(rule="L1", exit_due=str(_next_trading(day, 20)), why=_why("L1", fl)))
        prev = str(_prev_trading(day))
        with LOCK: seen = list(S.get("mexp_seen") or [])
        e0 = [e for e in seen if prev <= e < str(day)]
        if e0:
            e1 = _monthly_after(day)
            if not fl["Q_dip"]: plan["q_check"] = f"first day after the {e0[-1]} monthly expiry, but Nifty is only {fl['below_52w_high']:.1f}% below its 52-week high (Q needs 5%+)"
            elif e1 is None: plan["q_check"] = "Q day, but the next monthly expiry is not in the instrument list"
            else: plan["entries"].append(dict(rule="Q", exit_due=str(e1), why=f"first trading day after the {e0[-1]} monthly expiry and Nifty is {fl['below_52w_high']:.1f}% below its 52-week high"))
    else: plan["note"] = "daily data does not end on the previous trading day; P1/P2 not checked"
    if _left_in_month(day) == 4:
        plan["entries"].append(dict(rule="P3", exit_due=str(_nth_of_next_month(day, 4)), why=f"{day} is the 4th-last trading day of the month"))
    with LOCK:
        for e in list(plan["entries"]):       # a rule already holding a position past this day does not stack another
            busy = [it for it in S["intents"].values() if it["status"] == "OPEN" and it["rule"] == e["rule"] and it.get("exit_due", "") > str(day)]
            if busy: e["skip"] = "still holding this rule's previous trade"
        plan["exits"] = [it["id"] for it in S["intents"].values() if it["status"] == "OPEN" and it["kind"] == "swing" and it.get("exit_due", "9") <= str(day)]
    plan["p3_next"] = _next_p3(day)
    return plan

def _next_p3(day):
    x = day
    for _ in range(45):
        if _is_trading(x) and _left_in_month(x) == 4: return str(x)
        x += timedelta(days=1)
    return None

def _why(rule, fl):
    if rule == "L1": return f"RSI(14) is {fl['rsi14']:.0f} (above 70: a hot market) and Nifty closed in the bottom 20% of the day's range ({fl['close_pos']:.2f}); hold 20 trading days"
    if rule == "P1": return f"10-day rise {fl['ret10']:+.1f}% is in the top 20% of the last 2 years (rank {fl['ret10_rank']:.2f}) and Nifty closed in the bottom 20% of the day's range ({fl['close_pos']:.2f})"
    return f"Nifty is {fl['below_52w_high']:.1f}% below its 52-week high, opened {fl['gap']:+.2f}% higher and closed lower"


# ----------------------------------------------------------------------------- options: expiries, chain, prices, fees
def _expiries():
    try: return sorted(e for e in set(g("opts").exp) if e >= date.today())
    except Exception: return list(g("exp_choices", lambda: [])())

def _monthly_after(d):
    E = _expiries(); last = {}
    for e in E: last[(e.year, e.month)] = max(last.get((e.year, e.month), e), e)
    for e in sorted(last.values()):
        if e >= d: return e
    return None

def _any_after(d):
    for e in _expiries():
        if e >= d: return e
    return None

def _chain(expiry):
    requested = time.time()
    d = _get(f"/v2/option/chain?instrument_key={urlq(g('UNDERLYING_KEY'), safe='')}&expiry_date={expiry}", timeout=20)
    return d.get("data") or [], dict(quote_source="option_chain", request_t=requested, quote_received_t=time.time())

def _leg(chain, typ, strike):
    rows, timing = chain
    side = "call_options" if typ == "CE" else "put_options"; best = None
    for x in rows:
        o = x.get(side) or {}
        if not o.get("instrument_key") or x.get("strike_price") is None: continue
        dist = abs(float(x["strike_price"]) - strike)
        if best is None or dist < best[0]: best = (dist, float(x["strike_price"]), o)
    if best is None or best[0] > 60: raise RuntimeError(f"no {typ} near {strike}")
    md = best[2].get("market_data") or {}
    return dict(key=best[2]["instrument_key"], strike=best[1], typ=typ, bid=_f(md.get("bid_price")), ask=_f(md.get("ask_price")), ltp=_f(md.get("ltp")),
                bidq=_f(md.get("bid_qty")), askq=_f(md.get("ask_qty")), **timing)

def _buy_px(q):
    a = _f(q.get("ask")); return a if a and a > 0 else (_f(q.get("ltp")) or 0) + 0.5
def _sell_px(q):
    b = _f(q.get("bid")); return b if b and b > 0 else max((_f(q.get("ltp")) or 0) - 0.5, 0.05)

def _live_book_failure(q, buying):
    """Freshness belongs to the book update, not an LTP/Greek update."""
    if not q: return "no streamed quote cached"
    if q.get("quote_source") != "websocket": return "cached quote is not a streamed book"
    received = _f(q.get("book_t"))
    if received is None: return "streamed book timestamp missing"
    age = time.time() - received
    if not 0 <= age <= CFG["fresh_s"]: return "streamed book stale or timestamp invalid"
    bid, ask = _f(q.get("bid")), _f(q.get("ask"))
    price = ask if buying else bid
    if price is None or not math.isfinite(price) or price <= 0:
        return "streamed ask missing or invalid" if buying else "streamed bid missing or invalid"
    if bid and ask and bid > ask: return "streamed book crossed"
    return ""

def _execution_quote(leg, fallback, buying, cached=None):
    """Prefer received live touch; retain and explicitly label the old fallback."""
    live = _quote(leg["key"]) if cached is None else cached
    failure = _live_book_failure(live, buying)
    if not failure:
        return dict(live, request_t=None, fallback_used=False, fallback_reason=None,
                    fallback_policy="live_touch_first_v1")
    quote = dict(fallback or {})
    price = _f(quote.get("ask" if buying else "bid"))
    basis = "option-chain bid/ask" if price and price > 0 else "LTP estimate"
    quote.update(fallback_used=True, fallback_reason=failure + "; used " + basis,
                 fallback_policy="live_touch_first_v1",
                 rejected_live_source=live.get("quote_source"),
                 rejected_live_book_t=live.get("book_t"))
    return quote

def _strict_prices(legs, quotes, entry, qty):
    """Validate the complete spread at displayed touch prices."""
    prices = []
    for leg, quote in zip(legs, quotes):
        age = time.time() - (quote.get("book_t") or 0)
        bid, ask = _f(quote.get("bid")), _f(quote.get("ask"))
        buying = (leg["side"] > 0) == entry
        available = _f(quote.get("askq" if buying else "bidq"))
        if not 0 <= age <= CFG["fresh_s"] or not bid or not ask or not 0 < bid <= ask:
            return None, "missing, stale or crossed book"
        if available is None or available < qty:
            return None, "insufficient displayed size"
        prices.append(ask if buying else bid)
    return prices, ""


def _fees(orders):
    try: return float(g("charges")(orders))
    except Exception:
        t = sum(p * q for _, p, q in orders); return 20 * len(orders) * 1.18 + t * 0.0005

def _live_legs(it):
    """Live execution-side touch first; explicitly audited option-chain fallback."""
    out = []; need = []
    for l in it["legs"]:
        q = _quote(l["key"])
        if not _live_book_failure(q, l["side"] < 0):
            out.append(_execution_quote(l, {}, l["side"] < 0, cached=q))
        else: out.append(None); need.append(l)
    if need:
        rows = {}
        for l in need:
            ex = l["expiry"]
            if ex not in rows: rows[ex] = _chain(ex)
        for i, l in enumerate(it["legs"]):
            if out[i] is None:
                out[i] = _execution_quote(l, _leg(rows[l["expiry"]], l["typ"], l["strike"]), l["side"] < 0)
    return out


# ----------------------------------------------------------------------------- accounts
def _equity(a):
    """Book equity: free cash + money tied up in open positions at cost."""
    A = S["accts"][a]
    return A["cash"] + sum(p["blocked"] for it in S["intents"].values() if it["status"] == "OPEN" or (a == STRICT and it.get("strict")) for aa, p in it["pos"].items() if aa == a)

def _accts_for(tag):
    return [a for a, _, tags in ACCTS if tag in tags]

def _interest():
    today = str(date.today())
    for a, A in S["accts"].items():
        last = A.get("last_int_day") or today
        days = (date.fromisoformat(today) - date.fromisoformat(last)).days
        if days > 0 and A["cash"] > 0:
            add = A["cash"] * ((1 + CFG["liquid_rate"]) ** (days / 365) - 1); A["cash"] += add; A["interest"] += add
        A["last_int_day"] = today


# ----------------------------------------------------------------------------- opening and closing
def _swing_structures(rule, due, spot):
    if rule == "Q":
        return [("M", due, ["Q"], "PE", (round(spot*.94/50)*50, round(spot*.91/50)*50))]
    width = CFG["spread_pts"]
    default = (round((spot-width)/50)*50, round((spot+width)/50)*50)
    structs = [("M", _monthly_after(due + timedelta(days=7)), ["L1"] if rule == "L1" else ["SW_M", "SW_CP"] if rule == "P3" else ["SW_M"])]
    if rule in ("P1", "P2"): structs.append(("W", _any_after(due + timedelta(days=2)), ["SW_CP", "P12W", "TR_W"] + (["P2W"] if rule == "P2" else ["P1W"])))
    if rule == "P2": structs.append(("WA", _any_after(due + timedelta(days=2)), ["P2ATM"]))     # P2 at the money / +600 (combined book)
    return [(st, ex, tags, "CE", (round(spot/50)*50, round((spot+600*spot/23500)/50)*50)
             if st == "WA" else default) for st, ex, tags in structs]


def _warm_entry_keys(nw):
    """Subscribe around planned strikes using the instrument master before orders."""
    if not S["enabled"] or not _is_trading(nw.date()) or not 9*60+8 <= _mins(nw) <= 15*60+28:
        WARM_KEYS[:] = []
        return
    spot = _f(_quote(g("UNDERLYING_KEY")).get("ltp"))
    opts = g("opts")
    if not spot or opts is None or "strike" not in opts:
        return
    day = str(nw.date())
    atm = round(spot/50)*50
    targets = []
    plan = next((p for p in (S.get("plan"), S.get("preview")) if p and p.get("day") == day), {})
    if _mins(nw) <= _hm(CFG["swing_until"]) and plan.get("day") == day:
        for entry in plan["entries"]:
            if entry.get("skip"): continue
            for _, expiry, _, typ, strikes in _swing_structures(entry["rule"], date.fromisoformat(entry["exit_due"]), spot):
                targets.extend((expiry, typ, strike) for strike in strikes)
    expiry = _any_after(nw.date())
    targets += [(expiry, "CE", atm-CFG["acd_itm"]), (expiry, "PE", atm+CFG["acd_itm"]),
                (_any_after(_next_trading(nw.date())), "CE", round(spot*.99/50)*50)]
    wanted = []
    for expiry, typ, strike in dict.fromkeys(targets):
        matches = opts[(opts.exp == expiry) & (opts.option_type == typ)
                       & (opts.strike.between(strike-100, strike+100))]
        wanted.extend(matches.assign(distance=(matches.strike-strike).abs()).sort_values("distance").instrument_key)
    WARM_KEYS[:] = list(dict.fromkeys(wanted))


def _open_swing(rule, exit_due, why):
    """Open the planned monthly or weekly structure in the eligible accounts."""
    if rule == "Q": return _open_q(exit_due, why)
    spot = _spot()
    if not spot: raise RuntimeError("no fresh Nifty price")
    due = date.fromisoformat(exit_due)
    for st, ex, tags, typ, (k1, k2) in _swing_structures(rule, due, spot):
        if not any(_accts_for(t) for t in tags): continue
        try:
            if ex is None: raise RuntimeError("no suitable expiry in the instrument list")
            book_t = time.time()
            rows = _chain(ex); L, Sh = _leg(rows, typ, k1), _leg(rows, typ, k2)
            L["book_t"] = Sh["book_t"] = book_t
            debit = _buy_px(L) - _sell_px(Sh)
            accts = list(dict.fromkeys(a for t in tags for a in _accts_for(t)))
            _open_intent(kind="swing", rule=rule, struct=st, legs=[dict(L, side=1, expiry=str(ex), px=_buy_px(L)), dict(Sh, side=-1, expiry=str(ex), px=_sell_px(Sh))],
                         unit_pts=debit, accts=accts, spot=spot, exit_due=exit_due, why=why, extra=dict(stop_spot=None) if rule == "L1" else None,
                         label=f"{ex:%d %b} {L['strike']:.0f}/{Sh['strike']:.0f} CE spread ({'monthly' if st == 'M' else 'weekly, at the money / +600' if st == 'WA' else 'weekly'})")
        except Exception as e: _err(f"open {rule} {st}", e)

def _on_open():
    """Overnight call: at 15:20, if Nifty is above its 09:15 open, buy a call about 1% in the money (nearest expiry still alive tomorrow)
    and sell it at tomorrow's 09:16 open. Same rule as the research (192 real 1-minute trades, +5.8 pts a trade after 3 pts of costs)."""
    if not _accts_for("ON"): return
    spot = _spot(); bars = _today_bars()
    if not spot or not bars: _event("overnight call: no fresh price or no candles at 15:20 - skipped", "warn"); return
    day_open = bars[0][0]
    if spot <= day_open: _event(f"overnight call: Nifty {spot:,.1f} is not above today's open {day_open:,.1f} - no trade today"); return
    nxt = _next_trading(date.today()); ex = _any_after(nxt)
    if ex is None: raise RuntimeError("overnight call: no expiry alive tomorrow in the instrument list")
    strike = round(spot * 0.99 / 50) * 50
    L = _leg(_chain(ex), "CE", strike); px = _buy_px(L)
    if not px or px <= 0: raise RuntimeError(f"overnight call: bad price {px}")
    _open_intent(kind="overnight", rule="ON", struct="ITM1", legs=[dict(L, side=1, expiry=str(ex), px=px)], unit_pts=px, accts=_accts_for("ON"), spot=spot,
                 label=f"{ex:%d %b} {L['strike']:.0f} CE (call, ~1% in the money, held overnight)", why=f"Nifty {spot:,.1f} is above today's open {day_open:,.1f} at 15:20",
                 exit_due=str(nxt), side=1, extra=dict(exit_rule="NEXT_OPEN"))

def _open_q(exit_due, why):
    """Q: sell the monthly put ~6% below Nifty, buy the one ~9% below, hold to expiry."""
    spot = _spot()
    if not spot: raise RuntimeError("no fresh Nifty price")
    ex = date.fromisoformat(exit_due); book_t = time.time(); rows = _chain(ex)
    A, B = _leg(rows, "PE", round(spot * 0.94 / 50) * 50), _leg(rows, "PE", round(spot * 0.91 / 50) * 50)
    A["book_t"] = B["book_t"] = book_t
    if B["strike"] >= A["strike"]: raise RuntimeError("bad Q strikes")
    credit = _sell_px(A) - _buy_px(B)
    _open_intent(kind="credit", rule="Q", struct="M", legs=[dict(A, side=-1, expiry=str(ex), px=_sell_px(A)), dict(B, side=1, expiry=str(ex), px=_buy_px(B))],
                 unit_pts=-credit, accts=_accts_for("Q"), spot=spot, exit_due=exit_due, why=why, extra=dict(width=A["strike"] - B["strike"]),
                 label=f"{ex:%d %b} {A['strike']:.0f}/{B['strike']:.0f} PE credit spread (monthly, held to expiry)")

def _open_intent(kind, rule, struct, legs, unit_pts, accts, spot, label, why, exit_due=None, side=1, extra=None, strict=False, observed=None):
    if not strict:
        # Contract selection still uses the chain. Execution now checks the live
        # cache rather than always booking that earlier chain snapshot.
        quotes = [_execution_quote(leg, leg, leg["side"] > 0) for leg in legs]
        legs = [dict(leg, **quote) for leg, quote in zip(legs, quotes)]
        for leg in legs:
            leg["px"] = _buy_px(leg) if leg["side"] > 0 else _sell_px(leg)
        unit_pts = sum(leg["side"] * leg["px"] for leg in legs)
        if not math.isfinite(unit_pts) or (unit_pts >= 0 if kind == "credit" else unit_pts <= 0):
            raise RuntimeError("invalid spread value after live bid/ask pricing")
        observed = time.time()
    observed = time.time() if observed is None else observed
    if not strict:
        with LOCK:
            S["seq"] += 1
            iid = f"S{_now():%Y%m%d}-{S['seq']:03d}"
            if EXECUTION_AUDIT is not None:
                EXECUTION_AUDIT.capture(iid+"-entry", "entry", rule, legs, observed)
            for capital in HIGH_CAPITAL:
                for account in accts:
                    book = CAPITAL_BOOKS.get(f"{capital}:{account}")
                    if book is not None:
                        try:
                            book.signal(kind, rule, struct, legs, spot, label, exit_due, extra, iid, observed)
                        except Exception as exc:
                            _err(f"signal {book.account_id}", exc)
            if EXECUTION_PORTFOLIO is not None and "core" in accts:
                EXECUTION_PORTFOLIO.signal(kind, rule, struct, legs, spot, label, exit_due, extra, iid, observed)
        CAPITAL_WAKE.set()
    if not strict and "core" in accts:
        with LOCK:
            comparison = S.get("strict_comparison")
            if comparison:
                if sum(it.get("strict", False) for it in S["intents"].values()) >= STRICT_OPEN_LIMIT:
                    comparison["missed"] += 1
                    comparison["last_skip"] = "comparison position limit"
                    _save()
                else:
                    try:
                        _open_intent(kind, rule, struct, legs, unit_pts, [STRICT], spot, label, why,
                                     exit_due, side, extra, strict=True, observed=observed)
                    except Exception as error:
                        _err("strict comparison entry", error)
    lot = int(g("LOT", 65) or 65)
    with LOCK:
        if strict:
            comparison = S["strict_comparison"]
            comparison["seq"] = comparison.get("seq", 0) + 1
            iid = f"STRICT-{comparison['seq']}"
        it = dict(id=iid, kind=kind, rule=rule, struct=struct, legs=legs, unit_pts=_r(unit_pts), spot_in=_r(spot), side=side, label=label, why=why,
                  t_in=_ts(), day_in=str(date.today()), exit_due=exit_due, stop_spot=_r(spot * (1 - CFG["stop_pct"] / 100)) if kind == "swing" else None,
                  status="OPEN", pos={}, skipped={}, mark=None, strict=strict)
        if extra: it.update(extra)
        for a in accts:
            A = S["accts"][a]; eq = _equity(a); unit = unit_pts * lot
            sz = ACCT_SIZE.get("core" if strict else a)
            if kind == "credit":
                ml = (it["width"] + unit_pts) * lot                  # most a lot can lose: strike width minus the credit
                lots = min(max(int(eq // Q_PER_LOT), 1), int(A["cash"] // ml), 200); blocked = lots * ml
            elif kind == "swing":
                blk1 = unit + CFG["short_margin"]
                fr, mx = (sz["swing_frac"], sz["swing_max"]) if sz else (CFG["size_frac"], CFG["size_max_frac"])
                lots = max(int(eq * fr // unit), 1 if unit <= mx * eq else 0); lots = min(lots, int(A["cash"] // blk1), 200)
                blocked = lots * blk1
            else:
                lots = max(int(eq * sz["acd_frac"] // unit), 1 if unit <= sz["acd_max"] * eq else 0) if sz and "acd_frac" in sz else max(1, int(eq // (sz or {}).get("acd_per_lot", CFG["acd_per_lot"])))
                lots = min(lots, int(A["cash"] // unit), 200); blocked = lots * unit
            if lots < 1: it["skipped"][a] = "not enough free money"; continue
            qty = lots * lot
            orders = [("B" if l["side"] > 0 else "S", l["px"], qty) for l in legs]
            fee = _fees(orders)
            if strict:
                prices, reason = _strict_prices(legs, legs, True, qty)
                if prices is None or blocked + fee > A["cash"]:
                    it["skipped"][a] = reason or "insufficient cash including fees"
                    continue
            A["cash"] -= blocked + fee; A["fees"] += fee
            it["pos"][a] = dict(lots=lots, qty=qty, blocked=round(blocked, 2), fee_in=round(fee, 2))
        if not it["pos"]:
            if strict:
                comparison = S["strict_comparison"]
                comparison["missed"] += 1
                comparison["last_skip"] = it["skipped"].get(STRICT, "could not size entry")
                _save()
                return None
            _save()
            _event(f"{RULE_NAME.get(rule, rule)}: no account could afford {label}", "warn"); return None
        if EXECUTION_AUDIT is not None:
            if strict:
                EXECUTION_AUDIT.capture(iid+"-entry", "entry", rule, legs, observed)
            EXECUTION_AUDIT.submit(it, "entry", legs, [l["px"] for l in legs], observed)
        S["intents"][iid] = it; _save()
    _fill_log(it, "entry", legs, [l["px"] for l in legs], spot, observed)
    if strict:
        return iid
    _event(f"{'SOLD (credit)' if kind == 'credit' else 'BOUGHT'} {RULE_NAME.get(rule, rule)} - {label} at {unit_pts:.2f} pts (Nifty {spot:,.1f}) for " +
           ", ".join(f"{ANAME[a]} {p['lots']} lot" for a, p in it["pos"].items()), "trade")
    return iid

def _close_intent(iid, reason):
    with LOCK:
        it = S["intents"].get(iid)
        if not it or it["status"] not in ("OPEN", "QUEUED"): return
        it["status"] = "CLOSING"
    try:
        strict = it.get("strict", False)
        expiry = it["legs"][0].get("expiry") if strict else it["exit_due"]
        settled = bool(expiry and str(date.today()) > expiry and (strict or it["kind"] == "credit"))
        if settled:
            st = [row[4] for row in DATA["daily"] if row[0] == expiry]
            if not st:
                raise RuntimeError("expiry-day close not loaded yet")
            spot = float(st[0])
            qs = [dict(quote_source="settlement", ltp=max(spot - leg["strike"], 0) if leg["typ"] == "CE"
                       else max(leg["strike"] - spot, 0)) for leg in it["legs"]]
            exit_px = [q["ltp"] for q in qs]
            reason += " (settled at the expiry close)"
        else:
            spot = _spot() or _f((it.get("mark") or {}).get("spot")) or it["spot_in"]
            if it.get("strict"):
                qs = [_quote(leg["key"]) for leg in it["legs"]]
                exit_px, failure = _strict_prices(it["legs"], qs, False, it["pos"][STRICT]["qty"])
                if exit_px is None:
                    with LOCK:
                        if not it.get("pending_exit"):
                            S["strict_comparison"]["delayed"] += 1
                        it.update(status="OPEN", pending_exit=reason, pending_failure=failure,
                                  retry_at=time.time() + 20)
                        _save()
                    return
            else:
                qs = _live_legs(it)
                exit_px = [(_sell_px(q) if l["side"] > 0 else _buy_px(q)) for l, q in zip(it["legs"], qs)]
        observed = time.time()
        value = sum(l["side"] * p for l, p in zip(it["legs"], exit_px))          # what the position is worth per unit now
        if EXECUTION_AUDIT is not None and not settled:
            EXECUTION_AUDIT.capture(iid+"-exit", "exit", it["rule"], it["legs"], observed)
            EXECUTION_AUDIT.submit(it, "exit", qs, exit_px, observed)
        with LOCK:
            for a, p in it["pos"].items():
                A = S["accts"][a]; qty = p["qty"]
                fee = 0.0 if strict and settled else _fees([("S" if l["side"] > 0 else "B", px, qty) for l, px in zip(it["legs"], exit_px)])
                gross = (value - it["unit_pts"]) * qty
                net = gross - fee - p["fee_in"]
                A["cash"] += p["blocked"] + gross - fee; A["fees"] += fee; A["realized"] += net; A["n"] += 1
                if net > 0: A["wins"] += 1; A["gw"] += net
                else: A["gl"] += -net
                if not strict: _append(_p("swing_trades.csv"), TRADE_COLS, dict(acct=a, intent=iid, rule=it["rule"], kind=it["kind"], struct=it["struct"], label=it["label"],
                        lots=p["lots"], qty=qty, entry_time=it["t_in"], exit_time=_ts(), entry_spot=it["spot_in"], exit_spot=_r(spot), entry_pts=it["unit_pts"],
                        exit_pts=_r(value), gross=_r(gross), fees=_r(fee + p["fee_in"]), net=_r(net), reason=reason, blocked=_r(p["blocked"]),
                        days_held=(date.today() - date.fromisoformat(it["day_in"])).days, notes=it.get("why", "")[:160]))
            it.update(status="CLOSED", t_out=_ts(), exit_value=_r(value), spot_out=_r(spot), reason=reason, exit_px=[_r(x) for x in exit_px])
            if not it.get("strict"): S["closed"] = (S.get("closed") or [])[-300:] + [dict((k, it[k]) for k in ("id", "kind", "rule", "struct", "label", "t_in", "t_out", "unit_pts", "exit_value", "spot_in", "spot_out", "reason"))]
            del S["intents"][iid]; _save()
        _fill_log(it, "exit", qs, exit_px, spot, observed)
        if it.get("strict"):
            return
        _event(f"{'CLOSED' if it['kind'] == 'credit' else 'SOLD'} {RULE_NAME.get(it['rule'], it['rule'])} - {it['label']}: {it['unit_pts']:.2f} -> {value:.2f} pts ({reason})", "trade")
    except Exception as e:
        with LOCK:
            if iid in S["intents"]:
                it.update(status="OPEN", retry_at=time.time() + 20)
                if it.get("strict"):
                    if not it.get("pending_exit"):
                        S["strict_comparison"]["delayed"] += 1
                    it["pending_exit"] = reason
                    _save()
        _err(f"close {iid}", e)


# ----------------------------------------------------------------------------- A/C/D intraday
def _atr5(bars, k):
    n = (k // 5) * 5
    if n < 10: return None
    hh = [max(b[1] for b in bars[i:i + 5]) for i in range(0, n, 5)][-6:]
    ll = [min(b[2] for b in bars[i:i + 5]) for i in range(0, n, 5)][-6:]
    return sum(h - l for h, l in zip(hh, ll)) / len(hh)

def _acd_day_setup():
    """Facts A/C/D need that are known before the open: previous close, NR7 yesterday, opening-range history.
    Built from 1-minute data like the research (prev close = 15:29 close, ranges = 1-minute high/low); daily candles are the fallback."""
    today = str(date.today()); prev = str(_prev_trading(date.today()))
    d1 = [(d, v) for d, v in sorted(S["d1m"].items()) if d < today]
    if d1 and d1[-1][0] >= prev and len(d1) >= 7:          # >= : a special session (e.g. a Sunday budget day) counts as the previous day
        prev_close = d1[-1][1][3]; rng = [v[1] - v[2] for _, v in d1[-7:]]; src = "1-minute data"
    else:
        rows = DATA["daily"]
        if not rows or rows[-1][0] < prev: return None
        prev_close = rows[-1][4]; rng = [r[2] - r[3] for r in rows[-7:]]; src = "daily candles (1-minute history missing)"
    r30 = [v[0] for _, v in d1 if v[0] is not None][-20:]
    return dict(day=today, prev_close=prev_close, prev_nr7=bool(rng[-1] <= min(rng) + 1e-9), r30_hist=r30, c_checked=[], fired=None, src=src,
                status="waiting for 09:15", A=None, C=None, D=None, done=False, ac_pending=False, fired_ac=None)

def _acd_step(nw):
    """Run once a second in market hours: find the first A/C/D signal of the day, enter, and manage the exit."""
    A = S.get("acd")
    if not A or A.get("day") != str(date.today()):
        if not DATA["daily"]: return
        A = _acd_day_setup(); S["acd"] = A
        if A is None: return
    bars = _today_bars()
    if not bars: A["status"] = "no 1-minute bars yet"; return
    kd = len(bars) - 1                                # last completed bar
    o0 = bars[0][0]; gap = (o0 / A["prev_close"] - 1) * 100; A["gap"] = round(gap, 2); A["open"] = o0
    one = CFG["acd_one_per_day"]
    if (A["fired"] is None and not A["done"]) if one else True:
        cands = []
        if kd >= 29 and A["A"] is None:
            mv = (bars[29][3] / o0 - 1) * 100; s = 1 if mv > 0.3 else -1 if mv < -0.3 else 0
            A["A"] = dict(move=round(mv, 2), side=s if s and s == (1 if gap > 0 else -1 if gap < 0 else 0) else 0)
            if A["A"]["side"]: cands.append(("A", 29, A["A"]["side"]))
        if A["prev_nr7"] and kd >= 19:
            hi, lo = max(b[1] for b in bars[:15]), min(b[2] for b in bars[:15])
            for k in range(19, kd + 1, 5):
                if k in A["c_checked"]: continue
                A["c_checked"].append(k); s = 1 if bars[k][3] > hi else -1 if bars[k][3] < lo else 0
                if s and A["C"] is None: A["C"] = dict(k=k, side=s, hi=hi, lo=lo); cands.append(("C", k, s))
        if kd >= 44 and A["D"] is None:
            h30, l30 = max(b[1] for b in bars[:30]), min(b[2] for b in bars[:30]); r30 = (h30 - l30) / o0
            hist = A["r30_hist"]; avg = sum(hist) / len(hist) if hist else None
            ok = len(hist) >= 10 and r30 >= 1.5 * avg
            tp = sum((b[1] + b[2] + b[3]) / 3 for b in bars[:45]) / 45
            A["D"] = dict(r30=round(r30 * 100, 3), avg=round(avg * 100, 3) if avg else None, side=(-1 if bars[44][3] > tp else 1) if ok else 0)
            if A["D"]["side"]: cands.append(("D", 44, A["D"]["side"]))
        if cands:
            for name, k, s in (sorted(cands, key=lambda c: (c[1], "ACD".index(c[0])))[:1] if one else sorted(cands, key=lambda c: (c[1], "ACD".index(c[0])))):
                start = datetime.combine(date.today(), datetime.min.time()).replace(tzinfo=IST) + timedelta(minutes=9 * 60 + 15 + k + 1)
                late = (nw - start).total_seconds()
                if A["fired"] is None: A["fired"] = dict(rule=name, k=k, side=s, at=f"{start:%H:%M}")
                A.setdefault("fired_all", []).append(dict(rule=name, k=k, side=s, at=f"{start:%H:%M}"))
                if one and name == "D": A["ac_pending"] = True          # the A+C-only accounts skip D and can still take a later C breakout
                if late > CFG["acd_late_s"]:
                    A["status"] = f"{name} fired at {start:%H:%M} but the app saw it {late:.0f}s late: skipped"
                    if one: A["done"] = True
                else:
                    atr = _atr5(bars, k + 1)
                    _queue(("acd_open", dict(rule=name, k=k, side=s, atr=atr)))
                    A["status"] = f"{RULE_NAME[name]} fired - {'buying a call' if s > 0 else 'buying a put'}"
        elif kd >= 60 and A["fired"] is None and not (A["prev_nr7"] and A["C"] is None and kd < 370):
            A["status"] = "no A/C/D signal today"
        elif A["fired"] is None: A["status"] = "watching"
    _ac_only_step(A, bars, kd, nw)

def _ac_only_step(A, bars, kd, nw):
    """After D took the day: keep watching for C for the accounts that trade A and C but not D (same C rule as above)."""
    if not A.get("ac_pending") or A.get("fired_ac") is not None or A["C"] is not None or not A["prev_nr7"] or kd < 19: return
    hi, lo = max(b[1] for b in bars[:15]), min(b[2] for b in bars[:15])
    for k in range(19, kd + 1, 5):
        if k in A["c_checked"]: continue
        A["c_checked"].append(k); s = 1 if bars[k][3] > hi else -1 if bars[k][3] < lo else 0
        if not s: continue
        A["C"] = dict(k=k, side=s, hi=hi, lo=lo)
        start = datetime.combine(date.today(), datetime.min.time()).replace(tzinfo=IST) + timedelta(minutes=9 * 60 + 15 + k + 1)
        late = (nw - start).total_seconds(); A["fired_ac"] = dict(rule="C", k=k, side=s, at=f"{start:%H:%M}")
        if late > CFG["acd_late_s"]: A["ac_pending"] = False
        else: _queue(("acd_open", dict(rule="C", k=k, side=s, atr=_atr5(bars, k + 1), ac_only=True)))
        break

def _acd_open(rule, k, side, atr, ac_only=False):
    spot = _spot()
    if not spot: raise RuntimeError("no fresh Nifty price")
    ex = _any_after(date.today())
    if ex is None: raise RuntimeError("no expiry")
    atm = round(spot / 50) * 50; typ = "CE" if side > 0 else "PE"
    strike = atm - CFG["acd_itm"] if side > 0 else atm + CFG["acd_itm"]
    L = _leg(_chain(ex), typ, strike); px = _buy_px(L)
    a = atr if atr else spot * 0.0011
    extra = dict(exit_rule="HOLD60" if rule == "D" else "EOD_TRAIL", e_spot=spot, trail=2 * a, stop_lvl=-2 * a, best=0.0,
                 hold_until=(_now() + timedelta(minutes=60)).strftime("%H:%M:%S"))
    accts = _accts_for("AC") if ac_only else list(dict.fromkeys(_accts_for("ACD") + (_accts_for("AC") if rule in ("A", "C") else [])))
    _open_intent(kind="acd", rule=rule, struct="ITM", legs=[dict(L, side=1, expiry=str(ex), px=px)], unit_pts=px, accts=accts, spot=spot,
                 label=f"{ex:%d %b} {L['strike']:.0f} {typ} ({'call' if side > 0 else 'put'}, ~{CFG['acd_itm']} in the money)", why=RULE_NAME[rule], side=side, extra=extra)
    with LOCK:
        if S.get("acd"):
            if ac_only: S["acd"]["ac_pending"] = False
            elif CFG["acd_one_per_day"]: S["acd"]["done"] = True


# ----------------------------------------------------------------------------- the loops
def _worker():
    while True:
        job, arg, FILL_JOB.queued = JOBS.get()
        FILL_JOB.started = time.time()
        try:
            if job == "open_swing": _open_swing(**arg)
            elif job == "close": _close_intent(**arg)
            elif job == "acd_open": _acd_open(**arg)
            elif job == "on_open": _on_open()
            elif job == "data": _ensure_data()
        except Exception as e: _err(job, e)

def _mark(nw):
    """Update live marks of open positions from the feed (cheap, no API calls)."""
    spot = _spot()
    for it in list(S["intents"].values()):
        qs = [_quote(l["key"]) for l in it["legs"]]
        if it.get("strict"):
            prices, _ = _strict_prices(it["legs"], qs, False, 0)
            if prices is not None:
                val = sum(leg["side"] * price for leg, price in zip(it["legs"], prices))
                it["mark"] = dict(value=_r(val), t=_ts(nw), spot=_r(spot))
        elif all(_fresh(q) for q in qs):
            val = sum(l["side"] * (_sell_px(q) if l["side"] > 0 else _buy_px(q)) for l, q in zip(it["legs"], qs))
            it["mark"] = dict(value=_r(val), t=_ts(nw), spot=_r(spot))
        elif spot: it.setdefault("mark", {}); it["mark"] = dict(it["mark"] or {}, spot=_r(spot))

def _exit_checks(nw):
    spot = _spot(); hmv = nw.strftime("%H:%M")
    for it in list(S["intents"].values()):
        if it["status"] != "OPEN" or time.time() < it.get("retry_at", 0): continue
        if it.get("pending_exit") or (it.get("strict") and str(date.today()) > it["legs"][0]["expiry"]):
            _queue(("close", dict(iid=it["id"], reason=it.get("pending_exit") or "expiry settlement")))
            it["status"] = "QUEUED"
            continue
        if it["kind"] == "swing":
            if it.get("exit_due_hit") == str(date.today()):
                _queue(("close", dict(iid=it["id"], reason="planned exit (retry)"))); it["status"] = "QUEUED"; continue
            if spot and it.get("stop_spot") and spot <= it["stop_spot"]:
                _queue(("close", dict(iid=it["id"], reason=f"2% stop (Nifty {spot:,.1f})"))); it["status"] = "QUEUED"
        elif it["kind"] == "credit":
            ts_ = str(date.today())
            if ts_ > it["exit_due"] or (ts_ == it["exit_due"] and hmv >= "15:15"):
                _queue(("close", dict(iid=it["id"], reason="expiry"))); it["status"] = "QUEUED"
        elif it["kind"] == "overnight":
            if str(date.today()) > it["day_in"] and hmv >= "09:16":
                _queue(("close", dict(iid=it["id"], reason="next-day open (09:16)"))); it["status"] = "QUEUED"
        else:
            if it["day_in"] != str(date.today()) or hmv >= "15:20":
                _queue(("close", dict(iid=it["id"], reason="15:20 close"))); it["status"] = "QUEUED"; continue
            if it.get("exit_rule") == "HOLD60":
                if nw.strftime("%H:%M:%S") >= it["hold_until"]: _queue(("close", dict(iid=it["id"], reason="60 minutes"))); it["status"] = "QUEUED"
            elif spot:
                adv = (spot - it["e_spot"]) * it["side"]
                if adv <= it["stop_lvl"]:
                    _queue(("close", dict(iid=it["id"], reason=("trailing stop" if it["stop_lvl"] > -it["trail"] else "stop") + f" ({adv:+.1f} pts)"))); it["status"] = "QUEUED"
                else:
                    it["best"] = max(it["best"], adv); it["stop_lvl"] = max(it["stop_lvl"], it["best"] - it["trail"])

def _eod(nw):
    today = str(date.today())
    for a, A in S["accts"].items():
        book = _equity(a); mtm = book + _unreal(a)
        A["eq_hist"] = [x for x in A["eq_hist"] if x[0] != today] + [[today, round(book), round(mtm)]]
        if a == STRICT:
            A["peak"] = max(A.get("peak", A["start"]), mtm)
            A["maxdd"] = min(A.get("maxdd", 0.0), (mtm / A["peak"] - 1) * 100)
            A["eq_hist"] = A["eq_hist"][-STRICT_HISTORY:]
            continue
        _append(_p("swing_equity.csv"), EQ_COLS, dict(day=today, acct=a, book=round(book), mtm=round(mtm), cash=round(A["cash"]), interest=round(A["interest"]),
                                                     open_positions=sum(1 for it in S["intents"].values() if a in it["pos"])))
    bars = _today_bars()
    if len(bars) >= 300:
        S["d1m"][today] = _day_facts(bars); S["d1m"] = dict(sorted(S["d1m"].items())[-45:])

def _unreal(a):
    tot = 0.0
    for it in S["intents"].values():
        p = it["pos"].get(a); m = it.get("mark") or {}
        if p and m.get("value") is not None: tot += (m["value"] - it["unit_pts"]) * p["qty"]
    return tot

def _loop():
    time.sleep(20); last_data = last_warm = 0.0
    while True:
        try:
            nw = _now(); today = date.today(); ts = str(today); mn = _mins(nw)
            if S["enabled"] and time.time() - last_data > 300 and (DATA["daily_day"] != ts or DATA["hol_day"] != ts) and mn >= _hm("08:35"):
                last_data = time.time(); _queue(("data", {}))
            with LOCK:
                _interest()
                if DATA["daily_day"] == ts:
                    me = _monthly_after(today)
                    if me and str(me) not in S["mexp_seen"]: S["mexp_seen"] = sorted(S["mexp_seen"] + [str(me)])[-24:]; _save()
                if S["enabled"] and DATA["daily_day"] == ts and (not S.get("plan") or S["plan"].get("day") != ts or S["plan"].get("source") != "official"):
                    S["plan"] = _plan_for(today, DATA["daily"], "official"); _save(); _signal_log(S["plan"])
                    if S["plan"]["entries"]: _event("today's swing plan: " + ", ".join(e["rule"] + (" (skip: " + e["skip"] + ")" if e.get("skip") else "") for e in S["plan"]["entries"]))
                if time.time()-last_warm >= 4:
                    last_warm = time.time()
                    _warm_entry_keys(nw)
                trading = _is_trading(today)
                if trading and _hm("09:15") <= mn < _hm("15:30"):
                    _mark(nw)
                    if S["enabled"]:
                        _exit_checks(nw)
                        if _hm(CFG["swing_from"]) <= mn < _hm(CFG["swing_until"]) and S["done"].get("swing") != ts and _spot():
                            S["done"]["swing"] = ts
                            for it in list(S["intents"].values()):
                                if it["kind"] == "swing" and it["status"] == "OPEN" and it.get("exit_due", "9") <= ts:
                                    _queue(("close", dict(iid=it["id"], reason="planned exit at the open"))); it["status"] = "QUEUED"
                                    it["exit_due_hit"] = ts
                            pl = S.get("plan")
                            if pl and pl.get("day") == ts:
                                for e in pl["entries"]:
                                    if not e.get("skip"): _queue(("open_swing", dict(rule=e["rule"], exit_due=e["exit_due"], why=e["why"])))
                            elif pl is None or pl.get("day") != ts: _event("no swing plan for today (daily data missing) - swing entries skipped", "warn")
                        if mn >= _hm(CFG["swing_until"]) and S["done"].get("swing") != ts:
                            S["done"]["swing"] = ts; _event("the app was not running at the open: today's swing entries were skipped", "warn")
                            for it in list(S["intents"].values()):
                                if it["kind"] == "swing" and it["status"] == "OPEN" and it.get("exit_due", "9") <= ts:
                                    _queue(("close", dict(iid=it["id"], reason="planned exit (late)"))); it["status"] = "QUEUED"
                        if mn < _hm("15:20"): _acd_step(nw)
                        if _hm("15:20") <= mn < _hm("15:27") and S["done"].get("on") != ts and _spot():
                            S["done"]["on"] = ts; _queue(("on_open", {}))
                if trading and mn >= _hm(CFG["eod_at"]) and S["done"].get("eod") != ts:
                    S["done"]["eod"] = ts; _eod(nw); _save()
                if trading and mn >= _hm(CFG["eod_at"]) and S["done"].get("capital_eod") != ts:
                    for book in CAPITAL_BOOKS.values():
                        book.log_equity(ts)
                    S["done"]["capital_eod"] = ts
                    _save()
                if trading and mn >= _hm(CFG["preview_at"]) and DATA["daily"] and (not S.get("preview") or S["preview"].get("made", "")[:10] != ts):
                    bars = _today_bars()
                    if len(bars) > 300:
                        rows = DATA["daily"] + [(ts, bars[0][0], max(b[1] for b in bars), min(b[2] for b in bars), bars[-1][3])]
                        S["preview"] = _plan_for(_next_trading(today), rows, "preview from today's live candle"); _save()
                        if S["preview"]["entries"]: _event("tomorrow's swing preview: " + ", ".join(e["rule"] for e in S["preview"]["entries"]))
        except Exception as e: _err("loop", e)
        time.sleep(1.0)


# ----------------------------------------------------------------------------- page data and commands
def _acct_view(a, all_trades):
    A = S["accts"][a]; book = _equity(a); un = _unreal(a); mtm = book + un
    hist = A["eq_hist"] + [[str(date.today()), round(book), round(mtm)]]
    peak, dd = A["start"], 0.0
    for _, _, v in hist: peak = max(peak, v); dd = min(dd, (v / peak - 1) * 100)
    months = {}
    prev = A["start"]
    for d, b, m in hist:
        months.setdefault(d[:7], dict(month=d[:7], start=prev, end=m)); months[d[:7]]["end"] = m
    ms = sorted(months.values(), key=lambda x: x["month"])
    for i, x in enumerate(ms):
        x["start"] = ms[i - 1]["end"] if i else A["start"]; x["ret"] = round((x["end"] / x["start"] - 1) * 100, 2) if x["start"] else None
    trades = [r for r in all_trades if r.get("acct") == a]
    for x in ms:
        tt = [t for t in trades if t["exit_time"][:7] == x["month"]]; x["trades"] = len(tt); x["wins"] = sum(1 for t in tt if float(t["net"] or 0) > 0)
        x["pnl"] = round(sum(float(t["net"] or 0) for t in tt))
    td = [t for t in trades if t["exit_time"][:10] == str(date.today())]
    opens = []
    for it in S["intents"].values():
        p = it["pos"].get(a)
        if not p: continue
        m = it.get("mark") or {}
        opens.append(dict(id=it["id"], rule=it["rule"], rule_name=RULE_NAME.get(it["rule"]), kind=it["kind"], label=it["label"], lots=p["lots"], qty=p["qty"],
                          blocked=p["blocked"], entry=it["unit_pts"], now=m.get("value"), unreal=round((m["value"] - it["unit_pts"]) * p["qty"]) if m.get("value") is not None else None,
                          spot_in=it["spot_in"], spot=m.get("spot"), stop=it.get("stop_spot"), exit_due=it.get("exit_due"), t_in=it["t_in"], status=it["status"],
                          exit_rule=it.get("exit_rule"), stop_lvl=_r(it.get("stop_lvl"), 1), best=_r(it.get("best"), 1), hold_until=it.get("hold_until"), why=it.get("why")))
    n = A["n"]
    return dict(id=a, name=ANAME[a], start=A["start"], book=round(book), mtm=round(mtm), unreal=round(un), cash=round(A["cash"]), interest=round(A["interest"]),
                realized=round(A["realized"]), fees=round(A["fees"]), n=n, wins=A["wins"], win_rate=round(A["wins"] / n * 100) if n else None,
                pf=round(A["gw"] / A["gl"], 2) if A["gl"] > 0 else None, ret=round((mtm / A["start"] - 1) * 100, 2), maxdd=round(dd, 1),
                month_ret=ms[-1]["ret"] if ms else None, today=round(sum(float(t["net"] or 0) for t in td)), today_n=len(td),
                hist=hist[-800:], months=ms[-36:], trades=list(reversed(trades[-150:])), open=opens, backtest=BACKTEST[a])

ASSUMED = {"swing": 1.5, "credit": 1.5, "acd": 0.5, "overnight": 1.5}      # slippage per leg per side the research assumed (points)
REAL_COLS = ["t", "intent", "stage", "leg", "real_px", "paper_px", "note"]

def _fill_quality():
    """How the paper fills compare with what the research assumed, and with your own real fills when you log them."""
    rows = _read(_p("swing_fills.csv")); out = {}
    sources = dict(live=0, fallback=0, settlement=0, unknown=0)
    for r in rows:
        try: legs = json.loads(r["legs"])
        except Exception: continue
        if legs and legs[0].get("model") == "strict": continue
        k = r["kind"]; d = out.setdefault(k, dict(kind=k, fills=0, legs=0, half_spread=0.0, paid_vs_mid=0.0, too_big=0, sized=0))
        d["fills"] += 1
        for l in legs:
            if l.get("source") == "settlement": sources["settlement"] += 1
            elif l.get("fallback_used") is True: sources["fallback"] += 1
            elif l.get("fallback_used") is False: sources["live"] += 1
            else: sources["unknown"] += 1  # Historical records were not classified.
            b, a, px = _f(l.get("bid")), _f(l.get("ask")), _f(l.get("px"))
            if not (b and a and px) or a < b: continue
            mid = (a + b) / 2; buying = (l.get("side", 1) > 0) == (r["stage"] == "entry")
            d["legs"] += 1; d["half_spread"] += (a - b) / 2; d["paid_vs_mid"] += (px - mid) if buying else (mid - px)
            shown = _f(l.get("askq") if buying else l.get("bidq")); q = _f(l.get("qty"))
            if shown and q: d["sized"] += 1; d["too_big"] += q > shown
    res = []
    for k, d in out.items():
        n = d["legs"] or 1
        res.append(dict(kind=k, fills=d["fills"], legs=d["legs"], half_spread=_r(d["half_spread"] / n), paid_vs_mid=_r(d["paid_vs_mid"] / n),
                        assumed=ASSUMED.get(k), too_big_pct=round(d["too_big"] / d["sized"] * 100) if d["sized"] else None))
    real = _read(_p("swing_realfills.csv")); diffs = [(_f(x["real_px"]) or 0) - (_f(x["paper_px"]) or 0) for x in real if _f(x.get("paper_px"))]
    sgn = [(1 if x["note"] == "buy" else -1) for x in real if _f(x.get("paper_px"))]
    worse = [dd * s_ for dd, s_ in zip(diffs, sgn)]
    return dict(by_kind=sorted(res, key=lambda x: x["kind"]), sources=sources,
                real=dict(n=len(worse), avg_worse=_r(sum(worse) / len(worse)) if worse else None), real_rows=real[-30:])

def _mix_view(V):
    """X% Core + (100-X)% 8% target, both scaled from the day Core started (never rebalanced). Changing X redraws the whole history with the new split."""
    c, t = V["core"], V["target8"]; ref = (S.get("mix_ref") or {}).get("t8") or CFG["start_cash"]; start = CFG["start_cash"]
    wc = int(S.get("mix_core", MIX_DEFAULT)); kc, kt = wc / 100, (100 - wc) / 100 * start / ref; f = lambda x, y: round(kc * (x or 0) + kt * (y or 0))
    th = {d: (b, m) for d, b, m in t["hist"]}; lastt = (ref, ref); hist = []
    for d, b, m in c["hist"]:
        lastt = th.get(d, lastt); hist.append([d, f(b, lastt[0]), f(m, lastt[1])])
    peak, dd = start, 0.0
    for _, _, v in hist: peak = max(peak, v); dd = min(dd, (v / peak - 1) * 100)
    months = {}
    for d, b, m in hist: months.setdefault(d[:7], dict(month=d[:7], end=m)); months[d[:7]]["end"] = m
    ms = sorted(months.values(), key=lambda x: x["month"]); cm = {x["month"]: x for x in c["months"]}; tm = {x["month"]: x for x in t["months"]}
    for i, x in enumerate(ms):
        x["start"] = ms[i - 1]["end"] if i else start; x["ret"] = round((x["end"] / x["start"] - 1) * 100, 2)
        a_, b_ = cm.get(x["month"], {}), tm.get(x["month"], {})
        x["trades"] = a_.get("trades", 0) + b_.get("trades", 0); x["wins"] = a_.get("wins", 0) + b_.get("wins", 0); x["pnl"] = f(a_.get("pnl"), b_.get("pnl"))
    mtm = f(c["mtm"], t["mtm"]); n = c["n"] + t["n"]; w = c["wins"] + t["wins"]
    tr = sorted([dict(x, label="[Core] " + x["label"]) for x in c["trades"]] + [dict(x, label="[8% target] " + x["label"]) for x in t["trades"]], key=lambda x: x["exit_time"], reverse=True)
    b = MIX_BT[min(MIX_BT, key=lambda k: abs(k - wc))]
    bt = dict(month=b[1], period=f"Oct 2024 - Oct 2026, {min(MIX_BT, key=lambda k: abs(k - wc))}% Core (month-end values)", dd=b[4],
              note=f"Not a separate account: {wc}% of the money follows Core and {100 - wc}% follows the 8% target account, never rebalanced. Backtest at this split: Rs 1L became Rs {b[0]/1e5:.2f}L in 25 months, median month {b[2]:+.1f}%, worst month {b[3]}%, {b[5]} of 25 months up.")
    return dict(id="mix", name=f"{wc}% Core + {100 - wc}% 8% target", mix_core=wc, mix_bt={k: list(v) for k, v in MIX_BT.items()}, start=start, book=f(c["book"], t["book"]), mtm=mtm, unreal=f(c["unreal"], t["unreal"]), cash=f(c["cash"], t["cash"]),
                interest=f(c["interest"], t["interest"]), realized=f(c["realized"], t["realized"]), fees=f(c["fees"], t["fees"]), n=n, wins=w,
                win_rate=round(w / n * 100) if n else None, pf=None, ret=round((mtm / start - 1) * 100, 2), maxdd=round(dd, 1), month_ret=ms[-1]["ret"] if ms else None,
                today=f(c["today"], t["today"]), today_n=c["today_n"] + t["today_n"], hist=hist, months=ms[-36:], trades=tr[:150],
                open=c["open"] + t["open"], backtest=bt, virtual=True, since=(S.get("mix_ref") or {}).get("day"))

def _strict_view(core):
    comparison = S.get("strict_comparison")
    if not comparison:
        return None
    a = S["accts"][STRICT]
    value = round(_equity(STRICT) + _unreal(STRICT))
    today = str(date.today())
    points = {d: mtm for d, _, mtm in a["eq_hist"]}
    points[today] = value
    if len(a["eq_hist"]) < STRICT_HISTORY:
        points.setdefault(comparison["since"], round(a["start"]))
    matching = {d: mtm for d, _, mtm in core["hist"] if d in points}
    if comparison["since"] in points:
        matching.setdefault(comparison["since"], round(a["start"]))
    def drawdown(series, peak, worst=0.0):
        for _, equity in series:
            peak = max(peak, equity)
            worst = min(worst, (equity / peak - 1) * 100)
        return round(worst, 2)
    original = sorted(matching.items())
    strict = sorted(points.items())
    elapsed = (date.today() - date.fromisoformat(comparison["since"])).days
    pending = sum(bool(it.get("pending_exit")) for it in S["intents"].values() if it.get("strict"))
    return dict(**comparison, start=a["start"], original=original, strict=strict, pending=pending,
                baseline_fees=round(core["fees"] - comparison["fees_at_start"], 2),
                baseline_trades=core["n"] - comparison["trades_at_start"], fees=round(a["fees"], 2),
                trades=a["n"],
                original_dd=drawdown([(d, mtm) for d, _, mtm in S["accts"]["core"]["eq_hist"]
                                      if d >= comparison["since"]] + [(today, core["mtm"])], a["start"]),
                strict_dd=drawdown([(today, value)], a.get("peak", a["start"]), a.get("maxdd", 0.0)),
                days=elapsed)


PDF_LAB = None

def snapshot(include_comparison=False, include_execution=False):
    if not READY: return dict(ready=False)
    with LOCK:
        acd = S.get("acd") or {}; tr = _read(_p("swing_trades.csv"))
        views = [_acct_view(a, tr) for a, _, _ in ACCTS]
        try: views.append(_mix_view({v["id"]: v for v in views}))
        except Exception as e: _err("split view", e)
        if PDF_LAB is not None: views.extend(PDF_LAB.accounts)
        try: fq = _fill_quality()
        except Exception as e: fq = None; _err("fill quality", e)
        extra = {"strict_comparison": _strict_view(next(v for v in views if v["id"] == "core"))} if include_comparison else {}
        if include_execution:
            extra["execution_account"] = EXECUTION_PORTFOLIO.view() if EXECUTION_PORTFOLIO is not None else None
        return dict(**extra, ready=True, enabled=S["enabled"], created=S["created"], cfg=CFG, accts=views, q_per_lot=Q_PER_LOT, fillq=fq,
                    plan=S.get("plan"), preview=S.get("preview"), acd=dict((k, acd.get(k)) for k in ("day", "status", "gap", "prev_nr7", "A", "C", "D", "fired", "done", "prev_close", "src", "fired_ac", "fired_all")) if acd else None,
                    d1m_days=len(S["d1m"]), data=dict(daily_day=DATA["daily_day"], daily_last=DATA["daily"][-1][0] if DATA["daily"] else None, holidays_ok=DATA["hol_ok"]),
                    events=list(reversed(EVENTS[-60:])), err=S.get("last_err"), now=_ts(), lot=g("LOT"))

def _command(j):
    cmd = j.get("cmd")
    with LOCK:
        if cmd == "close" and PDF_LAB is not None and str(j.get("id")).startswith(("N5-", "N5B-")):
            return PDF_LAB.request_close(j["id"])
        if cmd == "start_execution_account":
            if EXECUTION_PORTFOLIO is None: return False, "Execution simulator is starting"
            try: delay = int(j.get("delay_ms", 250))
            except (TypeError, ValueError): return False, "Invalid delay"
            return EXECUTION_PORTFOLIO.start_account(delay)
        if cmd == "execution_close":
            a = S.get("execution_account") or {}
            p = a.get("positions", {}).get(j.get("id"))
            if not p: return False, "No such simulated position"
            p["exit_reason"] = "closed by hand"
            _save(); EXECUTION_PORTFOLIO.wake.set(); return True, ""
        if cmd == "start_strict_comparison":
            if S.get("strict_comparison"):
                return True, ""
            if any("core" in it["pos"] for it in S["intents"].values()):
                return False, "Start the comparison when Core has no open positions"
            core = S["accts"]["core"]
            if core["cash"] <= 0:
                return False, "Core needs a positive starting balance"
            a = _new_acct()
            a.update(start=core["cash"], cash=core["cash"])
            S["accts"][STRICT] = a
            S["strict_comparison"] = dict(since=str(date.today()), missed=0, delayed=0, last_skip="",
                                          fees_at_start=round(core["fees"]), trades_at_start=core["n"])
            _save()
            return True, ""
        if cmd == "enable": S["enabled"] = bool(j.get("on")); _save(); _event("auto-trading " + ("ON" if S["enabled"] else "PAUSED")); return True, ""
        if cmd == "realfill":                # you traded this for real: log your actual price next to the paper one
            fl = [r for r in _read(_p("swing_fills.csv")) if r["intent"] == j.get("intent") and r["stage"] == j.get("stage")]
            if not fl: return False, "no paper fill for that trade and stage"
            try: legs = json.loads(fl[-1]["legs"]); i = int(j.get("leg", 0)); px = float(j.get("price"))
            except Exception: return False, "need intent, stage (entry/exit), leg number and price"
            if not 0 <= i < len(legs): return False, "no such leg"
            buying = (legs[i].get("side", 1) > 0) == (j.get("stage") == "entry")
            _append(_p("swing_realfills.csv"), REAL_COLS, dict(t=_ts(), intent=j["intent"], stage=j["stage"], leg=i, real_px=px, paper_px=legs[i].get("px"), note="buy" if buying else "sell"))
            return True, ""
        if cmd == "mix":
            try: w = int(j.get("core"))
            except Exception: return False, "split must be a number"
            if not 0 <= w <= 100: return False, "split must be 0-100"
            S["mix_core"] = w; _save(); _event(f"split view changed to {w}% Core + {100 - w}% 8% target"); return True, ""
        if cmd == "close":
            it = S["intents"].get(j.get("id"))
            if not it or it["status"] != "OPEN": return False, "no such open trade"
            it["status"] = "QUEUED"; _queue(("close", dict(iid=it["id"], reason="closed by hand"))); return True, ""
        if cmd == "reset":
            if S["intents"]: return False, "close the open trades first"
            if (S.get("execution_account") or {}).get("positions"):
                return False, "Close the Execution account positions before resetting"
            if EXECUTION_AUDIT is not None and EXECUTION_AUDIT.summary()["pending"]:
                return False, "Wait two seconds for the pending fill audit before resetting"
            if EXECUTION_AUDIT is not None:
                EXECUTION_AUDIT.track([])
            stamp = _now().strftime("%Y%m%d_%H%M%S"); arch = _p(f"archive_{stamp}"); os.makedirs(arch, exist_ok=True)
            for f in ("swing_state.json", "swing_trades.csv", "swing_equity.csv", "swing_events.log", "swing_fills.csv", "swing_signals.csv", "swing_realfills.csv", "swing_fill_quotes.csv", "swing_execution_replay.csv", "swing_execution_account.csv"):
                if os.path.exists(_p(f)): shutil.move(_p(f), os.path.join(arch, f))
            d1m, me_, high = S["d1m"], S.get("mexp_seen", []), S.get("high_capital", {})
            capital_eod = S["done"].get("capital_eod")
            S.clear(); S.update(_new_state()); S["d1m"] = d1m; S["mexp_seen"] = me_
            S["high_capital"] = high
            if capital_eod: S["done"]["capital_eod"] = capital_eod
            _save(); _event("fresh original accounts started (old data archived)"); return True, ""
    return False, "unknown command"

def register_routes(app):
    from flask import jsonify, request, Response
    @app.route("/api/swing/state", endpoint="swing_state")
    def _state():
        try: return jsonify(snapshot(request.args.get("compare") == "1", request.args.get("execution") == "1"))
        except Exception as e: return jsonify(ready=False, error=str(e)), 500
    @app.route("/api/swing/cmd", methods=["POST"], endpoint="swing_cmd")
    def _cmd():
        ok, msg = _command(request.json or {})
        return jsonify(ok=True) if ok else (jsonify(ok=False, error=msg), 400)
    @app.route("/api/swing/execution-audit", endpoint="swing_execution_audit")
    def _execution_status():
        metrics = EXECUTION_AUDIT.summary() if EXECUTION_AUDIT is not None else {}
        path = _p("swing_execution_replay.csv")
        try:
            metrics["csv_bytes"] = os.path.getsize(path)
        except OSError:
            metrics["csv_bytes"] = 0
        metrics["available"] = EXECUTION_AUDIT is not None
        metrics.update(audit_version=ExecutionReplay.AUDIT_VERSION,
                       freshness_limit_ms=ExecutionReplay.MAX_AGE_NS//1_000_000,
                       fresh_quote_wait_ms=ExecutionReplay.WAIT_NS//1_000_000)
        return jsonify(metrics)
    @app.route("/api/swing/high-capital", endpoint="swing_high_capital")
    def _high_capital():
        if not READY or not CAPITAL_BOOKS:
            return jsonify(ready=False)
        capital = request.args.get("capital", default=10, type=int)
        if capital not in HIGH_CAPITAL:
            return jsonify(error="Unknown capital size"), 400
        with LOCK:
            selected = request.args.get("book", "core")
            books = [dict(portfolio.capital_view(book == selected), id=book, name=name)
                     for book, name, _ in ACCTS
                     if (portfolio := CAPITAL_BOOKS.get(f"{capital}:{book}")) is not None]
            return jsonify(ready=True, enabled=S["enabled"], capital=capital, choices=HIGH_CAPITAL,
                           books=books, quote_wait_ms=ExecutionReplay.WAIT_NS//1_000_000,
                           limit_bps=CAPITAL_LIMIT_BPS, audit=EXECUTION_AUDIT.summary())
    @app.route("/api/swing/execution-windows.jsonl", endpoint="swing_execution_windows")
    def _execution_windows():
        path = _p("swing_execution_windows.log")
        if READY and os.path.isfile(path):
            from flask import send_file
            return send_file(path, mimetype="application/x-ndjson", as_attachment=True,
                             download_name="swing_execution_windows.jsonl", conditional=True)
        return Response(b"", mimetype="application/x-ndjson",
                        headers={"Content-Disposition": "attachment; filename=swing_execution_windows.jsonl"})
    @app.route("/api/swing/<name>.csv", endpoint="swing_csv")
    def _csv(name):
        f = {"trades": "swing_trades.csv", "equity": "swing_equity.csv", "fills": "swing_fills.csv", "signals": "swing_signals.csv", "realfills": "swing_realfills.csv", "fillquotes": "swing_fill_quotes.csv", "execution": "swing_execution_replay.csv", "execution-account": "swing_execution_account.csv", "capital-orders": "swing_capital_orders.csv", "capital-equity": "swing_capital_equity.csv"}.get(name)
        if not f: return Response("not found", 404)
        if READY and os.path.exists(_p(f)):
            from flask import send_file
            return send_file(_p(f), mimetype="text/csv", as_attachment=True, download_name=f, conditional=True)
        return Response(b"", mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={f}"})


    if os.getenv("PDF_BOOKS", "").lower() in ("nifty", "all"):
        try:
            import sys, pdf_books
            pdf_books.install(app, sys.modules[__name__])
        except Exception as exc:
            print("[pdf-books] disabled:", type(exc).__name__, flush=True)

# ----------------------------------------------------------------------------- the page
from swinglab_ui import CSS as SW_CSS, PAGE as SW_PAGE, JS as SW_JS     # noqa: E402  (kept in its own file to keep this one readable)

def inject(html):
    """Add the Swing tab to the dashboard. If any anchor is missing the page is left as it was."""
    try:
        out = html
        def rep(old, new):
            nonlocal out
            if out.count(old) != 1: raise ValueError("anchor not found exactly once: " + old[:48])
            out = out.replace(old, new)
        rep("</style></head><body>", SW_CSS + "</style></head><body>")
        rep('<div class="page" id="vSettings">', SW_PAGE + '<div class="page" id="vSettings">')
        rep("['trades','", "['swing','🌊 Swing'],['trades','")
        rep("if(v==='lab')labLoad();", "if(v==='lab')labLoad();if(v==='swing')swLoad();")
        rep("['position','signals','score','lab','trades','settings'].includes(prev)", "['position','signals','score','lab','swing','trades','settings'].includes(prev)")
        rep("</script></body></html>", SW_JS + "</script></body></html>")
        return out
    except Exception as e:
        print("[swinglab] the Swing tab was NOT added:", e, flush=True)
        return html
