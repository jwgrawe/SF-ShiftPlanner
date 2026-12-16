"""The planner as an optimisation (R29, D140): the best plan for the day by
the evaluator's own score (app.evaluate), found with an integer program
solved by HiGHS – the `highspy` module, which runs inside Python, so it works
where group policy blocks separate programs (D143–D144).

One decision per *half* (a person's shift before / after their rotation
point): which post. Hard rules are constraints – qualified, lead codes,
«etter behov», and the rotation rule (stay; uren ↔ Arbeidsbord; to or from
Arbeidsbord, the pool). Everything else is the score: people missing per
post and hour, people too many, uren people who didn't rotate, moves via the
pool, heavy work, and – when re-planning – moving people the earlier plan
had placed. Locked placements are fixed. The date seeds a tiny tie-break,
so equal choices vary from day to day yet the same day always comes out
the same.

If highspy isn't installed, `available()` is False and the caller falls back
to the step-by-step planner.
"""
from __future__ import annotations

import hashlib

from app.evaluate import WEIGHTS
from app.problem import DayProblem

TIME_LIMIT = 20.0        # seconds, a safety net – a day normally takes well under one
GAP = 1.0                # score points: «as good as the best» for any practical purpose


class _Model:
    """The few modelling words the planner needs, on top of highspy."""

    def __init__(self):
        import highspy
        self.h = highspy.Highs()
        self.h.setOptionValue("output_flag", False)
        self.h.setOptionValue("time_limit", TIME_LIMIT)
        # Stop within GAP points of the best possible score: an hour short costs 100, so the last
        # fraction of a point only decides between equals – and proving that is what takes the time.
        self.h.setOptionValue("mip_abs_gap", GAP)
        self.solution: list = []

    def binary(self):
        return self.h.addBinary()

    def var(self):
        """A number ≥ 0 (a shortfall, a penalty …)."""
        return self.h.addVariable(lb=0)

    def total(self, terms):
        """The sum of variables and plain numbers, always an expression."""
        e = self.h.qsum([])
        for term in terms:
            e += term
        return e

    def require(self, constraint) -> None:
        if isinstance(constraint, bool):      # both sides were plain numbers
            if not constraint:
                raise ValueError("umulig betingelse")
            return
        self.h.addConstr(constraint)

    def minimise(self, cost) -> bool:
        """Solve; True if a plan was found (the best, or the best within the time limit)."""
        self.h.minimize(self.total(cost))
        if self.h.getInfo().primal_solution_status != 2:     # 2 = a feasible solution
            return False
        self.solution = list(self.h.getSolution().col_value)
        return True

    def value(self, v) -> float:
        return v if isinstance(v, (int, float)) else self.solution[v.index]


_STATUS: tuple[bool, str] | None = None


def status() -> tuple[bool, str]:
    """(works, which solver / why not): a tiny problem is actually solved."""
    global _STATUS
    if _STATUS is None:
        try:
            m = _Model()
            v = m.binary()
            m.require(v >= 1)
            ok = m.minimise([v]) and m.value(v) > 0.5
            _STATUS = (True, "HiGHS") if ok else (False, "HiGHS svarte ikke riktig")
        except ImportError:
            _STATUS = (False, "highspy er ikke installert")
        except Exception as error:                     # installed, but blocked or broken
            _STATUS = (False, f"HiGHS: {type(error).__name__}: {error}")
    return _STATUS


def available() -> bool:
    return status()[0]


def _tie(problem: DayProblem, person: str, post: str) -> float:
    h = hashlib.sha1(f"{problem.date}|{person}|{post}".encode()).hexdigest()
    return int(h[:6], 16) / 0xFFFFFF * 0.01


