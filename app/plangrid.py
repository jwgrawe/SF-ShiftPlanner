"""The day as a grid (R26, D134, R36): four columns – Dagvakt FØR/ETTER and
Aftenvakt FØR/ETTER rullering – and the department's rows down (zone by zone;
Arbeidsbord split into its worktable rows). One cell = the people on that row
in that half of *their own* shift: people rotate about halfway through, at
slightly different times, so the columns carry no clock times. A mellomvakt
spans the middle – its first half under Dagvakt ETTER, its second under
Aftenvakt FØR – and is marked «M». The planner still uses 11/16/18 as the
reference rotation times.

Shared by the printout, the plan editor and – later – a landscape board, so
they never disagree. Public content only (as the board, D46/D120): names,
placements, times, the ansvarsvakt marking and «Diverse info».
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from collections import defaultdict

from app import ansvar, domain, planner, service

GRID_GROUPS = ("tidligvakt", "mellomvakt", "senvakt", "helgevakt")   # shift groups placed in the grid
COLUMNS = [("dag:0", "Dagvakt", "FØR"), ("dag:1", "Dagvakt", "ETTER"),
           ("aften:0", "Aftenvakt", "FØR"), ("aften:1", "Aftenvakt", "ETTER")]
# (shift group, half of the person's own shift) -> column (R36)
COLUMN_OF = {("tidligvakt", 0): "dag:0", ("tidligvakt", 1): "dag:1",
             ("mellomvakt", 0): "dag:1", ("mellomvakt", 1): "aften:0",
             ("senvakt", 0): "aften:0", ("senvakt", 1): "aften:1",
             ("helgevakt", 0): "dag:0", ("helgevakt", 1): "dag:1"}
# whose «etter behov» a column shows
COLUMN_GROUP = {"dag:0": "tidligvakt", "dag:1": "tidligvakt", "aften:0": "senvakt", "aften:1": "senvakt"}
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


def person_spans(date: dt.date, shift: dict, rotations: dict) -> dict[str, tuple[dt.datetime, dt.datetime]]:
    """column key -> (start, end) of that part of one person's shift (R36): the
    half before their group's rotation point and the half after it."""
    category = shift["category"]
    if category not in GRID_GROUPS:
        return {}
    a = _dt(date, shift["start"])                  # a day group: an early start (06:00) is the same morning
    b = _dt(date, shift["end"], after=a)
    rot = rotations.get(category)
    cut = dt.datetime.combine(date, rot) if rot else None
    if cut and a < cut < b:
        halves = [(0, a, cut), (1, cut, b)]
    elif cut and a >= cut:
        halves = [(1, a, b)]
    else:
        halves = [(0, a, b)]
    return {COLUMN_OF[(category, h)]: (x, y) for h, x, y in halves}


def spans_of(conn: sqlite3.Connection, date: dt.date, employee_id: str) -> dict[str, tuple[dt.datetime, dt.datetime]]:
    shift = planner.day_shifts(conn, date).get(employee_id) or planner.utpost_shifts(conn, date).get(employee_id)
    return person_spans(date, shift, service.rotation_times(conn)) if shift else {}


