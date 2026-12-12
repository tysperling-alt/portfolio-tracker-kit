#!/usr/bin/env python3
"""Daily earnings check: which valued companies reported earnings since their last analysis.

The rule: re-run a company's analysis after any time it reports earnings.
This script finds those companies. It never runs an analysis and never reads a price.

Sources, in order of trust:
  1. SEC EDGAR: an 8-K with item 2.02 ("Results of Operations") filed after the record's
     information cutoff. Free and official. SEC asks automated clients to name themselves,
     so this source runs only when SEC_USER_AGENT is set in the environment (the same
     setting record.py filing-check uses).
  2. Nasdaq's free earnings calendar: the company is listed as reporting on a day after
     the cutoff. Covers foreign companies that file 6-K reports instead of 8-Ks.
  3. The record's own next_earnings_expected date. Used only when neither source above
     could be read, and marked "expected date only, not confirmed".

A company that already has a finished ("done") line in reviews/reruns.jsonl for the same
report is skipped, so one report triggers one re-run. A failed re-run is tried again the next day.

Times are US Pacific on purpose: they track the US market clock (the market closes at 1 PM
Pacific), wherever the owner lives.

Reads:  data/valuations/<TICKER>.json (newest record each), reviews/reruns.jsonl
Writes: nothing
Run:    python3 scripts/earnings_check.py [--date YYYY-MM-DD] [--json]
"""
import argparse
import json
import os
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
PACIFIC = ZoneInfo("America/Los_Angeles")
VALUED = ("resolved", "conditional", "range_only")
LOOKBACK_DAYS = 21          # how far back the calendar is read, at most
AFTER_CLOSE_HOUR_PT = 14    # after 2 PM Pacific, a same-day after-hours report counts as out
RERUNS = ROOT / "reviews" / "reruns.jsonl"


def latest_records():
    out = []
    for f in sorted((ROOT / "data" / "valuations").glob("*.json")):
        data = json.loads(f.read_text())
        recs = [r for r in (data.get("records", []) if isinstance(data, dict) else data) if isinstance(r, dict)]
        if recs:
            out.append(max(recs, key=lambda r: r.get("date", "")))
    return out


def norm(ticker):
    return "".join(ch for ch in ticker.upper() if ch.isalnum())


def logged_events():
    """(ticker, event_date) pairs already re-run to the end, so one report triggers one re-run."""
    seen = set()
    if RERUNS.exists():
        for line in RERUNS.read_text().splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("trigger") == "earnings" and row.get("event_date") and row.get("status") == "done":
                seen.add((norm(row.get("ticker", "")), row["event_date"]))
    return seen


def get_json(url, headers):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def sec_reports(tickers, since):
    """{normalized ticker: [(filing date, detail)]} from 8-K item 2.02 filings on or after `since`."""
    agent = os.environ.get("SEC_USER_AGENT")
    if not agent:
        return None, "not run: SEC_USER_AGENT is not set"
    headers = {"User-Agent": agent}
    try:
        table = get_json("https://www.sec.gov/files/company_tickers.json", headers)
    except Exception as e:  # network or SEC refusal: report, do not fail the run
        return None, f"error: {type(e).__name__}: {e}"
    ciks = {norm(row["ticker"]): row["cik_str"] for row in table.values()}
    found, missing, errors = {}, [], []
    for t in tickers:
        cik = ciks.get(norm(t))
        if cik is None:
            missing.append(t)
            continue
        try:
            sub = get_json(f"https://data.sec.gov/submissions/CIK{int(cik):010d}.json", headers)
        except Exception as e:
            errors.append(f"{t} ({type(e).__name__})")
            continue
        recent = (sub.get("filings") or {}).get("recent") or {}
        forms, dates, items = recent.get("form", []), recent.get("filingDate", []), recent.get("items", [])
        for form, filed, its in zip(forms, dates, items):
            if form in ("8-K", "8-K/A") and "2.02" in (its or "") and filed >= since:
                found.setdefault(norm(t), []).append((filed, f"SEC 8-K item 2.02 filed {filed}"))
        time.sleep(0.15)  # SEC's limit is 10 requests a second
    note = "ok"
    if missing:
        note += f"; not in SEC's ticker list: {', '.join(missing)}"
    if errors:
        note += f"; could not read: {', '.join(errors)}"
    return found, note


