"""SQLite connection and schema.

The database lives inside the repo/app folder (self-contained deployment,
D49). Master-data tables mirror the seed CSVs; runtime tables (roster,
absences, plans, imports) are owned by the app.

Two modes, two files (D89): the real database holds the imported HR exports
and real people; the demo database holds the fictional seed staff and a
generated roster. They never mix. `python run.py --demo` selects the demo.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = REPO_ROOT / "data"
REAL_DB_PATH = DATA_DIR / "sf_planlegger.db"
DEMO_DB_PATH = DATA_DIR / "sf_planlegger_demo.db"

# "real" or "demo". Set once at start-up (run.py); SF_MODE lets a bare
# `uvicorn app.main:app` pick the demo too.
MODE = "demo" if os.environ.get("SF_MODE") == "demo" else "real"


def set_mode(mode: str) -> None:
    global MODE
    MODE = "demo" if mode == "demo" else "real"
    os.environ["SF_MODE"] = MODE


def is_demo() -> bool:
    return MODE == "demo"


def current_db_path() -> Path:
    return DEMO_DB_PATH if is_demo() else REAL_DB_PATH


# Kept for scripts that predate the two modes.
DEFAULT_DB_PATH = REAL_DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS zones (
    zone_id TEXT PRIMARY KEY, name TEXT NOT NULL, sort_order INTEGER, notes TEXT);
CREATE TABLE IF NOT EXISTS functions (
    function_id TEXT PRIMARY KEY, zone_id TEXT NOT NULL REFERENCES zones(zone_id),
    name TEXT NOT NULL, short_name TEXT NOT NULL, staffing_mode TEXT NOT NULL,
    active TEXT NOT NULL, sort_order INTEGER, notes TEXT);
CREATE TABLE IF NOT EXISTS competency_types (
    competency_id TEXT PRIMARY KEY, name TEXT NOT NULL, source_column TEXT, notes TEXT);
CREATE TABLE IF NOT EXISTS function_competencies (
    function_id TEXT NOT NULL REFERENCES functions(function_id),
    competency_id TEXT NOT NULL REFERENCES competency_types(competency_id),
    priority INTEGER NOT NULL, notes TEXT,
    PRIMARY KEY (function_id, competency_id));
CREATE TABLE IF NOT EXISTS function_intensity (
    function_id TEXT NOT NULL REFERENCES functions(function_id),
    start TEXT NOT NULL, end TEXT NOT NULL, intensity REAL NOT NULL, notes TEXT);
-- Long format: one row per hour. function_ids may hold several ids separated
-- by ";" when row_type = 'function_group' (shared demand, Q20).
CREATE TABLE IF NOT EXISTS staffing_demand (
    row_type TEXT NOT NULL, zone_id TEXT, function_ids TEXT, category TEXT NOT NULL,
    day_type TEXT NOT NULL, hour INTEGER NOT NULL, required INTEGER NOT NULL, notes TEXT);
CREATE TABLE IF NOT EXISTS shift_codes (
    code TEXT PRIMARY KEY, start TEXT NOT NULL, end TEXT NOT NULL,
    crosses_midnight TEXT NOT NULL, category TEXT NOT NULL, utpost_code TEXT NOT NULL,
    duration_hours REAL, comment TEXT);
-- Planning rules (D108): seeded from data/seed/, then owned by the app –
-- edited under Administrasjon → Planregler; an edited row keeps its value
-- when the seed changes (edited = 1).
CREATE TABLE IF NOT EXISTS rotation_rules (
    category TEXT PRIMARY KEY, rotation_time TEXT, notes TEXT);
CREATE TABLE IF NOT EXISTS planner_settings (
    key TEXT PRIMARY KEY, value REAL NOT NULL, notes TEXT);
-- Changes on the floor a manager records (D119): they win over turnus and
-- ukeplan for that person and day. date = the day the shift starts.
-- kind: 'vakt' (another shift code) | 'tid' (own times) | 'fri' (not working).
-- replaced: what turnus/ukeplan said, as last seen (shown next to it).
CREATE TABLE IF NOT EXISTS roster_overrides (
    employee_id TEXT NOT NULL, date TEXT NOT NULL, kind TEXT NOT NULL, code TEXT,
    start TEXT, end TEXT, note TEXT, replaced TEXT, entered_at TEXT NOT NULL,
    PRIMARY KEY (employee_id, date));
-- Administrators (D121): Windows accounts («domene\bruker», lower case, or
-- just «bruker»), added in root mode. active = 0 keeps the history.
CREATE TABLE IF NOT EXISTS admins (
    account TEXT PRIMARY KEY, name TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1,
    added_at TEXT, added_by TEXT, last_login TEXT);
-- «Avvik og tiltak» (D114): only values changed from the default (app/contingency.py).
CREATE TABLE IF NOT EXISTS contingency_settings (
    rule_id TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT);
-- Worktable rows on Arbeidsbord (D133): one row is one or more physical tables
-- for one or more surgical departments («ORT» has two tables to itself).
CREATE TABLE IF NOT EXISTS worktables (
    row_id TEXT PRIMARY KEY, name TEXT NOT NULL, tables INTEGER NOT NULL DEFAULT 1,
    sort_order INTEGER NOT NULL DEFAULT 0, active INTEGER NOT NULL DEFAULT 1, notes TEXT,
    edited INTEGER NOT NULL DEFAULT 0);
-- The ansvarsvakt (D131): who holds it when – a marking on top of the plan,
-- one person at a time. locked = set by hand; the planner plans around it.
-- The plan editor's undo (D135): the day as it was before each change.
CREATE TABLE IF NOT EXISTS plan_edits (
    edit_id INTEGER PRIMARY KEY, plan_date TEXT NOT NULL, at TEXT NOT NULL, label TEXT NOT NULL,
    before TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ansvar_assignments (
    plan_date TEXT NOT NULL, employee_id TEXT NOT NULL REFERENCES employees(employee_id),
    start TEXT NOT NULL, end TEXT NOT NULL, locked INTEGER NOT NULL DEFAULT 0, source TEXT);
-- R37: who can be called to an utpost (☎) while placed elsewhere – one
-- utpost per person and day, the whole shift.
CREATE TABLE IF NOT EXISTS oncall (
    plan_date TEXT NOT NULL, employee_id TEXT NOT NULL REFERENCES employees(employee_id),
    function_id TEXT NOT NULL REFERENCES functions(function_id),
    PRIMARY KEY (plan_date, employee_id));
-- How each function is staffed in each shift group (D131, D145):
-- 'navngitt' (named, as many as Grunnbemanning says) or 'etter_behov'
-- (nobody named; the zone shares the work). No row = named. A group where
-- every function is «etter behov» only gets the ansvarsvakt (nights).
CREATE TABLE IF NOT EXISTS function_modes (
    function_id TEXT NOT NULL, category TEXT NOT NULL, mode TEXT NOT NULL, notes TEXT,
    edited INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (function_id, category));
-- What each function does at the rotation point (D146): 'roterer' (goes to
-- the reserve), 'reserve' (Arbeidsbord: takes their place and fills posts
-- that grow) or 'blir' (stays all shift). No row = 'blir'.
-- Rule settings that are text, not numbers (D147): e.g. where the
-- ansvarsvakt stands and which shift groups may hold it.
-- Arbeidsbelastning (D151): an hourly intensity profile for each function
-- changed in the app; its windows in function_intensity are rebuilt from it
-- after every seed reload.
CREATE TABLE IF NOT EXISTS intensity_overrides (
    function_id TEXT NOT NULL, hour INTEGER NOT NULL, intensity REAL NOT NULL,
    PRIMARY KEY (function_id, hour));
CREATE TABLE IF NOT EXISTS rule_settings (
    key TEXT PRIMARY KEY, value TEXT NOT NULL, notes TEXT, edited INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS rotation_roles (
    function_id TEXT PRIMARY KEY, role TEXT NOT NULL, notes TEXT, edited INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS opening_hours (
    period_type TEXT, shift_type TEXT, sort_order INTEGER, weekday TEXT,
    weekday_num INTEGER, start TEXT, end TEXT);
CREATE TABLE IF NOT EXISTS worktable_types (
    worktable_type TEXT PRIMARY KEY, notes TEXT);
CREATE TABLE IF NOT EXISTS weekday_rules (
    function_id TEXT NOT NULL, category TEXT, weekday TEXT NOT NULL, rule TEXT,
    start TEXT, end TEXT, count INTEGER, source_text TEXT);
CREATE TABLE IF NOT EXISTS employees (
    employee_id TEXT PRIMARY KEY, source_label TEXT, first_name TEXT, last_name TEXT,
    display_name TEXT NOT NULL, works_at TEXT NOT NULL);
-- Visningsnavn: the name shown on the board instead of the first name (R40, D160).
-- Runtime data: never reloaded from the seed, kept across imports.
CREATE TABLE IF NOT EXISTS employee_names (
    employee_id TEXT PRIMARY KEY, preferred TEXT NOT NULL, set_at TEXT, set_by TEXT);
CREATE TABLE IF NOT EXISTS employee_competencies (
    employee_id TEXT NOT NULL REFERENCES employees(employee_id),
    competency_id TEXT NOT NULL REFERENCES competency_types(competency_id),
    status TEXT NOT NULL,
    PRIMARY KEY (employee_id, competency_id));
CREATE TABLE IF NOT EXISTS employee_preferences (
    employee_id TEXT NOT NULL REFERENCES employees(employee_id),
    function_id TEXT NOT NULL REFERENCES functions(function_id),
    note TEXT,
    PRIMARY KEY (employee_id, function_id));
CREATE TABLE IF NOT EXISTS employee_restrictions (
    employee_id TEXT NOT NULL REFERENCES employees(employee_id),
    restriction_type TEXT NOT NULL, function_id TEXT,
    valid_from TEXT, valid_to TEXT, note TEXT);

-- Runtime tables (owned by the app, not wiped on re-import)
CREATE TABLE IF NOT EXISTS roster (
    date TEXT NOT NULL, employee_id TEXT NOT NULL REFERENCES employees(employee_id),
    shift_code TEXT NOT NULL REFERENCES shift_codes(code),
    PRIMARY KEY (date, employee_id));
CREATE TABLE IF NOT EXISTS absences (
    absence_id INTEGER PRIMARY KEY,
    employee_id TEXT NOT NULL REFERENCES employees(employee_id),
    date TEXT NOT NULL, start TEXT, end TEXT, type TEXT, note TEXT);
-- status: 'draft' (utkast) or 'published' (publisert). The display shows
-- published plans only (D22). manually_edited marks plans a manager changed.
CREATE TABLE IF NOT EXISTS plan_days (
    plan_date TEXT PRIMARY KEY, status TEXT NOT NULL, generated_at TEXT,
    manually_edited INTEGER NOT NULL DEFAULT 0, note TEXT);
CREATE TABLE IF NOT EXISTS assignments (
    assignment_id INTEGER PRIMARY KEY,
    plan_date TEXT NOT NULL REFERENCES plan_days(plan_date),
    employee_id TEXT NOT NULL REFERENCES employees(employee_id),
    function_id TEXT NOT NULL REFERENCES functions(function_id),
    start TEXT NOT NULL, end TEXT NOT NULL,
    locked INTEGER NOT NULL DEFAULT 0, source TEXT, note TEXT);
CREATE INDEX IF NOT EXISTS idx_assignments_date ON assignments(plan_date);
-- Small key/value store for app preferences set in the admin view.
CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY, value TEXT NOT NULL);
-- Free-text notice per day ("diverse info"), shown on the wall display.
CREATE TABLE IF NOT EXISTS day_info (
    plan_date TEXT PRIMARY KEY, info TEXT NOT NULL DEFAULT '', updated_at TEXT);

-- HR exports (D88): one row per file seen, its person rows and its non-empty
-- day cells exactly as exported (export_date = the date column it sat in).
-- kind: 'plan' | 'ajourhold' | 'kompetanse'
-- status: 'active' | 'superseded' | 'rejected'
CREATE TABLE IF NOT EXISTS import_files (
    file_id INTEGER PRIMARY KEY, kind TEXT NOT NULL, filename TEXT NOT NULL,
    sha256 TEXT NOT NULL, exported_at TEXT, first_date TEXT, last_date TEXT,
    imported_at TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
    person_count INTEGER, fingerprint TEXT, stored_path TEXT);
CREATE INDEX IF NOT EXISTS idx_import_files_sha ON import_files(sha256);
CREATE TABLE IF NOT EXISTS import_rows (
    file_id INTEGER NOT NULL, row_no INTEGER NOT NULL, full_name TEXT NOT NULL,
    person_id TEXT, title TEXT, first_date TEXT, last_date TEXT,
    PRIMARY KEY (file_id, row_no));
CREATE TABLE IF NOT EXISTS import_cells (
    file_id INTEGER NOT NULL, row_no INTEGER NOT NULL, export_date TEXT NOT NULL,
    raw TEXT NOT NULL, PRIMARY KEY (file_id, row_no, export_date));
CREATE INDEX IF NOT EXISTS idx_import_cells_date ON import_cells(export_date);
CREATE TABLE IF NOT EXISTS import_legend (
    file_id INTEGER NOT NULL, code TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
    PRIMARY KEY (file_id, code));
-- Findings of the latest refresh (rebuilt every time) and a lasting log of
-- what imports did, e.g. assignments removed because a shift disappeared.
-- «Ukeplanen stemmer» (D128): a manager confirmed that the people missing
-- from a week's ukeplan really aren't working. Valid for that ukeplan export
-- (exported) and that set of people (missing, filled in by the next rebuild).
CREATE TABLE IF NOT EXISTS coverage_acks (
    week TEXT PRIMARY KEY, exported TEXT NOT NULL, missing TEXT, at TEXT, who TEXT);
CREATE TABLE IF NOT EXISTS import_findings (
    finding_id INTEGER PRIMARY KEY, level TEXT NOT NULL, kind TEXT NOT NULL,
    text TEXT NOT NULL, date TEXT);
CREATE TABLE IF NOT EXISTS import_log (
    log_id INTEGER PRIMARY KEY, at TEXT NOT NULL, text TEXT NOT NULL);
-- Competency matrix rows by name (the workbook names people exactly as the
-- exports do, D82); linked to employees at every refresh.
CREATE TABLE IF NOT EXISTS competency_rows (
    full_name TEXT NOT NULL, competency_id TEXT NOT NULL, status TEXT NOT NULL,
    PRIMARY KEY (full_name, competency_id));
-- Job titles (D79/D87): one rule per title, set once by an admin.
-- rule: 'vanlig' | 'aldri' | 'begrenset' | 'uavklart'
CREATE TABLE IF NOT EXISTS positions (
    title TEXT PRIMARY KEY, rule TEXT NOT NULL, first_seen TEXT, classified_at TEXT,
    notes TEXT);
CREATE TABLE IF NOT EXISTS position_exclusions (
    title TEXT NOT NULL, function_id TEXT NOT NULL, PRIMARY KEY (title, function_id));
-- The shift-code master list (D103). Seeded from data/seed/shift_codes.csv,
-- then owned by the app: admin edits win, deleted codes stay deleted.
-- kind: 'vanlig' (fixed times) | 'ignoreres' (never planned, e.g. DMT)
--     | 'egen_tid' (times entered per occurrence, e.g. DX/AX).
-- source: 'standard' (seed) | 'turnus' (learned from a legend) | 'manuell'.
-- shift_codes (joined everywhere) is derived from it by sync_shift_codes().
CREATE TABLE IF NOT EXISTS shift_code_defs (
    code TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'vanlig', start TEXT, end TEXT,
    category TEXT, utpost_code TEXT NOT NULL DEFAULT 'no', comment TEXT,
    source TEXT NOT NULL, reviewed INTEGER NOT NULL DEFAULT 1,
    edited INTEGER NOT NULL DEFAULT 0, deleted_at TEXT, updated_at TEXT);
-- Shift codes learned from a Plan legend (not in data/seed/shift_codes.csv).
-- Survive the seed reload on start-up; merged into shift_codes after it.
CREATE TABLE IF NOT EXISTS learned_shift_codes (
    code TEXT PRIMARY KEY, start TEXT NOT NULL, end TEXT NOT NULL,
    crosses_midnight TEXT NOT NULL, category TEXT NOT NULL, utpost_code TEXT NOT NULL,
    duration_hours REAL, confirmed INTEGER NOT NULL DEFAULT 0, learned_at TEXT);
-- Competency data (D96–D99). The app's own copy is competency_rows (by the
-- export name, D82); Excel files are staged for review before they touch it.
CREATE TABLE IF NOT EXISTS standard_competencies (
    competency_id TEXT PRIMARY KEY, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS competency_aliases (
    alias TEXT PRIMARY KEY, full_name TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS competency_imports (
    import_id INTEGER PRIMARY KEY, filename TEXT NOT NULL, sha256 TEXT NOT NULL,
    uploaded_at TEXT NOT NULL, status TEXT NOT NULL, decided_at TEXT, payload TEXT NOT NULL);
-- Times a manager entered for a shift whose code the app doesn't know
-- (temps' codes such as DX, D95). Tied to the exact cell: person, export date
-- and the raw text — a changed cell drops the entry.
CREATE TABLE IF NOT EXISTS manual_shift_times (
    employee_id TEXT NOT NULL, export_date TEXT NOT NULL, raw TEXT NOT NULL,
    start TEXT NOT NULL, end TEXT NOT NULL, entered_at TEXT NOT NULL,
    PRIMARY KEY (employee_id, export_date));
-- Roster days that can't be planned yet: an unknown code, an ambiguous cell.
CREATE TABLE IF NOT EXISTS roster_pending (
    date TEXT NOT NULL, employee_id TEXT NOT NULL, raw TEXT NOT NULL,
    reason TEXT NOT NULL, source TEXT, PRIMARY KEY (date, employee_id));
"""

