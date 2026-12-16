"""«Hvorfor?» in the day editor (R31, D149): why a person stands where they
do, and a one-line summary of the day's plan – in the words of the rule
catalogue (app.rulebook), with the rule's number so a manager can look it up
on Planregler. Managers only: none of this goes on the board or on paper.

Everything is read back from the stored plan and the same DayProblem and
evaluation the planner uses, so the explanation can't disagree with what
the planner was trying to do.
"""
from __future__ import annotations

import datetime as dt
import sqlite3

from app import ansvar, evaluate, problem as problem_mod, rulebook, service


def _span(a: dt.datetime, b: dt.datetime) -> str:
    return f"{a:%H}" + (f".{a:%M}" if a.minute else "") + "–" + f"{b:%H}" + (f".{b:%M}" if b.minute else "")


def _hhmm(value: str) -> str:
    """«07:00» → «07», «13:30» → «13.30»."""
    return value[:2] if value[3:5] == "00" else f"{value[:2]}.{value[3:5]}"


def _line(text: str, rule: str | None = None) -> dict:
    return {"text": text, "rule": rule, "title": rulebook.BY_ID[rule].title if rule in rulebook.BY_ID else None}


def person(conn: sqlite3.Connection, date: dt.date, employee_id: str) -> dict:
    """{name, hours, lines: [{text, rule, title}]} for one person on one day."""
    from app import planner
    shifts = planner.day_shifts(conn, date)
    shift = shifts.get(employee_id)
    name_row = conn.execute("SELECT display_name FROM employees WHERE employee_id = ?", (employee_id,)).fetchone()
    name = name_row[0] if name_row else employee_id
    if shift is None:
        return {"name": name, "hours": "", "lines": [_line("Ikke på jobb denne dagen.")]}
    hours = f"{shift['start'][:5]}–{shift['end'][:5]}"
    group = rulebook.GROUP_NAMES.get(shift["category"], shift["category"])
    lines: list[dict] = []
    day = problem_mod.build(conn, date)
    ctx = {"names": day.names,
           "zones": {r[0]: r[1] for r in conn.execute("SELECT zone_id, name FROM zones")},
           "functions": {r["function_id"]: dict(r) for r in conn.execute("SELECT function_id, zone_id FROM functions")}}

    class Names(dict):
        def __missing__(self, f):
            return rulebook.place(ctx, f)
    names = Names()

    # not planned: the whole shift group is «etter behov» (nights, weekends)
    p = day.people.get(employee_id)
    holds = [h for h in ansvar.stored(conn, date) if h["employee_id"] == employee_id]
    if p is None:
        lines.append(_line(f"På {group} fordeles arbeidet etter behov – ingen navngis.", "4.1"))
        for h in holds:
            lines.append(_line(f"Har ansvarsvakten {_hhmm(h['start'])}–{_hhmm(h['end'])}.", "6.4"))
        return {"name": name, "hours": hours, "lines": lines}

    rows = list(conn.execute("SELECT * FROM assignments WHERE plan_date = ? AND employee_id = ? ORDER BY start",
                             (date.isoformat(), employee_id)))
    placement = evaluate.placement_from_rows(day, list(conn.execute(
        "SELECT * FROM assignments WHERE plan_date = ? ORDER BY start", (date.isoformat(),))))
    halves = sorted(day.halves_of(employee_id), key=lambda h: h.start)
    posts = [placement.get(h.key) for h in halves]

    # where, half by half
    runs: list[list] = []                              # consecutive halves on the same post as one
    for h, f in zip(halves, posts):
        if runs and runs[-1][2] == f:
            runs[-1][1] = h.end
        else:
            runs.append([h.start, h.end, f])
    where = [f"{_span(a, b)} {'på ' + names[f] if f else 'uten plassering'}" for a, b, f in runs]
    if where:
        lines.append(_line("Står " + rulebook.join(where) + "."))

    # a lead code
    if p.lead:
        lines.append(_line(f"Har vaktkode {p.code}, som gir fast plass som {names[p.lead].lower()} hele vakten.",
                           "1.5"))

    # the ansvarsvakt
    for h in holds:
        rule = "6.1" if p.lead else "6.3" if any(f in day.ansvar_posts for f in posts) else "6.2"
        lines.append(_line(f"Har ansvarsvakten {_hhmm(h['start'])}–{_hhmm(h['end'])}"
                           + (" og står derfor på samme funksjon hele vakten." if rule == "6.3" else "."), rule))

    # the rotation
    if len(halves) == 1 and not p.lead:
        t = service.rotation_times(conn).get(p.category)
        if not t:
            lines.append(_line(f"{group.capitalize()} rullerer ikke.", "5.1"))
    for h0, h1, a, b in zip(halves, halves[1:], posts, posts[1:]):
        if p.lead or a is None or b is None:
            continue
        when = f"kl. {h1.start:%H}" + (f".{h1.start:%M}" if h1.start.minute else "")
        if a in day.side_a and b in day.side_b:
            lines.append(_line(f"Byttet med reserven {when}: {names[a]} → {names[b]}.", "5.2"))
        elif a in day.side_b and b in day.side_a:
            lines.append(_line(f"Kom fra reserven {when} og tok plassen til en som byttet.", "5.2"))
        elif a == b and a in day.side_a:
            if not ((day.side_b - {day.adhoc}) & p.eligible):
                lines.append(_line(f"Blir på {names[a]} hele vakten: kan ikke stå på "
                                   f"{rulebook.join([names[f] for f in sorted(day.side_b - {day.adhoc})])}.", "5.2"))
            else:
                lines.append(_line(f"Blir på {names[a]} hele vakten: det var flere som skulle bytte enn det var plass til.",
                                   "5.5"))
        elif a == b and any(holds):
            pass                                              # said above: the ansvarsvakt doesn't rotate
        elif a == b and a not in day.side_b:
            lines.append(_line(f"{names[a]} bytter ikke ved rulleringen.", "5.4"))
        elif a in day.side_b and b not in day.side_b:
            lines.append(_line(f"Hentet fra reserven {when}, fordi {names[b]} trengte flere.", "5.3"))
        elif b in day.side_b and a not in day.side_b:
            lines.append(_line(f"Gikk til reserven {when}, fordi {names[a]} trengte færre.", "5.3"))

    # «Fleksibel» (R36): Arbeidsbord was full, or nothing else fits
    if any(f == day.adhoc for f in posts) and day.remainder in p.eligible and day.bord_capacity:
        lines.append(_line(f"Står i Fleksibel: {day.names.get(day.remainder, 'Arbeidsbord')} var fullt "
                           f"({day.bord_capacity} arbeidsstasjoner), og ingen annen funksjon manglet folk.", "4.4"))
    elif any(f is None or f == day.adhoc for f in posts) and posts:
        lines.append(_line("Passet ikke på noen funksjon som manglet folk.", "4.3"))

    # by hand, locked
    if any(r["locked"] for r in rows):
        lines.append(_line("Plasseringen er låst – planleggeren flytter den ikke."))
    elif any(r["source"] == "manuell" for r in rows):
        lines.append(_line("Flyttet for hånd i planen."))

    # what they can't do
    grid = [f["function_id"] for f in service.grid_functions(conn)]
    cannot = [names[f] for f in grid if f not in p.eligible and f in day.names]
    if cannot and not p.lead:
        lines.append(_line(f"Kan ikke settes på {rulebook.join(cannot)} (kompetanse, stilling eller fritak).", "1.1"))

    # heavy work this week
    ex = day.exposure
    done = ex.get("week", {}).get(employee_id, 0)
    heavy_today = any(ex.get("load", {}).get((h.key, f), (0, 0))[1] >= ex.get("threshold", 99)
                      for h, f in zip(halves, posts) if f)
    limits = f"(mål {ex.get('target')}, grense {ex.get('cap')} per uke)"
    sessions = f"{done} tung{'e' if done != 1 else ''} økt{'er' if done != 1 else ''}"
    if heavy_today and not done:
        lines.append(_line(f"Har tungt arbeid i dag – den første tunge økten denne uken {limits}.", "7.3"))
    elif heavy_today:
        lines.append(_line(f"Har tungt arbeid i dag, og har hatt {sessions} tidligere denne uken {limits}.", "7.3"))
    elif done:
        lines.append(_line(f"Har hatt {sessions} tidligere denne uken {limits}.", "7.3"))

    # rules this plan breaks for them (after a manual edit)
    ev = evaluate.evaluate(day, placement)
    rule_of = {"competency": "1.1", "lead": "1.5", "etter_behov": "4.1", "move": "5.4"}
    for check, who, text in ev.hard:
        if who == employee_id:
            lines.append(_line(f"Bryter en regel: {text}.", rule_of.get(check)))
    return {"name": name, "hours": hours, "lines": lines}


