"""The planner as an optimisation (R29, D140): the best plan for the day by
the evaluator's own score (app.evaluate), found with an integer program:
PuLP with the HiGHS solver (the highspy module – runs inside Python, so it
works where group policy blocks separate programs), or CBC where HiGHS is
missing and cbc.exe may run.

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
_SOLVER: str | None = None          # "HiGHS" or "CBC" – the first that works here


def _make_solver(name: str):
    import pulp
    if name == "HiGHS":
        # In-process (the highspy module inside python.exe): works where group
        # policy blocks separate programs such as cbc.exe (R29, WinError 1260).
        return pulp.HiGHS(msg=MSG, timeLimit=TIME_LIMIT, gapAbs=GAP)
    return pulp.PULP_CBC_CMD(msg=MSG, timeLimit=TIME_LIMIT, gapAbs=GAP)


def status() -> tuple[bool, str]:
    """(works, which solver / why not). A tiny problem is actually solved
    with each candidate, since importing PuLP proves little: CBC is a
    separate program (cbc.exe) that a locked-down PC may refuse to run."""
    global _STATUS, _SOLVER
    if _STATUS is None:
        try:
            import pulp
        except ImportError:
            _STATUS = (False, "PuLP er ikke installert")
            return _STATUS
        problems = []
        for name in ("HiGHS", "CBC"):
            try:
                m = pulp.LpProblem("probe", pulp.LpMinimize)
                v = pulp.LpVariable("v", cat="Binary")
                m += v
                m += v >= 1
                m.solve(_make_solver(name))
                if m.sol_status == pulp.LpSolutionOptimal and (v.value() or 0) > 0.5:
                    _SOLVER = name
                    _STATUS = (True, name)
                    return _STATUS
                problems.append(f"{name}: svarte ikke riktig")
            except Exception as error:                # not installed, or blocked
                problems.append(f"{name}: {type(error).__name__}: {error}")
        _STATUS = (False, "; ".join(problems))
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

    # -- the ansvarsvakt (R29): when the DK isn't there, someone from the planned
    # shifts holds it – and stays in ren sone all shift, on the same post, without
    # rotating: Sterrad + poliklinikker/løspakk if possible (ansvar = 1), else
    # Arbeidsbord (2). Mellomvakt never holds it (D131).
    from app import ansvar as ansvar_mod
    holder = {}
    if problem.ansvar_posts and problem.ansvar_slots:
        for person in problem.people.values():
            if person.id not in problem.ansvar_people or person.category in ansvar_mod.NEVER or person.lead:
                continue
            hs = sorted(problem.halves_of(person.id), key=lambda h: h.start)
            if not hs or any(not any((h.key, f) in x for f in problem.ansvar_posts) for h in hs
                             if h.key not in fixed):
                continue                                  # can't stand on an ansvarsvakt post
            if any(h.key in fixed and fixed[h.key] not in problem.ansvar_posts for h in hs):
                continue
            a = pulp.LpVariable(f"ansvar_{person.id}", cat="Binary")
            holder[person.id] = a
            cost.append(w["ansvar_holder"] * a)
            for h in hs:
                m += pulp.lpSum(placed(h.key, f) for f in problem.ansvar_posts) >= a
                fallback = pulp.lpSum(placed(h.key, f) for f, rank in problem.ansvar_posts.items() if rank > 1)
                pen = pulp.LpVariable(f"ansvar_fb_{person.id}_{h.index}", lowBound=0)
                m += pen >= fallback + a - 1
                cost.append(w["ansvar_fallback"] * pen / len(hs))
            for h0, h1 in zip(hs, hs[1:]):                # the same post all shift: no rotation
                for f in problem.ansvar_posts:
                    m += placed(h0.key, f) - placed(h1.key, f) <= 1 - a
                    m += placed(h1.key, f) - placed(h0.key, f) <= 1 - a
        for t in problem.ansvar_slots:
            here = [a for e, a in holder.items() if any(h.share(t) >= 0.5 for h in problem.halves_of(e))]
            gap = pulp.LpVariable(f"ansvar_gap_{t:%d%H}", lowBound=0)
            m += pulp.lpSum(here) + gap >= 1
            cost.append(w["ansvar_gap"] * gap)

    # -- re-planning: keep what the earlier plan had, where it costs nothing else
    for (k, f), var in x.items():
        before = problem.previous.get(k)
        if before is not None and before != f:
            cost.append(w["churn"] * var)

    m += pulp.lpSum(cost)
    # Stop within GAP points of the best possible score: an hour short costs 100, so the last
    # fraction of a point only decides between equals – and proving that is what takes the time.
    m.solve(_make_solver(_SOLVER or "HiGHS"))
    if m.sol_status not in (pulp.LpSolutionOptimal, pulp.LpSolutionIntegerFeasible):
        return None
    problem.holders = {e for e, a in holder.items() if (a.value() or 0) > 0.5}
    out = dict(fixed)
    for h in problem.halves:
        if h.key in fixed:
            continue
        chosen = [f for (k, f), var in x.items() if k == h.key and (var.value() or 0) > 0.5]
        out[h.key] = chosen[0] if chosen else None
    return out
