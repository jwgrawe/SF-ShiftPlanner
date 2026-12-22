"""Plan suggestion, v2: an hour-by-hour filler with the zone swap and
heavy-work balancing.

Day by day, in order, so each day sees the days planned before it. It
respects:

- the eligibility formula (competency + preferences + restrictions + works_at),
- roster presence per block (shift codes cut at each category's rotation time),
- U-coded roster days (excluded from SF planning, D55),
- roster days held out by a title or code rule (D87/D103) and F3-shortened shifts (D92),
- full-day absences,
- shift codes that lead to a function (DK/DKK → DK/ansvarsvakt, D41),
- the zone swap (D107): at the rotation point the people on one side of a
  swap rule (uren sone) move to the other (arbeidsbord) and that side's
  people take their place. Whoever can't go across (competency, fritak)
  stays where they were; checks.py points it out,
- continuity: someone on a function outside the swap keeps it after the
  rotation point while it is still needed (Kontrollsone, Sterrad, DK, steril),
- heavy work (D110): the weekly cap on full-intensity days is hard – broken
  only when nobody else can do it, and then warned (D53); the weekly target
  is soft; within that, heavy work goes to whoever has the fewest weighted
  heavy hours in the «utjevningsvindu» (default 28 days), light work to the
  most exposed,
- locked assignments: regeneration plans around them and never touches them (D22),
- shift groups marked «kun ansvarsvakt» (nights, weekends) get no functions,
  and a function «fordeles etter behov» in a group is not named there (D131),
- the ansvarsvakt is planned afterwards as a chain on top of the plan (ansvar.py).

Order of preference when picking someone: the lead code, the weekly cap, the
swap and continuity (structure), the weekly target, then the balance.

Nothing department-specific is written here (D109): fill order, lead codes,
zone remainders and swap rules all come from the data.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import sqlite3
from collections import Counter, defaultdict

from app import ansvar, contingency, domain, exposure, service

def segment_hours(segment: domain.Segment) -> list[int]:
    hours, cursor = [], segment.start
    while cursor < segment.end:
        hours.append(cursor.hour)
        cursor += dt.timedelta(hours=1)
    return hours


def load_demand(conn: sqlite3.Connection, day_type: str):
    required: dict[str, dict[int, int]] = defaultdict(dict)
    zone_total: dict[str, dict[int, int]] = defaultdict(dict)
    for row in conn.execute(
        "SELECT * FROM staffing_demand WHERE day_type = ? AND category = 'normal'", (day_type,)
    ):
        if row["row_type"] == "function":
            required[row["function_ids"]][row["hour"]] = row["required"]
        elif row["row_type"] == "function_group":
            # Combined demand (Q20) is booked on the group's first member.
            required[row["function_ids"].split(";")[0]][row["hour"]] = row["required"]
        elif row["row_type"] == "zone_total":
            zone_total[row["zone_id"]][row["hour"]] = row["required"]
    return required, zone_total


WEEKDAY_GROUPS = ("tidligvakt", "mellomvakt", "senvakt")


def weekday_group(start: str, end: str) -> str:
    """Which group a helgevakt shift counts as on a weekday (R43), from its
    hours: 08–16 is a Dagvakt, 10–18 a Mellomvakt (it spans the two), 14–22
    an Aftenvakt. Nights stay nights."""
    a, b = (domain.parse_time(t) for t in (start, end))
    m_a, m_b = a.hour * 60 + a.minute, b.hour * 60 + b.minute
    if m_b <= m_a or m_a >= 21 * 60:
        return "nattevakt"
    if m_a < 12 * 60:
        return "tidligvakt" if m_b <= 16 * 60 else "mellomvakt"
    return "mellomvakt" if m_a < 13 * 60 else "senvakt"


def day_shifts(conn: sqlite3.Connection, date: dt.date) -> dict[str, dict]:
    """employee_id -> {code, start, end, category} for everyone SF can plan
    that day. Left out: U-coded days (D55), full-day absences, and roster days
    held out by a job-title rule (D87). `end` honours an F3 short day (D92)."""
    date_str = date.isoformat()
    weekday = domain.day_kind(date) == "weekday"
    absent = {
        row["employee_id"]
        for row in conn.execute(
            "SELECT employee_id FROM absences WHERE date = ? AND (start IS NULL OR start = '')",
            (date_str,),
        )
    }
    partial = defaultdict(list)
    for row in conn.execute(
        "SELECT employee_id, start, end FROM absences WHERE date = ? AND start IS NOT NULL AND start <> ''",
        (date_str,),
    ):
        partial[row["employee_id"]].append((row["start"], row["end"]))
    shifts = {}
    for row in conn.execute(
        """SELECT r.employee_id, r.shift_code, r.hold, r.end_override,
                  COALESCE(r.start_override, s.start) AS start, s.end,
                  COALESCE(r.category_override, s.category) AS category,
                  s.utpost_code, s.weekday_category FROM roster r
           JOIN shift_codes s ON s.code = r.shift_code WHERE r.date = ?""",
        (date_str,),
    ):
        if row["utpost_code"] == "yes" or row["employee_id"] in absent or row["hold"]:
            continue
        start, end = row["start"], row["end_override"] or row["end"]
        if row["employee_id"] in partial:
            start, end = _without_absences(date, start, end, partial[row["employee_id"]])
            if start is None:
                continue                                    # away the whole shift
        category = row["category"]
        if category == "helgevakt" and weekday:
            # R43: an H code on a weekday (julaften, nyttårsaften …) is planned
            # like any shift, in the group its hours (or Vaktkoder) say.
            category = row["weekday_category"] or weekday_group(row["start"], row["end_override"] or row["end"])
        shifts[row["employee_id"]] = {
            "code": row["shift_code"], "start": start, "end": end, "category": category,
        }
    return shifts


def _without_absences(date: dt.date, start: str, end: str, away: list[tuple[str, str]]):
    """The shift shortened by absences at its start or end (R29: «borte
    14–15» on a 07–15 shift → 07–14). An absence in the middle leaves the
    shift as it is here – the placements around it are split instead."""
    a = dt.datetime.combine(date, domain.parse_time(start))
    b = dt.datetime.combine(date, domain.parse_time(end))
    if b <= a:
        b += dt.timedelta(days=1)
    for x_str, y_str in sorted(away):
        x = dt.datetime.combine(date, domain.parse_time(x_str))
        y = dt.datetime.combine(date, domain.parse_time(y_str))
        if x < a - dt.timedelta(hours=12):                # after midnight on a night shift
            x += dt.timedelta(days=1)
        if y <= x:
            y += dt.timedelta(days=1)
        if x <= a and y >= b:
            return None, None
        if x <= a < y:
            a = y
        elif x < b <= y:
            b = x
    return a.strftime("%H:%M"), b.strftime("%H:%M")


def day_roster(conn: sqlite3.Connection, date: dt.date) -> dict[str, str]:
    """employee_id -> shift_code for everyone SF can plan that day."""
    return {employee_id: shift["code"] for employee_id, shift in day_shifts(conn, date).items()}


def utposts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """The utposter (R37): placed by hand only – the planner never uses them
    (they are kept inactive for planning until utposter are planned, D39)."""
    return list(conn.execute("SELECT * FROM functions WHERE zone_id = 'utpost' ORDER BY sort_order"))


def utpost_shifts(conn: sqlite3.Connection, date: dt.date) -> dict[str, dict]:
    """People on an utpost shift code that day (not held, not away all day):
    outside the plan, placed on an utpost by hand (R37)."""
    d = date.isoformat()
    absent = {r[0] for r in conn.execute(
        "SELECT employee_id FROM absences WHERE date = ? AND (start IS NULL OR start = '')", (d,))}
    return {r["employee_id"]: {"code": r["shift_code"], "start": r["start"], "end": r["end"],
                               "category": r["category"]}
            for r in conn.execute(
                """SELECT r.employee_id, r.shift_code, COALESCE(r.start_override, s.start) AS start,
                          COALESCE(r.end_override, s.end) AS end,
                          COALESCE(r.category_override, s.category) AS category FROM roster r
                   JOIN shift_codes s ON s.code = r.shift_code
                   WHERE r.date = ? AND r.hold IS NULL AND s.utpost_code = 'yes'
                     AND COALESCE(r.start_override, s.start) <> ''""", (d,))
            if r["employee_id"] not in absent}


def plan_structure(conn: sqlite3.Connection) -> dict:
    """What the department's data says about filling a day (D109)."""
    functions = list(conn.execute(
        "SELECT * FROM functions WHERE active = 'yes' ORDER BY sort_order"))
    zone_order = [r[0] for r in conn.execute("SELECT zone_id FROM zones ORDER BY sort_order")]
    total_zones = {r[0] for r in conn.execute(
        "SELECT DISTINCT zone_id FROM staffing_demand WHERE row_type = 'zone_total' "
        "AND category = 'normal' AND zone_id IS NOT NULL")}
    # The department's rest (Arbeidsbord) is explicit – staffing_mode «rest»
    # (R29): everyone not needed elsewhere goes there, and a «totalt» for its
    # zone is only a minimum. A zone with a «totalt» and a «remainder» post
    # (uren/steril produksjon) fills that post up to the total.
    rest = next((f["function_id"] for f in functions if f["staffing_mode"] == "rest"), None)
    zone_fill = {}
    for zone in zone_order:
        if zone in total_zones:
            fill = next((f["function_id"] for f in functions if f["zone_id"] == zone
                         and f["staffing_mode"] in ("remainder", "adhoc_zone")), None)
            if fill:
                zone_fill[zone] = fill
    remainder = rest or next((f["function_id"] for f in functions if f["staffing_mode"] == "remainder"
                              and f["zone_id"] not in zone_fill), None)
    return {
        "zone_of": {f["function_id"]: f["zone_id"] for f in functions},
        "fill_order": [f["function_id"] for f in sorted(
            (f for f in functions if f["fill_priority"] is not None),
            key=lambda f: f["fill_priority"])],
        "lead_codes": {f["function_id"]: set((f["lead_codes"] or "").split(";")) - {""}
                       for f in functions},
        "zone_fill": zone_fill,
        "remainder": remainder,
        "adhoc": next((f["function_id"] for f in functions if f["staffing_mode"] == "adhoc"), None),
    }


