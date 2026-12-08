"""Grunnbemanning (R26, D132, D137): how many are needed where, hour by hour,
and how each shift group is planned – Administrasjon → Grunnbemanning.

The numbers started in data/seed/staffing_demand.csv (from the department's
Excel file) and are now the app's: a row edited here keeps its values when
the seed changes; a row nobody has edited follows the seed, so corrections
shipped with an update still arrive.
"""
from __future__ import annotations

import sqlite3
from collections import Counter

from app import applog, domain, service

KEY_SEP = "|"
GROUP_MODES = {"planlegg": "Planlegg funksjonene",
               "kun_ansvarsvakt": "Bare ansvarsvakten – resten fordeles etter behov"}
NAMED_GROUPS = ("tidligvakt", "mellomvakt", "senvakt")   # where functions can be «etter behov»


class Invalid(ValueError):
    pass


def row_key(row) -> str:
    return KEY_SEP.join([row["row_type"], row["zone_id"] or "", row["function_ids"] or "", row["day_type"]])


def _label(conn: sqlite3.Connection, row_type: str, zone_id: str, function_ids: str) -> str:
    zones = {r[0]: r[1] for r in conn.execute("SELECT zone_id, name FROM zones")}
    names = {r[0]: r[1] for r in conn.execute("SELECT function_id, name FROM functions")}
    if row_type == "zone_total":
        return f"{zones.get(zone_id, zone_id)} – totalt"
    return " + ".join(names.get(f, f) for f in function_ids.split(";"))


def _bounds(conn: sqlite3.Connection) -> tuple[int, int, int]:
    """Where Dagvakt, Aftenvakt and Nattevakt meet on the clock (07 · 15 · 22
    at SF): the most common end of a dagvakt code and start of a night code."""
    ends, nights = Counter(), Counter()
    for r in conn.execute("SELECT category, start, end FROM shift_codes WHERE kind = 'vanlig' AND utpost_code = 'no'"):
        if r["category"] == "tidligvakt":
            ends[int(r["end"][:2])] += 1
        elif r["category"] == "nattevakt":
            nights[int(r["start"][:2])] += 1
    start = domain.OPERATIONAL_DAY_START.hour
    day_end = ends.most_common(1)[0][0] if ends else 15
    night = nights.most_common(1)[0][0] if nights else 22
    if not start < day_end < night:
        start, day_end, night = 7, 15, 22
    return start, day_end, night


def columns(conn: sqlite3.Connection) -> dict:
    """The hours in shift order (07 … 23, 00 … 06) under Dagvakt, Aftenvakt
    and Nattevakt, each split at its rotation time (R27)."""
    start, day_end, night = _bounds(conn)
    rot = service.rotation_times(conn)
    hours = [(start + i) % 24 for i in range(24)]
    index = {h: i for i, h in enumerate(hours)}

    def part(label: str, a: int, b: int) -> dict:
        width = (b - a) % 24 or 24
        return {"label": label, "start": a, "end": b, "first": index[a], "last": index[a] + width - 1,
                "width": width, "span": f"{a:02d}–{b:02d}"}

    groups = []
    for category, label, a, b in (("tidligvakt", "Dagvakt", start, day_end), ("senvakt", "Aftenvakt", day_end, night),
                                  ("nattevakt", "Nattevakt", night, start)):
        cut = rot.get(category)
        whole = part(label, a, b)
        if cut is not None and cut.minute == 0 and 0 < (cut.hour - a) % 24 < whole["width"]:
            whole["subs"] = [part(f"før {cut.hour:02d}", a, cut.hour), part(f"etter {cut.hour:02d}", cut.hour, b)]
        else:
            whole["subs"] = [part("", a, b)]
        whole["category"] = category
        groups.append(whole)
    return {"hours": hours, "groups": groups}


INFO_ANSVAR = ("Ansvarsvakt", "Én om gangen, hele døgnet – en markering på den som har den (rødt i planen), ikke en "
               "egen plass. Velges etter reglene under Planregler.")