MASTER_TABLES = [
    "function_competencies", "function_intensity",
    "employee_competencies", "employee_preferences", "employee_restrictions",
    "weekday_rules", "worktable_types", "opening_hours",
    "functions", "competency_types",
    "employees", "zones",
]
# In real mode people come from the imports, not from the seed: these are
# never wiped or reloaded there.
PEOPLE_TABLES = {"employees", "employee_competencies", "employee_preferences",
                 "employee_restrictions"}


def get_conn(db_path: Path | str | None = None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path or current_db_path()), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def init_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    # Lightweight migrations for databases created by earlier versions.
    _ensure_column(conn, "functions", "short_name", "TEXT NOT NULL DEFAULT ''")
    # Generic planning (D109): fill order and the shift codes that lead to a
    # function (DK/DKK → DK/ansvarsvakt) live in data, not in code.
    _ensure_column(conn, "functions", "fill_priority", "INTEGER")
    _ensure_column(conn, "functions", "lead_codes", "TEXT")
    # Rows the printed plan tints (R26: uren sone and kontrollsone, as on the old plan).
    _ensure_column(conn, "functions", "highlight", "TEXT")
    for table in ("rotation_rules", "planner_settings"):
        _ensure_column(conn, table, "edited", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "plan_days", "manually_edited", "INTEGER NOT NULL DEFAULT 0")
    # Real roster (D73/D87): who/what decided a day, a shortened end (F3), and
    # why a rostered person is held out of placement (title rules).
    for column, decl in (("hold", "TEXT"), ("end_override", "TEXT"), ("title", "TEXT"),
                         ("source", "TEXT"), ("raw", "TEXT"), ("start_override", "TEXT"),
                         ("category_override", "TEXT")):
        _ensure_column(conn, "roster", column, decl)
    for column, decl in (("full_name", "TEXT"), ("person_id", "TEXT"), ("origin", "TEXT"),
                         ("is_temp", "INTEGER NOT NULL DEFAULT 0")):
        _ensure_column(conn, "employees", column, decl)
    # 'standard' marks competencies assumed for a temp (D97), not assessed.
    _ensure_column(conn, "employee_competencies", "source", "TEXT")
    # Every log line belongs to an area, so each page can show its own (D100).
    _ensure_column(conn, "import_log", "area", "TEXT NOT NULL DEFAULT 'import'")
    _ensure_column(conn, "import_log", "who", "TEXT")      # D121
    _ensure_column(conn, "roster_pending", "fixable", "INTEGER NOT NULL DEFAULT 0")
    _ensure_column(conn, "shift_codes", "kind", "TEXT NOT NULL DEFAULT 'vanlig'")
    # Which worktable row someone on Arbeidsbord stands at (D133).
    _ensure_column(conn, "assignments", "worktable_id", "TEXT")
    # Grunnbemanning edited in the app keeps its numbers when the seed changes (D132).
    _ensure_column(conn, "staffing_demand", "edited", "INTEGER NOT NULL DEFAULT 0")
    # A deviation from the turnus the admin chose to keep ("07:00-15:30").
    _ensure_column(conn, "shift_code_defs", "legend_ack", "TEXT")
    # A helgevakt code on a weekday is planned by its hours (R43): which group
    # it counts as there – empty means worked out from the times.
    for table in ("shift_code_defs", "shift_codes"):
        _ensure_column(conn, table, "weekday_category", "TEXT")
    # Codes learned before D103 move into the master list once. Committed
    # here: callers switch foreign keys off next, which a still-open
    # transaction would silently ignore.
    if conn.execute("SELECT 1 FROM learned_shift_codes LIMIT 1").fetchone():
        with conn:
            conn.execute(
                """INSERT OR IGNORE INTO shift_code_defs
                   (code, kind, start, end, category, utpost_code, comment, source, reviewed,
                    updated_at)
                   SELECT code, 'vanlig', start, end, category, utpost_code,
                          'Lært fra turnusens forklaring', 'turnus', confirmed, learned_at
                   FROM learned_shift_codes""")
            conn.execute("DELETE FROM learned_shift_codes")
    if conn.in_transaction:
        conn.commit()
    migrate(conn)


