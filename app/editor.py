"""The plan editor (R26, D135): changes made on the day grid (app.plangrid).

Every change is saved at once and can be undone: before each one the day's
assignments and ansvarsvakt holds are stored as a snapshot (plan_edits), and
«Angre» puts the last one back. What a manager changes is locked, so a new
proposal keeps it (D22), and the day is marked as edited by hand.

The operations work on the grid's columns – a shift group's half before or
after its rotation time. A segment that runs across a column edge is split
there first, so a change to one half leaves the other half as it was.
"""
from __future__ import annotations

import datetime as dt
import json
import sqlite3

from app import ansvar, domain, planner, plangrid, service

KEEP_UNDO = 30          # snapshots kept per day


class EditError(ValueError):
    """A change the editor can't make (shown to the manager as is)."""


# ------------------------------------------------------------------ undo
def _snapshot(conn: sqlite3.Connection, date: dt.date) -> str:
    d = date.isoformat()
    return json.dumps({
        "assignments": [dict(r) for r in conn.execute(
            "SELECT employee_id, function_id, worktable_id, start, end, locked, source, note "
            "FROM assignments WHERE plan_date = ? ORDER BY assignment_id", (d,))],
        "ansvar": [dict(r) for r in conn.execute(
            "SELECT employee_id, start, end, locked, source FROM ansvar_assignments WHERE plan_date = ?", (d,))],
        "absences": [dict(r) for r in conn.execute(
            "SELECT absence_id, employee_id, date, start, end, type, note FROM absences WHERE date = ?", (d,))],
        "oncall": [dict(r) for r in conn.execute(
            "SELECT employee_id, function_id FROM oncall WHERE plan_date = ?", (d,))],
    })


def _remember(conn: sqlite3.Connection, date: dt.date, label: str, extra: str | None = None,
              hours: dict | None = None) -> None:
    """Keep the day as it is, for «Angre». `extra`: someone added as an extra by
    this edit – undoing it takes their shift off the roster again. `hours`: the
    roster as it was before «Endre arbeidstid» (R41)."""
    d = date.isoformat()
    before = _snapshot(conn, date)
    if extra or hours:
        before = json.dumps(dict(json.loads(before), **({"extra": extra} if extra else {}),
                                 **({"hours": hours} if hours else {})))
    conn.execute("INSERT INTO plan_edits (plan_date, at, label, before) VALUES (?, ?, ?, ?)",
                 (d, domain.local_now().isoformat(timespec="seconds"), label, before))
    conn.execute("""DELETE FROM plan_edits WHERE plan_date = ? AND edit_id NOT IN (
                        SELECT edit_id FROM plan_edits WHERE plan_date = ? ORDER BY edit_id DESC LIMIT ?)""",
                 (d, d, KEEP_UNDO))


def last_edit(conn: sqlite3.Connection, date: dt.date) -> str | None:
    row = conn.execute("SELECT label FROM plan_edits WHERE plan_date = ? ORDER BY edit_id DESC LIMIT 1",
                       (date.isoformat(),)).fetchone()
    return row["label"] if row else None


def undo(conn: sqlite3.Connection, date: dt.date) -> str:
    d = date.isoformat()
    row = conn.execute("SELECT * FROM plan_edits WHERE plan_date = ? ORDER BY edit_id DESC LIMIT 1", (d,)).fetchone()
    if row is None:
        raise EditError("Det er ingenting å angre.")
    before = json.loads(row["before"])
    if before.get("extra"):                          # an extra added here: off the roster again
        from app import db, hr_import, roster_changes
        if db.is_demo():
            with conn:
                conn.execute("DELETE FROM roster WHERE date = ? AND employee_id = ? AND shift_code = 'MAN'",
                             (d, before["extra"]))
        else:
            try:
                roster_changes.remove(conn, before["extra"], d)     # logged like any removed change
            except roster_changes.Invalid:
                pass                                                 # already removed by hand
            hr_import.rebuild(conn)
    if before.get("hours"):                          # «Endre arbeidstid» (R41): the roster as it was
        _undo_hours(conn, d, before["hours"])
    with conn:
        conn.execute("DELETE FROM assignments WHERE plan_date = ?", (d,))
        conn.executemany(
            "INSERT INTO assignments (plan_date, employee_id, function_id, worktable_id, start, end, locked, source, note) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(d, a["employee_id"], a["function_id"], a["worktable_id"], a["start"], a["end"], a["locked"],
              a["source"], a["note"]) for a in before["assignments"]])
        conn.execute("DELETE FROM ansvar_assignments WHERE plan_date = ?", (d,))
        conn.executemany(
            "INSERT INTO ansvar_assignments (plan_date, employee_id, start, end, locked, source) VALUES (?, ?, ?, ?, ?, ?)",
            [(d, h["employee_id"], h["start"], h["end"], h["locked"], h["source"]) for h in before["ansvar"]])
        if "absences" in before:                     # (snapshots from before R29 had none)
            conn.execute("DELETE FROM absences WHERE date = ?", (d,))
            conn.executemany(
                "INSERT INTO absences (absence_id, employee_id, date, start, end, type, note) VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(a["absence_id"], a["employee_id"], a["date"], a["start"], a["end"], a["type"], a["note"])
                 for a in before["absences"]])
        if "oncall" in before:                       # (snapshots from before R37 had none)
            conn.execute("DELETE FROM oncall WHERE plan_date = ?", (d,))
            conn.executemany("INSERT INTO oncall (plan_date, employee_id, function_id) VALUES (?, ?, ?)",
                             [(d, o["employee_id"], o["function_id"]) for o in before["oncall"]])
        conn.execute("DELETE FROM plan_edits WHERE edit_id = ?", (row["edit_id"],))
    return row["label"]


