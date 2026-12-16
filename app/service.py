"""Read-side services: eligibility resolution and view models for the pages.

Eligibility (assessment §2.1, D17/D32/D40/D44/D56/D87): an employee may hold
a function iff they have a qualifying competency for it, are not restricted
from it (per-function or heavy-work fritak), the function is on their
preference allowlist when one exists, they work in SF, and the job title they
work under that day doesn't exclude it.
"""
from __future__ import annotations

import datetime as dt
import re
import sqlite3
from collections import defaultdict

from app import domain

WEEKDAYS_NB = ["Mandag", "Tirsdag", "Onsdag", "Torsdag", "Fredag", "Lørdag", "Søndag"]
WEEKDAYS_SHORT_NB = ["Man", "Tir", "Ons", "Tor", "Fre", "Lør", "Søn"]

# Display order and labels for shift categories (D35/D36).
SHIFT_CATEGORY_ORDER = ["tidligvakt", "mellomvakt", "senvakt", "nattevakt", "helgevakt"]
# Shift groups that bridge the others: planned after them, filling only what
# is left (R26).
FILL_LAST = ("mellomvakt",)
# The names the HR system and the department use (R26): D / Dagvakt,
# A / Aftenvakt, N / Nattevakt. The ids stay as they were.
SHIFT_CATEGORY_LABELS = {
    "tidligvakt": "Dagvakt", "mellomvakt": "Mellomvakt", "senvakt": "Aftenvakt",
    "nattevakt": "Nattevakt", "helgevakt": "Helgevakt", "": "Ukjent vaktkategori",
}


def function_modes(conn: sqlite3.Connection) -> dict[tuple[str, str], str]:
    """(function_id, shift group) -> 'etter_behov' | 'navngitt' – how each
    function is staffed in each shift group (D131, D145). No row = named."""
    return {(r["function_id"], r["category"]): r["mode"] for r in conn.execute(
        "SELECT function_id, category, mode FROM function_modes")}


# The columns of «Hvordan bemannes funksjonene» (D145). Weekends use the
# Helg column for everyone on duty, whatever their shift code's group.
MODE_GROUPS = ("tidligvakt", "mellomvakt", "senvakt", "nattevakt", "helgevakt")
GRID_ROLES = ("demand", "rest", "remainder", "adhoc_zone")


def grid_functions(conn: sqlite3.Connection) -> list:
    """The functions in that grid: active, not the ad hoc placement, not a
    lead-code function (the Driftskoordinator follows the DK code)."""
    return list(conn.execute(
        f"SELECT * FROM functions WHERE active = 'yes' AND staffing_mode IN ({','.join('?' * len(GRID_ROLES))}) "
        "AND COALESCE(lead_codes, '') = '' ORDER BY sort_order", GRID_ROLES))


def mode_group(category: str, date: dt.date) -> str:
    """The grid column that decides for a shift group on this date."""
    return "helgevakt" if domain.day_kind(date) != "weekday" else category


def etter_behov(conn: sqlite3.Connection, date: dt.date) -> set[tuple[str, str]]:
    """(function_id, shift group) pairs where nobody is named that day: the
    work is shared by those in the zone («fordeles etter behov»)."""
    modes = function_modes(conn)
    return {(f["function_id"], c) for f in grid_functions(conn) for c in SHIFT_CATEGORY_ORDER
            if modes.get((f["function_id"], mode_group(c, date))) == "etter_behov"}


def planned_categories(conn: sqlite3.Connection, date: dt.date) -> set[str]:
    """Shift groups whose people get functions that day: those where at least
    one function is named. A group where every function is «etter behov»
    (nights, weekends as standard) only gets the ansvarsvakt (R26, D145)."""
    shared = etter_behov(conn, date)
    ids = [f["function_id"] for f in grid_functions(conn)]
    return {c for c in SHIFT_CATEGORY_ORDER if any((f, c) not in shared for f in ids)}


def fleksibel_people(conn: sqlite3.Connection, first: dt.date, days: int = 1) -> list[str]:
    """«Dag dd.mm: Navn» for everyone still in «Fleksibel» (R36) – asked about
    before publishing."""
    out = []
    for r in conn.execute(
            """SELECT DISTINCT a.plan_date, e.display_name FROM assignments a
               JOIN functions f ON f.function_id = a.function_id JOIN employees e ON e.employee_id = a.employee_id
               WHERE f.staffing_mode = 'adhoc' AND a.plan_date BETWEEN ? AND ? ORDER BY a.plan_date, e.display_name""",
            (first.isoformat(), (first + dt.timedelta(days=days - 1)).isoformat())):
        out.append(f"{dt.date.fromisoformat(r[0]):%d.%m}: {r[1]}" if days > 1 else r[1])
    return out


def unplaced_crew(conn: sqlite3.Connection, date: dt.date) -> list[dict]:
    """People on duty whose shift group isn't planned (night, weekend: R26) –
    «fordeles etter behov» – with their hours. Ansvarsvakt holders included."""
    from app import planner
    planned = planned_categories(conn, date)
    placed = {r[0] for r in conn.execute("SELECT DISTINCT employee_id FROM assignments WHERE plan_date = ?",
                                         (date.isoformat(),))}
    names = {r["employee_id"]: r["display_name"] for r in conn.execute(
        "SELECT employee_id, display_name FROM employees")}
    crew = []
    for e, shift in planner.day_shifts(conn, date).items():
        if shift["category"] in planned or e in placed:
            continue
        crew.append({"employee_id": e, "name": names.get(e, e), "category": shift["category"],
                     "start": shift["start"], "end": shift["end"]})
    order = {c: i for i, c in enumerate(SHIFT_CATEGORY_ORDER)}
    return sorted(crew, key=lambda c: (order.get(c["category"], 9), c["start"], c["name"].lower()))


def rotation_times(conn: sqlite3.Connection) -> dict[str, dt.time | None]:
    return {
        row["category"]: domain.parse_time(row["rotation_time"]) if row["rotation_time"] else None
        for row in conn.execute("SELECT category, rotation_time FROM rotation_rules")
    }