# ------------------------------------------------------------ migrations (R29)
# Numbered, run once each, in order; PRAGMA user_version says how far a
# database has come. A step changes *runtime* data so it fits the seed of the
# same version (master tables are reloaded from data/seed on every start).
# Each step must be safe on an empty database and must never be edited once
# released – add a new step instead.

_STATUS_RANK = {"qualified": 3, "uncertain": 2}


def _merge_competency(conn: sqlite3.Connection, table: str, key: str, old: str, new: str) -> None:
    """Fold competency `old` into `new` per `key` (employee/name): the best
    status wins (qualified > uncertain > the rest)."""
    rows = conn.execute(f"SELECT {key}, status FROM {table} WHERE competency_id = ?", (old,)).fetchall()
    for who, status in rows:
        have = conn.execute(f"SELECT status FROM {table} WHERE {key} = ? AND competency_id = ?", (who, new)).fetchone()
        if have is None:
            conn.execute(f"UPDATE {table} SET competency_id = ? WHERE {key} = ? AND competency_id = ?", (new, who, old))
        else:
            if _STATUS_RANK.get(status, 0) > _STATUS_RANK.get(have[0], 0):
                conn.execute(f"UPDATE {table} SET status = ? WHERE {key} = ? AND competency_id = ?", (status, who, new))
            conn.execute(f"DELETE FROM {table} WHERE {key} = ? AND competency_id = ?", (who, old))


