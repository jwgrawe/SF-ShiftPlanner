"""The ansvarsvakt (R26, D131): one person at a time is responsible, from the
first shift of the day to the last one ends – through the night on
weekdays, until closing on weekends.

It is a marking, not a function: the person holding it works their ordinary
function too, and the plan shows them in red. It stays in ren sone (R29):
only someone placed in ren sone at that moment can hold it, and it moves
on when they leave ren (e.g. Arbeidsbord → uren at 18:00) – to whoever stays
in ren longest (Kontrollsone, Sterrad). Only when nobody qualified is in ren
(nights, weekends: everyone ad hoc) can someone without a ren placement
hold it. «Ren sone» is the zone of the Driftskoordinator's function. By day the driftskoordinator
(DK/DKK shift code) holds it – when a DK is working, nobody else needs to.
Otherwise anyone with the «Ansvarsvakt» (or «Driftskoordinator») competency
can. The day is covered as a chain: at each point the one who stays longest
takes over, so there are as few handovers as possible (15–22 is one person,
not two). Ties go to whoever has held it least lately. Mellomvakt never
holds it. What can't be covered is a gap, and the plan says so – with whom
to ask to start earlier or stay longer.

Nothing here knows SF's codes: the lead codes come from the Driftskoordinator
function, the competencies from the data.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import sqlite3

from app import domain

COMPETENCIES = ("ansvarsvakt", "driftskoordinator")
HISTORY_DAYS = 28
SUGGEST_WITHIN = dt.timedelta(hours=3)  # «starts/ends close to the gap»


def lead_codes(conn: sqlite3.Connection) -> set[str]:
    """Shift codes that make the person the day's driftskoordinator."""
    codes: set[str] = set()
    for row in conn.execute("SELECT lead_codes FROM functions WHERE COALESCE(lead_codes, '') <> ''"):
        codes |= set(row[0].split(";")) - {""}
    return codes


def eligible(conn: sqlite3.Connection) -> set[str]:
    """Everyone who may hold the ansvarsvakt (by competency)."""
    marks = ",".join("?" for _ in COMPETENCIES)
    return {r[0] for r in conn.execute(
        f"SELECT DISTINCT employee_id FROM employee_competencies WHERE status = 'qualified' "
        f"AND competency_id IN ({marks})", COMPETENCIES)}


def spans(date: dt.date, shifts: dict[str, dict]) -> dict[str, tuple[dt.datetime, dt.datetime]]:
    """employee_id -> (start, end) as datetimes; a night ends the next morning."""
    out = {}
    for e, shift in shifts.items():
        start = dt.datetime.combine(date, domain.parse_time(shift["start"]))
        end = dt.datetime.combine(date, domain.parse_time(shift["end"]))
        if end <= start:
            end += dt.timedelta(days=1)
        out[e] = (start, end)
    return out


def window(spans_: dict) -> tuple[dt.datetime, dt.datetime] | None:
    """From the first start to the last end: the ansvarsvakt is needed while
    anyone is working (R26 – «every hour of every shift type»)."""
    if not spans_:
        return None
    return min(s for s, _ in spans_.values()), max(e for _, e in spans_.values())


def recent_holds(conn: sqlite3.Connection, date: dt.date) -> dict[str, int]:
    first = (date - dt.timedelta(days=HISTORY_DAYS)).isoformat()
    return {r[0]: r[1] for r in conn.execute(
        "SELECT employee_id, COUNT(DISTINCT plan_date) FROM ansvar_assignments "
        "WHERE plan_date >= ? AND plan_date < ? GROUP BY employee_id", (first, date.isoformat()))}


def lead_zone(conn: sqlite3.Connection) -> str | None:
    """The zone the ansvarsvakt stays in: that of the function a lead code
    leads to (the Driftskoordinator's – ren sone)."""
    row = conn.execute("SELECT zone_id FROM functions WHERE COALESCE(lead_codes, '') <> '' LIMIT 1").fetchone()
    return row[0] if row else None