def swap_maps(conn: sqlite3.Connection) -> tuple[dict, dict, set]:
    """(leave_to, pulls, on_swap) from the active swap rules: side-A function
    -> where its people go; function -> whose people it draws first; every
    function in a swap."""
    leave_to: dict[str, set[str]] = defaultdict(set)
    pulls: dict[str, set[str]] = defaultdict(set)
    on_swap: set[str] = set()
    for swap in service.rotation_swaps(conn):
        for f in swap["a"]:
            leave_to[f] |= swap["b"]
            pulls[f] |= swap["b"]
        for f in swap["b"]:
            pulls[f] |= swap["a"]
        on_swap |= swap["a"] | swap["b"]
    return leave_to, pulls, on_swap


def plan_out_of_date(conn: sqlite3.Connection, date: dt.date) -> bool:
    """Does the day's plan no longer match the roster? (someone placed who
    isn't on duty or outside their hours, or someone on duty not placed)"""
    shifts = {**utpost_shifts(conn, date), **day_shifts(conn, date)}    # (utpost rows are on duty too – R37)
    planned = service.planned_categories(conn, date)
    placed: set[str] = set()
    for row in conn.execute("SELECT employee_id, start, end FROM assignments WHERE plan_date = ?",
                            (date.isoformat(),)):
        shift = shifts.get(row["employee_id"])
        if shift is None:
            return True
        s_start, s_end = (dt.datetime.combine(date, domain.parse_time(t)) for t in (shift["start"], shift["end"]))
        if s_end <= s_start:
            s_end += dt.timedelta(days=1)
        a, b = (dt.datetime.combine(date, domain.parse_time(t)) for t in (row["start"], row["end"]))
        if b <= a:
            b += dt.timedelta(days=1)
        if a < s_start or b > s_end:
            return True
        placed.add(row["employee_id"])
    expected = {e for e, shift in day_shifts(conn, date).items() if shift["category"] in planned}
    return bool(expected - placed)