def _m1_sterrad_poliklinikker(conn: sqlite3.Connection) -> None:
    """R29: Sterrad and Poliklinikker/løspakk are one function and one
    competency again (as before D43). Everything that pointed at Poliklinikker
    now points at Sterrad (renamed «Sterrad + poliklinikker/løspakk»)."""
    old_f, new_f, old_c, new_c = "ren_poliklinikker_lospakk", "ren_sterrad", "poliklinikker_lospakk", "sterrad"
    conn.execute("UPDATE assignments SET function_id = ? WHERE function_id = ?", (new_f, old_f))
    conn.execute("UPDATE employee_restrictions SET function_id = ? WHERE function_id = ?", (new_f, old_f))
    for table, other in (("employee_preferences", "employee_id"), ("position_exclusions", "title"),
                         ("function_modes", "category")):
        rows = conn.execute(f"SELECT * FROM {table} WHERE function_id = ?", (old_f,)).fetchall()
        for row in rows:
            exists = conn.execute(f"SELECT 1 FROM {table} WHERE function_id = ? AND {other} = ?",
                                  (new_f, row[other])).fetchone()
            if not exists:
                conn.execute(f"UPDATE {table} SET function_id = ? WHERE function_id = ? AND {other} = ?",
                             (new_f, old_f, row[other]))
        conn.execute(f"DELETE FROM {table} WHERE function_id = ?", (old_f,))
    # Grunnbemanning: the shared row becomes the function's own row (numbers kept, edited or not).
    for ids in (f"{new_f};{old_f}", f"{old_f};{new_f}"):
        if conn.execute("SELECT 1 FROM staffing_demand WHERE function_ids = ?", (ids,)).fetchone():
            conn.execute("DELETE FROM staffing_demand WHERE function_ids IN (?, ?) AND row_type = 'function'",
                         (new_f, old_f))
            conn.execute("UPDATE staffing_demand SET row_type = 'function', function_ids = ? WHERE function_ids = ?",
                         (new_f, ids))
    conn.execute("DELETE FROM staffing_demand WHERE function_ids = ?", (old_f,))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'rotation_swaps'").fetchone():   # gone in m3
        conn.execute("UPDATE rotation_swaps SET side_a = replace(side_a, ?, ?), side_b = replace(side_b, ?, ?)",
                     (old_f, new_f, old_f, new_f))
    _merge_competency(conn, "employee_competencies", "employee_id", old_c, new_c)
    _merge_competency(conn, "competency_rows", "full_name", old_c, new_c)
    for status, in conn.execute("SELECT status FROM standard_competencies WHERE competency_id = ?", (old_c,)).fetchall():
        have = conn.execute("SELECT status FROM standard_competencies WHERE competency_id = ?", (new_c,)).fetchone()
        if have is None or _STATUS_RANK.get(status, 0) > _STATUS_RANK.get(have[0], 0):
            conn.execute("INSERT OR REPLACE INTO standard_competencies (competency_id, status) VALUES (?, ?)",
                         (new_c, status))
    conn.execute("DELETE FROM standard_competencies WHERE competency_id = ?", (old_c,))


