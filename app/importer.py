"""Import data/seed/*.csv into the SQLite database.

Usage:  python -m app.importer [--demo] [--db PATH]

M1 scope: master data is fully reloaded (wipe + insert) from the seed CSVs;
runtime tables (roster, absences, plans) are left untouched. The richer
import pipeline — Excel workbooks in data/import/, structure-drift warnings
(D54), diff summaries, refusal to break published plans — lands with the
admin UI. Run scripts/validate_seed.py first; this importer assumes valid
seed files.
"""
from __future__ import annotations

import argparse
import sqlite3
from pathlib import Path

from app import csvfile, db

SEED_DIR = db.REPO_ROOT / "data" / "seed"


def read_csv(name: str) -> list[dict]:
    return csvfile.read(SEED_DIR / name)   # «;» or «,», UTF-8 or Windows-1252 (D112)


def insert(conn: sqlite3.Connection, table: str, columns: list[str], rows: list[tuple]) -> int:
    placeholders = ", ".join("?" for _ in columns)
    conn.executemany(
        f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})", rows
    )
    return len(rows)


def import_seed(conn: sqlite3.Connection, people: bool = True) -> dict[str, int]:
    """Reload master data from data/seed/. With people=False (real mode, D89)
    the people tables are left alone — real staff come from the imports and
    the seed's fictional staff must never mix with them."""
    counts: dict[str, int] = {}
    for table in db.MASTER_TABLES:
        if people or table not in db.PEOPLE_TABLES:
            conn.execute(f"DELETE FROM {table}")

    counts["zones"] = insert(conn, "zones", ["zone_id", "name", "sort_order", "notes"], [
        (r["zone_id"], r["name"], int(r["sort_order"]), r["notes"]) for r in read_csv("zones.csv")
    ])
    counts["functions"] = insert(
        conn, "functions",
        ["function_id", "zone_id", "name", "short_name", "staffing_mode", "active",
         "sort_order", "fill_priority", "lead_codes", "highlight", "notes"],
        [(r["function_id"], r["zone_id"], r["name"], r["short_name"], r["staffing_mode"],
          r["active"], int(r["sort_order"]), int(r["fill_priority"]) if r.get("fill_priority") else None,
          r.get("lead_codes") or None, r.get("highlight") or None, r["notes"]) for r in read_csv("functions.csv")],
    )
    counts["competency_types"] = insert(
        conn, "competency_types", ["competency_id", "name", "source_column", "notes"],
        [(r["competency_id"], r["name"], r["source_column"], r["notes"])
         for r in read_csv("competency_types.csv")],
    )
    counts["function_competencies"] = insert(
        conn, "function_competencies", ["function_id", "competency_id", "priority", "notes"],
        [(r["function_id"], r["competency_id"], int(r["priority"]), r["notes"])
         for r in read_csv("function_competencies.csv")],
    )
    counts["function_intensity"] = insert(
        conn, "function_intensity", ["function_id", "start", "end", "intensity", "notes"],
        [(r["function_id"], r["start"], r["end"], float(r["intensity"]), r["notes"])
         for r in read_csv("function_intensity.csv")],
    )
    from app import workload
    workload.apply_overrides(conn)            # functions changed under Arbeidsbelastning keep their profile (D151)

    counts["staffing_demand"] = seed_staffing(conn)

    counts["shift_codes"] = seed_shift_codes(conn)
    counts.update(seed_rules(conn))
    counts["opening_hours"] = insert(
        conn, "opening_hours",
        ["period_type", "shift_type", "sort_order", "weekday", "weekday_num", "start", "end"],
        [(r["period_type"], r["shift_type"], int(r["sort_order"]), r["weekday"],
          int(r["weekday_num"]), r["start"], r["end"]) for r in read_csv("opening_hours.csv")],
    )
    counts["worktable_types"] = insert(
        conn, "worktable_types", ["worktable_type", "notes"],
        [(r["worktable_type"], r["notes"]) for r in read_csv("worktable_types.csv")],
    )
    counts["weekday_rules"] = insert(
        conn, "weekday_rules",
        ["function_id", "category", "weekday", "rule", "start", "end", "count", "source_text"],
        [(r["function_id"], r["category"], r["weekday"], r["rule"], r["start"], r["end"],
          int(r["count"] or 0), r["source_text"]) for r in read_csv("weekday_rules.csv")],
    )
    db.sync_shift_codes(conn)
    seed_positions(conn)
    if not people:
        return counts
    counts["employees"] = insert(
        conn, "employees",
        ["employee_id", "source_label", "first_name", "last_name", "display_name", "works_at"],
        [(r["employee_id"], r["source_label"], r["first_name"], r["last_name"],
          r["display_name"], r["works_at"]) for r in read_csv("employees.csv")],
    )
    counts["employee_competencies"] = insert(
        conn, "employee_competencies", ["employee_id", "competency_id", "status"],
        [(r["employee_id"], r["competency_id"], r["status"])
         for r in read_csv("employee_competencies.csv")],
    )
    counts["employee_preferences"] = insert(
        conn, "employee_preferences", ["employee_id", "function_id", "note"],
        [(r["employee_id"], r["function_id"], r["note"])
         for r in read_csv("employee_preferences.csv")],
    )
    counts["employee_restrictions"] = insert(
        conn, "employee_restrictions",
        ["employee_id", "restriction_type", "function_id", "valid_from", "valid_to", "note"],
        [(r["employee_id"], r["restriction_type"], r["function_id"] or None,
          r["valid_from"] or None, r["valid_to"] or None, r["note"])
         for r in read_csv("employee_restrictions.csv")],
    )
    from app import names
    if conn.execute("SELECT name FROM sqlite_master WHERE name = 'employee_names'").fetchone():
        names.apply(conn)                     # visningsnavn outlive the reload of the seed staff (D160)
    return counts


