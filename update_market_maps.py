#!/usr/bin/env python3
"""
Market Maps — daily US-stock breadth snapshot (% of stocks above/below their
5/10/20/50-day moving averages), built from Finviz Elite screener exports.

Universe for every count below: US common stock, price > $3, volume > 100,000
shares (the same base filter is baked into every one of the 9 Finviz URLs, so
numerator and denominator are always measuring the same population).

Run this once per trading day, shortly after the close: targets 4:05pm ET,
Mon-Fri (see in_run_window() below for why the workflow fires on 2 cron lines
but this only actually runs at one real time of day). It appends one row per
trading day to docs/market_maps.json; it does NOT
touch docs/index.html or docs/movers.json, so it can run on a completely
independent schedule from update_movers.py without clobbering it.

The "date" stored for each row is always an actual NYSE trading session —
never a weekend or holiday. If this runs on a non-trading day (a manual
test run on a Sunday, or the scheduled run happening to land on a market
holiday since GitHub cron doesn't know the NYSE calendar), it looks up the
most recent real trading day and files the data under that date instead.
Half (early-close) trading days are flagged with is_half_day=True so the
page can mark them with a "*". The NYSE calendar comes from the
pandas_market_calendars package (exchange 'NYSE'), which encodes the
exchange's official holiday/half-day schedule rather than anything
hardcoded or scraped here.
"""

import csv
import io
import json
import os
import sys
from datetime import datetime, timedelta, time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas_market_calendars as mcal
import requests

# ---- CONFIG -------------------------------------------------------------
SCRIPT_DIR = Path(__file__).resolve().parent
OUTPUT_PATH = SCRIPT_DIR / "docs" / "market_maps.json"

FINVIZ_TOKEN = os.environ.get("FINVIZ_API_TOKEN")
if not FINVIZ_TOKEN:
    print("ERROR: FINVIZ_API_TOKEN environment variable is not set.", file=sys.stderr)
    sys.exit(1)

BASE = "https://elite.finviz.com/export/screener"

# Every filter string already includes the shared base criteria:
#   sh_curvol_o100  -> current volume > 100,000
#   sh_price_o3     -> price > $3
# so each MA count and the universe count are measured over the identical
# population.
FILTERS = {
    "universe": "sh_curvol_o100,sh_price_o3",
    "above_5": "sh_curvol_o100,sh_price_o3,tad_0_sma:5:sma:d|abv:::1|close::close:d",
    "below_5": "sh_curvol_o100,sh_price_o3,tad_0_sma:5:sma:d|blw:::1|close::close:d",
    "above_10": "sh_curvol_o100,sh_price_o3,tad_0_sma:10:sma:d|abv:::1|close::close:d",
    "below_10": "sh_curvol_o100,sh_price_o3,tad_0_sma:10:sma:d|blw:::1|close::close:d",
    "above_20": "sh_curvol_o100,sh_price_o3,ta_sma20_pa",
    "below_20": "sh_curvol_o100,sh_price_o3,ta_sma20_pb",
    "above_50": "sh_curvol_o100,sh_price_o3,ta_sma50_pa",
    "below_50": "sh_curvol_o100,sh_price_o3,ta_sma50_pb",
}


def fetch_count(filter_str: str) -> int:
    """Hit one Finviz Elite screener export and return the number of matching rows."""
    # type=stocks: Finviz split /export/screener into separate stock/ETF
    # products and is retiring the old no-type URL (which silently returned
    # stocks AND ETFs mixed together — confirmed live: the same filter
    # string returned ~4,910 rows without type= vs ~3,201 with type=stocks,
    # since ETFs were sneaking into every one of our "universe"/MA counts).
    # Explicit and required going forward for every one of our filters,
    # which are all stock-specific technicals anyway.
    url = f"{BASE}?type=stocks&v=111&f={filter_str}&ft=4&auth={FINVIZ_TOKEN}"
    r = requests.get(url, timeout=30)
    r.raise_for_status()
    text = r.text

    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows or "Ticker" not in rows[0]:
        raise RuntimeError(
            f"Unexpected response from Finviz (not a CSV export — check the auth "
            f"token / filter string). First 200 chars: {text[:200]!r}"
        )
    return len(rows) - 1  # minus header row


# Target: 4:15pm ET, Mon-Fri — 15 minutes after the 4:00pm close (moved from
# 4:05pm: that was only 5 minutes from update_movers.yml's own 4:00pm mark,
# close enough that the Cloudflare Worker's scheduler could dispatch both
# workflows on the same tick — and two workflows committing to main around
# the same moment can race, with one's push getting rejected; see
# cloudflare-worker.js's SCHEDULES comment). Still clear of Update Earnings'
# 5:45pm ET run so the two workflows' Finviz requests never land in the same
# 5-second rate-limit window (Finviz allows 10 requests/5s; this script
# alone sends 9 in one run, so any overlap with another Finviz-calling
# workflow eats into that margin).
#
# This guard is effectively dead code now — every trigger arrives as
# workflow_dispatch, which in_run_window() below always lets through
# regardless of time. Kept in sync with the Worker's SCHEDULES anyway as
# documentation / a safety net should a `schedule:` trigger ever come back.
RUN_WINDOW_ET = (16, 15)
RUN_TOLERANCE_MIN = 20


