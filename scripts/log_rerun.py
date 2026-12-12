#!/usr/bin/env python3
"""Append one line to reviews/reruns.jsonl after a company's analysis is re-run.

Every re-run of analyze-stock (after earnings, after a price crossed a call price, in the
monthly review, or on request) gets one dated line. The daily earnings check reads this file
so one report triggers one re-run, and it is a dated record of what changed. The numbers come from the two newest valuation records, never
from typed values.

One line per re-run, JSON, newest last:
  {"date": "2026-12-03", "logged_at": "2026-12-03T14:52:10-08:00", "ticker": "NVDA",
   "company": "NVIDIA Corporation", "trigger": "earnings", "event_date": "2026-12-02",
   "mode": "refresh", "status": "done", "call_before": "Hold", "call_after": "Buy",
   "value_before": 194.58, "value_after": 206.2, "value_change_pct": 0.06,
   "note": "<the report's one sentence on what changed>",
   "headline": "NVIDIA Corporation: re-run after earnings (2026-12-02). Value up 6%; call moves from Hold to Buy.",
   "report_path": "analyses/NVDA/2026-12-03.md"}
A run that did not finish has "status": "failed", a "reason", and no numbers.
The headline carries no dollar amounts, so the brief can quote it as is.

Run: python3 scripts/log_rerun.py <TICKER> --trigger earnings --event-date 2026-12-02 --note "..."
     python3 scripts/log_rerun.py <TICKER> --trigger earnings --event-date 2026-12-02 --failed "why"
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / ".claude" / "skills" / "analyze-stock" / "scripts"))
import bands  # noqa: E402

PACIFIC = ZoneInfo("America/Los_Angeles")
RERUNS = ROOT / "reviews" / "reruns.jsonl"
TRIGGERS = ("earnings", "price_cross", "monthly", "event", "asked")
TRIGGER_WORDS = {"earnings": "after earnings", "price_cross": "after the price crossed a call price",
                 "monthly": "in the monthly review", "event": "after a major event", "asked": "on your ask"}


def call_of(rec, settings):
    value = (rec.get("values") or {}).get("weighted")
    price = (rec.get("audit") or {}).get("price")
    return bands.verdict(price, bands.action_bands(value, settings)), value


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("ticker")
    ap.add_argument("--trigger", required=True, choices=TRIGGERS)
    ap.add_argument("--event-date", help="the earnings report or event date (YYYY-MM-DD), if any")
    ap.add_argument("--note", help="one plain sentence on what changed, from the report's first page")
    ap.add_argument("--failed", metavar="REASON", help="the re-run did not finish; say why in plain words")
    ap.add_argument("--dry-run", action="store_true", help="print the line, do not write it")
    a = ap.parse_args()

    now = datetime.now(PACIFIC)
    settings = bands.load_settings(ROOT)
    recs = bands.load_records(ROOT, a.ticker)
    ticker = a.ticker.upper()
    company = (recs[-1].get("company_name") if recs else None) or ticker
    when = TRIGGER_WORDS[a.trigger] + (f" ({a.event_date})" if a.event_date else "")
    row = {"date": now.date().isoformat(), "logged_at": now.isoformat(timespec="seconds"),
           "ticker": ticker, "company": company, "trigger": a.trigger, "event_date": a.event_date}

    if a.failed:
        row.update(status="failed", reason=a.failed,
                   headline=f"{company}: re-run {when} did not finish. {a.failed.rstrip('.')}.")
    else:
        if len(recs) < 2:
            bands.die(f"{ticker} has {len(recs)} record(s); a re-run needs the prior record and the new one. "
                      "Use --failed if the run did not finish.")
        new, old = recs[-1], recs[-2]
        if new.get("date", "") <= old.get("date", "") and new.get("date") != row["date"]:
            bands.die(f"the newest {ticker} record ({new.get('date')}) is not from this re-run")
        if not a.note:
            bands.die("--note is required: the report's one sentence on what changed since the last analysis")
        before, v0 = call_of(old, settings)
        after, v1 = call_of(new, settings)
        pct = round(v1 / v0 - 1, 4) if v0 and v1 else None
        if pct is None:
            moved = "No value to compare"
        elif abs(pct) < 0.005:
            moved = "Value unchanged"
        else:
            moved = f"Value {'up' if pct > 0 else 'down'} {abs(pct):.0%}" if abs(pct) >= 0.01 else \
                    f"Value {'up' if pct > 0 else 'down'} under 1%"
        if before and after and before != after:
            call = f"call moves from {before} to {after}"
        elif after:
            call = f"call stays {after}"
        else:
            call = "no call"
        row.update(mode=new.get("mode"), status="done", call_before=before, call_after=after,
                   value_before=v0, value_after=v1, value_change_pct=pct, note=a.note.strip(),
                   headline=f"{company}: re-run {when}. {moved}; {call}.",
                   report_path=new.get("report_path"))

    line = json.dumps(row, ensure_ascii=False)
    if a.dry_run:
        print(line)
        return
    RERUNS.parent.mkdir(parents=True, exist_ok=True)
    with RERUNS.open("a") as f:
        f.write(line + "\n")
    print(f"Logged to reviews/reruns.jsonl: {row['headline']}")


if __name__ == "__main__":
    main()