def model(conn: sqlite3.Connection) -> dict:
    rows: dict[str, dict] = {}
    # Only what the planner uses: zone totals, functions and shared groups
    # (the source's «total on duty» was an estimate – the roster says that).
    for r in conn.execute("""SELECT * FROM staffing_demand WHERE category = 'normal'
                             AND row_type IN ('zone_total', 'function', 'function_group') ORDER BY rowid"""):
        key = row_key(r)
        entry = rows.setdefault(key, {
            "key": key, "row_type": r["row_type"], "zone_id": r["zone_id"] or "",
            "function_ids": r["function_ids"] or "", "day_type": r["day_type"],
            "label": _label(conn, r["row_type"], r["zone_id"], r["function_ids"] or ""),
            "hours": [0] * 24, "notes": r["notes"] or "", "edited": False, "new": False})
        entry["hours"][r["hour"]] = r["required"]
        entry["edited"] = entry["edited"] or bool(r["edited"])
    weekday = {k: r for k, r in rows.items() if r["day_type"] == "weekday"}

    # The table (R27): every function, zone by zone. A function has its own
    # numbers, shares them with others (a group), gets the rest of its zone,
    # follows a shift code (the driftskoordinator) or is shared ad hoc in the
    # zone – each shown for what it is.
    sections = []
    for zone in conn.execute("SELECT * FROM zones ORDER BY sort_order"):
        functions = list(conn.execute(
            "SELECT * FROM functions WHERE zone_id = ? AND active = 'yes' AND staffing_mode <> 'adhoc' "
            "ORDER BY sort_order", (zone["zone_id"],)))
        zid = zone["zone_id"]
        if not functions:
            parked = list(conn.execute("SELECT * FROM functions WHERE zone_id = ? AND active <> 'yes' "
                                       "ORDER BY sort_order", (zid,)))
            if parked:                                  # Utposter: shown, not planned yet (R29/5)
                sections.append({"zone_id": zid, "name": zone["name"], "inactive": True, "rows": [
                    {"kind": "info", "label": service.label_in_zone(f["name"], zone["name"]),
                     "function_ids": f["function_id"],
                     "text": "Ikke i bruk ennå – utpostene planlegges ikke (de står med tider i planen)."}
                    for f in parked]})
            continue
        out = []
        # «totalt» for every zone (R29/F11): a minimum. Where the zone's rest is
        # the department's rest (Arbeidsbord), more than the total is fine.
        key = KEY_SEP.join(["zone_total", zid, "", "weekday"])
        total = weekday.get(key)
        if total is None:
            total = {"key": key, "row_type": "zone_total", "zone_id": zid, "function_ids": "",
                     "day_type": "weekday", "label": f"{zone['name']} – totalt", "hours": [0] * 24,
                     "notes": "", "edited": False, "new": True}
            weekday[key] = total
        out.append(dict(total, kind="total", label=f"{zone['name']} – totalt",
                        note="Minst så mange i sonen" + (" – flere går til Arbeidsbord"
                                                          if any(f["staffing_mode"] == "rest" for f in functions)
                                                          else "")))
        shown_groups = set()
        for f in functions:
            fid = f["function_id"]
            label = service.label_in_zone(f["name"], zone["name"])
            group = next((r for r in weekday.values() if r["row_type"] == "function_group"
                          and fid in r["function_ids"].split(";")), None)
            own = weekday.get(KEY_SEP.join(["function", zid, fid, "weekday"]))
            if group:
                if group["key"] in shown_groups:
                    continue
                shown_groups.add(group["key"])
                names = {r[0]: service.label_in_zone(r[1], zone["name"]) for r in conn.execute(
                    "SELECT function_id, name FROM functions")}
                out.append(dict(group, kind="fn", label=" + ".join(names.get(x, x) for x in group["function_ids"].split(";")),
                                note="Felles antall for funksjonene"))
            elif own:
                out.append(dict(own, kind="fn", label=label))
            elif f["lead_codes"]:
                codes = ", ".join(c for c in f["lead_codes"].split(";") if c)
                out.append({"kind": "info", "label": label, "function_ids": fid,
                            "text": f"Den som har vaktkoden {codes}. Ingen antall – én om dagen."})
                out.append({"kind": "info", "label": INFO_ANSVAR[0], "text": INFO_ANSVAR[1]})
            elif f["staffing_mode"] in ("remainder", "rest"):
                if f["staffing_mode"] == "remainder" or any(total["hours"]):
                    out.append({"kind": "rest", "label": label, "zone_id": zid, "function_ids": fid,
                                "text": "Resten av sonen – regnes ut"})
                else:
                    out.append({"kind": "info", "label": label, "function_ids": fid,
                                "text": "Resten – alle som ikke trengs på funksjonene over og under."})
            elif f["staffing_mode"] == "adhoc_zone":
                out.append({"kind": "info", "label": label, "function_ids": fid,
                            "text": "Fordeles ad hoc i sonen – det er antallet for sonen totalt som teller."})
            else:                                       # a function that has had no numbers yet
                key = KEY_SEP.join(["function", zid, fid, "weekday"])
                row = {"key": key, "row_type": "function", "zone_id": zid, "function_ids": fid,
                       "day_type": "weekday", "label": label, "hours": [0] * 24, "notes": "", "edited": False,
                       "new": True}
                weekday[key] = row
                out.append(dict(row, kind="fn"))
        sections.append({"zone_id": zid, "name": zone["name"], "rows": out})

    groups = service.shift_group_modes(conn)
    fmodes = service.function_modes(conn)
    functions = [dict(r) for r in conn.execute(
        "SELECT function_id, name, zone_id FROM functions WHERE active = 'yes' AND staffing_mode = 'demand' "
        "AND COALESCE(lead_codes, '') = '' ORDER BY sort_order")]
    for f in functions:
        f["etter_behov"] = {c: fmodes.get((f["function_id"], c)) == "etter_behov" for c in NAMED_GROUPS}
    cols = columns(conn)
    return {
        "worktables": [dict(r) for r in conn.execute("SELECT * FROM worktables ORDER BY sort_order, name")],
        "rows": list(weekday.values()),                 # every row whose numbers can be edited
        "sections": sections,
        "hours": cols["hours"], "column_groups": cols["groups"],
        # where a vertical rule goes: a shift group starts (strong) or its part after the rotation (light)
        "edges": {**{sub["first"]: "bm-sedge" for g in cols["groups"] for sub in g["subs"][1:]},
                  **{g["first"]: "bm-gedge" for g in cols["groups"][1:]}},
        "night_unused": groups.get("nattevakt", "planlegg") == "kun_ansvarsvakt",
        "groups": [{"category": c, "label": service.SHIFT_CATEGORY_LABELS[c],
                    "mode": groups.get(c, "planlegg")} for c in service.SHIFT_CATEGORY_ORDER],
        "group_modes": GROUP_MODES,
        "functions": functions,
        "named_groups": [(c, service.SHIFT_CATEGORY_LABELS[c]) for c in NAMED_GROUPS],
    }