# What a function does at the rotation point (R31, D146). The planner's
# rotation rule follows from these three words: those on a «roterer» post go
# to the reserve, the reserve's people take their place and also fill posts
# that need more people after the rotation, and everyone else stays.
ROTATION_ROLES = {
    "roterer": "Bytter med reserven",
    "reserve": "Reserve",
    "blir": "Blir hele vakten",
}


def rotation_roles(conn: sqlite3.Connection) -> dict[str, str]:
    """function_id -> roterer | reserve | blir, for every active function
    (no row = blir)."""
    roles = {r[0]: r[1] for r in conn.execute("SELECT function_id, role FROM rotation_roles")}
    return {r[0]: roles.get(r[0], "blir") for r in conn.execute(
        "SELECT function_id FROM functions WHERE active = 'yes' AND staffing_mode <> 'adhoc'")}


def rule_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM rule_settings WHERE key = ?", (key,)).fetchone()
    return row[0] if row else default


def ansvar_posts(conn: sqlite3.Connection) -> dict[str, int]:
    """Where a holder who isn't the DK stands (D147): post -> 1 (preferred) or 2."""
    active = {r[0] for r in conn.execute("SELECT function_id FROM functions WHERE active = 'yes'")}
    out = {}
    for part in rule_setting(conn, "ansvar_posts").split(","):
        post, _, rank = part.strip().partition("=")
        if post in active and rank.strip() in ("1", "2"):
            out[post] = int(rank)
    return out


def ansvar_groups(conn: sqlite3.Connection) -> set[str]:
    """The shift groups that may hold the ansvarsvakt (R26: not Mellomvakt)."""
    value = rule_setting(conn, "ansvar_groups", "tidligvakt,senvakt,nattevakt,helgevakt")
    return {c.strip() for c in value.split(",") if c.strip()}


def rotation_swaps(conn: sqlite3.Connection) -> list[dict]:
    """The rotation as one swap (the step-by-step planner and the rotation
    notice think in swaps): «roterer» posts on side A, the reserve on side B."""
    roles = rotation_roles(conn)
    a = {f for f, r in roles.items() if r == "roterer"}
    b = {f for f, r in roles.items() if r == "reserve"}
    return [{"swap_id": "roller", "name": "Rullering", "a": a, "b": b}] if a and b else []


def heavy_function_ids(conn: sqlite3.Connection) -> set[str]:
    """Functions with any intensity > 0 window — the scope of a heavy-work fritak."""
    return {
        row["function_id"]
        for row in conn.execute(
            "SELECT DISTINCT function_id FROM function_intensity WHERE intensity > 0")
    }


def label_in_zone(name: str, zone_name: str | None) -> str:
    """A function's name under its zone's header, without repeating the zone:
    «Produksjon, uren sone» → «Produksjon», «Ansvar daglige rutiner (uren
    sone)» → «Ansvar daglige rutiner» (R27). The full name stays everywhere
    the zone isn't already said."""
    if not zone_name:
        return name
    zone = re.escape(zone_name.strip())
    word = re.escape(zone_name.split()[0])            # «Produksjon uren» under «Uren sone»
    short = re.sub(rf"\s*(?:,\s*{zone}|\(\s*{zone}\s*\)|\s{word})\s*$", "", name, flags=re.IGNORECASE).strip()
    return short or name


def eligible_functions(conn: sqlite3.Connection, on_date: dt.date) -> dict[str, set[str]]:
    """employee_id -> set of function_ids the employee may be assigned on that date."""
    qualified: dict[str, set[str]] = defaultdict(set)  # employee -> competencies
    for row in conn.execute(
        "SELECT employee_id, competency_id FROM employee_competencies WHERE status = 'qualified'"
    ):
        qualified[row["employee_id"]].add(row["competency_id"])

    function_accepts: dict[str, set[str]] = defaultdict(set)  # function -> competencies
    for row in conn.execute("SELECT function_id, competency_id FROM function_competencies"):
        function_accepts[row["function_id"]].add(row["competency_id"])

    preferences: dict[str, set[str]] = defaultdict(set)
    for row in conn.execute("SELECT employee_id, function_id FROM employee_preferences"):
        preferences[row["employee_id"]].add(row["function_id"])

    date_str = on_date.isoformat()
    heavy = heavy_function_ids(conn)
    blocked: dict[str, set[str]] = defaultdict(set)
    for row in conn.execute(
        """SELECT employee_id, restriction_type, function_id FROM employee_restrictions
           WHERE (valid_from IS NULL OR valid_from <= ?)
             AND (valid_to IS NULL OR valid_to >= ?)""",
        (date_str, date_str),
    ):
        if row["restriction_type"] == "heavy_work":
            blocked[row["employee_id"]] |= heavy
        elif row["function_id"]:
            blocked[row["employee_id"]].add(row["function_id"])

    sf_employees = [
        row["employee_id"]
        for row in conn.execute("SELECT employee_id FROM employees WHERE works_at = 'sf'")
    ]

    # Title rules (D87): «aldri»/«uavklart» exclude every function (those days
    # are also held out of the roster), «begrenset» excludes the listed ones.
    rules = {row["title"]: row["rule"] for row in conn.execute("SELECT title, rule FROM positions")}
    excluded: dict[str, set[str]] = defaultdict(set)
    for row in conn.execute("SELECT title, function_id FROM position_exclusions"):
        excluded[row["title"]].add(row["function_id"])
    titles = {
        row["employee_id"]: row["title"]
        for row in conn.execute(
            "SELECT employee_id, title FROM roster WHERE date = ? AND title IS NOT NULL", (date_str,))
    }

    adhoc_functions = {r[0] for r in conn.execute(
        "SELECT function_id FROM functions WHERE staffing_mode = 'adhoc' AND active = 'yes'")}
    result: dict[str, set[str]] = {}
    for employee_id in sf_employees:
        functions = {
            function_id
            for function_id, accepts in function_accepts.items()
            if accepts & qualified.get(employee_id, set())
        }
        functions -= blocked.get(employee_id, set())
        if preferences.get(employee_id):
            functions &= preferences[employee_id]
        functions |= adhoc_functions          # «Ad hoc» needs no competency (D115)
        title = titles.get(employee_id)
        rule = rules.get(title) if title else None
        if rule in ("aldri", "uavklart"):
            functions = set()
        elif rule == "begrenset":
            functions -= excluded[title]
        result[employee_id] = functions
    return result


