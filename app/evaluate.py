"""What is wrong with a plan, and how good it is (R29, D140).

One definition, used by the planner (it minimises this score), the tests
(a proposal never breaks a hard rule) and the efficacy report. Everything
is measured on the plain-data day (app.problem) and a placement per half:
{(person, half): post}.

Hard rules – a proposal never breaks them; a manual edit may, and is shown:
  competency      placed on a post they aren't qualified for
  lead            someone with a lead code (DK/DKK) not on its post
  etter_behov     named on a post that is «fordeles etter behov» for their group
  move            a move at a rotation point that isn't allowed (R29/A1–A2):
                  only stay, uren ↔ Arbeidsbord, or to/from Arbeidsbord (the pool)

Soft – weighed and minimised (person-hours × weight):
  short           fewer than Grunnbemanning asks, per post (group) and hour
  excess          more than it asks, per post and hour – not in the handover
                  hour, when two shift groups are there at once (never stack people
                  to cover an edge hour, R29/A4: an hour short is cheaper
                  than the three extra hours it would take)
  zone_short      fewer in a zone than its «totalt» (a minimum, R29/F11)
  zone_excess     more in a zone than its totalt – except the zone whose
                  rest takes everyone left over (ren: Arbeidsbord)
  stay            someone in uren sone across a rotation point (also when they
                  can't go to Arbeidsbord: then uren must really need them)
  pool            a move to or from the pool (small: keeps people in place)
  heavy           weekly cap / target for full-intensity days, and heavy work
                  to the least exposed (D110)
  churn           re-planning moves someone the earlier plan had placed
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

from app.problem import DayProblem

# The hard rules' names, as they appear in Evaluation.hard (the rule
# catalogue, app.rulebook, has an entry for each).
HARD_CHECKS = ("competency", "lead", "etter_behov", "move")

WEIGHTS = {
    "short": 100.0,       # per person-hour missing
    "zone_short": 100.0,
    "excess": 40.0,       # per person-hour too many: > short/3, so a 4-hour block never covers a 1-hour dip
    "zone_excess": 40.0,
    "stay": 60.0,         # per person who should have rotated – below an hour short (P1 «dekk»)
    "pool": 5.0,          # per move to/from Arbeidsbord outside the swap
    "cap": 60.0,          # a new heavy day past the weekly cap (P2 «over»: cover first, then warn)
    "target": 20.0,       # a new heavy day past the weekly target (P3 «struktur»)
    "target_first": 70.0,  # … when the target comes before structure (P3 «maal»)
    "balance": 10.0,      # × exposure share (0–1) × heavy hours: decides between equals, never causes a shortfall
    "churn": 3.0,         # per half moved from the earlier plan when re-planning
    "ansvar_gap": 150.0,  # per hour nobody from the planned shifts can hold the ansvarsvakt (R29)
    "ansvar_holder": 30.0,  # per holder: one person for the whole evening rather than two
    "ansvar_fallback": 15.0,  # the holder on Arbeidsbord rather than Sterrad + poliklinikker
    "bord_over": 100.0,   # per person-hour on Arbeidsbord beyond its stations (R36): the rest go to Fleksibel
    "unplaced": 20.0,     # per half with no post: below an extra person's hours, above Arbeidsbord (0) –
                          # so someone who fits nowhere useful goes to «Fleksibel», never someone needed;
                          # also per half placed in Fleksibel (R36): Arbeidsbord first, up to its stations
}


@dataclass
class Evaluation:
    hard: list = field(default_factory=list)          # (rule, person, text)
    soft: dict = field(default_factory=lambda: defaultdict(float))   # term -> weighted cost
    short: dict = field(default_factory=dict)         # (posts, slot) -> people missing
    excess: dict = field(default_factory=dict)
    zone_short: dict = field(default_factory=dict)
    bord_over: dict = field(default_factory=dict)      # slot -> people on Arbeidsbord beyond its stations
    stays: list = field(default_factory=list)          # people who didn't rotate
    moves: list = field(default_factory=list)          # (person, from, to) at rotation points

    @property
    def score(self) -> float:
        return sum(self.soft.values()) + 10_000 * len(self.hard)

    def metrics(self) -> dict:
        return {"score": round(self.score, 1), "hard": len(self.hard),
                "short_hours": round(sum(self.short.values()), 2),
                "excess_hours": round(sum(self.excess.values()), 2),
                "zone_short_hours": round(sum(self.zone_short.values()), 2),
                "not_rotated": len(self.stays), "moves": len(self.moves)}


def coverage(problem: DayProblem, placement: dict) -> dict:
    """post -> slot -> people (fractional where someone is there part of the hour)."""
    cov: dict = defaultdict(lambda: defaultdict(float))
    for half in problem.halves:
        post = placement.get(half.key)
        if post is None:
            continue
        for t in problem.slots:
            share = half.share(t)
            if share:
                cov[post][t] += share
    return cov


def evaluate(problem: DayProblem, placement: dict) -> Evaluation:
    ev = Evaluation()
    w = WEIGHTS

    # -- hard rules
    for half in problem.halves:
        person = problem.people[half.person]
        post = placement.get(half.key)
        if post is None or post == problem.adhoc:      # no post, or «Fleksibel» (R36)
            ev.soft["unplaced"] += w["unplaced"]
            if post is None:
                continue
        if person.lead and post != person.lead:
            ev.hard.append(("lead", half.person, f"{person.name} har vaktkoden {person.code}, men står ikke på "
                                                 f"{problem.names.get(person.lead, person.lead)}"))
        if not person.lead and post not in person.eligible and post != problem.adhoc:
            ev.hard.append(("competency", half.person,
                            f"{person.name} mangler kompetanse for {problem.names.get(post, post)}"))
        if (post, person.category) in problem.etter_behov:
            ev.hard.append(("etter_behov", half.person,
                            f"{person.name} er navngitt på {problem.names.get(post, post)}, som fordeles etter behov"))
    for person in problem.people.values():
        halves = sorted(problem.halves_of(person.id), key=lambda h: h.start)
        for h0, h1 in zip(halves, halves[1:]):
            a, b = placement.get(h0.key), placement.get(h1.key)
            if a is None or b is None or person.lead:
                continue
            if a != b:
                ev.moves.append((person.id, a, b))
            if not problem.move_allowed(a, b):
                ev.hard.append(("move", person.id, f"{person.name}: {problem.names.get(a, a)} → "
                                                   f"{problem.names.get(b, b)} kl. {h1.start:%H:%M} er ikke en lovlig rullering"))
            elif a in problem.side_a and b == a:
                ev.stays.append(person.id)
                ev.soft["stay"] += w["stay"]
            elif a != b and not (a in problem.side_a and b in problem.side_b) \
                    and not (a in problem.side_b and b in problem.side_a) \
                    and not (a in problem.side_b and b in problem.side_b):   # Arbeidsbord ↔ Fleksibel: as the model
                ev.soft["pool"] += w["pool"]

    # -- numbers
    cov = coverage(problem, placement)
    for posts, need in problem.demand:
        for t, required in need.items():
            have = sum(cov[f][t] for f in posts)
            if have < required - 1e-6:
                ev.short[(posts, t)] = required - have
                ev.soft["short"] += w["short"] * (required - have)
            elif have > required + 1e-6 and t not in problem.handover:
                ev.excess[(posts, t)] = have - required
                ev.soft["excess"] += w["excess"] * (have - required)
    rest_zone = problem.zone_of.get(problem.remainder)
    for zone, need in problem.zone_min.items():
        posts = [f for f, z in problem.zone_of.items() if z == zone]
        for t, required in need.items():
            have = sum(cov[f][t] for f in posts)
            if have < required - 1e-6:
                ev.zone_short[(zone, t)] = required - have
                ev.soft["zone_short"] += w["zone_short"] * (required - have)
            elif have > required + 1e-6 and zone != rest_zone and t not in problem.handover:
                ev.soft["zone_excess"] += w["zone_excess"] * (have - required)
    # Arbeidsbord has as many places as stations (R36); the rest belong in Fleksibel
    if problem.bord_capacity and problem.remainder:
        for t in problem.slots:
            if t in problem.handover:                  # two crews at the handover, as for «too many»
                continue
            over = cov[problem.remainder][t] - problem.bord_capacity
            if over > 1e-6:
                ev.bord_over[t] = over
                ev.soft["bord_over"] += w["bord_over"] * over

    # -- heavy work and churn
    ex = problem.exposure
    target_w = w["target_first"] if problem.choice.get("P3") == "maal" else w["target"]
    heavy_people = set()
    for half in problem.halves:
        post = placement.get(half.key)
        weighted, peak = ex.get("load", {}).get((half.key, post), (0.0, 0.0))
        if peak >= ex.get("threshold", 99):
            heavy_people.add(half.person)
        if weighted:
            ev.soft["balance"] += w["balance"] * ex["share"].get(half.person, 1.0) * weighted
        before = problem.previous.get(half.key)
        if before is not None and post is not None and before != post:
            ev.soft["churn"] += w["churn"]
    for e in heavy_people:
        done = ex.get("week", {}).get(e, 0)
        if done >= ex.get("cap", 99):
            ev.soft["cap"] += w["cap"]
        elif done >= ex.get("target", 99):
            ev.soft["target"] += target_w
    return ev


def placement_from_rows(problem: DayProblem, rows) -> dict:
    """{(person, half): post} from assignment rows (the start decides the half)."""
    import datetime as dt
    from app import domain
    out = {}
    for r in rows:
        if r["function_id"] in problem.utposts:
            continue                          # time on an utpost is time away (R37)
        a = dt.datetime.combine(problem.date, domain.parse_time(r["start"]))
        # before 07:00: after midnight for a night, the same morning for an early day shift
        # (an extra from 06:00) – whichever is in the person's shift (R37 sweep)
        times = [a + dt.timedelta(days=1), a] if a.time() < domain.OPERATIONAL_DAY_START else [a]
        half = next((h for t in times for h in problem.halves
                     if h.person == r["employee_id"] and h.start <= t < h.end), None)
        if half is not None:
            out.setdefault(half.key, r["function_id"])
    return out