def _m2_staffing_grid(conn: sqlite3.Connection) -> None:
    """R31/D145: «Vaktgrupper» (planlegg / kun ansvarsvakt) and P6 (helg)
    become columns in the function × shift-group grid. The seed now has
    «etter behov» for every function at night and in the Helg column, so only
    choices a manager made by hand need carrying over."""
    fns = [r[0] for r in conn.execute(
        "SELECT function_id FROM functions WHERE active = 'yes' AND staffing_mode IN "
        "('demand', 'rest', 'remainder', 'adhoc_zone') AND COALESCE(lead_codes, '') = ''")]

    def set_group(category: str, mode: str) -> None:
        conn.executemany(
            "INSERT INTO function_modes (function_id, category, mode, edited) VALUES (?, ?, ?, 1) "
            "ON CONFLICT(function_id, category) DO UPDATE SET mode = excluded.mode, edited = 1",
            [(f, category, mode) for f in fns])

    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'shift_group_modes'").fetchone():
        for category, mode in conn.execute("SELECT category, mode FROM shift_group_modes WHERE edited = 1").fetchall():
            if mode == "planlegg" and category in ("nattevakt", "helgevakt"):
                set_group(category, "navngitt")
            elif mode == "kun_ansvarsvakt" and category not in ("nattevakt", "helgevakt"):
                set_group(category, "etter_behov")
        conn.execute("DROP TABLE shift_group_modes")
    p6 = conn.execute("SELECT value FROM contingency_settings WHERE rule_id = 'P6'").fetchone()
    if p6 is not None and p6[0] == "full":
        set_group("helgevakt", "navngitt")
    conn.execute("DELETE FROM contingency_settings WHERE rule_id = 'P6'")