def solve(problem: DayProblem) -> dict | None:
    """{(person, half): post or None} – None where a half has nowhere to go
    (the caller applies P5). Returns None if no solution was found."""
    w = WEIGHTS
    m = _Model()
    cost = []
    x: dict = {}                    # (half key, post) -> var
    fixed: dict = {}                # half key -> post (locked)
    unplaced: dict = {}
    halves = {h.key: h for h in problem.halves}

    for h in problem.halves:
        if h.key in problem.locked:
            fixed[h.key] = problem.locked[h.key][0]
            continue
        options = problem.options(h)
        # next to a locked half, staying on its post is always a way on (R37 sweep: a
        # lock on a post the planner doesn't staff must not make the day unsolvable)
        for other in problem.halves_of(h.person):
            post = problem.locked.get(other.key, (None,))[0]
            if post and post not in options and post in problem.people[h.person].eligible:
                options = options + [post]
        for f in options:
            x[(h.key, f)] = m.binary()
            cost.append(_tie(problem, h.person, f) * x[(h.key, f)])
            if f == problem.adhoc:
                cost.append(w["unplaced"] * x[(h.key, f)])     # «Fleksibel» (R36): Arbeidsbord first
        if problem.adhoc in options:
            m.require(m.total(x[(h.key, f)] for f in options) == 1)   # Fleksibel *is* the place for the rest
        else:
            unplaced[h.key] = m.binary()
            cost.append(w["unplaced"] * unplaced[h.key])
            m.require(m.total(x[(h.key, f)] for f in options) + unplaced[h.key] == 1)

    def placed(key, post):
        """1 if half `key` is on `post` (a constant for locked halves)."""
        if key in fixed:
            return 1 if fixed[key] == post else 0
        return x.get((key, post), 0)

    # -- the rotation rule, between a person's consecutive halves. Written as
    # «where may you come from / go to» (aggregated) rather than one constraint
    # per forbidden pair: the same rule, but a much tighter bound for the
    # solver, so it proves the best plan in a fraction of the time.
    #   on an uren post (A) or another post (N) before → the same post, or Arbeidsbord (B), after
    #   on an uren post or another post after          → the same post, or Arbeidsbord, before
    #   staying in uren sone (stay)   = uren after − Arbeidsbord before      (when Arbeidsbord was possible)
    #   moves via the pool (pool)     = |other posts after − other posts before|
    a_side, b_side = problem.side_a, problem.side_b
    for person in problem.people.values():
        if person.lead:
            continue
        hs = sorted(problem.halves_of(person.id), key=lambda h: h.start)
        for h0, h1 in zip(hs, hs[1:]):
            if h0.key in fixed and h1.key in fixed:
                continue
            posts0 = [fixed[h0.key]] if h0.key in fixed else [f for (k, f) in x if k == h0.key]
            posts1 = [fixed[h1.key]] if h1.key in fixed else [f for (k, f) in x if k == h1.key]
            pool0 = m.total(placed(h0.key, f) for f in posts0 if f in b_side)
            pool1 = m.total(placed(h1.key, f) for f in posts1 if f in b_side)
            # «no place» (then P5 decides) is a way on only from a post the other half
            # can't have – a way out of a dead end, not a way round «stay» (P1, D107)
            for f in set(posts0) - b_side:
                out = unplaced.get(h1.key, 0) if f not in posts1 else 0
                m.require(placed(h0.key, f) <= placed(h1.key, f) + pool1 + out)
            for f in set(posts1) - b_side:
                out = unplaced.get(h0.key, 0) if f not in posts0 else 0
                m.require(placed(h1.key, f) <= placed(h0.key, f) + pool0 + out)
            uren1 = m.total(placed(h1.key, f) for f in posts1 if f in a_side)
            # staying in uren sone across the rotation – also for someone who can't
            # go to Arbeidsbord: the rotation is there to relieve heavy work, so they
            # are only put in uren for a whole shift when uren really needs them
            stay = m.var()
            m.require(stay >= uren1 - pool0)
            if problem.choice.get("P1") == "roter" and (b_side - {problem.adhoc}) & person.eligible:
                m.require(stay <= 0)                           # rotate anyway (P1)
            cost.append(w["stay"] * stay)
            other0 = m.total(placed(h0.key, f) for f in posts0 if f not in a_side and f not in b_side)
            other1 = m.total(placed(h1.key, f) for f in posts1 if f not in a_side and f not in b_side)
            pool = m.var()
            m.require(pool >= other1 - other0)
            m.require(pool >= other0 - other1)
            cost.append(w["pool"] * pool)

    # -- coverage per post and hour
    def cov(post, t):
        return m.total(h.share(t) * placed(k, post) for k, h in halves.items()
                          if h.share(t) and (k in fixed or (k, post) in x))

    for i, (posts, need) in enumerate(problem.demand):
        for t, required in need.items():
            have = m.total(cov(f, t) for f in posts)
            short = m.var()
            over = m.var()
            m.require(have + short - over == required)
            cost.append(w["short"] * short)
            if t not in problem.handover:             # two crews at the handover is not «too many»
                cost.append(w["excess"] * over)
    rest_zone = problem.zone_of.get(problem.remainder)
    for zone, need in problem.zone_min.items():
        posts = [f for f, z in problem.zone_of.items() if z == zone]
        for t, required in need.items():
            have = m.total(cov(f, t) for f in posts)
            short = m.var()
            m.require(have + short >= required)
            cost.append(w["zone_short"] * short)
            if zone != rest_zone and t not in problem.handover:
                over = m.var()
                m.require(have - over <= required)
                cost.append(w["zone_excess"] * over)

    # -- Arbeidsbord has as many places as stations (R36); the rest go to Fleksibel
    if problem.bord_capacity and problem.remainder:
        for t in problem.slots:
            if t in problem.handover:                 # two crews at the handover, as for «too many»
                continue
            have = cov(problem.remainder, t)
            over = m.var()
            m.require(have - over <= problem.bord_capacity)
            cost.append(w["bord_over"] * over)

    # -- heavy work (D110)
    ex = problem.exposure
    cap_hard = problem.choice.get("P2") == "kort"
    target_w = w["target_first"] if problem.choice.get("P3") == "maal" else w["target"]
    for person in problem.people.values():
        heavy = [(k, f) for (k, f) in x if k[0] == person.id
                 and ex["load"].get((k, f), (0, 0))[1] >= ex["threshold"]]
        for (k, f) in x:
            if k[0] == person.id:
                weighted = ex["load"].get((k, f), (0, 0))[0]
                if weighted:
                    cost.append(w["balance"] * ex["share"].get(person.id, 1.0) * weighted * x[(k, f)])
        if not heavy:
            continue
        done = ex["week"].get(person.id, 0)
        if done >= ex["cap"]:
            if cap_hard:
                for key in heavy:
                    m.require(x[key] == 0)
                continue
            weight = w["cap"]
        elif done >= ex["target"]:
            weight = target_w
        else:
            continue
        occ = m.binary()
        for key in heavy:
            m.require(occ >= x[key])
        cost.append(weight * occ)

    # -- the ansvarsvakt (R29): when the DK isn't there, someone from the planned
    # shifts holds it – and stays in ren sone all shift, on the same post, without
    # rotating: Sterrad + poliklinikker/løspakk if possible (ansvar = 1), else
    # Arbeidsbord (2). Mellomvakt never holds it (D131).
    holder = {}
    if problem.ansvar_posts and problem.ansvar_slots:
        for person in problem.people.values():
            if person.id not in problem.ansvar_people or person.lead:
                continue
            hs = sorted(problem.halves_of(person.id), key=lambda h: h.start)
            if not hs or any(not any((h.key, f) in x for f in problem.ansvar_posts) for h in hs
                             if h.key not in fixed):
                continue                                  # can't stand on an ansvarsvakt post
            if any(h.key in fixed and fixed[h.key] not in problem.ansvar_posts for h in hs):
                continue
            a = m.binary()
            holder[person.id] = a
            cost.append(w["ansvar_holder"] * a)
            for h in hs:
                m.require(m.total(placed(h.key, f) for f in problem.ansvar_posts) >= a)
                fallback = m.total(placed(h.key, f) for f, rank in problem.ansvar_posts.items() if rank > 1)
                pen = m.var()
                m.require(pen >= fallback + a - 1)
                cost.append(w["ansvar_fallback"] * pen / len(hs))
            for h0, h1 in zip(hs, hs[1:]):                # the same post all shift: no rotation
                for f in problem.ansvar_posts:
                    m.require(placed(h0.key, f) - placed(h1.key, f) <= 1 - a)
                    m.require(placed(h1.key, f) - placed(h0.key, f) <= 1 - a)
        for t in problem.ansvar_slots:
            here = [a for e, a in holder.items() if any(h.share(t) >= 0.5 for h in problem.halves_of(e))]
            gap = m.var()
            m.require(m.total(here) + gap >= 1)
            cost.append(w["ansvar_gap"] * gap)

    # -- re-planning: keep what the earlier plan had, where it costs nothing else
    for (k, f), var in x.items():
        before = problem.previous.get(k)
        if before is not None and before != f:
            cost.append(w["churn"] * var)

    if not m.minimise(cost):
        return None
    problem.holders = {e for e, a in holder.items() if m.value(a) > 0.5}
    out = dict(fixed)
    for h in problem.halves:
        if h.key in fixed:
            continue
        chosen = [f for (k, f), var in x.items() if k == h.key and m.value(var) > 0.5]
        out[h.key] = chosen[0] if chosen else None
    return out
