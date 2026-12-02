"""Bemanning (R26, D132): how many are needed where, hour by hour, and how
each shift group is planned – Administrasjon → Bemanning.

The numbers started in data/seed/staffing_demand.csv (from the department's
Excel file) and are now the app's: a row edited here keeps its values when
the seed changes; a row nobody has edited follows the seed, so corrections
shipped with an update still arrive.
"""
from __future__ import annotations

import datetime as dt
import sqlite3

from app import applog, service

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
        return f"{zones.get(zone_id, zone_id)} – i alt"
    return " + ".join(names.get(f, f) for f in function_ids.split(";"))


def blocks(conn: sqlite3.Connection) -> list[dict]:
    """The hour bands shown above the grid: dagvakt before/after its rotation,
    aftenvakt before/after, night – from the rotation times (Planregler)."""
    rot = service.rotation_times(conn)
    day = rot.get("tidligvakt") or dt.time(11)
    eve = rot.get("senvakt") or dt.time(18)
    edges = [(7, day.hour, "Dag før"), (day.hour, 15, "Dag etter"), (15, eve.hour, "Aften før"),
             (eve.hour, 22, "Aften etter")]
    out = [{"label": "Natt", "start": 0, "end": 7}]
    out += [{"label": label, "start": a, "end": b} for a, b, label in edges if b > a]
    out.append({"label": "Natt", "start": 22, "end": 24})
    return out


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
            "hours": [0] * 24, "notes": r["notes"] or "", "edited": False})
        entry["hours"][r["hour"]] = r["required"]
        entry["edited"] = entry["edited"] or bool(r["edited"])
    zone_order = {r[0]: r[1] for r in conn.execute("SELECT zone_id, sort_order FROM zones")}
    weekday = sorted((r for r in rows.values() if r["day_type"] == "weekday"),
                     key=lambda r: (zone_order.get(r["zone_id"], 99), r["row_type"] != "zone_total", r["label"]))
    groups = service.shift_group_modes(conn)
    fmodes = service.function_modes(conn)
    functions = [dict(r) for r in conn.execute(
        "SELECT function_id, name, zone_id FROM functions WHERE active = 'yes' AND staffing_mode = 'demand' "
        "AND COALESCE(lead_codes, '') = '' ORDER BY sort_order")]
    for f in functions:
        f["etter_behov"] = {c: fmodes.get((f["function_id"], c)) == "etter_behov" for c in NAMED_GROUPS}
    return {
        "worktables": [dict(r) for r in conn.execute("SELECT * FROM worktables ORDER BY sort_order, name")],
        "rows": weekday,
        "weekend_rows": [r for r in rows.values() if r["day_type"] != "weekday"],
        "blocks": blocks(conn),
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
            applog.log(conn, "regler", f"Bemanning, {label}: {', '.join(what)}.")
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
                               + ("fordeles etter behov" if want else "navngis"))
        for line in changed:
            applog.log(conn, "regler", f"Bemanning – {line}.")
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
        applog.log(conn, "regler", "Bemanning tilbakestilt til standard.")
    return "Bemanningen er tilbakestilt til standard."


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
                raise Invalid(f"Antall bord for «{name}» må være et tall.") from None
            if not 1 <= tables <= 9:
                raise Invalid(f"Antall bord for «{name}» må være mellom 1 og 9.")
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
            applog.log(conn, "regler", f"Bemanning, arbeidsbord: {line}.")
    return "Lagret: " + ", ".join(changed) + "." if changed else "Ingen endringer å lagre."