def placements_of(conn: sqlite3.Connection, date: dt.date) -> dict[str, list]:
    """employee -> [(start, end, zone)] from the day's plan."""
    out: dict[str, list] = {}
    from app import planner
    night = {e for e, s in planner.day_shifts(conn, date).items() if s["category"] == "nattevakt"}
    for r in conn.execute("""SELECT a.employee_id, a.start, a.end, f.zone_id FROM assignments a
                             JOIN functions f ON f.function_id = a.function_id WHERE a.plan_date = ?""",
                          (date.isoformat(),)):
        a = dt.datetime.combine(date, domain.parse_time(r["start"]))
        if a.time() < domain.OPERATIONAL_DAY_START and (r["employee_id"] in night or a.time() < dt.time(5)):
            a += dt.timedelta(days=1)                # after midnight – not an early day shift (R37 sweep)
        b = dt.datetime.combine(date, domain.parse_time(r["end"]))
        if b <= a:
            b += dt.timedelta(days=1)
        out.setdefault(r["employee_id"], []).append((a, b, r["zone_id"]))
    for segs in out.values():
        segs.sort()
    return out


def chain(conn: sqlite3.Connection, date: dt.date, shifts: dict[str, dict],
          fixed: list[tuple[str, dt.datetime, dt.datetime]] = (),
          placements: dict[str, list] | None = None, prefer: set | None = None) -> tuple[list, list]:
    """Who holds the ansvarsvakt when: ([(employee, start, end)], [(gap start, gap end)]).
    `shifts` is planner.day_shifts(); `fixed` are locked holds kept as they are;
    `placements` (placements_of) keeps it in ren sone – without them (no plan
    yet) anyone on duty can hold it."""
    s = spans(date, shifts)
    win = window(s)
    if win is None:
        return [], []
    leads = lead_codes(conn)
    can = eligible(conn) | {e for e, shift in shifts.items() if shift["code"] in leads}
    from app import service
    groups = service.ansvar_groups(conn)                  # not Mellomvakt (R26, D147)
    candidates = {e: span for e, span in s.items()
                  if e in can and (shifts[e]["category"] in groups or shifts[e]["code"] in leads)}
    holds = recent_holds(conn, date)
    date_str = date.isoformat()
    ren = lead_zone(conn) if placements is not None else None
    prefer = prefer or set()
    placements = placements or {}

    def tie(e: str) -> str:
        return hashlib.sha1(f"ansvar|{date_str}|{e}".encode()).hexdigest()

    def in_ren_until(e: str, at: dt.datetime) -> dt.datetime | None:
        """End of the person's unbroken stretch in ren sone from `at`, or None."""
        until = None
        for a, b, zone in placements.get(e, []):
            if zone != ren:
                if until is not None and a <= until:
                    break
                continue
            if until is None and a <= at < b:
                until = b
            elif until is not None and a == until:
                until = b
        return until

    def free_until(e: str, at: dt.datetime) -> dt.datetime | None:
        """On duty at `at` without a place in the plan (ad hoc): until when."""
        segs = placements.get(e, [])
        if any(a <= at < b and zone not in (None, "adhoc") for a, b, zone in segs):
            return None
        later = [a for a, b, zone in segs if a > at and zone not in (None, "adhoc")]
        return min([*later, candidates[e][1]])

    def best(at: dt.datetime) -> tuple[str, dt.datetime] | None:
        here = [e for e, (a, b) in candidates.items() if a <= at < b]
        if ren is None:
            options = [(e, candidates[e][1]) for e in here]
        else:
            options = [(e, u) for e in here if (u := in_ren_until(e, at))]
            if not options:                          # nobody qualified in ren: someone ad hoc may (R29)
                options = [(e, u) for e in here if (u := free_until(e, at))]
        if not options:
            return None
        return min(options, key=lambda o: (shifts[o[0]]["code"] not in leads,     # the DK first
                                           o[0] not in prefer,                    # the one the plan chose (R29)
                                           -o[1].timestamp(),                     # stays longest
                                           holds.get(o[0], 0), tie(o[0])))        # held it least

    events = sorted({t for a, b in candidates.values() for t in (a, b)}
                    | {t for segs in placements.values() for a, b, _ in segs for t in (a, b)})
    held, gaps = [], []
    fixed = sorted(fixed, key=lambda f: f[1])
    at, end = win
    while at < end:
        lock = next((f for f in fixed if f[1] <= at < f[2]), None)
        if lock:
            held.append(lock)
            at = lock[2]
            continue
        next_lock = min((f[1] for f in fixed if f[1] > at), default=end)
        found = best(at)
        if found is None:
            until = min([t for t in events if t > at] + [next_lock, end])
            if gaps and gaps[-1][1] == at:
                gaps[-1] = (gaps[-1][0], until)
            else:
                gaps.append((at, until))
            at = until
            continue
        e, until = found
        stop = min(until, next_lock, end)
        if held and held[-1][0] == e and held[-1][2] == at and held[-1] not in fixed:
            held[-1] = (e, held[-1][1], stop)                # same person, one stretch
            # (a locked hold stays as it is: it is saved apart from the rest)
        else:
            held.append((e, at, stop))
        at = stop
    return held, gaps


