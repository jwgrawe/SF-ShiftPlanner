"""The day as plain data (R29, D140): everything the planner, the evaluator
and the tests need to know about one day, read from the database once – no
SQL beyond this module.

Terms (see docs/architecture-review.md):
  person      someone SF plans that day (shift group planned, not held out)
  half        a person's shift between rotation points: Dagvakt 07–11 and
              11–15, Mellomvakt 12–16 and 16–20, Aftenvakt 14–18 and 18–22.
              One post per half. A half may have holes (an absence in the
              middle): its *pieces*.
  slot        one clock hour of the day
  post        a function (Arbeidsbord is one post; its tables are chosen after)
  demand      required people per post (or group of posts) per slot
  zone_min    required people per zone per slot – a minimum (R29/F11)
  swap        the structured rotation: side A (uren sone) ↔ side B (Arbeidsbord)
  pool        side B: may also supply any post that grows at a rotation
              point, and take back anyone from a post that shrinks (R29/A2)
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from dataclasses import dataclass, field

from app import contingency, domain, exposure, service

HOUR = dt.timedelta(hours=1)


@dataclass(frozen=True)
class Half:
    person: str
    index: int                      # 0, 1, … within the person's shift
    start: dt.datetime
    end: dt.datetime
    pieces: tuple                   # ((start, end), …) – the hours actually there

    @property
    def key(self) -> tuple[str, int]:
        return (self.person, self.index)

    def share(self, slot: dt.datetime) -> float:
        """How much of the slot (an hour) the person is there in this half."""
        total = 0.0
        for a, b in self.pieces:
            x, y = max(a, slot), min(b, slot + HOUR)
            if x < y:
                total += (y - x).total_seconds() / 3600
        return total

    @property
    def hours(self) -> float:
        return sum((b - a).total_seconds() / 3600 for a, b in self.pieces)


@dataclass
class Person:
    id: str
    name: str
    code: str
    category: str
    start: dt.datetime
    end: dt.datetime
    eligible: frozenset
    lead: str | None = None         # a lead code puts them on this post (DK/DKK → Driftskoordinator)


@dataclass
class DayProblem:
    date: dt.date
    day_type: str
    people: dict[str, Person]
    halves: list[Half]
    slots: list[dt.datetime]
    zone_of: dict[str, str]                     # post -> zone
    names: dict[str, str]                       # post -> name
    demand: list[tuple[frozenset, dict]]        # (posts, {slot: required})
    zone_min: dict[str, dict]                   # zone -> {slot: required}
    zone_fill: dict[str, str]                   # zone -> the post that takes the zone's rest
    remainder: str | None                       # the department's rest (Arbeidsbord)
    adhoc: str | None
    side_a: frozenset                           # swap: uren sone
    side_b: frozenset                           # swap: Arbeidsbord – the pool
    etter_behov: frozenset                      # (post, category) not named
    planned_posts: frozenset                    # posts the planner may use at all
    locked: dict = field(default_factory=dict)  # (person, half) -> (post, worktable, source)
    previous: dict = field(default_factory=dict)  # (person, half) -> post in the plan before re-planning
    handover: frozenset = frozenset()             # slots where two shift groups overlap (14–15): not «too many»
    ansvar_posts: dict = field(default_factory=dict)   # post -> 1 (preferred) / 2: where a non-DK ansvarsvakt stands
    ansvar_people: frozenset = frozenset()        # who may hold it (competency or lead code)
    ansvar_slots: tuple = ()                      # slots the planned shifts must cover (not the DK's)
    holders: set = field(default_factory=set)     # set by the optimiser: who holds it, all shift, in ren
    choice: dict = field(default_factory=dict)    # «Avvik og tiltak»
    exposure: dict = field(default_factory=dict)  # see build()
    bord_capacity: int = 0                         # Arbeidsbord's stations (R36); 0 = no limit
    utposts: frozenset = frozenset()               # placed by hand only (R37): time there is time away

    def halves_of(self, person: str) -> list[Half]:
        return [h for h in self.halves if h.person == person]

    def options(self, half: Half) -> list[str]:
        """Posts this half may be placed on (before any rotation rule)."""
        person = self.people[half.person]
        if person.lead:
            return [person.lead]
        posts = [f for f in sorted(self.planned_posts)
                 if f in person.eligible and (f, person.category) not in self.etter_behov]
        # «Fleksibel» (R36): where those go who could stand on Arbeidsbord when it is full. Someone
        # who can't stand there isn't sent to Fleksibel by the rotation – they stay (rule 5.2),
        # or, fitting nowhere, follow P5 as before.
        if self.adhoc and self.adhoc in person.eligible and self.remainder in person.eligible:
            posts.append(self.adhoc)
        return posts

    def move_allowed(self, before: str, after: str) -> bool:
        """At a rotation point (R29/A1–A2): stay; swap uren ↔ Arbeidsbord;
        Arbeidsbord supplies any post or takes anyone back. Nothing else –
        not within uren sone, not between ren and steril."""
        if before == after:
            return True
        a, b = self.side_a, self.side_b
        if before in a:
            return after in b
        if before in b or after in b:
            return True
        return False


def _dt(date: dt.date, value: str, after: dt.datetime | None = None) -> dt.datetime:
    t = dt.datetime.combine(date, domain.parse_time(value))
    if after is not None and t <= after:
        t += dt.timedelta(days=1)
    return t


def build(conn: sqlite3.Connection, date: dt.date, fresh: bool = False) -> DayProblem:
    from app import planner                      # day_shifts, plan_structure, load_demand, swap_maps

    date_str = date.isoformat()
    day_type = domain.day_kind(date)
    shifts = planner.day_shifts(conn, date)
    utposts = frozenset(r["function_id"] for r in planner.utposts(conn))
    # someone on an utpost shift that a manager put in a department row (R38): in
    # the plan for those halves only – counted, kept, never placed by the planner
    visiting = {e: s for e, s in planner.utpost_shifts(conn, date).items() if e not in shifts and conn.execute(
        f"SELECT 1 FROM assignments WHERE plan_date = ? AND employee_id = ? AND locked = 1 AND function_id NOT IN "
        f"({','.join('?' * len(utposts)) or 'NULL'})", (date_str, e, *utposts)).fetchone()}
    shifts = {**shifts, **visiting}
    planned = service.planned_categories(conn, date)
    rotations = service.rotation_times(conn)
    eligibility = service.eligible_functions(conn, date)
    structure = planner.plan_structure(conn)
    lead_of = {code: f for f, codes in structure["lead_codes"].items() for code in codes}
    names = {r[0]: r[1] for r in conn.execute("SELECT employee_id, display_name FROM employees")}

    # absences in the middle of a shift (those at its ends already shortened it)
    holes: dict[str, list] = {}
    for r in conn.execute("SELECT employee_id, start, end FROM absences WHERE date = ? AND start IS NOT NULL "
                          "AND start <> ''", (date_str,)):
        a = _dt(date, r["start"])
        holes.setdefault(r["employee_id"], []).append((a, _dt(date, r["end"], after=a)))
    # time put on an utpost by hand (R37) is time away from the department's plan
    for r in conn.execute(f"SELECT employee_id, start, end FROM assignments WHERE plan_date = ? AND function_id IN "
                          f"({','.join('?' * len(utposts)) or 'NULL'})", (date_str, *utposts)):
        a = _dt(date, r["start"])                 # read as the absences above: day groups only
        holes.setdefault(r["employee_id"], []).append((a, _dt(date, r["end"], after=a)))

    people, halves = {}, []
    for e, s in shifts.items():
        if s["category"] not in planned:
            continue
        start = _dt(date, s["start"])
        end = _dt(date, s["end"], after=start)
        people[e] = Person(e, names.get(e, e), s["code"], s["category"], start, end,
                           frozenset(eligibility.get(e, set())), lead_of.get(s["code"]))
        for i, seg in enumerate(domain.shift_segments(date, start.time(), end.time(), rotations.get(s["category"]))):
            pieces = [(seg.start, seg.end)]
            for x, y in holes.get(e, []):
                pieces = [p for a, b in pieces for p in ((a, min(b, x)), (max(a, y), b)) if p[0] < p[1]]
            if pieces:
                halves.append(Half(e, i, seg.start, seg.end, tuple(pieces)))

    # the handover: the hour two main shift groups share (dagvakt until 15, aftenvakt
    # from 14) – by each group's usual hours, so one odd shift (an A1 from 13:30, an
    # extra 07–19) doesn't widen it and hide «too many» (R37 sweep)
    from collections import Counter
    usual: dict = {}
    crew = [p for p in people.values() if p.id not in visiting]
    for cat in {p.category for p in crew} - set(service.FILL_LAST):
        spans = Counter((p.start, p.end) for p in crew if p.category == cat)
        usual[cat] = spans.most_common(1)[0][0]
    on_duty: dict = {}
    for cat, (a, b) in usual.items():
        t = a.replace(minute=0)
        while t < b:
            on_duty.setdefault(t, set()).add(cat)
            t += HOUR
    handover = frozenset(t for t, cats in on_duty.items() if len(cats) > 1)

    # Locked rows (R37 sweep): a half is locked to the place that holds most of
    # its hours, if that is at least half of them – so a lock survives a shift
    # that got shorter or a rotation time that moved, and is then rewritten to
    # fit the half instead of being kept beside it.
    locked, previous = {}, {}
    held: dict[tuple, dict] = {}
    for r in conn.execute("SELECT * FROM assignments WHERE plan_date = ?", (date_str,)):
        if r["function_id"] in utposts:
            continue                          # a hole above, not a placement
        a = _dt(date, r["start"])
        b = _dt(date, r["end"], after=a)
        mine = [h for h in halves if h.person == r["employee_id"]]
        if r["locked"]:
            for h in mine:
                overlap = sum(max(0.0, (min(y, b) - max(x, a)).total_seconds() / 3600) for x, y in h.pieces)
                if overlap > 0:
                    key = (r["function_id"], r["worktable_id"], r["source"])
                    held.setdefault(h.key, {})[key] = held.get(h.key, {}).get(key, 0.0) + overlap
            continue
        half = next((h for h in mine if h.start <= a < h.end), None)
        if half is not None and not fresh:    # «lag hele planen på nytt»: no regard for the old one (D152)
            previous[half.key] = r["function_id"]
    for h in halves:
        if h.key in held:
            (fn, table, src), hours = max(held[h.key].items(), key=lambda kv: kv[1])
            if hours >= h.hours / 2 - 1e-9:
                locked[h.key] = (fn, table, src)
    halves = [h for h in halves if h.person not in visiting or h.key in locked]   # the rest: their utpost time
    for e in visiting:
        if not any(h.person == e for h in halves):
            people.pop(e, None)

    first = min((h.start for h in halves), default=None)
    last = max((h.end for h in halves), default=None)
    slots = []
    if first is not None:
        t = first.replace(minute=0)
        while t < last:
            slots.append(t)
            t += HOUR

    # demand per slot; groups of posts with a shared number stay one entry
    required, zone_total = planner.load_demand(conn, day_type)
    groups = {r[0].split(";")[0]: frozenset(r[0].split(";")) for r in conn.execute(
        "SELECT DISTINCT function_ids FROM staffing_demand WHERE row_type = 'function_group' AND day_type = ?",
        (day_type,))}
    demand = [(groups.get(f, frozenset([f])), {t: hours.get(t.hour, 0) for t in slots})
              for f, hours in required.items() if any(hours.values())]
    zone_min = {z: {t: hours.get(t.hour, 0) for t in slots} for z, hours in zone_total.items() if any(hours.values())}

    roles = service.rotation_roles(conn)
    side_a = frozenset(f for f, r in roles.items() if r == "roterer")
    side_b = frozenset(f for f, r in roles.items() if r == "reserve")
    shared = service.etter_behov(conn, date)
    demand_posts = {f for posts, _ in demand for f in posts}
    planned_posts = frozenset(demand_posts | set(structure["zone_fill"].values())
                              | ({structure["remainder"]} if structure["remainder"] else set()))

    # heavy work (D110): this week's heavy days, and the exposure share over the window
    rules = exposure.settings(conn)
    wins = exposure.windows(conn)
    first_day, last_day = date - dt.timedelta(days=rules["window_days"]), date - dt.timedelta(days=1)
    history = exposure.ledger(conn, first_day, last_day, wins)
    worked = exposure.worked(conn, first_day, last_day)
    total_hours = sum(worked.values())
    average = sum(history.values()) / total_hours if total_hours else 0.0
    week = exposure.week_occurrences(conn, date - dt.timedelta(days=date.weekday()), rules["threshold"],
                                     exclude=date, wins=wins)
    load = {}
    for h in halves:
        for f in planned_posts:
            weighted, peak = 0.0, 0.0
            for a, b in h.pieces:
                w, p = exposure.load(wins, f, a, b)
                weighted, peak = weighted + w, max(peak, p)
            if weighted or peak:
                load[(h.key, f)] = (weighted, peak)
    share = {e: exposure.share(history.get(e, 0.0), worked.get(e, 0.0), average) for e in people}

    # The ansvarsvakt (R29): by day the DK; otherwise someone from the planned
    # shifts who stays in ren sone all shift – on Sterrad + poliklinikker/løspakk
    # if possible, else on Arbeidsbord – and doesn't rotate.
    from app import ansvar as ansvar_mod
    ansvar_posts = service.ansvar_posts(conn)
    leads = ansvar_mod.lead_codes(conn)
    groups = service.ansvar_groups(conn)
    ansvar_people = frozenset(e for e in (ansvar_mod.eligible(conn) | {e for e, sh in shifts.items() if sh["code"] in leads})
                              if e in people and e not in visiting and (people[e].category in groups or people[e].lead))
    lead_halves = [h for h in halves if people[h.person].lead]
    ansvar_slots = tuple(t for t in slots if not any(h.share(t) >= 0.99 for h in lead_halves))

    return DayProblem(
        date=date, day_type=day_type, people=people, halves=halves, slots=slots,
        zone_of=dict(structure["zone_of"]),
        names={r[0]: r[1] for r in conn.execute("SELECT function_id, name FROM functions")},
        demand=demand, zone_min=zone_min, zone_fill=dict(structure["zone_fill"]),
        remainder=structure["remainder"], adhoc=structure["adhoc"],
        side_a=side_a, side_b=side_b | ({structure["adhoc"]} if structure["adhoc"] else set()),   # Fleksibel is reserve too
        etter_behov=frozenset(shared),
        planned_posts=planned_posts, handover=handover, locked=locked,
        ansvar_posts=ansvar_posts, ansvar_people=ansvar_people, ansvar_slots=ansvar_slots, previous=previous, choice=contingency.values(conn),
        exposure={"threshold": rules["threshold"], "cap": rules["cap"], "target": rules["target"],
                  "week": week, "load": load, "share": share},
        utposts=utposts,
        bord_capacity=conn.execute("SELECT COALESCE(SUM(tables), 0) FROM worktables WHERE active = 1").fetchone()[0],
    )
