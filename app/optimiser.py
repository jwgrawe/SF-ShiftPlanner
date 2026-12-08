"""The planner as an optimisation (R29, D140): the best plan for the day by
the evaluator's own score (app.evaluate), found with an integer program
(PuLP with the bundled CBC solver).

One decision per *half* (a person's shift before / after their rotation
point): which post. Hard rules are constraints – qualified, lead codes,
«etter behov», and the rotation rule (stay; uren ↔ Arbeidsbord; to or from
Arbeidsbord, the pool). Everything else is the score: people missing per
post and hour, people too many, uren people who didn't rotate, moves via the
pool, heavy work, and – when re-planning – moving people the earlier plan
had placed. Locked placements are fixed. The date seeds a tiny tie-break,
so equal choices vary from day to day yet the same day always comes out
the same.

If PuLP isn't installed, `available()` is False and the caller falls back to
the step-by-step planner.
"""
from __future__ import annotations

import hashlib

from app.evaluate import WEIGHTS
from app.problem import DayProblem

TIME_LIMIT = 20          # seconds, a safety net – a day normally takes well under one
MSG = False
GAP = 1.0                # score points: «as good as the best» for any practical purpose


_STATUS: tuple[bool, str] | None = None


def status() -> tuple[bool, str]:
    """(works, why not). Not just «can PuLP be imported»: a tiny problem is
    actually solved once, since the solver is a separate program (cbc.exe)
    that a locked-down PC may refuse to run even when PuLP imports fine."""
    global _STATUS
    if _STATUS is None:
        try:
            import pulp
            m = pulp.LpProblem("probe", pulp.LpMinimize)
            v = pulp.LpVariable("v", cat="Binary")
            m += v
            m += v >= 1
            m.solve(pulp.PULP_CBC_CMD(msg=False, timeLimit=10))
            ok = m.sol_status == pulp.LpSolutionOptimal and (v.value() or 0) > 0.5
            _STATUS = (ok, "" if ok else f"løseren svarte ikke riktig (status {pulp.LpStatus[m.status]})")
        except ImportError:
            _STATUS = (False, "PuLP er ikke installert")
        except Exception as error:                   # e.g. cbc.exe blocked or missing
            _STATUS = (False, f"{type(error).__name__}: {error}")
    return _STATUS


def available() -> bool:
    return status()[0]


def _tie(problem: DayProblem, person: str, post: str) -> float:
    h = hashlib.sha1(f"{problem.date}|{person}|{post}".encode()).hexdigest()
    return int(h[:6], 16) / 0xFFFFFF * 0.01


def solve(problem: DayProblem) -> dict | None:
    """{(person, half): post or None} – None where a half has nowhere to go
    (the caller applies P5). Returns None if no solution was found."""
    import pulp

    w = WEIGHTS
    m = pulp.LpProblem("dag", pulp.LpMinimize)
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
        for f in options:
            x[(h.key, f)] = pulp.LpVariable(f"x_{len(x)}", cat="Binary")
            cost.append(_tie(problem, h.person, f) * x[(h.key, f)])
        unplaced[h.key] = pulp.LpVariable(f"u_{len(unplaced)}", cat="Binary")
        cost.append(w["unplaced"] * unplaced[h.key])
        m += pulp.lpSum(x[(h.key, f)] for f in options) + unplaced[h.key] == 1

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
            pool0 = pulp.lpSum(placed(h0.key, f) for f in posts0 if f in b_side)
            pool1 = pulp.lpSum(placed(h1.key, f) for f in posts1 if f in b_side)
            for f in set(posts0) - b_side:
                m += placed(h0.key, f) <= placed(h1.key, f) + pool1
            for f in set(posts1) - b_side:
                m += placed(h1.key, f) <= placed(h0.key, f) + pool0
            uren1 = pulp.lpSum(placed(h1.key, f) for f in posts1 if f in a_side)
            # staying in uren sone across the rotation – also for someone who can't
            # go to Arbeidsbord: the rotation is there to relieve heavy work, so they
            # are only put in uren for a whole shift when uren really needs them
            stay = pulp.LpVariable(f"stay_{person.id}_{h1.index}", lowBound=0)
            m += stay >= uren1 - pool0
            if problem.choice.get("P1") == "roter" and b_side & person.eligible:
                m += stay <= 0                            # rotate anyway (P1)
            cost.append(w["stay"] * stay)
            other0 = pulp.lpSum(placed(h0.key, f) for f in posts0 if f not in a_side and f not in b_side)
            other1 = pulp.lpSum(placed(h1.key, f) for f in posts1 if f not in a_side and f not in b_side)
            pool = pulp.LpVariable(f"pool_{person.id}_{h1.index}", lowBound=0)
            m += pool >= other1 - other0
            m += pool >= other0 - other1
            cost.append(w["pool"] * pool)

    # -- coverage per post and hour
    def cov(post, t):
        return pulp.lpSum(h.share(t) * placed(k, post) for k, h in halves.items()
                          if h.share(t) and (k in fixed or (k, post) in x))

    for i, (posts, need) in enumerate(problem.demand):
        for t, required in need.items():
            have = pulp.lpSum(cov(f, t) for f in posts)
            short = pulp.LpVariable(f"s_{i}_{t:%d%H}", lowBound=0)
            over = pulp.LpVariable(f"o_{i}_{t:%d%H}", lowBound=0)
            m += have + short - over == required
            cost.append(w["short"] * short)
            if t not in problem.handover:             # two crews at the handover is not «too many»
                cost.append(w["excess"] * over)
    rest_zone = problem.zone_of.get(problem.remainder)
    for zone, need in problem.zone_min.items():
        posts = [f for f, z in problem.zone_of.items() if z == zone]
        for t, required in need.items():
            have = pulp.lpSum(cov(f, t) for f in posts)
            short = pulp.LpVariable(f"zs_{zone}_{t:%d%H}", lowBound=0)
            m += have + short >= required
            cost.append(w["zone_short"] * short)
            if zone != rest_zone and t not in problem.handover:
                over = pulp.LpVariable(f"zo_{zone}_{t:%d%H}", lowBound=0)
                m += have - over <= required
                cost.append(w["zone_excess"] * over)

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
                    m += x[key] == 0
                continue
            weight = w["cap"]
        elif done >= ex["target"]:
            weight = target_w
        else:
            continue
        occ = pulp.LpVariable(f"heavy_{person.id}", cat="Binary")
        for key in heavy:
            m += occ >= x[key]
        cost.append(weight * occ)

    # -- re-planning: keep what the earlier plan had, where it costs nothing else
    for (k, f), var in x.items():
        before = problem.previous.get(k)
        if before is not None and before != f:
            cost.append(w["churn"] * var)

    m += pulp.lpSum(cost)
    # Stop within GAP points of the best possible score: an hour short costs 100, so the last
    # fraction of a point only decides between equals – and proving that is what takes the time.
    m.solve(pulp.PULP_CBC_CMD(msg=MSG, timeLimit=TIME_LIMIT, gapAbs=GAP))
    if m.sol_status not in (pulp.LpSolutionOptimal, pulp.LpSolutionIntegerFeasible):
        return None
    out = dict(fixed)
    for h in problem.halves:
        if h.key in fixed:
            continue
        chosen = [f for (k, f), var in x.items() if k == h.key and (var.value() or 0) > 0.5]
        out[h.key] = chosen[0] if chosen else None
    return out