def save_numbers(conn: sqlite3.Connection, changes: list[dict]) -> str:
    """changes: [{key, hour, value}] – only what changed on the page."""
    current = {r["key"]: r for r in model(conn)["rows"]}
    touched: dict[str, list[str]] = {}
    with conn:
        for c in changes:
            key, hour = str(c.get("key", "")), c.get("hour")
            if key not in current or not isinstance(hour, int) or not 0 <= hour < 24:
                raise Invalid("Ukjent rad eller time – last siden på nytt.")
            try:
                value = int(c.get("value"))
            except (TypeError, ValueError):
                raise Invalid("Antall må være et helt tall.") from None
            if not 0 <= value <= 30:
                raise Invalid("Antall må være mellom 0 og 30.")
            row = current[key]
            if row["hours"][hour] == value:
                continue
            if row.get("new"):                          # first numbers for this function
                conn.executemany(
                    "INSERT INTO staffing_demand (row_type, zone_id, function_ids, category, day_type, hour, required, "
                    "notes, edited) VALUES (?, ?, ?, 'normal', ?, ?, 0, NULL, 1)",
                    [(row["row_type"], row["zone_id"], row["function_ids"], row["day_type"], h) for h in range(24)])
                row["new"] = False
            conn.execute(
                """UPDATE staffing_demand SET required = ?, edited = 1
                   WHERE row_type = ? AND COALESCE(zone_id, '') = ? AND COALESCE(function_ids, '') = ?
                     AND day_type = ? AND category = 'normal' AND hour = ?""",
                (value, row["row_type"], row["zone_id"], row["function_ids"], row["day_type"], hour))
            conn.execute(
                """UPDATE staffing_demand SET edited = 1
                   WHERE row_type = ? AND COALESCE(zone_id, '') = ? AND COALESCE(function_ids, '') = ?
                     AND day_type = ? AND category = 'normal'""",
                (row["row_type"], row["zone_id"], row["function_ids"], row["day_type"]))
            touched.setdefault(row["label"], []).append(f"kl. {hour:02d}: {row['hours'][hour]} → {value}")
            row["hours"][hour] = value
        for label, what in touched.items():
            applog.log(conn, "regler", f"Grunnbemanning, {label}: {', '.join(what)}.")
    n = sum(len(v) for v in touched.values())
    return (f"{n} time{'r' if n != 1 else ''} endret. Gjelder nye forslag – lag forslag på nytt for dager "
            "som allerede er planlagt." if n else "Ingen endringer å lagre.")


def save_group_modes(conn: sqlite3.Connection, form) -> str:
    current = service.shift_group_modes(conn)
    changed = []
    with conn:
        for c in service.SHIFT_CATEGORY_ORDER:
            mode = form.get(f"mode_{c}")
            if mode is None or mode == current.get(c, "planlegg"):
                continue
            if mode not in GROUP_MODES:
                raise Invalid("Ukjent valg.")
            conn.execute("INSERT INTO shift_group_modes (category, mode, edited) VALUES (?, ?, 1) "
                         "ON CONFLICT(category) DO UPDATE SET mode = excluded.mode, edited = 1", (c, mode))
            changed.append(f"{service.SHIFT_CATEGORY_LABELS[c]}: {GROUP_MODES[mode].lower()}")
        for line in changed:
            applog.log(conn, "regler", f"Vaktgruppe – {line}.")
    return "Lagret: " + "; ".join(changed) + "." if changed else "Ingen endringer å lagre."