def summary(conn: sqlite3.Connection, date: dt.date) -> dict | None:
    """One line about the whole plan: rules broken, hours short/too many,
    people who didn't rotate. None when nothing is planned."""
    if not conn.execute("SELECT 1 FROM assignments WHERE plan_date = ? LIMIT 1", (date.isoformat(),)).fetchone():
        return None
    day = problem_mod.build(conn, date)
    placement = evaluate.placement_from_rows(day, list(conn.execute(
        "SELECT * FROM assignments WHERE plan_date = ? ORDER BY start", (date.isoformat(),))))
    ev = evaluate.evaluate(day, placement)
    m = ev.metrics()

    def hours(x: float) -> str:
        x = round(x * 2) / 2
        whole = int(x) if x == int(x) else str(x).replace(".", ",")
        return f"{whole} time{'r' if x != 1 else ''}"

    zones = {r[0]: r[1] for r in conn.execute("SELECT zone_id, name FROM zones")}
    ctx = {"names": day.names, "zones": zones,
           "functions": {r["function_id"]: dict(r) for r in conn.execute("SELECT function_id, zone_id FROM functions")}}

    def name(f: str) -> str:
        return rulebook.place(ctx, f)                  # «Produksjon i uren sone»

    def runs(cases: dict, label_of) -> list[str]:
        """{(key, slot): amount} → «Sterrad kl. 18–20: 1 for lite», consecutive hours with
        the same amount together (R34)."""
        by_key: dict = {}
        for (key, t), amount in cases.items():
            if amount >= 0.5:
                by_key.setdefault(key, []).append((t, round(amount * 2) / 2))
        lines = []
        for key, items in sorted(by_key.items(), key=lambda kv: min(t for t, _ in kv[1])):
            items.sort()
            start, last, amount = items[0][0], items[0][0], items[0][1]
            for t, a in items[1:] + [(None, None)]:
                if t is not None and a == amount and (t - last).total_seconds() == 3600:
                    last = t
                    continue
                n = int(amount) if amount == int(amount) else str(amount).replace(".", ",")
                lines.append({"what": label_of(key), "when": f"kl. {start:%H}–{(last + dt.timedelta(hours=1)):%H}",
                              "amount": n})
                if t is not None:
                    start, last, amount = t, t, a
        return lines

    def post_label(posts) -> str:
        return " + ".join(name(f) for f in posts)

    short_lines = runs(ev.short, post_label) + runs(ev.zone_short, lambda z: f"{zones.get(z, z)} totalt")
    excess_lines = runs(ev.excess, post_label)

    # who didn't rotate, when, and why (R34: precise, not just «stood in uren»)
    stay_lines = []
    reserve = " / ".join(sorted(day.names.get(f, f) for f in day.side_b - {day.adhoc})) or "reserven"
    for person in day.people.values():
        hs = sorted(day.halves_of(person.id), key=lambda h: h.start)
        for h0, h1 in zip(hs, hs[1:]):
            a, b = placement.get(h0.key), placement.get(h1.key)
            if a is not None and a == b and a in day.side_a and not person.lead:
                why = (f"kan ikke stå på {reserve}" if not ((day.side_b - {day.adhoc}) & person.eligible)
                       else f"for få på {reserve} å bytte med")
                stay_lines.append({"what": person.name, "when": f"kl. {h1.start:%H:%M}",
                                   "detail": f"ble på {name(a)} – {why}"})

    parts = []
    hard = m["hard"]
    parts.append({"key": "hard", "text": "Ingen regler er brutt" if not hard else f"{hard} regelbrudd", "ok": not hard,
                  "family": None,
                  "lines": [{"what": t, "when": "", "detail": ""} for _, _, t in ev.hard] if hard else [],
                  "empty": "Kompetanse, faste plasser, «etter behov» og rulleringen er fulgt for alle."})
    short = m["short_hours"] + m["zone_short_hours"]
    if short >= 0.5:
        parts.append({"key": "short", "text": f"{hours(short)} med for få", "ok": False, "family": 3,
                      "lines": [{"what": l["what"], "when": l["when"], "detail": f"{l['amount']} for lite"} for l in short_lines]})
    if m["excess_hours"] >= 0.5:
        parts.append({"key": "excess", "text": f"{hours(m['excess_hours'])} med for mange", "ok": None, "family": 3,
                      "lines": [{"what": l["what"], "when": l["when"], "detail": f"{l['amount']} for mye"} for l in excess_lines],
                      "note": "Timen ved vaktskiftet, når to vaktgrupper er på jobb samtidig, telles ikke."})
    if m["not_rotated"]:
        n = len(stay_lines) or m["not_rotated"]
        parts.append({"key": "stay", "text": f"{n} rullerte ikke", "ok": None, "family": 5, "lines": stay_lines,
                      "note": "Ble stående i uren sone etter rulleringspunktet i stedet for å bytte med reserven."})
    for part in parts:
        part["tip"] = "\n".join(" ".join(x for x in (l["what"], l["when"], l.get("detail", "")) if x)
                                for l in part["lines"][:12]) or part.get("empty", "")
    return {"parts": parts, "hard": [t for _, _, t in ev.hard]}