def redo_changed_drafts(conn: sqlite3.Connection, today: dt.date, touched: set[str] = frozenset()) -> list[dt.date]:
    """P8 «utkast»: remake unpublished plans from `today` on whose roster
    changed. Locked rows are kept (suggest_day plans around them)."""
    redone = []
    for row in conn.execute("SELECT plan_date FROM plan_days WHERE status <> 'published' AND plan_date >= ? "
                            "ORDER BY plan_date", (today.isoformat(),)).fetchall():
        date = dt.date.fromisoformat(row["plan_date"])
        if row["plan_date"] in touched or plan_out_of_date(conn, date):
            suggest_day(conn, date)
            redone.append(date)
    return redone


ENGINE = "optimal"          # "optimal" (D140) or "greedy" (the step-by-step filler below, the fallback)


def suggest_day(conn: sqlite3.Connection, date: dt.date, source: str = "forslag", fresh: bool = False) -> int:
    """(Re)generate the suggestion for one day. Locked assignments are kept
    and planned around; all other assignments for the day are replaced.
    Returns the number of assignments written (locked ones excluded).

    The optimiser (app.optimiser, D140) when HiGHS (highspy) is installed; otherwise –
    or if it finds no solution – the step-by-step planner.

    By default the new proposal keeps people where the earlier one had them
    unless moving them makes the plan better (D152); `fresh` plans the day as
    if there were no earlier proposal. Locked placements are kept either way."""
    from app import applog, optimiser, problem as problem_mod
    if ENGINE == "optimal" and optimiser.available():
        try:
            day = problem_mod.build(conn, date, fresh=fresh)
            placement = optimiser.solve(day)
            if placement is not None:
                return _write_placement(conn, date, day, placement, source)
            reason = "fant ingen løsning"
        except Exception as error:                  # never leave the managers without a plan
            import traceback
            traceback.print_exc()
            if conn.in_transaction:
                conn.rollback()
            reason = f"{type(error).__name__}: {error}"
        applog.write(conn, "plan", f"Optimeringen virket ikke for {date:%d.%m.%Y} ({reason}) – "
                                   "brukte den trinnvise planleggeren.")
    elif ENGINE == "optimal":                        # never silently (R37 sweep): the editor shows a banner too
        applog.write(conn, "plan", f"Optimeringen (highspy) er ikke installert – {date:%d.%m.%Y} ble planlagt "
                                   "med den trinnvise planleggeren, som ikke følger alle reglene.")
    return suggest_day_greedy(conn, date, source)