def day_assignments(
    conn: sqlite3.Connection, plan_date: dt.date, published_only: bool = False
) -> list[sqlite3.Row]:
    """Assignments for a day, joined with the employee's roster shift so views
    can group by shift category (tidligvakt/mellomvakt/…)."""
    status_filter = "AND p.status = 'published'" if published_only else ""
    return list(conn.execute(
        f"""SELECT a.*, e.display_name, f.name AS function_name, f.short_name,
                   f.zone_id, f.staffing_mode,
                   z.name AS zone_name, z.sort_order AS zone_order,
                   f.sort_order AS function_order,
                   r.shift_code, COALESCE(r.category_override, sc.category, '') AS shift_category,
                   w.name AS worktable_name, w.sort_order AS worktable_order
            FROM assignments a
            JOIN plan_days p ON p.plan_date = a.plan_date
            LEFT JOIN worktables w ON w.row_id = a.worktable_id
            JOIN employees e ON e.employee_id = a.employee_id
            JOIN functions f ON f.function_id = a.function_id
            JOIN zones z ON z.zone_id = f.zone_id
            LEFT JOIN roster r ON r.date = a.plan_date AND r.employee_id = a.employee_id
            LEFT JOIN shift_codes sc ON sc.code = r.shift_code
            WHERE a.plan_date = ? {status_filter}
            ORDER BY z.sort_order, f.sort_order, a.start, e.display_name""",
        (plan_date.isoformat(),),
    ))


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    with conn:
        conn.execute(
            """INSERT INTO app_settings (key, value) VALUES (?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
            (key, value),
        )


def day_info(conn: sqlite3.Connection, plan_date: dt.date) -> str:
    """Free-text notice for the day, shown at the foot of the wall display."""
    row = conn.execute(
        "SELECT info FROM day_info WHERE plan_date = ?", (plan_date.isoformat(),)
    ).fetchone()
    return (row["info"] if row else "") or ""


def set_day_info(conn: sqlite3.Connection, plan_date: dt.date, info: str) -> None:
    text = info.strip()
    with conn:
        if text:
            conn.execute(
                """INSERT INTO day_info (plan_date, info, updated_at) VALUES (?, ?, ?)
                   ON CONFLICT(plan_date) DO UPDATE SET info = excluded.info,
                                                        updated_at = excluded.updated_at""",
                (plan_date.isoformat(), text, dt.datetime.now().isoformat(timespec="seconds")),
            )
        else:
            conn.execute("DELETE FROM day_info WHERE plan_date = ?", (plan_date.isoformat(),))


def plan_day_row(conn: sqlite3.Connection, plan_date: dt.date) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM plan_days WHERE plan_date = ?", (plan_date.isoformat(),)
    ).fetchone()


def _to_datetimes(plan_date: dt.date, row: sqlite3.Row) -> tuple[dt.datetime, dt.datetime]:
    start = dt.datetime.combine(plan_date, domain.parse_time(row["start"]))
    end = dt.datetime.combine(plan_date, domain.parse_time(row["end"]))
    if end <= start:
        end += dt.timedelta(days=1)
    return start, end


# --------------------------------------------------------------------------
# Display (wall screen)

def build_display_model(conn: sqlite3.Connection, now: dt.datetime) -> dict:
    """Everything the wall display needs for the operational day containing
    `now`. Grouped zone -> function -> employees. Published plans only (D22)."""
    plan_date = domain.operational_day(now)
    kind = domain.day_kind(plan_date)
    rows = day_assignments(conn, plan_date, published_only=True)
    has_plan = bool(rows) or bool(conn.execute(
        "SELECT 1 FROM plan_days WHERE plan_date = ? AND status = 'published'", (plan_date.isoformat(),)).fetchone())
    holder_now, ansvar_now = None, None
    if has_plan:
        from app import ansvar
        for hold in ansvar.stored(conn, plan_date):
            a = dt.datetime.combine(plan_date, domain.parse_time(hold["start"]))
            b = dt.datetime.combine(plan_date, domain.parse_time(hold["end"]))
            if a.time() < domain.OPERATIONAL_DAY_START:
                a += dt.timedelta(days=1)
            if b <= a:
                b += dt.timedelta(days=1)
            if a <= now < b:
                holder_now = hold["employee_id"]
                ansvar_now = {"display_name": hold["display_name"], "until": b.strftime("%H:%M")}

    active, upcoming_times = [], set()
    next_by_employee: dict[str, list] = defaultdict(list)
    for row in rows:
        start, end = _to_datetimes(plan_date, row)
        if start <= now < end:
            active.append(row)
        elif start > now:
            upcoming_times.add(start)
            next_by_employee[row["employee_id"]].append((start, row))

    next_change = min(upcoming_times) if upcoming_times else None

    def next_move(employee_id: str, current_function: str):
        """The employee's own next segment, if it changes their function."""
        upcoming = sorted(next_by_employee.get(employee_id, []), key=lambda item: item[0])
        if not upcoming:
            return None
        start, row = upcoming[0]
        if row["function_id"] == current_function:
            return None
        return {
            "short_name": label_in_zone(row["short_name"], row["zone_name"]),
            "zone_id": row["zone_id"],
            "zone_name": row["zone_name"],
            "time": start.strftime("%H:%M") if next_change and start != next_change else None,
        }

    active_ids = {row["employee_id"] for row in active}
    arrivals = []
    if next_change is not None:
        for row in rows:
            start, _ = _to_datetimes(plan_date, row)
            if start == next_change and row["employee_id"] not in active_ids:
                arrivals.append({
                    "display_name": row["display_name"],
                    "function_name": row["function_name"],
                    "zone_id": row["zone_id"],
                })

    # R37: who can be called to an utpost (☎), among those at work now
    oncall = {r["employee_id"]: (r["function_id"], r["short_name"]) for r in conn.execute(
        "SELECT o.employee_id, o.function_id, f.short_name FROM oncall o JOIN functions f USING (function_id) "
        "WHERE o.plan_date = ?", (plan_date.isoformat(),))} if has_plan else {}
    zones: list[dict] = []
    for zone in conn.execute("SELECT * FROM zones ORDER BY sort_order"):
        functions: dict[str, dict] = {}
        for row in active:
            if row["zone_id"] != zone["zone_id"]:
                continue
            entry = functions.setdefault(row["function_id"], {
                "function_name": label_in_zone(row["function_name"], zone["name"]),
                "adhoc": row["staffing_mode"] == "adhoc_zone",
                "order": row["function_order"],
                "people": [],
            })
            entry["people"].append({
                "display_name": row["display_name"],
                "next": next_move(row["employee_id"], row["function_id"]),
                "ansvar": row["employee_id"] == holder_now,
                "oncall": oncall.get(row["employee_id"], (None, None))[1],
            })
        if zone["zone_id"] == "utpost":
            names = {f["function_id"]: f for f in conn.execute("SELECT * FROM functions WHERE zone_id = 'utpost'")}
            seen = set()
            for row in active:
                fid = oncall.get(row["employee_id"], (None,))[0]
                if fid in names and row["employee_id"] not in seen:
                    seen.add(row["employee_id"])
                    entry = functions.setdefault(fid, {"function_name": names[fid]["name"], "adhoc": False,
                                                       "order": names[fid]["sort_order"], "people": []})
                    entry["people"].append({"display_name": row["display_name"], "next": None,
                                            "ansvar": False, "oncall_only": True})
        function_list = sorted(functions.values(), key=lambda f: f["order"])
        has_active_functions = conn.execute(
            "SELECT COUNT(*) FROM functions WHERE zone_id = ? AND active = 'yes'",
            (zone["zone_id"],),
        ).fetchone()[0]
        if zone["zone_id"] == "utpost":                # R37: placed by hand; shown when someone is there
            if function_list:
                zones.append({"zone_id": "utpost", "name": zone["name"], "functions": function_list,
                              "adhoc_zone": False, "optional": True, "side": True})
        elif has_active_functions:
            only_adhoc = not conn.execute(
                "SELECT COUNT(*) FROM functions WHERE zone_id = ? AND active = 'yes' "
                "AND staffing_mode <> 'adhoc'", (zone["zone_id"],)).fetchone()[0]
            zones.append({
                "zone_id": zone["zone_id"], "name": zone["name"],
                "functions": function_list,
                "adhoc_zone": bool(function_list) and all(f["adhoc"] for f in function_list),
                "optional": only_adhoc,          # «Fleksibel» (D115): shown only when used
                "side": only_adhoc,              # R37: beside the plan on a landscape screen
            })

    # Weekend/holiday: the crew largely self-manages (D21) — show the rostered
    # crew, not only explicit assignments.
    # Nights and weekends (R26): nobody is placed but the ansvarsvakt – the
    # rest «fordeles etter behov», shown with their hours.
    adhoc_crew = []
    if has_plan:
        for person in unplaced_crew(conn, plan_date):
            adhoc_crew.append({"display_name": person["name"],
                               "hours": f"{person['start']}–{person['end']}",
                               "ansvar": person["employee_id"] == holder_now})

    return {
        "now": now,
        "plan_date": plan_date,
        "ansvar_now": ansvar_now,
        "day_kind": kind,
        "zones": zones,
        "next_change": next_change,
        "arrivals": arrivals,
        "adhoc_crew": adhoc_crew,
        "day_info": day_info(conn, plan_date),
        "has_plan": has_plan,
    }


# --------------------------------------------------------------------------
# Planning views (manager)

def monday_of(date: dt.date) -> dt.date:
    return date - dt.timedelta(days=date.weekday())


def _day_status(conn: sqlite3.Connection, date: dt.date) -> dict:
    date_str = date.isoformat()
    plan = plan_day_row(conn, date)
    roster_count = conn.execute(
        "SELECT COUNT(*) FROM roster WHERE date = ? AND hold IS NULL", (date_str,)
    ).fetchone()[0]
    assignment_count = conn.execute(
        "SELECT COUNT(*) FROM assignments WHERE plan_date = ?", (date_str,)
    ).fetchone()[0]
    return {
        "date": date,
        "weekday": WEEKDAYS_NB[date.weekday()],
        "day_kind": domain.day_kind(date),
        "roster_count": roster_count,
        "assignment_count": assignment_count,
        "status": plan["status"] if plan else None,
        "manually_edited": bool(plan["manually_edited"]) if plan else False,
    }


def day_status(conn: sqlite3.Connection, date: dt.date) -> dict:
    """Public wrapper: one day's roster/plan state."""
    return _day_status(conn, date)


def build_overview_model(conn: sqlite3.Connection, from_date: dt.date, n_weeks: int = 5) -> dict:
    start = monday_of(from_date)
    weeks = []
    for week_index in range(n_weeks):
        monday = start + dt.timedelta(days=7 * week_index)
        days = [_day_status(conn, monday + dt.timedelta(days=i)) for i in range(7)]
        weeks.append({
            "monday": monday,
            "iso_week": monday.isocalendar().week,
            "sources": week_sources(conn, monday),
            "days": days,
            "has_roster": any(day["roster_count"] for day in days),
            "planned_days": sum(1 for day in days if day["status"]),
            "published_days": sum(1 for day in days if day["status"] == "published"),
        })
    return {"weeks": weeks}


def build_week_model(conn: sqlite3.Connection, monday: dt.date) -> dict:
    """Compact week preview: employees × days, cells showing the day's
    function sequence in short form."""
    days = [_day_status(conn, monday + dt.timedelta(days=i)) for i in range(7)]

    cells: dict[str, dict[str, dict]] = defaultdict(dict)  # employee -> date_str -> cell
    names: dict[str, str] = {}
    for offset in range(7):
        date = monday + dt.timedelta(days=offset)
        date_str = date.isoformat()
        for row in day_assignments(conn, date):
            names[row["employee_id"]] = row["display_name"]
            cell = cells[row["employee_id"]].setdefault(
                date_str, {"parts": [], "locked": False}
            )
            start, _ = _to_datetimes(date, row)
            cell["parts"].append((start, row["short_name"], row["zone_id"]))
            if row["locked"]:
                cell["locked"] = True
        # People rostered but without assignments (e.g. ad hoc weekends).
        for row in conn.execute(
            """SELECT r.employee_id, e.display_name,
                      COALESCE(r.category_override, s.category) AS category FROM roster r
               JOIN employees e ON e.employee_id = r.employee_id
               JOIN shift_codes s ON s.code = r.shift_code
               WHERE r.date = ? AND r.hold IS NULL""",
            (date_str,),
        ):
            names.setdefault(row["employee_id"], row["display_name"])
            cells[row["employee_id"]].setdefault(
                date_str, {"parts": [], "locked": False, "category": row["category"]}
            )

    employees = []
    for employee_id in sorted(cells, key=lambda e: names.get(e, e)):
        row_cells = []
        for offset in range(7):
            date_str = (monday + dt.timedelta(days=offset)).isoformat()
            cell = cells[employee_id].get(date_str)
            if cell is None:
                row_cells.append(None)
            else:
                parts = sorted(cell["parts"])
                seen, sequence = set(), []
                for _, short_name, zone_id in parts:
                    if short_name not in seen:
                        seen.add(short_name)
                        sequence.append({"short_name": short_name, "zone_id": zone_id})
                row_cells.append({
                    "sequence": sequence,
                    "locked": cell["locked"],
                    "adhoc": not sequence,
                })
        employees.append({
            "employee_id": employee_id,
            "name": names.get(employee_id, employee_id),
            "cells": row_cells,
        })

    return {
        "monday": monday,
        "iso_week": monday.isocalendar().week,
        "prev_monday": (monday - dt.timedelta(days=7)).isoformat(),
        "next_monday": (monday + dt.timedelta(days=7)).isoformat(),
        "days": days,
        "employees": employees,
    }


def _timeline_axis(
    conn: sqlite3.Connection, plan_date: dt.date, spans: list[tuple[dt.datetime, dt.datetime]]
) -> dict | None:
    """Time axis for the swimlane view: hour ticks, rotation marks and the
    30-minute grid, all as percentages of the day's actual span."""
    if not spans:
        return None
    axis_start = min(start for start, _ in spans)
    axis_end = max(end for _, end in spans)
    total = (axis_end - axis_start).total_seconds() / 60
    if total <= 0:
        return None

    def pct(when: dt.datetime) -> float:
        return (when - axis_start).total_seconds() / 60 / total * 100

    step = 1                                     # every hour (R32)
    ticks = []
    cursor = axis_start.replace(minute=0, second=0, microsecond=0)
    if cursor < axis_start:
        cursor += dt.timedelta(hours=1)
    while cursor <= axis_end:
        if cursor.hour % step == 0:
            ticks.append({"label": cursor.strftime("%H"), "pct": round(pct(cursor), 4)})
        cursor += dt.timedelta(hours=1)

    # Rotation markers (D35): mellomvakt's 16:00 is drawn subtler than the
    # main 11:00/18:00 points, since only mid shifts use it.
    marks: dict[dt.datetime, dict] = {}
    for row in conn.execute(
        """SELECT category, rotation_time FROM rotation_rules
           WHERE rotation_time IS NOT NULL AND rotation_time <> ''"""
    ):
        rotation = domain.parse_time(row["rotation_time"])
        kind = "secondary" if row["category"] == "mellomvakt" else "primary"
        for day_offset in (0, 1):
            when = dt.datetime.combine(plan_date + dt.timedelta(days=day_offset), rotation)
            if axis_start < when < axis_end:
                existing = marks.get(when)
                if existing is None or kind == "primary":
                    marks[when] = {
                        "pct": round(pct(when), 4), "label": when.strftime("%H:%M"), "kind": kind,
                    }
    return {
        "start": axis_start, "end": axis_end, "total_minutes": total,
        "ticks": ticks,
        "marks": [marks[key] for key in sorted(marks)],
        "segment_pct": round(30 / total * 100, 4),
    }


def build_day_model(conn: sqlite3.Connection, plan_date: dt.date) -> dict:
    """Manager day view, in two shapes: grouped per zone as a timeline
    (default), and grouped by shift category → time block."""
    rows = day_assignments(conn, plan_date)
    spans = {row["assignment_id"]: _to_datetimes(plan_date, row) for row in rows}
    axis = _timeline_axis(conn, plan_date, list(spans.values()))

    # Every assignment the employee holds that day, so a bar's ends can say
    # whether they mark a rotation to/from another function or the shift edge.
    per_employee: dict[str, list[tuple[dt.datetime, dt.datetime, str]]] = defaultdict(list)
    for row in rows:
        start, end = spans[row["assignment_id"]]
        per_employee[row["employee_id"]].append((start, end, row["function_id"]))

    function_names = {row["function_id"]: row["function_name"] for row in rows}

    def edge(employee_id: str, when: dt.datetime, function_id: str, side: str
             ) -> tuple[str, str | None]:
        """The meaning of one end of a bar: 'rotation' (changes function here,
        with the other function's name), 'same' (continues in the same
        function) or 'shift' (start/end of the working day)."""
        for other_start, other_end, other_function in per_employee[employee_id]:
            neighbour = other_end if side == "from" else other_start
            if neighbour == when:
                if other_function == function_id:
                    return "same", None
                return "rotation", function_names.get(other_function, other_function)
        return "shift", None

    def bar(row) -> dict:
        start, end = spans[row["assignment_id"]]
        left = (start - axis["start"]).total_seconds() / 60 / axis["total_minutes"] * 100
        width = (end - start).total_seconds() / 60 / axis["total_minutes"] * 100
        employee_id, function_id = row["employee_id"], row["function_id"]
        from_kind, from_function = edge(employee_id, start, function_id, "from")
        to_kind, to_function = edge(employee_id, end, function_id, "to")
        return {
            "left": round(left, 4), "width": round(width, 4),
            "start": start, "end": end, "locked": bool(row["locked"]),
            "label": f"{start.strftime('%H:%M')}–{end.strftime('%H:%M')}",
            "from_kind": from_kind, "from_function": from_function,
            "to_kind": to_kind, "to_function": to_function,
            "worktable": row["worktable_name"],
        }

    # --- shape 1: zone -> function -> one row per employee (timeline)
    zone_groups: dict[str, dict] = {}
    for row in rows:
        zone = zone_groups.setdefault(row["zone_id"], {
            "zone_id": row["zone_id"], "zone_name": row["zone_name"],
            "order": row["zone_order"], "functions": {},
        })
        fn = zone["functions"].setdefault(row["function_id"], {
            "function_name": row["function_name"], "order": row["function_order"],
            "people": {},
        })
        person = fn["people"].setdefault(row["employee_id"], {
            "employee_id": row["employee_id"], "name": row["display_name"], "bars": [],
        })
        if axis:
            person["bars"].append(bar(row))

    zone_list = []
    for zone in sorted(zone_groups.values(), key=lambda z: z["order"]):
        functions = []
        for fn in sorted(zone["functions"].values(), key=lambda f: f["order"]):
            people = []
            for person in fn["people"].values():
                person["bars"].sort(key=lambda b: b["start"])
                people.append(person)
            people.sort(key=lambda p: (p["bars"][0]["start"] if p["bars"] else dt.datetime.max,
                                       p["name"]))
            functions.append({"function_name": label_in_zone(fn["function_name"], zone["zone_name"]),
                              "people": people})
        zone_list.append({
            "zone_id": zone["zone_id"], "zone_name": zone["zone_name"], "functions": functions,
        })

    # --- shape 2: shift category -> time block -> function -> people
    by_category: dict[str, dict] = {}
    for row in rows:
        start, end = spans[row["assignment_id"]]
        category = row["shift_category"] or ""
        group = by_category.setdefault(category, {})
        block = group.setdefault((start, end), {})
        entry = block.setdefault(row["function_id"], {
            "function_name": row["function_name"], "zone_name": row["zone_name"],
            "zone_id": row["zone_id"], "order": (row["zone_order"], row["function_order"]),
            "people": [],
        })
        entry["people"].append({"name": row["display_name"], "locked": bool(row["locked"])})

    category_list = []
    for category in sorted(
        by_category,
        key=lambda c: SHIFT_CATEGORY_ORDER.index(c) if c in SHIFT_CATEGORY_ORDER else 99,
    ):
        blocks = [
            {"start": start, "end": end,
             "functions": sorted(block.values(), key=lambda item: item["order"])}
            for (start, end), block in sorted(by_category[category].items())
        ]
        category_list.append({
            "category": category,
            "label": SHIFT_CATEGORY_LABELS.get(category, category.capitalize()),
            "blocks": blocks,
        })

    roster_rows = list(conn.execute(
        """SELECT e.display_name, r.shift_code,
                  COALESCE(r.category_override, s.category) AS category,
                  COALESCE(r.start_override, s.start) AS start,
                  COALESCE(r.end_override, s.end) AS end, r.end_override, r.hold, r.title,
                  r.raw, r.source, s.utpost_code, NULL AS pending, 0 AS fixable
           FROM roster r JOIN employees e ON e.employee_id = r.employee_id
           JOIN shift_codes s ON s.code = r.shift_code
           WHERE r.date = ?
           UNION ALL
           SELECT e.display_name, p.raw, '', '', '', NULL, NULL, NULL, p.raw, p.source, 'no',
                  p.reason, p.fixable
           FROM roster_pending p JOIN employees e ON e.employee_id = p.employee_id
           WHERE p.date = ?
           ORDER BY 4, 1""",
        (plan_date.isoformat(), plan_date.isoformat()),
    ))
    status = _day_status(conn, plan_date)
    plan = plan_day_row(conn, plan_date)
    return {
        "zones": zone_list,
        "axis": axis,
        "categories": category_list,
        "plan_date": plan_date,
        "weekday": WEEKDAYS_NB[plan_date.weekday()],
        "day_kind": status["day_kind"],
        "status": status["status"],
        "manually_edited": status["manually_edited"],
        "generated_at": plan["generated_at"] if plan else None,
        "roster": roster_rows,
        "roster_count": status["roster_count"],
        "has_plan": bool(rows) or plan is not None,      # a weekend may hold only the ansvarsvakt
        "day_info": day_info(conn, plan_date),
        "monday": monday_of(plan_date).isoformat(),
    }


def employee_options(conn: sqlite3.Connection, plan_date: dt.date) -> list[sqlite3.Row]:
    """Everyone rostered that day — the candidate list for absence reporting."""
    return list(conn.execute(
        """SELECT r.employee_id, e.display_name, r.shift_code
           FROM roster r JOIN employees e ON e.employee_id = r.employee_id
           WHERE r.date = ? AND r.hold IS NULL ORDER BY e.display_name""",
        (plan_date.isoformat(),),
    ))


def build_person_model(
    conn: sqlite3.Connection, employee_id: str, first: dt.date, last: dt.date
) -> dict | None:
    """One employee's period: shifts, placements and rotation pattern.
    Preferences and fritak are deliberately absent — those live only in the
    admin view (D32/D11)."""
    employee = conn.execute(
        "SELECT * FROM employees WHERE employee_id = ?", (employee_id,)).fetchone()
    if employee is None:
        return None

    competencies = [
        {"name": row["name"], "status": row["status"]}
        for row in conn.execute(
            """SELECT ct.name, ec.status FROM employee_competencies ec
               JOIN competency_types ct ON ct.competency_id = ec.competency_id
               WHERE ec.employee_id = ? ORDER BY ct.name""", (employee_id,))
    ]

    shifts = {
        row["date"]: row["shift_code"]
        for row in conn.execute(
            "SELECT date, shift_code FROM roster WHERE employee_id = ? AND date BETWEEN ? AND ?",
            (employee_id, first.isoformat(), last.isoformat()))
    }
    placements: dict[str, list] = defaultdict(list)
    for row in conn.execute(
        """SELECT a.plan_date, a.start, a.end, a.locked, f.name AS function_name,
                  f.zone_id, f.sort_order
           FROM assignments a JOIN functions f ON f.function_id = a.function_id
           WHERE a.employee_id = ? AND a.plan_date BETWEEN ? AND ?
           ORDER BY a.plan_date, a.start""",
        (employee_id, first.isoformat(), last.isoformat()),
    ):
        placements[row["plan_date"]].append({
            "function_name": row["function_name"], "zone_id": row["zone_id"],
            "span": f"{row['start']}–{row['end']}", "locked": bool(row["locked"]),
        })
    absences = {
        row["date"]: row["type"]
        for row in conn.execute(
            "SELECT date, type FROM absences WHERE employee_id = ? AND date BETWEEN ? AND ?",
            (employee_id, first.isoformat(), last.isoformat()))
    }

    days = []
    cursor = first
    while cursor <= last:
        key = cursor.isoformat()
        if key in shifts or key in placements or key in absences:
            days.append({
                "date": cursor,
                "weekday": WEEKDAYS_SHORT_NB[cursor.weekday()],
                "shift_code": shifts.get(key),
                "placements": placements.get(key, []),
                "absence": absences.get(key),
            })
        cursor += dt.timedelta(days=1)

    return {
        "employee": employee,
        "competencies": competencies,
        "days": days,
        "first": first,
        "last": last,
    }


# --------------------------------------------------------------------------
# Data sources (real mode): which turnus/ukeplan each week rests on (D75)

def week_sources(conn: sqlite3.Connection, monday: dt.date) -> dict:
    """The newest turnus and ukeplan behind one week."""
    first, last = monday.isoformat(), (monday + dt.timedelta(days=6)).isoformat()
    plan = conn.execute(
        """SELECT * FROM import_files WHERE kind = 'plan' AND status = 'active'
           AND first_date <= ? AND last_date >= ? ORDER BY exported_at DESC LIMIT 1""",
        (last, first)).fetchone()
    full_plan = plan is not None and plan["first_date"] <= first and plan["last_date"] >= last
    ukeplan = conn.execute(
        """SELECT * FROM import_files WHERE kind = 'ajourhold' AND status = 'active'
           AND first_date = ? ORDER BY exported_at DESC LIMIT 1""", (first,)).fetchone()
    return {
        "plan": plan, "plan_full": full_plan, "ukeplan": ukeplan,
        "ukeplan_at": dt.datetime.fromisoformat(ukeplan["exported_at"]) if ukeplan else None,
    }


def import_findings(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM import_findings ORDER BY finding_id"))


def build_import_model(conn: sqlite3.Connection, today: dt.date) -> dict:
    monday = monday_of(today)
    weeks = []
    for offset in range(-1, 9):
        start = monday + dt.timedelta(days=7 * offset)
        sources = week_sources(conn, start)
        on_duty = conn.execute(
            "SELECT COUNT(DISTINCT employee_id) FROM roster WHERE date BETWEEN ? AND ? "
            "AND hold IS NULL",
            (start.isoformat(), (start + dt.timedelta(days=6)).isoformat())).fetchone()[0]
        weeks.append({"monday": start, "sunday": start + dt.timedelta(days=6),
                      "iso_week": start.isocalendar().week,
                      "current": offset == 0, "past": offset < 0, "on_duty": on_duty,
                      **sources})
    files = []
    for row in conn.execute("SELECT * FROM import_files ORDER BY imported_at DESC, file_id DESC"):
        files.append({
            **dict(row),
            "exported": dt.datetime.fromisoformat(row["exported_at"]) if row["exported_at"] else None,
            "imported": dt.datetime.fromisoformat(row["imported_at"]),
            "first": dt.date.fromisoformat(row["first_date"]) if row["first_date"] else None,
            "last": dt.date.fromisoformat(row["last_date"]) if row["last_date"] else None,
            "reasons": (row["reason"] or "").splitlines(),
        })
    log = [{"at": dt.datetime.fromisoformat(r["at"]), "text": r["text"]} for r in conn.execute(
        "SELECT at, text FROM import_log WHERE area = 'import' ORDER BY log_id DESC LIMIT 100")]
    pending = [
        {**dict(r), "date": dt.date.fromisoformat(r["date"])}
        for r in conn.execute(
            """SELECT p.date, p.raw, p.reason, p.fixable, p.employee_id, e.display_name
               FROM roster_pending p JOIN employees e ON e.employee_id = p.employee_id
               WHERE p.date >= ? ORDER BY p.date, e.display_name""", (today.isoformat(),))
    ]
    manual = [t for t in saved_times(conn, today) if t["status"] == "brukt"]
    return {"weeks": weeks, "files": files, "log": log, "pending": pending, "manual": manual,
            "findings": import_findings(conn),
            "built_at": get_setting(conn, "roster_built_at", "")}


def positions_model(conn: sqlite3.Connection) -> list[dict]:
    exclusions: dict[str, set[str]] = defaultdict(set)
    for row in conn.execute("SELECT title, function_id FROM position_exclusions"):
        exclusions[row["title"]].add(row["function_id"])
    counts = {row["title"]: row["n"] for row in conn.execute(
        "SELECT title, COUNT(DISTINCT employee_id) AS n FROM roster WHERE title IS NOT NULL "
        "GROUP BY title")}
    return [
        {**dict(row), "excluded": exclusions[row["title"]], "people": counts.get(row["title"], 0)}
        for row in conn.execute(
            "SELECT * FROM positions ORDER BY rule = 'uavklart' DESC, title")
    ]


# --------------------------------------------------------------------------
# Unknown shift codes (D95/D101): occurrences a manager gives times by hand

def saved_times(conn: sqlite3.Connection, first: dt.date) -> list[dict]:
    """Times managers entered (D95), each with what became of it (R25):
    «brukt» – the shift is planned with it; «erstattet» – the cell changed
    in a newer export, so the shift waits for a time again; «ubrukt» – the
    cell no longer needs a time (another code, a roster change, gone)."""
    open_cells = {(r["employee_id"], r["date"]) for r in conn.execute(
        "SELECT employee_id, date FROM roster_pending WHERE fixable = 1")}
    out = []
    for r in conn.execute("SELECT * FROM manual_shift_times WHERE export_date >= ? ORDER BY export_date",
                          (first.isoformat(),)):
        day = dt.date.fromisoformat(r["export_date"])
        used = conn.execute(
            "SELECT 1 FROM roster WHERE employee_id = ? AND shift_code = 'MAN' AND raw = ? "
            "AND date IN (?, ?)", (r["employee_id"], r["raw"], day.isoformat(),
                                   (day - dt.timedelta(days=1)).isoformat())).fetchone()
        status = ("brukt" if used else
                  "erstattet" if (r["employee_id"], r["export_date"]) in open_cells else "ubrukt")
        out.append({**dict(r), "date": day, "status": status})
    return out


def missing_times(conn: sqlite3.Connection, today: dt.date, first: dt.date | None = None,
                  last: dt.date | None = None) -> dict:
    """Shifts held until a manager enters their time (DX/AX, partial leave),
    the one count every page uses (R25): {"upcoming": from today on,
    "earlier": before today} – within first..last when given."""
    where, params = "fixable = 1", []
    if first:
        where += " AND date >= ?"; params.append(first.isoformat())
    if last:
        where += " AND date <= ?"; params.append(last.isoformat())
    row = conn.execute(
        f"SELECT SUM(date >= ?) AS upcoming, SUM(date < ?) AS earlier FROM roster_pending WHERE {where}",
        [today.isoformat(), today.isoformat(), *params]).fetchone()
    return {"upcoming": row["upcoming"] or 0, "earlier": row["earlier"] or 0}


def unknown_shift_count(conn: sqlite3.Connection, today: dt.date) -> int:
    return missing_times(conn, today)["upcoming"]


def unknown_shifts_model(conn: sqlite3.Connection, today: dt.date, show_past: bool = False) -> dict:
    """Every shift whose code has no fixed time (DX/AX, D95/D103) from
    `first` on, grouped per person, each with that person's week for context."""
    first = today - dt.timedelta(days=14) if show_past else today
    names = {r["employee_id"]: r for r in conn.execute(
        "SELECT employee_id, display_name, full_name, is_temp FROM employees")}
    people: dict[str, dict] = {}

    def person(eid: str) -> dict:
        if eid not in people:
            row = names.get(eid)
            title = conn.execute(
                "SELECT title FROM roster WHERE employee_id = ? AND title IS NOT NULL "
                "ORDER BY date DESC LIMIT 1", (eid,)).fetchone()
            people[eid] = {
                "employee_id": eid,
                "display": row["display_name"] if row else eid,
                "full_name": (row["full_name"] if row else None) or "",
                "temp": bool(row["is_temp"]) if row else False,
                "title": title[0] if title else "",
                "items": [],
            }
        return people[eid]

    saved = saved_times(conn, first)
    replaced = {(t["employee_id"], t["export_date"]): t for t in saved if t["status"] == "erstattet"}
    for r in conn.execute(
            "SELECT * FROM roster_pending WHERE fixable = 1 AND date >= ? ORDER BY date",
            (first.isoformat(),)):
        person(r["employee_id"])["items"].append(
            {"date": dt.date.fromisoformat(r["date"]), "raw": r["raw"], "done": False,
             "start": "", "end": "", "reason": r["reason"],
             "previous": replaced.get((r["employee_id"], r["date"]))})
    # Only times the plan actually uses count as done (R25): one that no
    # longer fits its cell is never shown as if it still applied.
    for t in saved:
        if t["status"] == "brukt":
            person(t["employee_id"])["items"].append(
                {"date": t["date"], "raw": t["raw"], "done": True,
                 "start": t["start"], "end": t["end"], "reason": "", "previous": None})

    def week_strip(eid: str, day: dt.date) -> list[dict]:
        monday = day - dt.timedelta(days=day.weekday())
        strip = []
        for i in range(7):
            d = monday + dt.timedelta(days=i)
            shift = conn.execute(
                """SELECT r.shift_code, COALESCE(r.start_override, s.start) AS start,
                          COALESCE(r.end_override, s.end) AS end
                   FROM roster r JOIN shift_codes s ON s.code = r.shift_code
                   WHERE r.employee_id = ? AND r.date = ?""", (eid, d.isoformat())).fetchone()
            pending = conn.execute(
                "SELECT raw FROM roster_pending WHERE employee_id = ? AND date = ?",
                (eid, d.isoformat())).fetchone()
            if pending:
                label, kind = pending[0], "pending"
            elif shift:
                def short(t: str) -> str:
                    return t[:2] if t.endswith(":00") else t
                label = (f"{short(shift['start'])}–{short(shift['end'])}" if shift["shift_code"] == "MAN"
                         else shift["shift_code"])
                kind = "manual" if shift["shift_code"] == "MAN" else "shift"
            else:
                label, kind = "", "off"
            strip.append({"weekday": WEEKDAYS_SHORT_NB[i][:2], "date": d, "label": label,
                          "kind": kind, "this": d == day})
        return strip

    from app import hr_import                      # here: hr_import imports this module's users

    times = {r["code"]: (r["start"], r["end"]) for r in conn.execute(
        "SELECT code, start, end FROM shift_codes WHERE kind = 'vanlig'")}

    def usual(raw: str) -> tuple[str, str] | None:
        """A partial-leave cell («A (permisjon)», R19): the shift's own time,
        offered as a starting point – the export doesn't say how it's shortened."""
        if not raw.endswith("(permisjon)"):
            return None
        code, end_override, problem, _ = hr_import.parse_cell(raw)
        if problem or code not in times:
            return None
        return times[code][0], end_override or times[code][1]

    for eid, p in people.items():
        p["items"].sort(key=lambda item: item["date"])
        for item in p["items"]:
            item["usual"] = usual(item["raw"])
            item["weekday"] = WEEKDAYS_NB[item["date"].weekday()]
            item["relative"] = ("i dag" if item["date"] == today else
                                "i morgen" if item["date"] == today + dt.timedelta(days=1) else
                                "passert" if item["date"] < today else "")
            item["week"] = week_strip(eid, item["date"])
            item["previous_day"] = item["date"] - dt.timedelta(days=1)
        p["open"] = sum(1 for item in p["items"] if not item["done"])
    ordered = sorted(people.values(), key=lambda p: (p["open"] == 0, p["items"][0]["date"],
                                                     p["display"]))
    blocked = conn.execute("SELECT COUNT(*) FROM roster_pending WHERE fixable = 0 AND date >= ?",
                           (today.isoformat(),)).fetchone()[0]
    return {"people": ordered, "open": sum(p["open"] for p in ordered),
            "done": sum(len(p["items"]) - p["open"] for p in ordered), "show_past": show_past,
            "blocked": blocked}
