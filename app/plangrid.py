"""The day as a grid (R26, D134): shift groups across, split at their rotation
time (Dagvakt før/etter 11 · Mellomvakt før/etter 16 · Aftenvakt før/etter
18), the department's rows down (zone by zone; Arbeidsbord split into its
worktable rows). One cell = the people on that row in that half of the shift.

Shared by the printout, the plan editor and – later – a landscape board, so
they never disagree. Public content only (as the board, D46/D120): names,
placements, times, the ansvarsvakt marking and «Diverse info».
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from collections import defaultdict

from app import ansvar, domain, planner, service

GRID_GROUPS = ("tidligvakt", "mellomvakt", "senvakt")     # shift groups that get columns
WORKTABLE_SECTION = "Arbeidsbord"                          # the header over the worktable rows


def short(t: str | dt.time | dt.datetime) -> str:
    """07:00 → 07, 13:30 → 13:30."""
    if isinstance(t, str):
        t = domain.parse_time(t)
    return f"{t:%H}" if t.minute == 0 else f"{t:%H:%M}"


def _dt(date: dt.date, t: str, after: dt.datetime | None = None) -> dt.datetime:
    value = dt.datetime.combine(date, domain.parse_time(t))
    if after is not None and value <= after:
        value += dt.timedelta(days=1)
    return value


def build(conn: sqlite3.Connection, date: dt.date, published_only: bool = False) -> dict:
    rows = service.day_assignments(conn, date, published_only=published_only)
    shifts = planner.day_shifts(conn, date)
    rotations = service.rotation_times(conn)
    fmodes = service.function_modes(conn)
    names = {r["employee_id"]: r["display_name"] for r in conn.execute(
        "SELECT employee_id, display_name FROM employees")}

    # -- who works when (the hours after every name, R26/Q1)
    hours = {e: f"{short(s['start'])}–{short(s['end'])}" for e, s in shifts.items()}

    # -- the ansvarsvakt holds, as datetimes
    holds = []
    for h in ansvar.stored(conn, date):
        a = _dt(date, h["start"])
        if a.time() < domain.OPERATIONAL_DAY_START:
            a += dt.timedelta(days=1)
        holds.append((h["employee_id"], a, _dt(date, h["end"], after=a)))

    def holds_ansvar(e: str, a: dt.datetime, b: dt.datetime) -> bool:
        return any(h == e and x < b and a < y for h, x, y in holds)

    # -- columns: each grid group present, split at its rotation time
    columns = []
    for category in GRID_GROUPS:
        mine = [r for r in rows if r["shift_category"] == category]
        if not mine:
            continue
        spans = [service._to_datetimes(date, r) for r in mine]
        first, last = min(a for a, _ in spans), max(b for _, b in spans)
        rot = rotations.get(category)
        cut = dt.datetime.combine(date, rot) if rot else None
        label = service.SHIFT_CATEGORY_LABELS.get(category, category)
        if cut and first < cut < last:
            columns.append({"key": f"{category}:0", "category": category, "group": label, "half": f"før {short(cut)}",
                            "start": first, "end": cut})
            columns.append({"key": f"{category}:1", "category": category, "group": label, "half": f"etter {short(cut)}",
                            "start": cut, "end": last})
        else:
            columns.append({"key": f"{category}:0", "category": category, "group": label, "half": "",
                            "start": first, "end": last})
    for c in columns:
        c["span"] = f"{short(c['start'])}–{short(c['end'])}"

    def columns_of(r) -> list[dict]:
        """Every column of the person's group the segment overlaps (usually one)."""
        a, b = service._to_datetimes(date, r)
        mine = [c for c in columns if c["category"] == r["shift_category"]]
        return [c for c in mine if c["start"] < b and a < c["end"]] or mine[-1:]

    # -- rows: zone by zone; Arbeidsbord split into its worktable rows
    structure = planner.plan_structure(conn)
    remainder = structure["remainder"]
    worktables = [dict(r) for r in conn.execute("SELECT * FROM worktables WHERE active = 1 ORDER BY sort_order, name")]
    demanded = {r[0] for r in conn.execute(
        "SELECT DISTINCT function_ids FROM staffing_demand WHERE day_type = 'weekday' AND required > 0 "
        "AND row_type IN ('function', 'function_group')")}
    demanded = {f for ids in demanded for f in (ids or "").split(";")}
    cells: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r, col in ((r, col) for r in rows for col in columns_of(r)):
        key = col["key"]
        row_id = f"bord:{r['worktable_id']}" if r["function_id"] == remainder and r["worktable_id"] else r["function_id"]
        a, b = service._to_datetimes(date, r)
        if any(p["employee_id"] == r["employee_id"] for p in cells[(row_id, key)]):
            continue                                    # two segments in one half, same place: once
        cells[(row_id, key)].append({
            "assignment_id": r["assignment_id"], "employee_id": r["employee_id"],
            "name": r["display_name"], "hours": hours.get(r["employee_id"], f"{short(a)}–{short(b)}"),
            "ansvar": holds_ansvar(r["employee_id"], max(a, col["start"]), min(b, col["end"])),
            "locked": bool(r["locked"]), "start": r["start"], "end": r["end"],
            "function_id": r["function_id"], "worktable_id": r["worktable_id"],
        })
    for people in cells.values():
        people.sort(key=lambda p: (p["start"], p["name"].lower()))

    zones = []
    for zone in conn.execute("SELECT * FROM zones ORDER BY sort_order"):
        functions = list(conn.execute(
            "SELECT * FROM functions WHERE zone_id = ? AND active = 'yes' ORDER BY sort_order", (zone["zone_id"],)))
        grid_rows = []
        for f in functions:
            fid = f["function_id"]
            behov = {c["key"]: fmodes.get((fid, c["category"])) == "etter_behov" for c in columns}
            if fid == remainder and worktables:
                # A subsection of its own (R27): «Arbeidsbord» over the worktable rows.
                tables = []
                for t in worktables:
                    rid = f"bord:{t['row_id']}"
                    tables.append({"row_id": rid, "label": t["name"], "function_id": fid, "worktable_id": t["row_id"],
                                   "kind": "bord", "highlight": False,
                                   "cells": {c["key"]: cells.get((rid, c["key"]), []) for c in columns},
                                   "behov": {c["key"]: False for c in columns}})
                loose = {c["key"]: cells.get((fid, c["key"]), []) for c in columns}
                if any(loose.values()):
                    tables.append({"row_id": fid, "label": "Uten bord", "function_id": fid,
                                   "worktable_id": None, "kind": "bord", "highlight": False, "cells": loose,
                                   "behov": {c["key"]: False for c in columns}})
                for i, t in enumerate(tables):
                    t["section"] = WORKTABLE_SECTION if i == 0 else None
                    t["section_end"] = i == len(tables) - 1
                grid_rows += tables
                continue
            row_cells = {c["key"]: cells.get((fid, c["key"]), []) for c in columns}
            used = any(row_cells.values())
            if not used and not (fid in demanded or any(behov.values())) and not f["lead_codes"]:
                continue                                        # nothing to show on this row
            if not used and f["staffing_mode"] in ("adhoc", "adhoc_zone"):
                continue
            grid_rows.append({"row_id": fid, "label": service.label_in_zone(f["name"], zone["name"]),
                              "function_id": fid, "worktable_id": None, "kind": "fn", "highlight": f["highlight"] == "yes", "cells": row_cells,
                              "behov": behov})
        if grid_rows:
            zones.append({"zone_id": zone["zone_id"], "name": zone["name"], "rows": grid_rows})

    # -- outside the grid: night/weekend crew, utposter
    crew = service.unplaced_crew(conn, date)
    crew_holds = {}
    for p in crew:
        a = _dt(date, p["start"]); b = _dt(date, p["end"], after=a)
        crew_holds[p["employee_id"]] = holds_ansvar(p["employee_id"], a, b)
    crew_out = [{"name": p["name"], "hours": f"{short(p['start'])}–{short(p['end'])}",
                 "category": service.SHIFT_CATEGORY_LABELS.get(p["category"], p["category"]),
                 "ansvar": crew_holds[p["employee_id"]]} for p in crew]
    utpost = []
    for r in conn.execute(
            """SELECT r.employee_id, e.display_name, r.shift_code, COALESCE(r.start_override, s.start) AS start,
                      COALESCE(r.end_override, s.end) AS end FROM roster r
               JOIN employees e ON e.employee_id = r.employee_id JOIN shift_codes s ON s.code = r.shift_code
               WHERE r.date = ? AND r.hold IS NULL AND s.utpost_code = 'yes'
               ORDER BY COALESCE(r.start_override, s.start), e.display_name""", (date.isoformat(),)):
        utpost.append({"name": r["display_name"], "hours": f"{short(r['start'])}–{short(r['end'])}", "code": r["shift_code"]})

    status = service.day_status(conn, date)
    return {
        "date": date, "weekday": service.WEEKDAYS_NB[date.weekday()],
        "weekend": status["day_kind"] == "weekend_holiday",
        "published": status["status"] == "published",
        "has_plan": bool(rows) or service.plan_day_row(conn, date) is not None,
        "columns": columns, "zones": zones, "crew": crew_out, "utpost": utpost,
        "ansvar": [{"name": names.get(e, e), "span": f"{short(a)}–{short(b)}"} for e, a, b in holds],
        "day_info": service.day_info(conn, date),
    }