def in_run_window() -> bool:
    # Manual runs (workflow_dispatch) always proceed regardless of time of day.
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return True
    now = datetime.now(ZoneInfo("America/New_York"))
    now_minutes = now.hour * 60 + now.minute
    h, m = RUN_WINDOW_ET
    return abs(now_minutes - (h * 60 + m)) <= RUN_TOLERANCE_MIN


NYSE = mcal.get_calendar("NYSE")


def last_trading_session():
    """Return (date_str, is_half_day) for the most recent actual NYSE trading
    session as of right now — today's date if today is a normal trading day,
    otherwise the most recent prior trading day (skips weekends and NYSE
    holidays automatically)."""
    today = datetime.now(ZoneInfo("America/New_York")).date()
    sched = NYSE.schedule(start_date=today - timedelta(days=10), end_date=today)
    if sched.empty:
        raise RuntimeError(
            f"pandas_market_calendars found no NYSE trading days in the 10 days "
            f"up to {today} — that shouldn't happen, check the library/date."
        )
    print(f"DEBUG last_trading_session: today(ET)={today}, trading days in window:")
    for idx in sched.index:
        print(f"  {idx.date()}")
    last_day = sched.index[-1].date()
    close_et = sched.iloc[-1]["market_close"].tz_convert("America/New_York").time()
    is_half_day = close_et < dtime(16, 0)
    print(f"DEBUG last_trading_session: resolved date={last_day}, is_half_day={is_half_day}")
    return last_day.strftime("%Y-%m-%d"), is_half_day


def build_snapshot():
    counts = {}
    for key, filt in FILTERS.items():
        counts[key] = fetch_count(filt)
        print(f"  {key}: {counts[key]}")

    total = counts["universe"]
    if total == 0:
        raise RuntimeError("Universe count came back as 0 — aborting, something is wrong.")

    def pct(n):
        return round(100.0 * n / total, 2)

    trading_date, is_half_day = last_trading_session()

    return {
        "date": trading_date,
        "is_half_day": is_half_day,
        "universe": total,
        "pct_above_5": pct(counts["above_5"]),
        "pct_below_5": pct(counts["below_5"]),
        "pct_above_10": pct(counts["above_10"]),
        "pct_below_10": pct(counts["below_10"]),
        "pct_above_20": pct(counts["above_20"]),
        "pct_below_20": pct(counts["below_20"]),
        "pct_above_50": pct(counts["above_50"]),
        "pct_below_50": pct(counts["below_50"]),
        "counts": counts,
    }


def load_history():
    if OUTPUT_PATH.exists():
        try:
            return json.loads(OUTPUT_PATH.read_text(encoding="utf-8")).get("history", [])
        except (json.JSONDecodeError, OSError):
            return []
    return []


def is_same_as_last(new_row, history):
    """Cheap holiday/duplicate guard: if every % matches the most recent stored
    row exactly, Finviz almost certainly hasn't rolled to a new session (e.g.
    the workflow fired on a market holiday) — skip adding a duplicate row."""
    if not history:
        return False
    last = history[-1]
    keys = [k for k in new_row if k.startswith("pct_")]
    return last["date"] != new_row["date"] and all(last.get(k) == new_row.get(k) for k in keys)


def main():
    if not in_run_window():
        now = datetime.now(ZoneInfo("America/New_York"))
        print(
            f"Skipping: {now.strftime('%H:%M %Z')} is not within {RUN_TOLERANCE_MIN} min of "
            f"the 4:05pm ET run time — this is the DST-offset cron firing a no-op, not an error."
        )
        return

    print("Fetching Finviz Elite breadth counts...")
    snapshot = build_snapshot()
    history = load_history()

    if is_same_as_last(snapshot, history):
        print(
            f"Skipping {snapshot['date']}: percentages identical to last stored day "
            f"({history[-1]['date']}) — likely a non-trading day."
        )
        return

    history = [row for row in history if row["date"] != snapshot["date"]]
    history.append(snapshot)
    history.sort(key=lambda r: r["date"])

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(
        json.dumps(
            {
                "generated_at": datetime.now(ZoneInfo("America/New_York")).isoformat(),
                "history": history,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"Wrote {len(history)} day(s) of history to {OUTPUT_PATH}, latest: {snapshot['date']}")


if __name__ == "__main__":
    main()