def save_function_modes(conn: sqlite3.Connection, form) -> str:
    fmodes = service.function_modes(conn)
    names = {r[0]: r[1] for r in conn.execute("SELECT function_id, name FROM functions")}
    changed = []
    with conn:
        for f in model(conn)["functions"]:
            for c in NAMED_GROUPS:
                want = bool(form.get(f"eb_{f['function_id']}_{c}"))
                have = fmodes.get((f["function_id"], c)) == "etter_behov"
                if want == have:
                    continue
                if want:
                    conn.execute("INSERT INTO function_modes (function_id, category, mode, edited) "
                                 "VALUES (?, ?, 'etter_behov', 1) ON CONFLICT(function_id, category) "
                                 "DO UPDATE SET mode = 'etter_behov', edited = 1", (f["function_id"], c))
                else:
                    conn.execute("INSERT INTO function_modes (function_id, category, mode, edited) "
                                 "VALUES (?, ?, 'navngitt', 1) ON CONFLICT(function_id, category) "
                                 "DO UPDATE SET mode = 'navngitt', edited = 1", (f["function_id"], c))
                changed.append(f"{names.get(f['function_id'])} på {service.SHIFT_CATEGORY_LABELS[c].lower()}: "
                               + ("fordeles etter behov" if want else "fordeles spesifikt"))
        for line in changed:
            applog.log(conn, "regler", f"Grunnbemanning – {line}.")
    return "Lagret: " + "; ".join(changed) + "." if changed else "Ingen endringer å lagre."


def reset(conn: sqlite3.Connection) -> str:
    """Back to the standard (the seed) for numbers and modes."""
    from app import importer
    with conn:
        conn.execute("UPDATE staffing_demand SET edited = 0")
        conn.execute("UPDATE shift_group_modes SET edited = 0")
        conn.execute("UPDATE function_modes SET edited = 0")
        conn.execute("UPDATE worktables SET edited = 0")
        importer.seed_staffing(conn)
        importer.seed_rules(conn)
        applog.log(conn, "regler", "Grunnbemanning tilbakestilt til standard.")
    return "Grunnbemanningen er tilbakestilt til standard."


def save_worktables(conn: sqlite3.Connection, form) -> str:
    """The worktable rows (D133), in the order they stand on the page.
    Fields per row i: id_i, name_i, tables_i, active_i, remove_i."""
    import re
    indexes = sorted({int(k.split("_", 1)[1]) for k in form.keys() if re.fullmatch(r"name_\d+", k)})
    existing = {r["row_id"]: dict(r) for r in conn.execute("SELECT * FROM worktables")}
    seen, changed, order = set(), [], 0
    with conn:
        for i in indexes:
            name = str(form.get(f"name_{i}", "")).strip()[:60]
            row_id = str(form.get(f"id_{i}", "")).strip()
            if form.get(f"remove_{i}"):
                if row_id in existing:
                    conn.execute("DELETE FROM worktables WHERE row_id = ?", (row_id,))
                    conn.execute("UPDATE assignments SET worktable_id = NULL WHERE worktable_id = ?", (row_id,))
                    changed.append(f"«{existing[row_id]['name']}» fjernet")
                continue
            if not name:
                if row_id:
                    raise Invalid("Hver rad må ha et navn.")
                continue                                   # an empty new row
            try:
                tables = int(form.get(f"tables_{i}", 1))
            except (TypeError, ValueError):
                raise Invalid(f"Antall arbeidsstasjoner for «{name}» må være et tall.") from None
            if not 1 <= tables <= 9:
                raise Invalid(f"Antall arbeidsstasjoner for «{name}» må være mellom 1 og 9.")
            active = 1 if form.get(f"active_{i}") else 0
            order += 1
            if row_id not in existing:
                base = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_") or "bord"
                row_id, n = base, 2
                while row_id in existing or row_id in seen:
                    row_id, n = f"{base}_{n}", n + 1
                conn.execute("INSERT INTO worktables (row_id, name, tables, sort_order, active, edited) "
                             "VALUES (?, ?, ?, ?, ?, 1)", (row_id, name, tables, order, active))
                changed.append(f"«{name}» lagt til")
            else:
                before = existing[row_id]
                if (before["name"], before["tables"], before["sort_order"], before["active"]) != (name, tables, order, active):
                    conn.execute("UPDATE worktables SET name = ?, tables = ?, sort_order = ?, active = ?, edited = 1 "
                                 "WHERE row_id = ?", (name, tables, order, active, row_id))
                    changed.append(f"«{name}» endret")
            seen.add(row_id)
        for line in changed:
            applog.log(conn, "regler", f"Grunnbemanning, arbeidsbord: {line}.")
    return "Lagret: " + ", ".join(changed) + "." if changed else "Ingen endringer å lagre."