def seed_shift_codes(conn: sqlite3.Connection) -> int:
    """The shift-code master list (D103) starts from the seed. A code the app
    already has keeps the admin's version; a standard code nobody has edited
    is refreshed, so corrections shipped in the seed arrive with a pull."""
    rows = read_csv("shift_codes.csv")
    for r in rows:
        values = (r.get("kind") or "vanlig", r["start"] or None, r["end"] or None,
                  r["category"] or None, r["utpost_code"] or "no", r["comment"])
        current = conn.execute("SELECT source, edited FROM shift_code_defs WHERE code = ?",
                               (r["code"],)).fetchone()
        if current is None:
            conn.execute(
                """INSERT INTO shift_code_defs (code, kind, start, end, category, utpost_code, comment,
                       source, reviewed) VALUES (?, ?, ?, ?, ?, ?, ?, 'standard', 1)""",
                (r["code"], *values))
        elif not current["edited"] and (current["source"] == "standard" or (
                values[0] in ("fravaer", "permisjon") and current["source"] == "turnus")):
            # A leave/absence code the turnus legend taught the app as a shift
            # (R19) becomes what the standard list says, unless edited here.
            conn.execute(
                """UPDATE shift_code_defs SET kind = ?, start = ?, end = ?, category = ?,
                       utpost_code = ?, comment = ? WHERE code = ? AND deleted_at IS NULL""",
                (*values, r["code"]))
    return len(rows)


def seed_staffing(conn: sqlite3.Connection) -> int:
    """Staffing numbers (D132): a row (zone, function or group, per day type)
    edited under Administrasjon → Grunnbemanning keeps its values; every other row
    follows the seed – added, refreshed or dropped with it."""
    edited = {(r[0], r[1] or "", r[2] or "", r[3], r[4]) for r in conn.execute(
        "SELECT DISTINCT row_type, zone_id, function_ids, category, day_type FROM staffing_demand WHERE edited = 1")}
    conn.execute("DELETE FROM staffing_demand WHERE edited = 0")
    rows = []
    for r in read_csv("staffing_demand.csv"):
        key = (r["row_type"], r["zone_id"] or "", r["function_id"] or "", r["category"], r["day_type"])
        if key in edited:
            continue
        for hour in range(24):
            rows.append((r["row_type"], r["zone_id"] or None, r["function_id"] or None, r["category"],
                         r["day_type"], hour, int(r[f"h{hour:02d}"] or 0), r["notes"]))
    return insert(conn, "staffing_demand",
                  ["row_type", "zone_id", "function_ids", "category", "day_type", "hour", "required", "notes"], rows)