def build(conn: sqlite3.Connection, date: dt.date, published_only: bool = False) -> dict:
    rows = service.day_assignments(conn, date, published_only=published_only)
    shifts = planner.day_shifts(conn, date)
    rotations = service.rotation_times(conn)
    shared = service.etter_behov(conn, date)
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

    # -- columns (R36): Dagvakt FØR/ETTER, Aftenvakt FØR/ETTER – each person by
    # the halves of their own shift; a group shows when anyone placed falls in it
    spans = {e: person_spans(date, s, rotations) for e, s in shifts.items()}
    # utpost shift codes (R37): outside the plan, shown in «Fleksibel – utposter» until placed
    ushifts = {e: s for e, s in planner.utpost_shifts(conn, date).items() if e not in shifts}
    for e, s in ushifts.items():
        spans[e] = person_spans(date, s, rotations)
        hours[e] = f"{short(s['start'])}–{short(s['end'])}"
    utpost_fns = planner.utposts(conn)
    oncall = {r["employee_id"]: r["function_id"] for r in conn.execute(
        "SELECT employee_id, function_id FROM oncall WHERE plan_date = ?", (date.isoformat(),))}
    short_name = {f["function_id"]: f["short_name"] for f in utpost_fns}
    placed = {r["employee_id"] for r in rows} | set(ushifts)
    used = {k for e in placed for k in spans.get(e, {})}
    columns = []
    for key, group, half in COLUMNS:
        if not any(k.split(":")[0] == key.split(":")[0] for k in used):
            continue
        times = [ab for e in placed for k, ab in spans.get(e, {}).items() if k == key]
        start = min((a for a, _ in times), default=None)
        end = max((b for _, b in times), default=None)
        columns.append({"key": key, "group": group, "half": half, "start": start, "end": end,
                        "groupstart": half == "FØR", "groupend": half == "ETTER",
                        "categories": sorted({c for (c, h), k in COLUMN_OF.items() if k == key})})
    for c in columns:
        c["span"] = f"{short(c['start'])}–{short(c['end'])}" if c["start"] else ""

    def columns_of(r) -> list[dict]:
        """The columns the segment falls in, by the halves of the person's own shift."""
        a, b = service._to_datetimes(date, r)
        mine = spans.get(r["employee_id"], {})
        keys = [k for k, (x, y) in mine.items() if x < b and a < y] or list(mine)[-1:]
        return [c for c in columns if c["key"] in keys]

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
            "mellom": r["shift_category"] == "mellomvakt", "category": r["shift_category"],
            "function_id": r["function_id"], "worktable_id": r["worktable_id"],
            "utpost": r["employee_id"] in ushifts, "oncall": short_name.get(oncall.get(r["employee_id"])),
        })
    # the utpost people where they aren't placed yet – on an utpost or, now and
    # then, in a department row (R38) – and who can be called to one
    covered = defaultdict(set)
    for r in rows:
        covered[r["employee_id"]] |= {c["key"] for c in columns_of(r)}
    for e in sorted(ushifts, key=lambda e: (ushifts[e]["start"], names.get(e, e).lower())):
        s = ushifts[e]
        for c in columns:
            if c["key"] in spans[e] and c["key"] not in covered[e]:
                cells[("utpost-pool", c["key"])].append({
                    "assignment_id": None, "employee_id": e, "name": names.get(e, e), "hours": hours[e],
                    "ansvar": False, "locked": False, "start": s["start"], "end": s["end"],
                    "mellom": s["category"] == "mellomvakt", "category": s["category"], "function_id": None,
                    "worktable_id": None, "utpost": True, "oncall": None})
    for e, fid in oncall.items():
        for c in columns:
            if c["key"] in spans.get(e, {}):
                cells[(fid, c["key"])].append({
                    "assignment_id": None, "employee_id": e, "name": names.get(e, e), "hours": hours.get(e, ""),
                    "ansvar": False, "locked": False, "start": "", "end": "", "mellom": False, "category": "",
                    "function_id": fid, "worktable_id": None, "utpost": False, "oncall": short_name.get(fid),
                    "oncall_only": True})
    for people in cells.values():
        people.sort(key=lambda p: (p["start"], p["name"].lower()))

    zones = []
    for zone in conn.execute("SELECT * FROM zones ORDER BY sort_order"):
        functions = list(conn.execute(
            "SELECT * FROM functions WHERE zone_id = ? AND active = 'yes' ORDER BY sort_order", (zone["zone_id"],)))
        grid_rows = []
        for f in functions:
            fid = f["function_id"]
            behov = {c["key"]: (fid, COLUMN_GROUP[c["key"]]) in shared for c in columns}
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
            if (not used and not (fid in demanded or any(behov.values())) and not f["lead_codes"]
                    and f["staffing_mode"] != "adhoc"):
                continue                                        # nothing to show on this row
            if not used and f["staffing_mode"] == "adhoc_zone":
                continue                                        # «Fleksibel» is always there: a place to drag from and to
            grid_rows.append({"row_id": fid, "label": service.label_in_zone(f["name"], zone["name"]),
                              "function_id": fid, "worktable_id": None, "kind": "fn",
                              "fleksibel": f["staffing_mode"] == "adhoc", "used": used, "highlight": f["highlight"] == "yes", "cells": row_cells,
                              "behov": behov})
        if zone["zone_id"] == "utpost":
            grid_rows = [{"row_id": f["function_id"], "label": f["name"], "function_id": f["function_id"],
                          "worktable_id": None, "kind": "utpost", "used": False, "highlight": False,
                          "cells": {c["key"]: cells.get((f["function_id"], c["key"]), []) for c in columns},
                          "behov": {c["key"]: False for c in columns}} for f in utpost_fns]
            for r in grid_rows:
                r["used"] = any(r["cells"].values())
        if zone["zone_id"] == "adhoc" and ushifts:
            pool = {c["key"]: cells.get(("utpost-pool", c["key"]), []) for c in columns}
            grid_rows.append({"row_id": "utpost-pool", "label": "Fleksibel – utposter", "function_id": "utpost-pool",
                              "worktable_id": None, "kind": "pool", "fleksibel": True, "used": any(pool.values()),
                              "highlight": False, "cells": pool, "behov": {c["key"]: False for c in columns}})
        if grid_rows:
            zones.append({"zone_id": zone["zone_id"], "name": zone["name"], "rows": grid_rows})

    # -- beside the grid on paper (R37): Fleksibel, and the utposter with who is there or on call
    def people_in(row_ids, entries=lambda p: True) -> list[dict]:
        seen, out = set(), []
        for z in zones:
            for r in z["rows"]:
                if r["row_id"] not in row_ids:
                    continue
                for c in columns:
                    for p in r["cells"][c["key"]]:
                        if p["employee_id"] not in seen and entries(p):
                            seen.add(p["employee_id"])
                            out.append(p)
        return out
    adhoc_row = planner.plan_structure(conn)["adhoc"]
    fleksibel = [{"name": p["name"], "hours": p["hours"]} for p in people_in({adhoc_row})]
    utpost_side = []
    for f in utpost_fns:
        there = people_in({f["function_id"]}, lambda p: not p.get("oncall_only"))
        calls = people_in({f["function_id"]}, lambda p: bool(p.get("oncall_only")))
        if there or calls:
            utpost_side.append({"name": f["name"], "people": [{"name": p["name"], "hours": p["hours"]} for p in there],
                                "oncall": [{"name": p["name"], "hours": p["hours"]} for p in calls]})
    loose = people_in({"utpost-pool"})
    if loose:                                     # an utpost shift not yet put on a particular utpost
        utpost_side.append({"name": "Utpost ikke valgt", "people": [{"name": p["name"], "hours": p["hours"]}
                                                                   for p in loose], "oncall": []})

    # -- the editor's utposter box (R39): every utpost, a place to drop people on,
    # with who is there (and when, if not the whole shift) and who can be called
    utpost_box = []
    for f in utpost_fns:
        there, calls = [], []
        for p in people_in({f["function_id"]}):
            if p.get("oncall_only"):
                calls.append(p)
                continue
            mine = [r for r in rows if r["employee_id"] == p["employee_id"] and r["function_id"] == f["function_id"]]
            spans_here = sorted(service._to_datetimes(date, r) for r in mine)
            when = (f"{short(spans_here[0][0])}–{short(spans_here[-1][1])}" if spans_here else p["hours"])
            there.append({**p, "stint": "" if when == p["hours"] else when})
        utpost_box.append({"function_id": f["function_id"], "name": f["name"], "people": there, "oncall": calls})

    # -- outside the grid: night/weekend crew, utposter
    crew = service.unplaced_crew(conn, date)
    crew_holds = {}
    for p in crew:
        a = _dt(date, p["start"]); b = _dt(date, p["end"], after=a)
        crew_holds[p["employee_id"]] = holds_ansvar(p["employee_id"], a, b)
    crew_out = [{"name": p["name"], "hours": f"{short(p['start'])}–{short(p['end'])}",
                 "category": service.SHIFT_CATEGORY_LABELS.get(p["category"], p["category"]),
                 "ansvar": crew_holds[p["employee_id"]],
                 "oncall": short_name.get(oncall.get(p["employee_id"])),
                 "employee_id": p["employee_id"], "shift_category": p["category"]}   # (the editor's menu – R42)
                for p in crew]
    # The box is titled by who is in it (R43): «Nattevakt» only when it holds
    # nights alone; on a day without a grid it is everyone on duty.
    groups = [c for c in service.SHIFT_CATEGORY_ORDER if any(p["category"] == c for p in crew)]
    groups += sorted({p["category"] for p in crew} - set(groups))
    crew_title = (" og ".join(service.SHIFT_CATEGORY_LABELS.get(c, c) for c in groups)
                  if columns else "På jobb i dag")
    crew_mixed = bool(columns) and len(groups) > 1
    utpost = []
    for r in conn.execute(
            """SELECT r.employee_id, e.display_name, r.shift_code, COALESCE(r.start_override, s.start) AS start,
                      COALESCE(r.end_override, s.end) AS end FROM roster r
               JOIN employees e ON e.employee_id = r.employee_id JOIN shift_codes s ON s.code = r.shift_code
               WHERE r.date = ? AND r.hold IS NULL AND s.utpost_code = 'yes'
               ORDER BY COALESCE(r.start_override, s.start), e.display_name""", (date.isoformat(),)):
        utpost.append({"name": r["display_name"], "hours": f"{short(r['start'])}–{short(r['end'])}", "code": r["shift_code"],
                       "employee_id": r["employee_id"]})

    status = service.day_status(conn, date)
    return {
        "date": date, "weekday": service.WEEKDAYS_NB[date.weekday()],
        "weekend": status["day_kind"] == "weekend_holiday",
        "published": status["status"] == "published",
        "has_plan": bool(rows) or service.plan_day_row(conn, date) is not None,
        "columns": columns, "zones": zones, "crew": crew_out, "utpost": utpost,
        "crew_title": crew_title, "crew_mixed": crew_mixed,
        "fleksibel": fleksibel, "utpost_side": utpost_side, "utpost_box": utpost_box,
        "ansvar": [{"name": names.get(e, e), "span": f"{short(a)}–{short(b)}"} for e, a, b in holds],
        "day_info": service.day_info(conn, date),
    }