def _m3_rotation_roles(conn: sqlite3.Connection) -> None:
    """R31/D146: swap pairs («side A ↔ side B», with «zone:…» tokens) become
    one role per function. Only rules a manager changed are carried over –
    otherwise the seed's roles say the same as the standard swap did."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'rotation_swaps'").fetchone():
        return
    swaps = conn.execute("SELECT swap_id, side_a, side_b, active, edited FROM rotation_swaps").fetchall()
    standard = {"uren_arbeidsbord", "kontrollsone_arbeidsbord"}
    if any(r["edited"] or r["swap_id"] not in standard for r in swaps):
        def expand(side: str) -> set:
            out = set()
            for token in (t.strip() for t in (side or "").split(";")):
                if token.startswith("zone:"):
                    out |= {r[0] for r in conn.execute(
                        "SELECT function_id FROM functions WHERE zone_id = ? AND staffing_mode <> 'adhoc'", (token[5:],))}
                elif token:
                    out.add(token)
            return out
        a = set().union(*(expand(r["side_a"]) for r in swaps if r["active"])) if swaps else set()
        b = set().union(*(expand(r["side_b"]) for r in swaps if r["active"])) if swaps else set()
        from app.importer import read_csv
        standard_roles = {r["function_id"]: r["role"] for r in read_csv("rotation_roles.csv")}
        for (f,) in conn.execute("SELECT function_id FROM functions WHERE staffing_mode <> 'adhoc'").fetchall():
            role = "reserve" if f in b else "roterer" if f in a else "blir"
            if role == standard_roles.get(f, "blir"):
                continue                      # the same as the standard: let the seed own it
            conn.execute("INSERT INTO rotation_roles (function_id, role, edited) VALUES (?, ?, 1) "
                         "ON CONFLICT(function_id) DO UPDATE SET role = excluded.role, edited = 1", (f, role))
    conn.execute("DROP TABLE rotation_swaps")


MIGRATIONS = [_m1_sterrad_poliklinikker, _m2_staffing_grid, _m3_rotation_roles]


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Run the steps this database hasn't had yet. Foreign keys are off while
    they run: a step may point rows at a function the seed reload adds next."""
    done = conn.execute("PRAGMA user_version").fetchone()[0]
    ran = []
    if done >= len(MIGRATIONS):
        return ran
    fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    conn.execute("PRAGMA foreign_keys = OFF")
    try:
        for number, step in enumerate(MIGRATIONS[done:], start=done + 1):
            with conn:
                step(conn)
                conn.execute(f"PRAGMA user_version = {number}")
            ran.append(step.__name__)
    finally:
        conn.execute(f"PRAGMA foreign_keys = {'ON' if fk else 'OFF'}")
    return ran