def _write_placement(conn: sqlite3.Connection, date: dt.date, day, placement: dict, source: str) -> int:
    """Store an optimiser placement: a row per piece of each half; P5 for
    anyone with nowhere to go; worktables and the ansvarsvakt after."""
    date_str = date.isoformat()
    plan = plan_structure(conn)
    choice = day.choice
    assigned: dict[tuple[str, dt.datetime], str] = {}
    pieces: dict[tuple[str, dt.datetime], dt.datetime] = {}
    locked_tables = {}
    for half in day.halves:
        post = placement.get(half.key)
        person = day.people[half.person]
        if post is None and choice.get("P5") != "ingen":      # nowhere to go (P5, D115)
            if choice.get("P5") == "adhoc":
                post = plan["adhoc"] if plan["adhoc"] in person.eligible else None
            else:
                post = next((f for f in plan["zone_fill"].values() if f in person.eligible), None)
        if post is None:
            continue
        for a, b in half.pieces:
            assigned[(half.person, a)] = post
            pieces[(half.person, a)] = b
            if half.key in day.locked and day.locked[half.key][1]:
                locked_tables[(half.person, a)] = day.locked[half.key][1]
    tables = assign_worktables(conn, date_str, plan["remainder"], assigned, locked_tables, pieces)
    # Every half is written fresh – a locked one too, with its lock, so a lock
    # that no longer lines up with the shift is redrawn to fit it (R37 sweep).
    new_rows = []
    for (e, a), post in sorted(assigned.items()):
        key = (e, next(h.index for h in day.halves if h.person == e and h.start <= a < h.end))
        lock = day.locked.get(key)
        new_rows.append((date_str, e, post, a.strftime("%H:%M"), pieces[(e, a)].strftime("%H:%M"),
                         1 if lock else 0, lock[2] if lock else source, tables.get((e, a))))
    people = list(day.people)
    with conn:
        # keep: the utposter (placed by hand, R37) and locked rows of anyone this plan doesn't cover
        conn.execute(f"DELETE FROM assignments WHERE plan_date = ? AND function_id NOT IN "
                     f"({','.join('?' * len(day.utposts)) or 'NULL'}) AND (locked = 0 OR employee_id IN "
                     f"({','.join('?' * len(people)) or 'NULL'}))", (date_str, *day.utposts, *people))
        row = conn.execute("SELECT status, manually_edited FROM plan_days WHERE plan_date = ?", (date_str,)).fetchone()
        conn.execute(
            "INSERT OR REPLACE INTO plan_days (plan_date, status, generated_at, manually_edited, note) "
            "VALUES (?, ?, ?, ?, COALESCE((SELECT note FROM plan_days WHERE plan_date = ?), ''))",
            (date_str, row["status"] if row else "draft", dt.datetime.now().isoformat(timespec="seconds"),
             row["manually_edited"] if row else 0, date_str))
        conn.executemany(
            "INSERT INTO assignments (plan_date, employee_id, function_id, start, end, locked, source, "
            "worktable_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", new_rows)
        plan_ansvar(conn, date, None, source, prefer=day.holders)
    return len(new_rows)


