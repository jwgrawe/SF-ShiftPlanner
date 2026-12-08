#!/usr/bin/env python3
"""How good are the plans? (R29, D140) – the evaluator over a date range.

  python scripts/evaluate_plans.py                       # the real database, the last 14 days and next 14
  python scripts/evaluate_plans.py --fra 2026-12-01 --til 2026-12-14
  python scripts/evaluate_plans.py --db data/private/anonymisert/sf_planlegger_anonym.db --sammenlign

For each day with a plan: the score (lower is better), broken hard rules,
person-hours short and extra against Grunnbemanning, people in uren who
didn't rotate, and the moves at rotation points. With --sammenlign each day
is also planned afresh by both planners – on a copy, the database itself is
never changed – so the stored plan (what the managers published, edits and
all), the step-by-step planner and the optimiser can be compared on the
same days.
"""
from __future__ import annotations

import argparse
import datetime as dt
import shutil
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def score_day(conn: sqlite3.Connection, day: dt.date) -> dict | None:
    from app import evaluate, problem, service
    rows = service.day_assignments(conn, day)
    p = problem.build(conn, day)
    if not rows or not p.halves:
        return None
    ev = evaluate.evaluate(p, evaluate.placement_from_rows(p, rows))
    return ev.metrics()


def main() -> None:
    from app import db, importer, planner
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=str(db.REAL_DB_PATH))
    today = dt.date.today()
    parser.add_argument("--fra", default=str(today - dt.timedelta(days=14)))
    parser.add_argument("--til", default=str(today + dt.timedelta(days=14)))
    parser.add_argument("--sammenlign", action="store_true", help="plan each day again with both planners (on a copy)")
    args = parser.parse_args()

    work = Path(tempfile.mkdtemp()) / "kopi.db"
    src = sqlite3.connect(Path(args.db).resolve().as_uri() + "?mode=ro", uri=True)
    dst = sqlite3.connect(work)
    src.backup(dst)
    src.close()
    dst.close()
    conn = db.get_conn(work)
    db.init_schema(conn)                       # migrations and the seed reload, as the app does on start
    conn.execute("PRAGMA foreign_keys = OFF")
    with conn:
        importer.import_seed(conn, people=False)
    conn.execute("PRAGMA foreign_keys = ON")
    first, last = dt.date.fromisoformat(args.fra), dt.date.fromisoformat(args.til)
    keys = ["score", "hard", "short_hours", "excess_hours", "zone_short_hours", "not_rotated", "moves"]
    head = f"{'dag':<12}{'plan':<11}" + "".join(f"{k:>17}" for k in keys)
    print(head)
    print("-" * len(head))
    totals: dict[str, dict[str, float]] = {}
    day = first
    try:
        while day <= last:
            results = {}
            stored = score_day(conn, day)
            if stored:
                results["lagret"] = stored
            if args.sammenlign and planner.day_roster(conn, day):
                for engine, label in (("greedy", "trinnvis"), ("optimal", "optimal")):
                    planner.ENGINE = engine
                    with conn:
                        conn.execute("DELETE FROM assignments WHERE plan_date = ? AND locked = 0", (day.isoformat(),))
                    planner.suggest_day(conn, day)
                    scored = score_day(conn, day)
                    if scored:
                        results[label] = scored
                planner.ENGINE = "optimal"
            for label, m in results.items():
                print(f"{day!s:<12}{label:<11}" + "".join(f"{m[k]:>17}" for k in keys))
                t = totals.setdefault(label, {k: 0.0 for k in keys} | {"dager": 0})
                for k in keys:
                    t[k] += m[k]
                t["dager"] += 1
            day += dt.timedelta(days=1)
    finally:
        conn.close()
        shutil.rmtree(work.parent, ignore_errors=True)
    print("-" * len(head))
    for label, t in totals.items():
        n = t["dager"] or 1
        print(f"{'snitt':<12}{label:<11}" + "".join(f"{round(t[k] / n, 2):>17}" for k in keys) + f"   ({int(n)} dager)")


if __name__ == "__main__":
    main()
