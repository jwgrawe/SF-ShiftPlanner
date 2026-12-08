#!/usr/bin/env python3
"""Sanity-check the CSV files in data/seed/ for internal consistency.

Run after editing any seed file:  python scripts/validate_seed.py
Exits non-zero if a check fails.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import csvfile  # noqa: E402  (semicolon + BOM, D112)

SEED_DIR = Path(__file__).resolve().parent.parent / "data" / "seed"

TIME_RE = re.compile(r"^([01]?\d|2[0-3]):[0-5]\d$|^24:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SHIFT_CATEGORIES = {"tidligvakt", "senvakt", "mellomvakt", "nattevakt", "helgevakt"}

errors: list[str] = []


def load(name: str) -> list[dict]:
    path = SEED_DIR / name
    if not path.exists():
        errors.append(f"{name}: file missing")
        return []
    return csvfile.read(path)


def check_unique(rows: list[dict], key: str, name: str) -> None:
    seen: set[str] = set()
    for row in rows:
        value = row[key]
        if value in seen:
            errors.append(f"{name}: duplicate {key} {value!r}")
        seen.add(value)


def main() -> int:
    zones = load("zones.csv")
    functions = load("functions.csv")
    competency_types = load("competency_types.csv")
    function_competencies = load("function_competencies.csv")
    intensity = load("function_intensity.csv")
    demand = load("staffing_demand.csv")
    shift_codes = load("shift_codes.csv")
    rotation_rules = load("rotation_rules.csv")
    planner_settings = load("planner_settings.csv")
    rotation_swaps = load("rotation_swaps.csv")
    employees = load("employees.csv")
    employee_competencies = load("employee_competencies.csv")
    preferences = load("employee_preferences.csv")
    restrictions = load("employee_restrictions.csv")
    weekday_rules = load("weekday_rules.csv")

    check_unique(zones, "zone_id", "zones.csv")
    check_unique(functions, "function_id", "functions.csv")
    check_unique(competency_types, "competency_id", "competency_types.csv")
    check_unique(shift_codes, "code", "shift_codes.csv")
    check_unique(rotation_rules, "category", "rotation_rules.csv")
    check_unique(employees, "employee_id", "employees.csv")
    check_unique(employees, "source_label", "employees.csv")

    zone_ids = {r["zone_id"] for r in zones}
    function_ids = {r["function_id"] for r in functions}
    competency_ids = {r["competency_id"] for r in competency_types}
    employee_ids = {r["employee_id"] for r in employees}

    for row in functions:
        if row["zone_id"] not in zone_ids:
            errors.append(f"functions.csv: unknown zone_id {row['zone_id']!r}")
        if row["staffing_mode"] not in {"demand", "remainder", "rest", "adhoc_zone", "adhoc"}:
            errors.append(
                f"functions.csv: {row['function_id']}: bad staffing_mode {row['staffing_mode']!r}"
            )
        if row["active"] not in {"yes", "no"}:
            errors.append(f"functions.csv: {row['function_id']}: bad active {row['active']!r}")
        if not row["short_name"].strip():
            errors.append(f"functions.csv: {row['function_id']}: short_name is empty")
        if row.get("fill_priority") and not row["fill_priority"].isdigit():
            errors.append(f"functions.csv: {row['function_id']}: fill_priority must be a whole number")
        if row.get("fill_priority") and row["staffing_mode"] != "demand":
            errors.append(f"functions.csv: {row['function_id']}: fill_priority only for demand functions")

    covered_functions: set[str] = set()
    for row in function_competencies:
        if row["function_id"] not in function_ids:
            errors.append(f"function_competencies.csv: unknown function_id {row['function_id']!r}")
        if row["competency_id"] not in competency_ids:
            errors.append(
                f"function_competencies.csv: unknown competency_id {row['competency_id']!r}"
            )
        if not row["priority"].isdigit():
            errors.append(
                f"function_competencies.csv: {row['function_id']}: bad priority {row['priority']!r}"
            )
        covered_functions.add(row["function_id"])
    adhoc = {r["function_id"] for r in functions if r["staffing_mode"] == "adhoc"}   # anyone (D115)
    for function_id in sorted(function_ids - covered_functions - adhoc):
        errors.append(f"function_competencies.csv: function {function_id} has no competency mapping")

    for row in intensity:
        if row["function_id"] not in function_ids:
            errors.append(f"function_intensity.csv: unknown function_id {row['function_id']!r}")
        for col in ("start", "end"):
            if not TIME_RE.match(row[col]):
                errors.append(
                    f"function_intensity.csv: {row['function_id']}: bad {col} {row[col]!r}"
                )
        try:
            value = float(row["intensity"])
            if not 0.0 <= value <= 1.0:
                raise ValueError
        except ValueError:
            errors.append(
                f"function_intensity.csv: {row['function_id']}: intensity {row['intensity']!r} "
                "not a number in [0, 1]"
            )

    hour_cols = [f"h{h:02d}" for h in range(24)]
    for row in demand:
        label = f"{row['row_type']}/{row['zone_id']}/{row['function_id']}"
        if row["row_type"] not in {"zone_total", "function", "function_group", "total_on_duty"}:
            errors.append(f"staffing_demand.csv: {label}: bad row_type")
        if row["row_type"] == "function" and row["function_id"] not in function_ids:
            errors.append(f"staffing_demand.csv: unknown function_id {row['function_id']!r}")
        if row["row_type"] == "function_group":
            members = row["function_id"].split(";")
            if len(members) < 2:
                errors.append(f"staffing_demand.csv: {label}: function_group needs >= 2 ids")
            for member in members:
                if member not in function_ids:
                    errors.append(f"staffing_demand.csv: unknown function_id {member!r} in group")
        if row["row_type"] == "zone_total" and row["zone_id"] not in zone_ids:
            errors.append(f"staffing_demand.csv: unknown zone_id {row['zone_id']!r}")
        if row["category"] not in {"normal", "fast", "rullering_fra_sf"}:
            errors.append(f"staffing_demand.csv: {label}: bad category {row['category']!r}")
        if row["day_type"] not in {"weekday", "weekend_holiday"}:
            errors.append(f"staffing_demand.csv: {label}: bad day_type {row['day_type']!r}")
        for col in hour_cols:
            value = row[col]
            if value != "" and not value.isdigit():
                errors.append(f"staffing_demand.csv: {label}: {col}={value!r} not a number")

    for row in shift_codes:
        kind = row.get("kind", "vanlig")
        if kind not in {"vanlig", "ignoreres", "egen_tid", "permisjon", "fravaer"}:
            errors.append(f"shift_codes.csv: {row['code']}: bad kind {kind!r}")
        if kind == "vanlig":  # only regular codes have fixed times and a category
            for col in ("start", "end"):
                if not TIME_RE.match(row[col]):
                    errors.append(f"shift_codes.csv: {row['code']}: bad {col} {row[col]!r}")
            if row["category"] not in SHIFT_CATEGORIES:
                errors.append(f"shift_codes.csv: {row['code']}: bad category {row['category']!r}")
        if row["utpost_code"] not in {"yes", "no"}:
            errors.append(f"shift_codes.csv: {row['code']}: bad utpost_code {row['utpost_code']!r}")

    for row in planner_settings:
        try:
            float(row["value"])
        except ValueError:
            errors.append(f"planner_settings.csv: {row['key']}: value {row['value']!r} not numeric")

    rule_categories = set()
    for row in rotation_rules:
        if row["category"] not in SHIFT_CATEGORIES:
            errors.append(f"rotation_rules.csv: bad category {row['category']!r}")
        if row["rotation_time"] and not TIME_RE.match(row["rotation_time"]):
            errors.append(
                f"rotation_rules.csv: {row['category']}: bad rotation_time {row['rotation_time']!r}"
            )
        rule_categories.add(row["category"])
    for category in sorted(SHIFT_CATEGORIES - rule_categories):
        errors.append(f"rotation_rules.csv: category {category} has no row")

    known_codes = {r["code"] for r in shift_codes}
    for row in functions:
        for code in filter(None, (row.get("lead_codes") or "").split(";")):
            if code not in known_codes:
                errors.append(f"functions.csv: {row['function_id']}: lead code {code!r} not in shift_codes.csv")
    check_unique(rotation_swaps, "swap_id", "rotation_swaps.csv")
    for row in rotation_swaps:
        sides = []
        for column in ("side_a", "side_b"):
            tokens = [t.strip() for t in row[column].split(";") if t.strip()]
            if not tokens:
                errors.append(f"rotation_swaps.csv: {row['swap_id']}: {column} is empty")
            for token in tokens:
                if token.startswith("zone:") and token[5:] not in zone_ids:
                    errors.append(f"rotation_swaps.csv: {row['swap_id']}: unknown zone {token!r}")
                elif not token.startswith("zone:") and token not in function_ids:
                    errors.append(f"rotation_swaps.csv: {row['swap_id']}: unknown function {token!r}")
            sides.append({f["function_id"] for f in functions
                          if f["function_id"] in tokens or f"zone:{f['zone_id']}" in tokens})
        if len(sides) == 2 and sides[0] & sides[1]:
            errors.append(f"rotation_swaps.csv: {row['swap_id']}: a function is on both sides")
        if row["active"] not in {"yes", "no"}:
            errors.append(f"rotation_swaps.csv: {row['swap_id']}: bad active {row['active']!r}")

    for row in employees:
        if row["works_at"] not in {"sf", "utpost_fast"}:
            errors.append(f"employees.csv: {row['employee_id']}: bad works_at {row['works_at']!r}")

    for row in weekday_rules:
        if row["function_id"] not in function_ids:
            errors.append(f"weekday_rules.csv: unknown function_id {row['function_id']!r}")
        if row["weekday"] not in {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}:
            errors.append(f"weekday_rules.csv: bad weekday {row['weekday']!r}")

    for row in employee_competencies:
        if row["employee_id"] not in employee_ids:
            errors.append(f"employee_competencies.csv: unknown employee_id {row['employee_id']!r}")
        if row["competency_id"] not in competency_ids:
            errors.append(
                f"employee_competencies.csv: unknown competency_id {row['competency_id']!r}"
            )
        if row["status"] not in {"qualified", "uncertain"}:
            errors.append(f"employee_competencies.csv: bad status {row['status']!r}")

    for row in preferences:
        if row["employee_id"] not in employee_ids:
            errors.append(f"employee_preferences.csv: unknown employee_id {row['employee_id']!r}")
        if row["function_id"] not in function_ids:
            errors.append(f"employee_preferences.csv: unknown function_id {row['function_id']!r}")

    for row in restrictions:
        if row["employee_id"] not in employee_ids:
            errors.append(f"employee_restrictions.csv: unknown employee_id {row['employee_id']!r}")
        if row["restriction_type"] not in {"function", "heavy_work"}:
            errors.append(
                f"employee_restrictions.csv: bad restriction_type {row['restriction_type']!r}"
            )
        if row["restriction_type"] == "function" and row["function_id"] not in function_ids:
            errors.append(
                f"employee_restrictions.csv: {row['employee_id']}: restriction_type=function "
                f"requires a valid function_id, got {row['function_id']!r}"
            )
        for col in ("valid_from", "valid_to"):
            if row[col] and not DATE_RE.match(row[col]):
                errors.append(
                    f"employee_restrictions.csv: {row['employee_id']}: bad {col} {row[col]!r}"
                )

    positions = load("positions.csv")
    check_unique(positions, "title", "positions.csv")
    for row in positions:
        if row["rule"] not in ("vanlig", "aldri", "begrenset", "uavklart"):
            errors.append(f"positions.csv: {row['title']!r}: unknown rule {row['rule']!r}")

    if errors:
        print(f"FAILED – {len(errors)} problem(s):")
        for error in errors:
            print(f"  - {error}")
        return 1

    qualified = sum(1 for r in employee_competencies if r["status"] == "qualified")
    print("OK – all seed files consistent")
    print(f"  zones: {len(zones)}, functions: {len(functions)}, "
          f"competency types: {len(competency_types)}, "
          f"function-competency mappings: {len(function_competencies)}")
    print(f"  intensity windows: {len(intensity)}, demand rows: {len(demand)}, "
          f"shift codes: {len(shift_codes)}, rotation rules: {len(rotation_rules)}, "
          f"planner settings: {len(planner_settings)}")
    print(f"  employees: {len(employees)}, competency rows: {len(employee_competencies)} "
          f"({qualified} qualified), preferences: {len(preferences)}, "
          f"restrictions: {len(restrictions)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