def nasdaq_reports(tickers, since, today, now_pt):
    """{normalized ticker: [(report date, detail)]} from Nasdaq's earnings calendar."""
    wanted = {norm(t) for t in tickers}
    headers = {"User-Agent": "Mozilla/5.0", "Accept": "application/json"}
    found, read, errors = {}, 0, []
    day = max(date.fromisoformat(since), date.fromisoformat(today) - timedelta(days=LOOKBACK_DAYS))
    end = date.fromisoformat(today)
    while day <= end:
        if day.weekday() < 5:
            try:
                data = get_json(f"https://api.nasdaq.com/api/calendar/earnings?date={day.isoformat()}", headers)
                read += 1
            except Exception as e:
                errors.append(f"{day.isoformat()} ({type(e).__name__})")
                data = None
            for row in ((data or {}).get("data") or {}).get("rows") or []:
                sym = norm(row.get("symbol", ""))
                if sym not in wanted:
                    continue
                when = row.get("time", "")
                if day.isoformat() == today and when != "time-pre-market" and now_pt.hour < AFTER_CLOSE_HOUR_PT:
                    continue  # reports later today; tomorrow's run picks it up
                label = {"time-pre-market": "before the open", "time-after-hours": "after the close"}.get(when, "time not given")
                found.setdefault(sym, []).append((day.isoformat(), f"Nasdaq calendar: reported {day.isoformat()}, {label}"))
            time.sleep(0.3)
        day += timedelta(days=1)
    if read == 0:
        return None, "error: could not read the calendar" + (f" ({errors[0]})" if errors else "")
    return found, "ok" + (f"; could not read {len(errors)} day(s)" if errors else "")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--date", help="today's date, Pacific (default: now)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()
    now_pt = datetime.now(PACIFIC)
    today = a.date or now_pt.date().isoformat()

    stocks = [r for r in latest_records()
              if r.get("asset_type") != "fund" and (r.get("lock") or {}).get("valuation_status") in VALUED]
    tickers = [r["ticker"] for r in stocks]
    cutoffs = {norm(r["ticker"]): r.get("information_cutoff") or r.get("date") or "" for r in stocks}
    since = min(cutoffs.values()) if cutoffs else today

    sec, sec_note = sec_reports(tickers, since)
    cal, cal_note = nasdaq_reports(tickers, since, today, now_pt)
    seen = logged_events()

    due, waiting = [], []
    for r in stocks:
        t, key, cutoff = r["ticker"], norm(r["ticker"]), cutoffs[norm(r["ticker"])]
        events = [e for src in (sec, cal) if src for e in src.get(key, []) if cutoff < e[0] <= today]
        source = "confirmed"
        if not events and sec is None and cal is None:
            earn = (r.get("next_review") or {}).get("next_earnings_expected")
            if earn and cutoff < earn <= today:
                events = [(earn, f"expected date only, not confirmed ({earn})")]
                source = "expected"
        if not events:
            continue
        event_date = min(e[0] for e in events)  # the first sign of this report
        if (key, event_date) in seen:
            continue
        row = {"ticker": t, "company": r.get("company_name") or t, "event_date": event_date,
               "source": source, "evidence": sorted({e[1] for e in events}),
               "record_date": r.get("date"), "information_cutoff": cutoff}
        (waiting if source == "expected" and event_date == today else due).append(row)

    out = {"date": today, "checked": len(tickers), "due": due, "waiting": waiting,
           "sources": {"sec": sec_note, "nasdaq": cal_note}}
    if a.json:
        print(json.dumps(out, indent=2))
        return
    print(f"Earnings check {today} (Pacific): {len(tickers)} valued companies checked.")
    print(f"  SEC: {sec_note}")
    print(f"  Nasdaq calendar: {cal_note}")
    if not due:
        print("  No company has reported since its last analysis.")
    for row in due:
        print(f"  RE-RUN {row['ticker']}: {'; '.join(row['evidence'])} (last analysis {row['record_date']})")
    for row in waiting:
        print(f"  WAIT   {row['ticker']}: {'; '.join(row['evidence'])}")
    if sec is None and cal is None:
        print("  WARNING: no earnings source could be read. Only expected dates on the records were used.")


if __name__ == "__main__":
    sys.exit(main())