def _minutes(value: str) -> int:
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def sync_shift_codes(conn: sqlite3.Connection) -> None:
    """Derive shift_codes from the master list (D103). Rows are upserted, so
    roster rows keep their references; a code removed from the list goes
    once nothing refers to it any more. MAN is the reserved code for a shift
    whose times a manager entered (D95)."""
    rows = [("MAN", "egen_tid", "00:00", "00:00", "no", "tidligvakt", "no", 0.0,
             "Reservert: vakt med manuelt angitt tid (D95)")]
    for r in conn.execute("SELECT * FROM shift_code_defs WHERE deleted_at IS NULL"):
        start, end = r["start"] or "00:00", r["end"] or "00:00"
        span = (_minutes(end) - _minutes(start)) % (24 * 60)
        crosses = "yes" if r["kind"] == "vanlig" and _minutes(end) <= _minutes(start) else "no"
        rows.append((r["code"], r["kind"], start, end, crosses, r["category"] or "tidligvakt",
                     r["utpost_code"] or "no", round(span / 60, 2), r["comment"] or "",
                     r["weekday_category"] if "weekday_category" in r.keys() else None))
    rows[0] = rows[0] + (None,)
    conn.executemany(
        """INSERT INTO shift_codes (code, kind, start, end, crosses_midnight, category, utpost_code,
               duration_hours, comment, weekday_category) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(code) DO UPDATE SET kind = excluded.kind, start = excluded.start,
               end = excluded.end, crosses_midnight = excluded.crosses_midnight,
               category = excluded.category, utpost_code = excluded.utpost_code,
               duration_hours = excluded.duration_hours, comment = excluded.comment,
               weekday_category = excluded.weekday_category""", rows)
    keep = {r[0] for r in rows}
    used = {r[0] for r in conn.execute("SELECT DISTINCT shift_code FROM roster")}
    for (code,) in conn.execute("SELECT code FROM shift_codes").fetchall():
        if code not in keep and code not in used:
            conn.execute("DELETE FROM shift_codes WHERE code = ?", (code,))


# Kept for callers from before D103.
merge_learned_codes = sync_shift_codes


def migrate_legacy_demo_db() -> str | None:
    """Before D89 the demo lived in sf_planlegger.db. If that file holds demo
    data and no imports, it becomes the demo database, so real mode starts
    clean. Returns a message when something was moved."""
    if not REAL_DB_PATH.exists() or DEMO_DB_PATH.exists():
        return None
    conn = sqlite3.connect(str(REAL_DB_PATH))
    try:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "import_files" in tables and conn.execute(
                "SELECT COUNT(*) FROM import_files").fetchone()[0]:
            return None
        demo_rows = 0
        if "employees" in tables:
            demo_rows = conn.execute(
                "SELECT COUNT(*) FROM employees WHERE source_label LIKE 'Employee %'").fetchone()[0]
    finally:
        conn.close()
    if not demo_rows:
        return None
    shutil.move(str(REAL_DB_PATH), str(DEMO_DB_PATH))
    return (f"Den gamle demodatabasen ble flyttet til {DEMO_DB_PATH.name} "
            "(start demo med: python run.py --demo).")