def suggest_day_greedy(conn: sqlite3.Connection, date: dt.date, source: str = "forslag") -> int:
    """The step-by-step planner (v2, D107–D133) – kept as the fallback when
    HiGHS is missing, and for comparison."""
    date_str = date.isoformat()
    day_type = domain.day_kind(date)
    shifts = day_shifts(conn, date)
    roster = {employee_id: shift["code"] for employee_id, shift in shifts.items()}
    required, zone_total = load_demand(conn, day_type)
    eligibility = service.eligible_functions(conn, date)
    rotations = service.rotation_times(conn)
    plan = plan_structure(conn)
    choice = contingency.values(conn)          # «Avvik og tiltak» (D114)

    def tie(e: str) -> str:
        """Last resort between equals: varies from day to day, so the same
        employee numbers don't always win (D116), yet reproducible."""
        return hashlib.sha1(f"{date_str}|{e}".encode()).hexdigest()
    leave_to, pulls, on_swap = swap_maps(conn)
    # A function whose people some swap draws elsewhere (Arbeidsbord → uren).
    pulls_from = {f: {g for g, sources in pulls.items() if f in sources and g not in leave_to.get(f, ())}
                  for f in on_swap}
    zone_functions: dict[str, list[str]] = defaultdict(list)
    for function_id, zone in plan["zone_of"].items():
        zone_functions[zone].append(function_id)

    planned = service.planned_categories(conn, date)        # not night/weekend (R26)
    shared = service.etter_behov(conn, date)
    plan_all = bool(planned)
    groups: dict[domain.Segment, list[str]] = defaultdict(list)
    for employee_id, shift in shifts.items():
        if shift["category"] not in planned:
            continue
        for segment in domain.shift_segments(
            date, domain.parse_time(shift["start"]), domain.parse_time(shift["end"]),
            rotations.get(shift["category"]),
        ):
            groups[segment].append(employee_id)

    shift_end = {e: max(s.end for s, people in groups.items() if e in people)
                 for e in shifts if any(e in people for people in groups.values())}

    def segment_category(segment: domain.Segment) -> str:
        cats = [shifts[e]["category"] for e in groups[segment]]
        return max(set(cats), key=cats.count) if cats else ""

    # Exposure (D110): weighted heavy hours over the «utjevningsvindu» before
    # this day, and this week's full-intensity days apart from this one.
    rules = exposure.settings(conn)
    wins = exposure.windows(conn)
    window_first, window_last = date - dt.timedelta(days=rules["window_days"]), date - dt.timedelta(days=1)
    history = exposure.ledger(conn, window_first, window_last, wins)
    history_hours = exposure.worked(conn, window_first, window_last)
    group_hours = sum(history_hours.values())
    average_share = sum(history.values()) / group_hours if group_hours else 0.0
    week = exposure.week_occurrences(conn, date - dt.timedelta(days=date.weekday()),
                                     rules["threshold"], exclude=date, wins=wins)
    today_hours: dict[str, float] = defaultdict(float)       # belastningstimer today
    today_worked: dict[str, float] = defaultdict(float)      # hours placed today
    heavy_today: set[str] = set()
    load_cache: dict[tuple, tuple[float, float]] = {}

    def load(function_id: str, start: dt.datetime, end: dt.datetime) -> tuple[float, float]:
        key = (function_id, start, end)
        if key not in load_cache:
            load_cache[key] = exposure.load(wins, function_id, start, end)
        return load_cache[key]

    coverage: dict[str, dict[int, int]] = defaultdict(lambda: defaultdict(int))
    assigned: dict[tuple[str, dt.datetime], str] = {}
    segment_end: dict[tuple[str, dt.datetime], dt.datetime] = {}
    ends: dict[tuple[str, dt.datetime], str] = {}   # (person, end) -> function: the block before

    def register(employee_id: str, segment: domain.Segment, function_id: str) -> None:
        assigned[(employee_id, segment.start)] = function_id
        segment_end[(employee_id, segment.start)] = segment.end
        ends[(employee_id, segment.end)] = function_id
        for hour in segment_hours(segment):
            coverage[function_id][hour] += 1
        weighted, peak = load(function_id, segment.start, segment.end)
        today_hours[employee_id] += weighted
        today_worked[employee_id] += (segment.end - segment.start).total_seconds() / 3600
        if peak >= rules["threshold"]:
            heavy_today.add(employee_id)

    def exposure_key(e: str, function_id: str, segment: domain.Segment) -> tuple:
        """How suitable `e` is for `function_id` from `segment` on, as far as
        heavy work goes: (breaks the weekly cap, passes the weekly target,
        balance). A function outside the swap is counted to the end of the
        shift, since the person keeps it after the rotation point."""
        end = segment.end if function_id in on_swap else shift_end.get(e, segment.end)
        weighted, peak = load(function_id, segment.start, end)
        new_occurrence = peak >= rules["threshold"] and e not in heavy_today
        done = week.get(e, 0)
        # Belastningstimer per hour worked in the window (D118), not the sum:
        # fewer shifts must not mean more heavy work per shift.
        exposed = exposure.share(history.get(e, 0.0) + today_hours[e],
                                 history_hours.get(e, 0.0) + today_worked[e], average_share)
        return (new_occurrence and done >= rules["cap"],
                new_occurrence and done >= rules["target"],
                # Heavy work goes to the least exposed; light work to the most
                # exposed, which keeps the less exposed free for heavy work.
                exposed if weighted > 0 else -exposed)

    # Locked assignments are fixed points: seed coverage from them, plan around.
    locked_keys: set[tuple[str, dt.datetime]] = set()
    locked_tables: dict[tuple[str, dt.datetime], str] = {}
    for row in conn.execute(
        "SELECT * FROM assignments WHERE plan_date = ? AND locked = 1", (date_str,)
    ):
        start = dt.datetime.combine(date, domain.parse_time(row["start"]))
        end = dt.datetime.combine(date, domain.parse_time(row["end"]))
        if end <= start:
            end += dt.timedelta(days=1)
        segment = domain.Segment(start, end)
        register(row["employee_id"], segment, row["function_id"])
        locked_keys.add((row["employee_id"], start))
        if row["worktable_id"]:
            locked_tables[(row["employee_id"], start)] = row["worktable_id"]

    def free_people(segment: domain.Segment) -> list[str]:
        return sorted(e for e in groups[segment] if (e, segment.start) not in assigned)

    # The main shift groups first, then those that bridge them (mellomvakt):
    # a bridging shift fills only what the others leave, instead of claiming
    # an hour at its edge and then keeping its people all shift (R26).
    def fill_rank(segment: domain.Segment) -> tuple:
        return (segment_category(segment) in service.FILL_LAST, segment.start, segment.end)

    main_segments = [s for s in groups if segment_category(s) not in service.FILL_LAST]

    def own_hours(segment: domain.Segment) -> list[int]:
        """The hours a block is staffed for: not those it shares with another
        shift group's block (the handover hour 14–15, when dagvakt and
        aftenvakt are both there). Bridging groups count every hour (R26)."""
        hours = segment_hours(segment)
        if segment_category(segment) in service.FILL_LAST:
            return hours
        cat = segment_category(segment)
        own, cursor = [], segment.start
        for h in hours:
            if not any(t is not segment and segment_category(t) != cat and t.start <= cursor < t.end
                       for t in main_segments):
                own.append(h)
            cursor += dt.timedelta(hours=1)
        return own or hours

    for segment in sorted(groups, key=fill_rank):
        hours = own_hours(segment)

        def short(function_id: str) -> int:
            return max((required.get(function_id, {}).get(h, 0) - coverage[function_id][h]
                        for h in hours), default=0)

        def zone_short(zone: str) -> int:
            return max((zone_total.get(zone, {}).get(h, 0)
                        - sum(coverage[f][h] for f in zone_functions[zone]) for h in hours),
                       default=0)

        prev = {e: ends.get((e, segment.start)) for e in groups[segment]}
        must_leave = {e: leave_to[p] for e, p in prev.items() if p in leave_to}
        stuck = {e for e, targets in must_leave.items()
                 if not targets & eligibility.get(e, set())}

        def continuing(e: str) -> str | None:
            """The function outside the swap that `e` would simply keep."""
            p = prev.get(e)
            if p is None or p in on_swap or p not in eligibility.get(e, set()):
                return None
            if p in plan["fill_order"] and short(p) > 0:
                return p
            if p in plan["zone_fill"].values() and zone_short(plan["zone_of"][p]) > 0:
                return p
            return None

        def rank(e: str, function_id: str) -> int:
            """0 = drawn here by a swap, 1 = new on duty, 2 = free after the
            rotation point, 3 = wanted by a swap elsewhere, 4 = should go
            across instead, 5 = keeps a function outside the swap (steril,
            Kontrollsone …: those don't rotate, so they are taken last)."""
            p = prev.get(e)
            if continuing(e) not in (None, function_id):
                return 5
            if e in must_leave and function_id not in must_leave[e]:
                return 4
            if p is not None and p in pulls.get(function_id, ()):
                return 0
            if p is not None and pulls_from.get(p):
                return 3
            return 1 if p is None else 2

        def order(e: str, function_id: str, segment: domain.Segment, lead: set[str]) -> tuple:
            """Who first: the lead code, then never past the weekly cap unless
            nobody else can, the swap, the weekly target, the exposure balance."""
            over_cap, over_target, balance = exposure_key(e, function_id, segment)
            if choice["P3"] == "maal":             # the weekly target before structure
                return (roster.get(e) not in lead, over_cap, over_target, rank(e, function_id),
                        balance, tie(e))
            return (roster.get(e) not in lead, over_cap, rank(e, function_id), over_target,
                    balance, tie(e))

        def allowed(e: str, function_id: str) -> bool:
            """Candidates the chosen contingency rules rule out entirely."""
            if function_id not in eligibility.get(e, set()):
                return False
            if choice["P1"] == "roter" and rank(e, function_id) == 4:
                return False                        # rotate anyway, leave it short
            if choice["P2"] == "kort" and exposure_key(e, function_id, segment)[0]:
                return False                        # never past the weekly cap
            return True

        def keep(function_id: str, still_short) -> None:
            """Continuity: people already on `function_id` (outside the swap)
            keep it while it is short – unless that breaks the weekly cap."""
            for e in free_people(segment):
                if continuing(e) != function_id or still_short() <= 0:
                    continue
                over_cap, over_target, _ = exposure_key(e, function_id, segment)
                if over_cap or (over_target and choice["P3"] == "maal"):
                    continue
                register(e, segment, function_id)

        # 0) A lead code places its holder on its function (DK/DKK → Driftskoordinator),
        #    whatever the numbers say (R26).
        for function_id, codes in plan["lead_codes"].items():
            for e in free_people(segment):
                if codes and roster.get(e) in codes:
                    register(e, segment, function_id)
        # 0b) Whoever can't cross over stays where they were.
        for e in free_people(segment):
            if e in stuck and prev[e] in eligibility.get(e, set()):
                register(e, segment, prev[e])
        # 1) Demand functions, in the department's fill order: first those
        #    continuing, then the best of the rest.
        category = segment_category(segment)
        for function_id in plan["fill_order"]:
            if (function_id, category) in shared:
                continue                      # shared by the zone, nobody named (R26)
            keep(function_id, lambda f=function_id: short(f))
            needed = short(function_id)
            if needed <= 0:
                continue
            lead = plan["lead_codes"].get(function_id, set())
            candidates = [e for e in free_people(segment) if allowed(e, function_id)]
            candidates.sort(key=lambda e: order(e, function_id, segment, lead))
            for employee_id in candidates[:needed]:
                register(employee_id, segment, function_id)
        # 2) Zone totals -> each zone's own remainder (Produksjon uren/steril).
        for zone, function_id in plan["zone_fill"].items():
            keep(function_id, lambda z=zone: zone_short(z))
            needed = zone_short(zone)
            if needed <= 0:
                continue
            candidates = [e for e in free_people(segment) if allowed(e, function_id)]
            candidates.sort(key=lambda e: order(e, function_id, segment, set()))
            for employee_id in candidates[:needed]:
                register(employee_id, segment, function_id)
        # 3) Everyone left -> the department's remainder (Arbeidsbord, D13/D14).
        #    Not in a group where everything is «etter behov» (D21, D145).
        if plan_all and plan["remainder"]:
            for employee_id in free_people(segment):
                if plan["remainder"] in eligibility.get(employee_id, set()):
                    register(employee_id, segment, plan["remainder"])
        # 4) Anyone still free (e.g. no Arbeidsbord competency): «Ad hoc», a
        #    zone they can work in, or nothing – as chosen (P5, D115).
        if plan_all and choice["P5"] != "ingen":
            for employee_id in free_people(segment):
                if choice["P5"] == "adhoc":
                    fill = plan["adhoc"] if plan["adhoc"] in eligibility.get(employee_id, set()) else None
                else:
                    fill = next((f for f in plan["zone_fill"].values()
                                 if f in eligibility.get(employee_id, set())), None)
                if fill:
                    register(employee_id, segment, fill)
        # 5) Within a zone the only moves are into or out of it (R26): whoever
        #    stays keeps their role – swap roles with a newcomer if need be.
        for zone in plan["zone_fill"]:
            in_zone = set(zone_functions[zone])
            members = [e for e in groups[segment] if assigned.get((e, segment.start)) in in_zone
                       and (e, segment.start) not in locked_keys]
            for e in members:
                want, have = prev.get(e), assigned[(e, segment.start)]
                if want not in in_zone or want == have or want not in eligibility.get(e, set()):
                    continue
                other = next((o for o in members if o != e and assigned[(o, segment.start)] == want
                              and prev.get(o) != want and have in eligibility.get(o, set())), None)
                if other:
                    assigned[(e, segment.start)], assigned[(other, segment.start)] = want, have
                    ends[(e, segment.end)], ends[(other, segment.end)] = want, have

    tables = assign_worktables(conn, date_str, plan["remainder"], assigned, locked_tables)
    new_rows = [
        (date_str, employee_id, function_id,
         start.strftime("%H:%M"), segment_end[(employee_id, start)].strftime("%H:%M"),
         0, source, tables.get((employee_id, start)))
        for (employee_id, start), function_id in sorted(assigned.items())
        if (employee_id, start) not in locked_keys
    ]

    with conn:
        conn.execute(
            "DELETE FROM assignments WHERE plan_date = ? AND locked = 0", (date_str,)
        )
        row = conn.execute(
            "SELECT status, manually_edited FROM plan_days WHERE plan_date = ?", (date_str,)
        ).fetchone()
        status = row["status"] if row else "draft"
        edited = row["manually_edited"] if row else 0
        conn.execute(
            "INSERT OR REPLACE INTO plan_days (plan_date, status, generated_at, manually_edited, note) "
            "VALUES (?, ?, ?, ?, COALESCE((SELECT note FROM plan_days WHERE plan_date = ?), ''))",
            (date_str, status, dt.datetime.now().isoformat(timespec="seconds"), edited, date_str),
        )
        conn.executemany(
            "INSERT INTO assignments (plan_date, employee_id, function_id, start, end, locked, source, "
            "worktable_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)", new_rows,
        )
        plan_ansvar(conn, date, shifts, source)
    return len(new_rows)