def seed_rules(conn: sqlite3.Connection) -> dict[str, int]:
    """Planning rules (D108) start from the seed and are then the app's: a
    missing row is added, a row nobody has edited follows the seed, an
    edited row is left alone."""
    rotation = read_csv("rotation_rules.csv")
    for r in rotation:
        conn.execute(
            """INSERT INTO rotation_rules (category, rotation_time, notes) VALUES (?, ?, ?)
               ON CONFLICT(category) DO UPDATE SET rotation_time = excluded.rotation_time,
                   notes = excluded.notes WHERE rotation_rules.edited = 0""",
            (r["category"], r["rotation_time"] or None, r["notes"]))
    settings = read_csv("planner_settings.csv")
    for r in settings:
        conn.execute(
            """INSERT INTO planner_settings (key, value, notes) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value, notes = excluded.notes
               WHERE planner_settings.edited = 0""",
            (r["key"], float(r["value"]), r["notes"]))
    for r in read_csv("rule_settings.csv"):
        conn.execute(
            """INSERT INTO rule_settings (key, value, notes) VALUES (?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value, notes = excluded.notes
               WHERE rule_settings.edited = 0""", (r["key"], r["value"], r["notes"]))
    roles = read_csv("rotation_roles.csv")
    for r in roles:
        conn.execute(
            """INSERT INTO rotation_roles (function_id, role, notes) VALUES (?, ?, ?)
               ON CONFLICT(function_id) DO UPDATE SET role = excluded.role, notes = excluded.notes
               WHERE rotation_roles.edited = 0""", (r["function_id"], r["role"], r["notes"]))
    tables = read_csv("worktables.csv")
    for r in tables:
        conn.execute(
            """INSERT INTO worktables (row_id, name, tables, sort_order, active, notes) VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(row_id) DO UPDATE SET name = excluded.name, tables = excluded.tables,
                   sort_order = excluded.sort_order, active = excluded.active, notes = excluded.notes
               WHERE worktables.edited = 0""",
            (r["row_id"], r["name"], int(r["tables"] or 1), int(r["sort_order"] or 0),
             1 if r["active"].strip().lower() in ("yes", "ja", "1") else 0, r["notes"]))
    modes = read_csv("function_modes.csv")
    seeded = {(r["function_id"], r["category"]) for r in modes}
    for r in modes:
        conn.execute(
            """INSERT INTO function_modes (function_id, category, mode, notes) VALUES (?, ?, ?, ?)
               ON CONFLICT(function_id, category) DO UPDATE SET mode = excluded.mode, notes = excluded.notes
               WHERE function_modes.edited = 0""", (r["function_id"], r["category"], r["mode"], r["notes"]))
    for row in conn.execute("SELECT function_id, category FROM function_modes WHERE edited = 0").fetchall():
        if (row[0], row[1]) not in seeded:          # dropped from the seed and never edited here
            conn.execute("DELETE FROM function_modes WHERE function_id = ? AND category = ?", tuple(row))
    return {"rotation_rules": len(rotation), "planner_settings": len(settings),
            "rotation_roles": len(roles), "function_modes": len(modes)}


def seed_positions(conn: sqlite3.Connection) -> None:
    """Default rules per job title (D79/D87). Only fills in titles the
    database doesn't know yet — an admin's classification always stands."""
    for r in read_csv("positions.csv"):
        conn.execute(
            "INSERT OR IGNORE INTO positions (title, rule, first_seen, classified_at, notes) "
            "VALUES (?, ?, NULL, 'standard', ?)", (r["title"].strip(), r["rule"], r["notes"]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--demo", action="store_true", help="the demo database (with seed staff)")
    parser.add_argument("--db", default=None)
    args = parser.parse_args()
    db.set_mode("demo" if args.demo else "real")
    args.db = args.db or str(db.current_db_path())

    conn = db.get_conn(args.db)
    db.init_schema(conn)
    # Master tables are wiped and reloaded while runtime tables (roster,
    # assignments) keep referencing them, so FK enforcement is suspended for
    # the reload and integrity is verified afterwards — a violation (e.g. a
    # roster row pointing at a removed shift code) rolls everything back.
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        with conn:
            counts = import_seed(conn, people=db.is_demo())
            violations = conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                details = ", ".join(
                    f"{row[0]} row {row[1]} -> {row[2]}" for row in violations[:10]
                )
                raise SystemExit(
                    f"Import rolled back: {len(violations)} rows in runtime tables "
                    f"would lose their reference ({details}). Remove or update those "
                    "rows first, or restore the missing master data."
                )
    finally:
        conn.execute("PRAGMA foreign_keys = ON")
    print(f"Imported seed data into {args.db}:")
    for table, count in counts.items():
        print(f"  {table:24s} {count:5d} rows")


if __name__ == "__main__":
    main()