def stored(conn: sqlite3.Connection, date: dt.date) -> list[dict]:
    """The day's holds as saved with the plan."""
    out = []
    for r in conn.execute(
            """SELECT a.*, e.display_name FROM ansvar_assignments a
               JOIN employees e ON e.employee_id = a.employee_id
               WHERE a.plan_date = ? ORDER BY a.start < '07:00', a.start""", (date.isoformat(),)):
        out.append(dict(r))
    return out


def gaps(conn: sqlite3.Connection, date: dt.date, shifts: dict[str, dict]) -> list[tuple]:
    """Stretches of the day nobody holds, from what is saved."""
    s = spans(date, shifts)
    win = window(s)
    if win is None:
        return []
    covered = []
    for r in stored(conn, date):
        a = dt.datetime.combine(date, domain.parse_time(r["start"]))
        b = dt.datetime.combine(date, domain.parse_time(r["end"]))
        if a < win[0]:                         # after midnight: the next morning
            a += dt.timedelta(days=1)
        if b <= a:
            b += dt.timedelta(days=1)
        covered.append((a, b))
    out, at = [], win[0]
    for a, b in sorted(covered):
        if a > at:
            out.append((at, a))
        at = max(at, b)
    if at < win[1]:
        out.append((at, win[1]))
    return out


def suggestions(conn: sqlite3.Connection, date: dt.date, shifts: dict[str, dict],
                gap: tuple[dt.datetime, dt.datetime]) -> list[str]:
    """Whom to ask for a gap (R26, Q5): eligible people whose shift ends just
    before it or starts just after – or who are on duty but don't hold it
    (mellomvakt)."""
    s = spans(date, shifts)
    leads = lead_codes(conn)
    can = eligible(conn) | {e for e, shift in shifts.items() if shift["code"] in leads}
    names = {r[0]: r[1] for r in conn.execute("SELECT employee_id, display_name FROM employees")}
    start, end = gap
    found = []
    for e, (a, b) in sorted(s.items(), key=lambda kv: kv[1]):
        if e not in can:
            continue
        name = names.get(e, e)
        if a <= start and b >= end:
            found.append(f"{name} ({shifts[e]['category']}, på jobb {a:%H:%M}–{b:%H:%M})")
        elif start - SUGGEST_WITHIN <= b <= start:
            found.append(f"{name} (slutter {b:%H:%M})")
        elif end <= a <= end + SUGGEST_WITHIN:
            found.append(f"{name} (begynner {a:%H:%M})")
        elif a < end and b > start:
            found.append(f"{name} (på jobb {a:%H:%M}–{b:%H:%M})")
    return found


def describe_gap(conn: sqlite3.Connection, date: dt.date, shifts: dict[str, dict], gap) -> str:
    who = suggestions(conn, date, shifts, gap)
    ask = (" – spør " + " eller ".join(who[:3]) if who
           else " – ingen med ansvarsvakt-kompetanse er på jobb i nærheten")
    return f"Ingen ansvarsvakt {gap[0]:%H:%M}–{gap[1]:%H:%M}{ask}."