def assign_worktables(conn: sqlite3.Connection, date_str: str, function_id: str | None,
                      assigned: dict, fixed: dict, ends: dict | None = None) -> dict:
    """Worktable rows for those on Arbeidsbord (D133, R36), block by block. A fair
    random basis the managers adjust (R26): the order of people differs from
    day to day. Every row (department) gets one before any row gets a second
    – in the rows' order, which is their priority – and a row's second station
    only fills when every row has someone. Whoever is on Arbeidsbord on both
    sides of the rotation changes row once, for some variation (R36)."""
    rows = [dict(r) for r in conn.execute("SELECT * FROM worktables WHERE active = 1 ORDER BY sort_order, name")]
    if not rows or not function_id:
        return {}
    slots = [r["row_id"] for depth in range(1, max(r["tables"] for r in rows) + 1)
             for r in rows if r["tables"] >= depth]
    order = {r["row_id"]: i for i, r in enumerate(rows)}
    out: dict[tuple[str, dt.datetime], str] = dict(fixed)
    by_start: dict[dt.datetime, list[str]] = defaultdict(list)
    for (e, start), f in assigned.items():
        if f == function_id:
            by_start[start].append(e)
    last: dict[str, str] = {}
    busy: list[tuple[str, dt.datetime, dt.datetime]] = []   # (row, from, to) of everyone placed so far
    for start in sorted(by_start):
        people = by_start[start]
        taken: dict[str, int] = defaultdict(int)
        if ends:                                       # still there from an earlier block (R36)
            for row_id, a, b in busy:
                if a <= start < b:
                    taken[row_id] += 1
        for e in people:                               # locked placements stay where they are
            keep = fixed.get((e, start))
            if keep and keep in order:
                out[(e, start)] = keep
                taken[keep] += 1
        free = sorted((e for e in people if (e, start) not in out),
                      key=lambda e: hashlib.sha1(f"bord|{date_str}|{start:%H%M}|{e}".encode()).hexdigest())
        queue = []
        for row_id in slots:                          # open slots, departments first
            if taken[row_id] > 0:
                taken[row_id] -= 1
            else:
                queue.append(row_id)
        count = Counter(out[(e, start)] for e in people if (e, start) in out)
        for row_id, a, b in busy:
            if ends and a <= start < b:
                count[row_id] += 1
        for row_id in queue:
            if not free:
                break
            # someone who had another row before the rotation, if there is one
            e = next((x for x in free if last.get(x) != row_id), free[0])
            free.remove(e)
            out[(e, start)] = row_id
            count[row_id] += 1
        for e in free:                                # more people than stations (only by hand, R36):
            row_id = min(order, key=lambda r: (count[r], order[r]))   # spread over the departments
            out[(e, start)] = row_id
            count[row_id] += 1
        last.update({e: out[(e, start)] for e in people})
        if ends:
            busy += [(out[(e, start)], start, ends[(e, start)]) for e in people if (e, start) in ends]
    return out