def _undo_hours(conn: sqlite3.Connection, d: str, hours: dict) -> None:
    from app import applog, db, hr_import
    eid, row, override = hours["employee_id"], hours.get("roster"), hours.get("override")
    with conn:
        if db.is_demo():
            if row:
                conn.execute("UPDATE roster SET start_override = ?, end_override = ?, category_override = ?, "
                             "source = ? WHERE date = ? AND employee_id = ?",
                             (row["start_override"], row["end_override"], row["category_override"],
                              row["source"], d, eid))
        else:
            conn.execute("DELETE FROM roster_overrides WHERE employee_id = ? AND date = ?", (eid, d))
            if override:
                cols = list(override)
                conn.execute(f"INSERT INTO roster_overrides ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                             [override[c] for c in cols])
        applog.log(conn, "vaktliste" if not db.is_demo() else "plan",
                   f"Endret arbeidstid {dt.date.fromisoformat(d):%d.%m.%Y} for {_name(conn, eid)} angret.")
    if not db.is_demo():
        hr_import.rebuild(conn)


def _touched(conn: sqlite3.Connection, date: dt.date) -> None:
    conn.execute("UPDATE plan_days SET manually_edited = 1 WHERE plan_date = ?", (date.isoformat(),))


# ------------------------------------------------------------------ columns and segments
def _columns(conn: sqlite3.Connection, date: dt.date) -> dict[str, dict]:
    return {c["key"]: c for c in plangrid.build(conn, date)["columns"]}


def _segments(conn: sqlite3.Connection, date: dt.date, employee_id: str,
              column: dict) -> list[sqlite3.Row]:
    """The person's assignments inside the column – that half of *their* shift
    (R36) – split at its edges first."""
    d = date.isoformat()
    out = []
    span = plangrid.spans_of(conn, date, employee_id).get(column["key"])
    if span is None:
        return out                                      # not a column this person's shift has
    lo, hi = span
    for row in conn.execute("SELECT * FROM assignments WHERE plan_date = ? AND employee_id = ? ORDER BY start",
                            (d, employee_id)).fetchall():
        a, b = service._to_datetimes(date, row)
        if b <= lo or a >= hi:
            continue
        current = row["assignment_id"]                  # the piece still to cut: [a, b)
        for cut in (lo, hi):
            if a < cut < b:                             # (a row across both edges is cut twice – R37 sweep)
                conn.execute("UPDATE assignments SET end = ? WHERE assignment_id = ?",
                             (cut.strftime("%H:%M"), current))
                current = conn.execute(
                    "INSERT INTO assignments (plan_date, employee_id, function_id, worktable_id, start, end, locked, source, note) "
                    "SELECT plan_date, employee_id, function_id, worktable_id, ?, ?, locked, source, note "
                    "FROM assignments WHERE assignment_id = ?",
                    (cut.strftime("%H:%M"), b.strftime("%H:%M"), current)).lastrowid
                a = cut
        for r in conn.execute("SELECT * FROM assignments WHERE plan_date = ? AND employee_id = ? ORDER BY start",
                              (d, employee_id)):
            a2, b2 = service._to_datetimes(date, r)
            if lo <= a2 and b2 <= hi and r["assignment_id"] not in {x["assignment_id"] for x in out}:
                out.append(r)
    return out


def _merge(conn: sqlite3.Connection, date: dt.date, employee_id: str) -> None:
    """Join back-to-back segments with the same placement (tidy after splits)."""
    rows = conn.execute("SELECT * FROM assignments WHERE plan_date = ? AND employee_id = ? ORDER BY start",
                        (date.isoformat(), employee_id)).fetchall()
    rows = sorted(rows, key=lambda r: service._to_datetimes(date, r)[0])
    keep = None
    rotations = {t.strftime("%H:%M") for t in service.rotation_times(conn).values() if t}
    for r in rows:
        if (keep is not None and keep["end"] == r["start"] and keep["function_id"] == r["function_id"]
                and keep["worktable_id"] == r["worktable_id"] and r["start"] not in rotations):
            conn.execute("UPDATE assignments SET end = ? WHERE assignment_id = ?", (r["end"], keep["assignment_id"]))
            conn.execute("DELETE FROM assignments WHERE assignment_id = ?", (r["assignment_id"],))
            keep = dict(keep, end=r["end"])
        else:
            keep = dict(r)


def _name(conn: sqlite3.Connection, employee_id: str) -> str:
    row = conn.execute("SELECT display_name FROM employees WHERE employee_id = ?", (employee_id,)).fetchone()
    if row is None:
        raise EditError("Ukjent ansatt.")
    return row["display_name"]


def _row_target(conn: sqlite3.Connection, row_id: str) -> tuple[str, str | None, str]:
    """A grid row → (function_id, worktable_id, label)."""
    if row_id.startswith("bord:"):
        table = conn.execute("SELECT * FROM worktables WHERE row_id = ?", (row_id[5:],)).fetchone()
        if table is None:
            raise EditError("Ukjent arbeidsbord.")
        return planner.plan_structure(conn)["remainder"], table["row_id"], table["name"]
    fn = conn.execute("SELECT * FROM functions WHERE function_id = ? AND (active = 'yes' OR zone_id = 'utpost')",
                      (row_id,)).fetchone()
    if fn is None:
        raise EditError("Ukjent funksjon.")
    return fn["function_id"], None, fn["name"]


# ------------------------------------------------------------------ operations
def move(conn: sqlite3.Connection, date: dt.date, employee_id: str, column_key: str, row_id: str,
         whole: bool = False) -> str:
    """Put the person on another row – in this half of the shift, or the whole shift."""
    columns = _columns(conn, date)
    column = columns.get(column_key)
    if column is None and whole:                  # from the utposter box (R39): no column, the whole shift
        mine = plangrid.spans_of(conn, date, employee_id)
        column = next((c for c in columns.values() if c["key"] in mine), None)
    if column is None:
        raise EditError("Ukjent kolonne.")
    function_id, worktable_id, label = _row_target(conn, row_id)
    name = _name(conn, employee_id)
    mine = plangrid.spans_of(conn, date, employee_id)
    targets = [c for c in columns.values() if c["key"] in mine] if whole else [column]
    # someone on an utpost shift (R38) has no department rows to move: the half is
    # written fresh, over whatever stood there (an utpost, or nothing – the pool)
    fresh = employee_id not in planner.day_shifts(conn, date) and employee_id in planner.utpost_shifts(conn, date)
    with conn:
        _remember(conn, date, f"{name} til {label}{' (hele vakten)' if whole else ''}")
        moved = 0
        for c in targets if fresh else ():
            if c["key"] not in mine:
                continue
            for seg in _segments(conn, date, employee_id, c):
                conn.execute("DELETE FROM assignments WHERE assignment_id = ?", (seg["assignment_id"],))
            lo, hi = mine[c["key"]]
            conn.execute("INSERT INTO assignments (plan_date, employee_id, function_id, worktable_id, start, end, "
                         "locked, source) VALUES (?, ?, ?, ?, ?, ?, 1, 'manuell')",
                         (date.isoformat(), employee_id, function_id, worktable_id,
                          lo.strftime("%H:%M"), hi.strftime("%H:%M")))
            moved += 1
        for c in () if fresh else targets:
            for seg in _segments(conn, date, employee_id, c):
                conn.execute("UPDATE assignments SET function_id = ?, worktable_id = ?, locked = 1, source = 'manuell' "
                             "WHERE assignment_id = ?", (function_id, worktable_id, seg["assignment_id"]))
                moved += 1
        if not moved:
            raise EditError(f"{name} er ikke på jobb i {column['group'].lower()} {column['half'].lower()} rullering.")
        _merge(conn, date, employee_id)
        planner.plan_ansvar(conn, date)              # R37 sweep: the ansvarsvakt follows the new placements
        _touched(conn, date)
    span = mine.get(column["key"])
    half = "" if whole or not span or len(mine) < 2 else f" ({plangrid.short(span[0])}–{plangrid.short(span[1])})"
    return f"{name} er flyttet til {label.rstrip('.') if not half else label}{half}."


def swap(conn: sqlite3.Connection, date: dt.date, first: str, second: str) -> str:
    """Swap two people's placements for the whole day, column by column."""
    if first == second:
        raise EditError("Velg en annen ansatt å bytte med.")
    a_name, b_name = _name(conn, first), _name(conn, second)
    with conn:
        _remember(conn, date, f"Bytte {a_name} ↔ {b_name}")
        swapped = 0
        for column in _columns(conn, date).values():
            mine, theirs = _segments(conn, date, first, column), _segments(conn, date, second, column)
            if not mine or not theirs:
                continue
            place_a = (mine[0]["function_id"], mine[0]["worktable_id"])
            place_b = (theirs[0]["function_id"], theirs[0]["worktable_id"])
            for segs, (fn, wt) in ((mine, place_b), (theirs, place_a)):
                for seg in segs:
                    conn.execute("UPDATE assignments SET function_id = ?, worktable_id = ?, locked = 1, "
                                 "source = 'manuell' WHERE assignment_id = ?", (fn, wt, seg["assignment_id"]))
            swapped += 1
        if not swapped:
            raise EditError(f"{a_name} og {b_name} er ikke på jobb samtidig.")
        _merge(conn, date, first)
        _merge(conn, date, second)
        planner.plan_ansvar(conn, date)              # R37 sweep: the ansvarsvakt follows the new placements
        _touched(conn, date)
    return f"{a_name} og {b_name} har byttet plass."


def swap_partners(conn: sqlite3.Connection, date: dt.date, employee_id: str) -> list[dict]:
    """Whom the person can swap with: the others placed in the same shift group."""
    shifts = planner.day_shifts(conn, date)
    me = shifts.get(employee_id)
    if me is None:
        return []
    spans = ansvar.spans(date, shifts)
    a, b = spans[employee_id]
    placed = {r[0] for r in conn.execute("SELECT DISTINCT employee_id FROM assignments WHERE plan_date = ?",
                                         (date.isoformat(),))}
    out = []
    for e, (x, y) in spans.items():
        if e != employee_id and e in placed and x < b and a < y and shifts[e]["category"] == me["category"]:
            out.append({"employee_id": e, "name": _name(conn, e), "same": (x, y) == (a, b),
                        "hours": f"{plangrid.short(x)}–{plangrid.short(y)}"})
    return sorted(out, key=lambda p: (not p["same"], p["name"].lower()))


def set_ansvar(conn: sqlite3.Connection, date: dt.date, employee_id: str) -> str:
    """Make the person the ansvarsvakt for their whole shift (inside the day's
    window); the rest of the chain is planned around it again."""
    shifts = planner.day_shifts(conn, date)
    if employee_id not in shifts:
        raise EditError("Personen er ikke på jobb denne dagen.")
    name = _name(conn, employee_id)
    spans = ansvar.spans(date, shifts)
    a, b = spans[employee_id]
    d = date.isoformat()
    with conn:
        _remember(conn, date, f"{name} som ansvarsvakt")
        # earlier locked holds give way where they overlap
        for h in conn.execute("SELECT rowid, * FROM ansvar_assignments WHERE plan_date = ? AND locked = 1", (d,)).fetchall():
            x = dt.datetime.combine(date, domain.parse_time(h["start"]))
            if x.time() < domain.OPERATIONAL_DAY_START:
                x += dt.timedelta(days=1)
            y = dt.datetime.combine(date, domain.parse_time(h["end"]))
            if y <= x:
                y += dt.timedelta(days=1)
            if y <= a or x >= b:
                continue
            conn.execute("DELETE FROM ansvar_assignments WHERE rowid = ?", (h["rowid"],))
            for s, e in ((x, min(y, a)), (max(x, b), y)):
                if s < e:
                    conn.execute("INSERT INTO ansvar_assignments (plan_date, employee_id, start, end, locked, source) "
                                 "VALUES (?, ?, ?, ?, 1, ?)", (d, h["employee_id"], s.strftime("%H:%M"),
                                                               e.strftime("%H:%M"), h["source"]))
        conn.execute("INSERT INTO ansvar_assignments (plan_date, employee_id, start, end, locked, source) "
                     "VALUES (?, ?, ?, ?, 1, 'manuell')", (d, employee_id, a.strftime("%H:%M"), b.strftime("%H:%M")))
        planner.plan_ansvar(conn, date, shifts, source="forslag")
        _touched(conn, date)
    return f"{name} er ansvarsvakt {plangrid.short(a)}–{plangrid.short(b)}."


def reset_ansvar(conn: sqlite3.Connection, date: dt.date) -> str:
    """Back to the proposed chain: drop manual holds, plan it again."""
    with conn:
        _remember(conn, date, "Eget valg av ansvarsvakt fjernet")
        # the planner's own holders (not chosen by hand) stay first choice
        prefer = {r[0] for r in conn.execute(
            "SELECT employee_id FROM ansvar_assignments WHERE plan_date = ? AND locked = 0", (date.isoformat(),))}
        conn.execute("DELETE FROM ansvar_assignments WHERE plan_date = ?", (date.isoformat(),))
        planner.plan_ansvar(conn, date, prefer=prefer or None)
    return "Eget valg av ansvarsvakt er fjernet – planleggeren har valgt på nytt etter reglene."


def set_lock(conn: sqlite3.Connection, date: dt.date, employee_id: str, locked: bool) -> str:
    name = _name(conn, employee_id)
    with conn:
        _remember(conn, date, f"{name} {'låst' if locked else 'låst opp'}")
        conn.execute("UPDATE assignments SET locked = ? WHERE plan_date = ? AND employee_id = ?",
                     (1 if locked else 0, date.isoformat(), employee_id))
    return (f"{name} er låst – et nytt forslag beholder plasseringen." if locked
            else f"{name} er låst opp – et nytt forslag kan flytte personen.")


def repropose(conn: sqlite3.Connection, date: dt.date, fresh: bool = False) -> str:
    """A new proposal for the day (D152). Normally it keeps what still works –
    people stay where they are unless moving them makes the plan better;
    `fresh` makes the whole plan again. Locked placements stay (D22). Undoable."""
    with conn:
        _remember(conn, date, "Hele planen på nytt" if fresh else "Nytt forslag")
    planner.suggest_day(conn, date, fresh=fresh)
    if fresh:
        return "Hele planen er laget på nytt – bare låste plasseringer er beholdt."
    return "Nytt forslag laget – det som fortsatt fungerer, er beholdt, og låste plasseringer står."


# ------------------------------------------------------------------ absences (R29/E)
def _shortages(conn: sqlite3.Connection, date: dt.date) -> dict:
    """{label: set of hours} short against Grunnbemanning – the evaluator's measure."""
    from app import evaluate, problem as problem_mod
    day = problem_mod.build(conn, date)
    if not day.halves:
        return {}
    ev = evaluate.evaluate(day, evaluate.placement_from_rows(day, service.day_assignments(conn, date)))
    zones = {r[0]: r[1] for r in conn.execute("SELECT zone_id, name FROM zones")}
    out: dict[str, set] = {}
    for (posts, t), missing in ev.short.items():
        if missing >= 0.5:
            out.setdefault(" / ".join(sorted(day.names.get(f, f) for f in posts)), set()).add(t.hour)
    for (zone, t), missing in ev.zone_short.items():
        if missing >= 0.5:
            out.setdefault(zones.get(zone, zone), set()).add(t.hour)
    return out


def _spans_text(spans: list[tuple[dt.datetime, dt.datetime]]) -> str:
    merged = []
    for a, b in sorted(spans):
        if merged and merged[-1][1] == a:
            merged[-1] = (merged[-1][0], b)
        else:
            merged.append((a, b))
    return " og ".join(f"{plangrid.short(a)}–{plangrid.short(b)}" for a, b in merged)


def register_absence(conn: sqlite3.Connection, date: dt.date, employee_id: str,
                     start: str | None, end: str | None) -> str:
    """Someone is away – the whole shift or part of it. Their placements are
    shortened (or removed); the rest of the plan stands; any gap it leaves is
    named, not filled (R29/E9). Undoable like every other change."""
    from app import absences as absences_mod
    name = _name(conn, employee_id)
    shift = planner.day_shifts(conn, date).get(employee_id)
    if shift is None:
        raise EditError(f"{name} er ikke på jobb denne dagen (eller er allerede meldt borte hele dagen).")
    s_start = dt.datetime.combine(date, domain.parse_time(shift["start"]))
    s_end = dt.datetime.combine(date, domain.parse_time(shift["end"]))
    if s_end <= s_start:
        s_end += dt.timedelta(days=1)
    whole = not start or not end
    if not whole:
        try:
            a = dt.datetime.combine(date, domain.parse_time(start))
            b = dt.datetime.combine(date, domain.parse_time(end))
        except ValueError:
            raise EditError("Skriv tidene som tt:mm, f.eks. 14:00.") from None
        if a < s_start - dt.timedelta(hours=12):
            a += dt.timedelta(days=1)
        if b <= a:
            b += dt.timedelta(days=1)
        if b <= s_start or a >= s_end:
            raise EditError(f"{name} er på jobb {plangrid.short(s_start)}–{plangrid.short(s_end)} – "
                            "tidsrommet er utenfor vakten.")
        a, b = max(a, s_start), min(b, s_end)
        whole = a <= s_start and b >= s_end
    before = _shortages(conn, date)
    _remember(conn, date, f"{name} borte" + ("" if whole else f" {plangrid.short(a)}–{plangrid.short(b)}"))
    if whole:
        absences_mod.register(conn, employee_id, date, "Fravær")
    else:
        absences_mod.register(conn, employee_id, date, "Fravær", a.strftime("%H:%M"), b.strftime("%H:%M"))
    with conn:
        planner.plan_ansvar(conn, date)              # the ansvarsvakt moves on if it was them
    after = _shortages(conn, date)
    spans = [service._to_datetimes(date, r) for r in conn.execute(
        "SELECT start, end FROM assignments WHERE plan_date = ? AND employee_id = ?", (date.isoformat(), employee_id))]
    if whole:
        message = f"{name} er borte hele vakten og er tatt ut av planen."
    elif spans:
        message = (f"{name} er borte {plangrid.short(a)}–{plangrid.short(b)} og står i planen "
                   f"{_spans_text(spans)} fra nå av. Ellers er planen som før.")
    else:
        message = f"{name} er borte {plangrid.short(a)}–{plangrid.short(b)}."
    gaps = []
    for label, hours in sorted(after.items()):
        new = hours - before.get(label, set())
        if new:
            gaps.append(f"{label} mangler 1 kl. {checks_hours(new)}")
    if gaps:
        message += " " + "; ".join(gaps) + "."
    return message


def remove_absence(conn: sqlite3.Connection, date: dt.date, absence_id: int) -> str:
    row = conn.execute("SELECT * FROM absences WHERE absence_id = ? AND date = ?", (absence_id, date.isoformat())).fetchone()
    if row is None:
        raise EditError("Fant ikke fraværet – last siden på nytt.")
    name = _name(conn, row["employee_id"])
    with conn:
        _remember(conn, date, f"Fravær fjernet: {name}")
        conn.execute("DELETE FROM absences WHERE absence_id = ?", (absence_id,))
    return (f"Fraværet til {name} er fjernet. Planen er ikke endret – dra {name} inn der det trengs, "
            "eller angre om det var feil.")


def checks_hours(hours: set) -> str:
    from app import checks
    return checks._hour_ranges(sorted(hours, key=lambda h: (h - 7) % 24))


# ------------------------------------------------------------------ what the editor shows besides the grid
def _hours(hours: list[int]) -> str:
    """[14, 15, 16, 19] → 14–17, 19–20"""
    out, run = [], []
    for h in sorted(hours):
        if run and h != run[-1] + 1:
            out.append(run)
            run = []
        run.append(h)
    if run:
        out.append(run)
    return ", ".join(f"{r[0]:02d}–{(r[-1] + 1) % 24:02d}" for r in out)


def editor_extras(conn: sqlite3.Connection, date: dt.date, grid: dict) -> dict:
    """Per cell and zone: how many there are against what is asked for
    (Grunnbemanning, D132), hour by hour; per person: the functions they may hold,
    whether they are locked or moved by hand. Only for the editor – none of
    it goes on paper or the board."""
    eligible = service.eligible_functions(conn, date)
    rows = service.day_assignments(conn, date)
    required, zone_total = planner.load_demand(conn, domain.day_kind(date))
    groups = {}                                          # first member -> all members (Q20)
    for r in conn.execute("SELECT DISTINCT function_ids FROM staffing_demand WHERE row_type = 'function_group'"):
        ids = r[0].split(";")
        groups[ids[0]] = ids
    zone_of = {r["function_id"]: r["zone_id"] for r in conn.execute("SELECT function_id, zone_id FROM functions")}
    cov_fn: dict[str, dict[int, int]] = {}
    cov_zone: dict[str, dict[int, int]] = {}
    for r in rows:
        a, b = service._to_datetimes(date, r)
        for h in planner.segment_hours(domain.Segment(a, b)):
            cov_fn.setdefault(r["function_id"], {}).setdefault(h, 0)
            cov_fn[r["function_id"]][h] += 1
            z = zone_of.get(r["function_id"])
            cov_zone.setdefault(z, {}).setdefault(h, 0)
            cov_zone[z][h] += 1

    def judge(need: dict[int, int], have: dict[int, int], c: dict) -> dict | None:
        if c["start"] is None:
            return None
        start = c["start"].hour
        last = c["end"].hour if c["end"].minute == 0 else c["end"].hour + 1
        hours = [h for h in range(start, last) if h in need]
        if not hours or not any(need[h] for h in hours):
            return None
        diffs = {h: have.get(h, 0) - need[h] for h in hours}
        worst = min(diffs, key=lambda h: (diffs[h], h))
        if diffs[worst] < 0:                           # someone missing at some hour
            short = [h for h in hours if diffs[h] < 0]
            return {"state": "short", "badge": f"−{-diffs[worst]}",
                    "tip": f"Mangler {-diffs[worst]} kl. {_hours(short)} (trengs {need[worst]}, har {have.get(worst, 0)})"}
        if all(v > 0 for v in diffs.values()):         # more than needed the whole time
            extra = min(diffs.values())
            return {"state": "over", "badge": f"+{extra}",
                    "tip": f"{extra} flere enn det som trengs hele perioden"}
        return None

    counts, zone_counts = {}, {}
    for zone in grid["zones"]:
        for c in grid["columns"]:
            v = judge(zone_total.get(zone["zone_id"], {}), cov_zone.get(zone["zone_id"], {}), c)
            if v:
                zone_counts[f"{zone['zone_id']}|{c['key']}"] = v
            for row in zone["rows"]:
                if row["kind"] != "fn" or row["function_id"] not in required:
                    continue
                members = groups.get(row["function_id"], [row["function_id"]])
                have = {}
                for f in members:
                    for h, k in cov_fn.get(f, {}).items():
                        have[h] = have.get(h, 0) + k
                v = judge(required[row["function_id"]], have, c)
                if v:
                    if len(members) > 1:
                        v["tip"] += " (sammen med " + ", ".join(
                            r2["label"] for r2 in zone["rows"] if r2["function_id"] in members[1:]) + ")"
                    counts[f"{row['row_id']}|{c['key']}"] = v
    people = {}
    for r in rows:
        p = people.setdefault(r["employee_id"], {"can": sorted(eligible.get(r["employee_id"], set())),
                                                 "locked": False, "manual": False})
        p["locked"] |= bool(r["locked"])
        p["manual"] |= r["source"] == "manuell"
    oncall = {r[0]: r[1] for r in conn.execute("SELECT employee_id, function_id FROM oncall WHERE plan_date = ?",
                                               (date.isoformat(),))}
    return {"counts": counts, "zone_counts": zone_counts, "people": people, "oncall": oncall}


# ------------------------------------------------------------------ an extra on duty (R36)
def extra_people(conn: sqlite3.Connection, date: dt.date | None = None) -> list[dict]:
    """Who can be added as an extra: everyone known from the imports, and
    people added here earlier – not those already on duty that day."""
    busy = set(planner.day_shifts(conn, date)) | set(planner.utpost_shifts(conn, date)) if date else set()
    return [dict(r) for r in conn.execute(
        """SELECT employee_id, display_name, full_name FROM employees
           WHERE (origin = 'import' OR source_label = 'manuell')
             AND NOT (person_id IS NOT NULL AND person_id <> '' AND CAST(person_id AS INTEGER) = 0)
           ORDER BY full_name""") if r["employee_id"] not in busy]


def _new_person(conn: sqlite3.Connection, first: str, last: str, temp: bool) -> tuple[str, str]:
    """A person not in turnus or ukeplan. Named as the exports name people
    («Etternavn Fornavn»), so the next import with that name is the same
    person, not a new one. A vikar gets the standard competency as their own."""
    full = f"{last} {first}"
    same = conn.execute("SELECT employee_id, display_name FROM employees WHERE full_name = ? AND "
                        "(origin = 'import' OR source_label = 'manuell')", (full,)).fetchall()
    if len(same) == 1:
        return same[0]["employee_id"], f"{same[0]['display_name']} fantes allerede og er brukt"
    if len(same) > 1:
        raise EditError(f"Flere heter «{full}» – velg riktig person i søket i stedet.")
    ids = [r[0] for r in conn.execute("SELECT employee_id FROM employees WHERE employee_id LIKE 'A%'")]
    n = max([int(i[1:]) for i in ids if i[1:].isdigit()] or [0]) + 1
    eid = f"A{n:04d}"
    conn.execute("INSERT INTO employees (employee_id, source_label, first_name, last_name, display_name, works_at, "
                 "full_name, person_id, origin, is_temp) VALUES (?, 'manuell', ?, ?, ?, 'sf', ?, NULL, 'import', ?)",
                 (eid, first, last, f"{first} {last[:1]}.", full, 1 if temp else 0))
    if temp:
        standard = list(conn.execute("SELECT competency_id, status FROM standard_competencies"))
        conn.executemany("INSERT OR IGNORE INTO competency_rows (full_name, competency_id, status) VALUES (?, ?, ?)",
                         [(full, r[0], r[1]) for r in standard])
        conn.executemany("INSERT OR REPLACE INTO employee_competencies (employee_id, competency_id, status, source) "
                         "VALUES (?, ?, ?, 'standard')", [(eid, r[0], r[1]) for r in standard])
    return eid, f"{first} {last} er lagt til som ny{' vikar med standardkompetansen' if temp else ''}"


def add_extra(conn: sqlite3.Connection, date: dt.date, employee_id: str = "", first: str = "", last: str = "",
              temp: bool = True, start: str = "", end: str = "") -> str:
    """Someone on duty who isn't in turnus or ukeplan (an extra hired for the
    day): recorded as an «Endring i vaktlisten» with own times – so it outlives
    new imports and is logged – and put in «Fleksibel», ready to be dragged."""
    from app import applog, db, hr_import, roster_changes
    try:
        a = domain.parse_clock(start).strftime("%H:%M")
        b = domain.parse_clock(end).strftime("%H:%M")
    except ValueError:
        raise EditError("Skriv når personen er på jobb, f.eks. 8 og 1530.") from None
    if a == b:
        raise EditError("Fra og til kan ikke være like.")
    first, last = first.strip(), last.strip()
    on_duty = {**planner.utpost_shifts(conn, date), **planner.day_shifts(conn, date)}
    with conn:
        if employee_id:
            row = conn.execute("SELECT display_name FROM employees WHERE employee_id = ?", (employee_id,)).fetchone()
            if row is None:
                raise EditError("Fant ikke personen – velg fra listen.")
            eid, who = employee_id, row["display_name"]
        else:
            if not first or not last:
                raise EditError("Skriv både fornavn og etternavn – da kjennes personen igjen i neste turnus eller ukeplan.")
            eid, who = _new_person(conn, first, last, temp)
            if eid not in on_duty:
                applog.log(conn, "vaktliste", f"Ny person lagt til fra planen: {first} {last}"
                                              f"{' (vikar, standardkompetanse)' if temp else ''}.")
        if eid in on_duty:                             # R37 sweep: never overwrite someone's shift from here
            s = on_duty[eid]
            raise EditError(f"{_name(conn, eid)} er allerede på jobb {plangrid.short(s['start'])}–"
                            f"{plangrid.short(s['end'])}. Endre vakten under Endringer i vaktlisten.")
    with conn:                                         # undo takes the shift away again (R37 sweep)
        _remember(conn, date, f"{_name(conn, eid)} lagt til som ekstra", extra=eid)
    if db.is_demo():                                   # the demo roster is generated: write the day directly
        with conn:
            conn.execute("INSERT OR REPLACE INTO roster (date, employee_id, shift_code, start_override, end_override, "
                         "category_override, source) VALUES (?, ?, 'MAN', ?, ?, ?, 'manuell')",
                         (date.isoformat(), eid, a, b, hr_import.suggest_category(a, b)))
    else:
        try:
            roster_changes.save(conn, {"employee_id": eid, "date": date.isoformat(), "kind": "tid",
                                       "start": a, "end": b, "note": "Ekstra – lagt til fra planen"})
        except roster_changes.Invalid as error:
            raise EditError(str(error)) from None
        hr_import.rebuild(conn)
    name = _name(conn, eid)
    with conn:
        adhoc = planner.plan_structure(conn)["adhoc"]
        spans = plangrid.spans_of(conn, date, eid)    # one row per half, as the planner writes them
        planned = adhoc and spans and conn.execute("SELECT 1 FROM assignments WHERE plan_date = ? LIMIT 1",
                                                   (date.isoformat(),)).fetchone()
        if planned:
            conn.execute("DELETE FROM assignments WHERE plan_date = ? AND employee_id = ?", (date.isoformat(), eid))
            conn.executemany("INSERT INTO assignments (plan_date, employee_id, function_id, start, end, locked, source) "
                             "VALUES (?, ?, ?, ?, ?, 0, 'manuell')",
                             [(date.isoformat(), eid, adhoc, x.strftime("%H:%M"), y.strftime("%H:%M"))
                              for x, y in sorted(spans.values())])
            planner.plan_ansvar(conn, date)          # an extra may close a gap in the ansvarsvakt
        _touched(conn, date)
    where = ("står i Fleksibel – dra personen dit de trengs" if planned
             else "kommer med når planen for dagen lages" if spans
             else "står på vaktlisten (vaktgruppen planlegges ikke i rutenettet)")
    return (f"{who}. {name} er på jobb {plangrid.short(a)}–{plangrid.short(b)} og {where}. "
            "Vakten fjernes under Endringer i vaktlisten.")


# ------------------------------------------------------------------ own hours (R41)
def own_hours(conn: sqlite3.Connection, date: dt.date) -> set[str]:
    """People whose hours that day were set by a manager («Endre arbeidstid»
    or Endringer i vaktlisten → Egen tid)."""
    from app import db
    d = date.isoformat()
    if db.is_demo():
        return {r[0] for r in conn.execute("SELECT employee_id FROM roster WHERE date = ? AND source = 'manuell'", (d,))}
    return {r[0] for r in conn.execute("SELECT employee_id FROM roster_overrides WHERE date = ? AND kind = 'tid'", (d,))}


def _fit_to(conn: sqlite3.Connection, date: dt.date, employee_id: str, shift: dict) -> None:
    """Cut the person's placements and ansvarsvakt holds to `shift` (one wholly
    outside goes). Call inside a transaction."""
    from app.hr_import import _spans
    for table, key in (("assignments", "assignment_id"), ("ansvar_assignments", "rowid")):
        for a in conn.execute(f"SELECT {key} AS k, start, end FROM {table} WHERE plan_date = ? AND employee_id = ?",
                              (date.isoformat(), employee_id)).fetchall():
            (x, y), (s, e) = _spans(date, a["start"], a["end"], shift)
            lo, hi = max(x, s), min(y, e)
            if lo >= hi:
                conn.execute(f"DELETE FROM {table} WHERE {key} = ?", (a["k"],))
            elif (lo, hi) != (x, y):
                conn.execute(f"UPDATE {table} SET start = ?, end = ? WHERE {key} = ?",
                             (f"{lo:%H:%M}", f"{hi:%H:%M}", a["k"]))


def set_hours(conn: sqlite3.Connection, date: dt.date, employee_id: str, start: str = "", end: str = "",
              reset: bool = False) -> str:
    """«Endre arbeidstid»: the person works other hours this day than turnus
    and ukeplan say (a swap, went home early, the app read something wrong).
    Stored as an «Endring i vaktlisten» with own times – the shift code is
    kept – so it outlives imports and is logged. The plan follows: placements
    outside the new hours are cut, new hours wait in Fleksibel. `reset` goes
    back to the hours from turnus/ukeplan. Undoable."""
    from app import applog, db, hr_import, roster_changes
    on_duty = {**planner.utpost_shifts(conn, date), **planner.day_shifts(conn, date)}
    shift = on_duty.get(employee_id)
    if shift is None:
        raise EditError("Personen er ikke på vakt denne dagen – bruk «Legg til en ekstra på vakt».")
    name, d = _name(conn, employee_id), date.isoformat()
    was = f"{plangrid.short(shift['start'])}–{plangrid.short(shift['end'])}"
    if reset:
        if employee_id not in own_hours(conn, date):
            raise EditError(f"{name} har ingen endret arbeidstid denne dagen.")
    else:
        try:
            a = domain.parse_clock(start).strftime("%H:%M")
            b = domain.parse_clock(end).strftime("%H:%M")
        except ValueError:
            raise EditError("Skriv fra og til som klokkeslett, f.eks. 7 og 12 eller 0730 og 1530.") from None
        if a == b:
            raise EditError("Fra og til kan ikke være like.")
        if (a, b) == (shift["start"], shift["end"]):
            return f"{name} arbeider allerede {was}."
        new = {"start": a, "end": b, "category": hr_import.suggest_category(a, b)}
    demo_row = conn.execute("SELECT * FROM roster WHERE date = ? AND employee_id = ?", (d, employee_id)).fetchone()
    old_override = conn.execute("SELECT * FROM roster_overrides WHERE date = ? AND employee_id = ?",
                                (d, employee_id)).fetchone()
    with conn:
        _remember(conn, date, f"Arbeidstid for {name}",       # undo puts the roster back too
                  hours={"employee_id": employee_id, "roster": dict(demo_row) if demo_row else None,
                         "override": dict(old_override) if old_override else None})
        if not reset:
            _fit_to(conn, date, employee_id, new)       # before the rebuild: nothing left for it to fix
    try:
        if db.is_demo():
            with conn:
                if reset:
                    conn.execute("UPDATE roster SET start_override = NULL, end_override = NULL, "
                                 "category_override = NULL, source = NULL WHERE date = ? AND employee_id = ?",
                                 (d, employee_id))
                else:
                    category = new["category"] if new["category"] != shift["category"] else None
                    conn.execute("UPDATE roster SET start_override = ?, end_override = ?, category_override = ?, "
                                 "source = 'manuell' WHERE date = ? AND employee_id = ?",
                                 (a, b, category, d, employee_id))
        else:
            if reset:
                roster_changes.remove(conn, employee_id, d)
            else:
                code = demo_row["shift_code"] if demo_row else ""
                roster_changes.save(conn, {"employee_id": employee_id, "date": d, "kind": "tid", "start": a,
                                           "end": b, "keep_code": code,
                                           "note": f"Endret i planen (var {was})"})
            hr_import.rebuild(conn)
    except roster_changes.Invalid as error:
        raise EditError(str(error)) from None
    now = {**planner.utpost_shifts(conn, date), **planner.day_shifts(conn, date)}.get(employee_id)
    added = False
    with conn:
        if now is not None:
            _fit_to(conn, date, employee_id, now)
            added = _fill_with_fleksibel(conn, date, employee_id)
        planner.plan_ansvar(conn, date)
        _touched(conn, date)
    hours = f"{plangrid.short(now['start'])}–{plangrid.short(now['end'])}" if now else "ikke på vakt"
    text = (f"{name} arbeider igjen {hours} som i vaktlisten" if reset
            else f"{name} arbeider {hours} (var {was})")
    return (text + (" – den nye tiden står i Fleksibel" if added else "") + ". "
            + ("" if db.is_demo() else "Lagret som endring i vaktlisten – går foran turnus og ukeplan."))


def _fill_with_fleksibel(conn: sqlite3.Connection, date: dt.date, employee_id: str) -> bool:
    """Hours of the person's shift with no placement go to Fleksibel – if the
    day has a plan and the shift group is planned. Returns whether any did."""
    d = date.isoformat()
    adhoc = planner.plan_structure(conn)["adhoc"]
    if not adhoc or not conn.execute("SELECT 1 FROM assignments WHERE plan_date = ? LIMIT 1", (d,)).fetchone():
        return False
    shift = planner.day_shifts(conn, date).get(employee_id)
    if shift is None or shift["category"] not in service.planned_categories(conn, date):
        return False
    from app.hr_import import _spans
    have = sorted(_spans(date, r["start"], r["end"], shift)[0] for r in conn.execute(
        "SELECT start, end FROM assignments WHERE plan_date = ? AND employee_id = ?", (d, employee_id)))
    added = False
    for x, y in sorted(plangrid.spans_of(conn, date, employee_id).values()):
        cursor = x
        for a, b in have + [(y, y)]:
            if a > cursor and cursor < y:
                gap_end = min(a, y)
                conn.execute("INSERT INTO assignments (plan_date, employee_id, function_id, start, end, locked, source) "
                             "VALUES (?, ?, ?, ?, ?, 0, 'manuell')", (d, employee_id, adhoc,
                                                                      f"{cursor:%H:%M}", f"{gap_end:%H:%M}"))
                added = True
            cursor = max(cursor, b)
    return added


# ------------------------------------------------------------------ utposter (R37)
def _utpost(conn: sqlite3.Connection, function_id: str) -> sqlite3.Row:
    fn = conn.execute("SELECT * FROM functions WHERE function_id = ? AND zone_id = 'utpost'", (function_id,)).fetchone()
    if fn is None:
        raise EditError("Ukjent utpost.")
    return fn


def place_utpost(conn: sqlite3.Connection, date: dt.date, employee_id: str, target: str) -> str:
    """Someone on an utpost shift code onto an utpost for the whole shift – or
    back to «Fleksibel – utposter» (target «utpost-pool»)."""
    shift = planner.utpost_shifts(conn, date).get(employee_id)
    if shift is None:
        raise EditError("Personen har ikke en utpostvakt denne dagen.")
    if not conn.execute("SELECT 1 FROM plan_days WHERE plan_date = ?", (date.isoformat(),)).fetchone():
        raise EditError("Lag planen for dagen først.")
    name = _name(conn, employee_id)
    label = "Fleksibel – utposter" if target == "utpost-pool" else _utpost(conn, target)["name"]
    with conn:
        _remember(conn, date, f"{name} til {label}")
        conn.execute("DELETE FROM assignments WHERE plan_date = ? AND employee_id = ?", (date.isoformat(), employee_id))
        if target != "utpost-pool":
            conn.execute("INSERT INTO assignments (plan_date, employee_id, function_id, start, end, locked, source) "
                         "VALUES (?, ?, ?, ?, ?, 1, 'manuell')",
                         (date.isoformat(), employee_id, target, shift["start"], shift["end"]))
        _touched(conn, date)
    return f"{name} er satt på {label.rstrip('.')}."


def set_oncall(conn: sqlite3.Connection, date: dt.date, employee_id: str, function_id: str) -> str:
    """☎: the person stays where they are, and can be called to the utpost
    the whole shift (empty function_id: no longer)."""
    name = _name(conn, employee_id)
    on_duty = set(planner.day_shifts(conn, date)) | set(planner.utpost_shifts(conn, date))
    if employee_id not in on_duty:
        raise EditError(f"{name} er ikke på jobb denne dagen.")
    with conn:
        if function_id:
            fn = _utpost(conn, function_id)
            _remember(conn, date, f"{name} kan tilkalles til {fn['name']}")
            conn.execute("INSERT OR REPLACE INTO oncall (plan_date, employee_id, function_id) VALUES (?, ?, ?)",
                         (date.isoformat(), employee_id, function_id))
            text = f"{name} forblir i tildelt funksjon og kan tilkalles til {fn['name']} (☎)."
        else:
            _remember(conn, date, f"{name} kan ikke lenger tilkalles")
            conn.execute("DELETE FROM oncall WHERE plan_date = ? AND employee_id = ?", (date.isoformat(), employee_id))
            text = f"{name} kan ikke lenger tilkalles til en utpost."
        _touched(conn, date)
    return text