def plan_ansvar(conn: sqlite3.Connection, date: dt.date, shifts: dict | None = None,
                source: str = "forslag", prefer: set | None = None) -> list[tuple]:
    """The day's ansvarsvakt chain (D131): locked holds stay, the rest is
    planned around them. Returns the gaps. Call inside a transaction."""
    date_str = date.isoformat()
    shifts = day_shifts(conn, date) if shifts is None else shifts
    fixed = []
    for row in conn.execute("SELECT * FROM ansvar_assignments WHERE plan_date = ? AND locked = 1", (date_str,)):
        a = dt.datetime.combine(date, domain.parse_time(row["start"]))
        b = dt.datetime.combine(date, domain.parse_time(row["end"]))
        if a.time() < domain.OPERATIONAL_DAY_START:
            a += dt.timedelta(days=1)
        if b <= a:
            b += dt.timedelta(days=1)
        fixed.append((row["employee_id"], a, b))
    if prefer is None:                     # re-planned later (an edit, an absence): keep who the plan chose
        prefer = {r[0] for r in conn.execute("SELECT employee_id FROM ansvar_assignments WHERE plan_date = ?",
                                             (date.isoformat(),))}
    held, gaps = ansvar.chain(conn, date, shifts, fixed, ansvar.placements_of(conn, date), prefer)
    locked = {(e, a) for e, a, _ in fixed}
    conn.execute("DELETE FROM ansvar_assignments WHERE plan_date = ? AND locked = 0", (date_str,))
    conn.executemany(
        "INSERT INTO ansvar_assignments (plan_date, employee_id, start, end, locked, source) "
        "VALUES (?, ?, ?, ?, 0, ?)",
        [(date_str, e, a.strftime("%H:%M"), b.strftime("%H:%M"), source)
         for e, a, b in held if (e, a) not in locked])
    return gaps
