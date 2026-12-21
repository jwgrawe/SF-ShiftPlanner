"""The roster import pipeline (real mode, D84–D95).

    data/import/  ──scan──▶  hr_export.read()  ──▶  import_files / _rows / _cells
         │                       │ Rejected                    │
         ▼                       ▼                             ▼
    arkiv/ (raw kept         avvist/ (+ .txt with       rebuild(): the effective
    until superseded)        the reasons)               roster + findings

`refresh()` is called on page loads (at most every 30 s) and by the
«Se etter nye filer nå» button, so new files dropped into data/import/ are
picked up without anyone running anything (D91).

`rebuild()` derives everything from the stored files, so it can run any time:

1. **Supersession** – of several ukeplans for one week only the newest counts;
   a turnus is superseded where newer turnuses cover all its remaining days.
2. **Identity** (D82) – people are matched by their full name as exported;
   PersonIDs from the ukeplan are attached; every ambiguity is a finding.
3. **Precedence** (D73/D93) – per person and export date: the newest ukeplan
   for that week if it lists the person (a blank day = not working), else
   the newest turnus covering the date (blank = no shift).
4. **Interpretation** – `M` (overtime) is ignored, `*` (paid lunch) is
   ignored, `/F3` ends the shift at 12:00, a night code moves to the evening
   it starts (D92). Anything else uncertain is held, not guessed (D86).
5. **Title rules** (D87) – a title marked «aldri», or one nobody has
   classified yet, keeps the day out of placement.
6. **Plans** – people no longer on duty are taken out of today's and future
   plans, and the change is logged.
"""
from __future__ import annotations

import datetime as dt
import json
import re
import shutil
import sqlite3
import threading
import time
from collections import defaultdict
from pathlib import Path

from app import applog, competency, contingency, db, domain, hr_export, names, planner
from app.hr_export import Rejected, norm

INBOX = db.DATA_DIR / "import"
ARCHIVE_DIRNAME, REJECTED_DIRNAME = "arkiv", "avvist"
DEFAULT_RETENTION_DAYS = 92
SCAN_INTERVAL_SECONDS = 30
LOOKAHEAD_DAYS = 28
WEEKDAYS = ("mandag", "tirsdag", "onsdag", "torsdag", "fredag", "lørdag", "søndag")
HEADCOUNT_CHANGE_WARN = 0.15

_lock = threading.Lock()
_last_scan = 0.0
_last_purge: dt.date | None = None
last_error: str | None = None   # shown on «Datagrunnlag» if a rebuild failed


# ------------------------------------------------------------------ util
def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _setting(conn: sqlite3.Connection, key: str, default: str) -> str:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def retention_days(conn: sqlite3.Connection) -> int:
    try:
        return max(14, int(_setting(conn, "retention_days", str(DEFAULT_RETENTION_DAYS))))
    except ValueError:
        return DEFAULT_RETENTION_DAYS


def log(conn: sqlite3.Connection, text: str, area: str = "import") -> None:
    applog.log(conn, area, text)


def _move(path: Path, folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / path.name
    n = 2
    while target.exists():
        target = folder / f"{path.stem} ({n}){path.suffix}"
        n += 1
    shutil.move(str(path), str(target))
    return target


def _unlink(stored: str | None) -> None:
    if stored:
        try:
            Path(stored).unlink()
        except OSError:
            pass


def kind_label(kind: str) -> str:
    return {"plan": "turnus", "ajourhold": "ukeplan", "kompetanse": "kompetansefil"}.get(kind, kind)


# ------------------------------------------------------------ intake
def store_export(conn: sqlite3.Connection, export: hr_export.Export, filename: str,
                 digest: str, stored_path: str | None) -> int:
    cursor = conn.execute(
        """INSERT INTO import_files (kind, filename, sha256, exported_at, first_date, last_date,
               imported_at, status, reason, person_count, fingerprint, stored_path)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)""",
        (export.kind, filename, digest, export.exported_at.isoformat(timespec="seconds"),
         export.first_date.isoformat(), export.last_date.isoformat(), _now(),
         "\n".join(export.alerts) or None, len(export.rows), export.fingerprint, stored_path))
    file_id = cursor.lastrowid
    for row in export.rows:
        dates = sorted(row.cells)
        conn.execute(
            """INSERT INTO import_rows (file_id, row_no, full_name, person_id, title,
                   first_date, last_date) VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (file_id, row.row_no, row.full_name, row.person_id, row.title,
             dates[0].isoformat() if dates else None, dates[-1].isoformat() if dates else None))
        conn.executemany(
            "INSERT INTO import_cells (file_id, row_no, export_date, raw) VALUES (?, ?, ?, ?)",
            [(file_id, row.row_no, d.isoformat(), raw) for d, raw in row.cells.items()])
    conn.executemany(
        "INSERT INTO import_legend (file_id, code, start, end) VALUES (?, ?, ?, ?)",
        [(file_id, code, start, end) for code, (start, end) in export.legend.items()])
    return file_id


def process_file(conn: sqlite3.Connection, path: Path, unit: str) -> str:
    """Import one file from the inbox and move it out of the inbox."""
    raw = path.read_bytes()
    digest = hr_export.sha256(raw)
    known = conn.execute(
        "SELECT status FROM import_files WHERE sha256 = ? ORDER BY file_id DESC", (digest,)
    ).fetchone()
    inbox = path.parent
    if known:
        folder = REJECTED_DIRNAME if known["status"] == "rejected" else ARCHIVE_DIRNAME
        if folder == ARCHIVE_DIRNAME:
            path.unlink()
        else:
            _move(path, inbox / folder)
        message = f"{path.name}: samme fil er allerede behandlet – ignorert."
        log(conn, message)
        return message

    try:
        if path.suffix.lower() == ".xlsx" or competency.is_competency_file(conn, raw):
            # Never applied directly: staged for review under Administrasjon
            # → Kompetanse, where every change is shown first (D98).
            import_id = competency.stage(conn, path.name, raw)
            stored = _move(path, inbox / ARCHIVE_DIRNAME)
            people = len(json.loads(conn.execute(
                "SELECT payload FROM competency_imports WHERE import_id = ?",
                (import_id,)).fetchone()[0])["rows"])
            conn.execute(
                """INSERT INTO import_files (kind, filename, sha256, imported_at, status, reason,
                       person_count, stored_path) VALUES ('kompetanse', ?, ?, ?, 'active', ?, ?, ?)""",
                (path.name, digest, _now(), None, people, str(stored)))
            message = (f"{path.name}: kompetansefil med {people} navn venter på gjennomgang under "
                       "Administrasjon → Kompetanse.")
        else:
            try:
                export = hr_export.read(raw, path.name, unit)
            except Rejected:
                raise
            except Exception as exc:  # noqa: BLE001 - a reader bug must refuse, never misread
                raise Rejected([f"Uventet feil under lesing ({exc.__class__.__name__}: {exc}). "
                                "Filen er ikke importert – meld fra til den som drifter appen."]
                               ) from None
            stored = _move(path, inbox / ARCHIVE_DIRNAME)
            store_export(conn, export, path.name, digest, str(stored))
            message = (f"{path.name}: {kind_label(export.kind)} "
                       f"{export.first_date:%d.%m.%Y}–{export.last_date:%d.%m.%Y} importert "
                       f"({len(export.rows)} rader).")
    except Rejected as exc:
        stored = _move(path, inbox / REJECTED_DIRNAME)
        stored.with_name(stored.name + ".txt").write_text(
            "Filen ble avvist og er IKKE importert:\n\n" + "\n".join(f"- {r}" for r in exc.reasons)
            + "\n\nRett eksporten og legg den nye filen i data/import/.\n", encoding="utf-8")
        conn.execute(
            """INSERT INTO import_files (kind, filename, sha256, imported_at, status, reason,
                   stored_path) VALUES ('ukjent', ?, ?, ?, 'rejected', ?, ?)""",
            (path.name, digest, _now(), "\n".join(exc.reasons), str(stored)))
        message = f"{path.name}: AVVIST – {exc.reasons[0]}"
    log(conn, message)
    return message


def inbox_files(inbox: Path) -> list[Path]:
    if not inbox.exists():
        return []
    ready = time.time() - 2  # skip files still being copied in
    return sorted(
        p for p in inbox.iterdir()
        if p.is_file() and p.suffix.lower() in (".csv", ".xlsx")
        and not p.name.startswith(("~$", ".")) and p.stat().st_mtime < ready)


def scan_inbox(conn: sqlite3.Connection, inbox: Path | None = None) -> list[str]:
    inbox = inbox or INBOX
    unit = _setting(conn, "expected_unit", hr_export.DEFAULT_UNIT)
    messages = []
    for path in inbox_files(inbox):
        with conn:
            messages.append(process_file(conn, path, unit))
    return messages


# ---------------------------------------------------------- the rebuild
def placeholder(person_id: str | None) -> bool:
    """PersonID 0 marks a row that isn't a person (R20, D126): skipped."""
    return bool(person_id) and person_id.strip().isdigit() and int(person_id) == 0


# The same test in SQL, for queries over import_rows / employees.
PLACEHOLDER_SQL = "(person_id IS NOT NULL AND person_id <> '' AND CAST(person_id AS INTEGER) = 0)"


# Codes that mean the person is away (R19, D125): never planned, and the app
# keeps no record of which code it was – only that the day isn't worked.
LEAVE_KINDS = ("fravaer", "permisjon")
PARTIAL = re.compile(r"^(?P<rest>.*?)\s*\((?P<leave>[^()]*)\)\s*$")


def parse_cell(raw: str) -> tuple[str | None, str | None, str | None, str | None]:
    """Raw cell -> (code, end override, problem, code in parentheses).
    «A (PLB)» is shift A with partial leave PLB on top (R19): the code in
    parentheses comes back separately."""
    # Overtime (M) beside it is no part of the shift (Q34): «N (PLB), M».
    cell = ", ".join(p.strip() for p in raw.split(",") if p.strip() and p.strip().upper() != "M")
    match = PARTIAL.match(cell)
    if match and match.group("rest").strip():
        code, end_override, problem = interpret(match.group("rest"))
        return code, end_override, problem, match.group("leave").strip().upper() or None
    return (*interpret(raw), None)


def with_star(raw: str) -> str | None:
    """The cell's code with a trailing «*» kept (R32). A star normally means
    paid lunch (Q37) and is dropped – but a code may itself end in «*», and
    then the list decides: the caller uses this when it knows the code."""
    cell = ", ".join(p.strip() for p in raw.split(",") if p.strip() and p.strip().upper() != "M")
    match = PARTIAL.match(cell)
    rest = match.group("rest") if match and match.group("rest").strip() else cell
    parts = [p.strip() for p in rest.split(",") if p.strip()]
    if len(parts) != 1:
        return None
    base = parts[0].partition("/")[0].strip().upper()
    return base if base.endswith("*") else None


def generic_partial(raw: str) -> str:
    """What the app keeps of a partial-leave cell: the shift, not the leave
    code (R19) – «A (PLB)» becomes «A (permisjon)»."""
    cell = ", ".join(p.strip() for p in raw.split(",") if p.strip() and p.strip().upper() != "M")
    match = PARTIAL.match(cell)
    return f"{match.group('rest').strip()} (permisjon)" if match else raw


def without_leave_codes(raw: str, codes: dict) -> str:
    """A cell as the app may keep it (R19): a leave/absence code becomes
    «fravær»/«permisjon», a known one in parentheses «(permisjon)»."""
    code, _, problem, leave = parse_cell(raw)
    starred = with_star(raw)
    if starred and starred in codes:
        code = starred
    if not problem and code in codes and codes[code]["kind"] in LEAVE_KINDS:
        return "permisjon" if codes[code]["kind"] == "permisjon" else "fravær"
    if leave and leave in codes and codes[leave]["kind"] in LEAVE_KINDS:
        return generic_partial(raw)
    return raw


def interpret(raw: str) -> tuple[str | None, str | None, str | None]:
    """Raw cell -> (code, end override, problem). Only what is confirmed is
    applied (D86/D92); everything else comes back as a problem. A cell with
    only overtime (M) is no shift at all (Q34): (None, None, None). A code in
    parentheses (partial leave, R19) is read by parse_cell, not here."""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    parts = [p for p in parts if p.upper() != "M"]          # overtime (Q34)
    if not parts:
        return None, None, None
    if len(parts) > 1:                                       # «D, A» is never valid (R9)
        return None, None, f"ukjent vaktkode «{raw.strip()}» (to koder samme dag)"
    base, _, modifier = parts[0].partition("/")
    base = base.strip().rstrip("*").strip()                  # paid lunch (Q37)
    end_override = None
    if modifier:
        if modifier.strip().upper() == "F3":                 # ends 12:00 (Q36)
            end_override = "12:00"
        else:
            return None, None, f"ukjent tillegg «/{modifier.strip()}»"
    return base, end_override, None


def suggest_category(start: str, end: str) -> str:
    """Advisory category for a code learned from a legend (D59)."""
    s = domain.parse_time(start)
    e = domain.parse_time(end)
    minutes = s.hour * 60 + s.minute
    if (e.hour * 60 + e.minute) <= minutes or minutes >= 21 * 60:
        return "nattevakt"
    if minutes < 12 * 60:
        return "tidligvakt"
    if minutes < 13 * 60:
        return "mellomvakt"
    return "senvakt"


def newest_legend(conn: sqlite3.Connection, plan_files=None) -> dict[str, tuple[str, str]]:
    """code -> (start, end) as the newest active turnus describes it. Codes
    ending in * are the paid-lunch variant of the same shift (Q37)."""
    if plan_files is None:
        plan_files = list(conn.execute(
            "SELECT * FROM import_files WHERE status = 'active' AND kind = 'plan' "
            "ORDER BY exported_at DESC, file_id DESC LIMIT 1"))
    out = {}
    for f in plan_files[:1]:
        for row in conn.execute("SELECT code, start, end FROM import_legend WHERE file_id = ?",
                                (f["file_id"],)):
            if not row["code"].endswith("*"):
                out[row["code"]] = (row["start"], row["end"])
    return out


def _supersede(conn: sqlite3.Connection, cutoff: dt.date) -> None:
    def retire(row) -> None:
        conn.execute("UPDATE import_files SET status = 'superseded' WHERE file_id = ?",
                     (row["file_id"],))
        conn.execute("DELETE FROM import_cells WHERE file_id = ?", (row["file_id"],))
        _unlink(row["stored_path"])
        log(conn, f"{row['filename']}: erstattet av nyere {kind_label(row['kind'])} – "
                  "rådata slettet.")

    weeks: dict[str, list] = defaultdict(list)
    for row in conn.execute("SELECT * FROM import_files WHERE kind = 'ajourhold' AND status = "
                            "'active' ORDER BY exported_at DESC, file_id DESC"):
        weeks[row["first_date"]].append(row)
    for rows in weeks.values():
        for row in rows[1:]:
            retire(row)

    plans = list(conn.execute("SELECT * FROM import_files WHERE kind = 'plan' AND status = "
                              "'active' ORDER BY exported_at DESC, file_id DESC"))
    for index, row in enumerate(plans):
        newer = plans[:index]
        start = max(dt.date.fromisoformat(row["first_date"]), cutoff)
        last = dt.date.fromisoformat(row["last_date"])
        if not newer or start > last:
            continue
        day = start
        covered = True
        while day <= last:
            if not any(n["first_date"] <= day.isoformat() <= n["last_date"] for n in newer):
                covered = False
                break
            day += dt.timedelta(days=1)
        if covered:
            retire(row)


def _spans(date: dt.date, start: str, end: str, shift: dict):
    """(span start–end, the shift's span) as datetimes, nights over midnight."""
    def span(a, b):
        x = dt.datetime.combine(date, domain.parse_time(a))
        if x.time() < domain.OPERATIONAL_DAY_START and shift.get("category") == "nattevakt":
            x += dt.timedelta(days=1)
        y = dt.datetime.combine(date, domain.parse_time(b))
        if y <= x:
            y += dt.timedelta(days=1)
        return x, y
    return span(start, end), span(shift["start"], shift["end"])


def _within(date: dt.date, start: str, end: str, shift: dict) -> bool:
    """Is the span start–end inside the shift (times as HH:MM, nights over midnight)?"""
    (a, b), (s, e) = _spans(date, start, end, shift)
    return s <= a and b <= e


def trim_to_shifts(conn: sqlite3.Connection, date: dt.date, shifts: dict) -> list[str]:
    """R41: a shift that now ends earlier (a DK that became DK/F3 ends at 12:00,
    not 15:00) cuts the placements reaching past its end; one wholly after it
    goes. Published plans too – a plan must never show someone at work after
    they have gone home. Any other change to the shift (moved, starts later)
    is left to P8: the plan stays and the manager is warned. Returns the
    people whose placements were cut."""
    rows: dict[str, list] = defaultdict(list)
    for a in conn.execute("SELECT assignment_id, employee_id, start, end FROM assignments WHERE plan_date = ?",
                          (date.isoformat(),)).fetchall():
        if a["employee_id"] in shifts:
            rows[a["employee_id"]].append((a, *_spans(date, a["start"], a["end"], shifts[a["employee_id"]])))
    changed = []
    for eid, placed in rows.items():
        # Same start as before (the earliest placement is at the shift's start),
        # only the end came earlier – anything else is a moved shift (P8).
        same_start = min(x for _, (x, _y), _ in placed) == placed[0][2][0]
        overlaps = any(x < e for _, (x, _y), (_s, e) in placed)
        past_end = [(a, x, e) for a, (x, y), (_s, e) in placed if y > e]
        if not past_end or not same_start or not overlaps:
            continue
        for a, x, e in past_end:
            if x >= e:
                conn.execute("DELETE FROM assignments WHERE assignment_id = ?", (a["assignment_id"],))
            else:
                conn.execute("UPDATE assignments SET end = ? WHERE assignment_id = ?",
                             (f"{e:%H:%M}", a["assignment_id"]))
        changed.append(eid)
    return sorted(changed)


class Rebuild:
    """One pass from stored files to roster, competencies and findings."""

    def __init__(self, conn: sqlite3.Connection, today: dt.date):
        self.conn, self.today = conn, today
        self.findings: list[tuple[str, str, str, str | None]] = []
        self.choice = contingency.values(conn)      # «Avvik og tiltak» (D114)
        self.touched: set[str] = set()                 # plan days changed by the rebuild

    def find_at(self, rule_id: str, kind: str, text: str, date: dt.date | None = None) -> None:
        """A finding whose level is chosen under Avvik og tiltak (or off)."""
        level = contingency.LEVEL_TO_FINDING[self.choice[rule_id]]
        if level:
            self.find(level, kind, text, date)

    def find(self, level: str, kind: str, text: str, date: dt.date | None = None) -> None:
        self.findings.append((level, kind, text, date.isoformat() if date else None))

    # -- identity (D82) ------------------------------------------------
    def identities(self, files) -> dict[tuple[int, int], str | None]:
        conn = self.conn
        employees = {r["employee_id"]: dict(r) for r in conn.execute(
            "SELECT * FROM employees WHERE origin = 'import'")}
        by_pid = {e["person_id"]: eid for eid, e in employees.items() if e["person_id"]}
        by_name: dict[str, list[str]] = defaultdict(list)
        for eid, e in employees.items():
            by_name[e["full_name"]].append(eid)
        counter = [max([int(e[1:]) for e in employees if e[1:].isdigit()] or [0])]

        def create(name: str, pid: str | None) -> str:
            counter[0] += 1
            eid = f"A{counter[0]:04d}"
            conn.execute(
                """INSERT INTO employees (employee_id, source_label, first_name, last_name,
                       display_name, works_at, full_name, person_id, origin)
                   VALUES (?, NULL, NULL, NULL, ?, 'sf', ?, ?, 'import')""",
                (eid, name, name, pid))
            employees[eid] = {"employee_id": eid, "full_name": name, "person_id": pid}
            by_name[name].append(eid)
            if pid:
                by_pid[pid] = eid
            return eid

        pid_names: dict[str, set[str]] = defaultdict(set)
        name_pids: dict[str, set[str]] = defaultdict(set)
        names_without_pid: set[str] = set()
        mapping: dict[tuple[int, int], str | None] = {}
        # Ukeplans first (newest first) so PersonIDs attach before names are used.
        ordered = ([f for f in files if f["kind"] == "ajourhold"][::-1]
                   + [f for f in files if f["kind"] == "plan"][::-1])
        skipped: dict[str, set[str]] = defaultdict(set)
        for f in ordered:
            for r in conn.execute("SELECT * FROM import_rows WHERE file_id = ?", (f["file_id"],)):
                name, pid = r["full_name"], r["person_id"]
                key = (f["file_id"], r["row_no"])
                if placeholder(pid):
                    skipped[kind_label(f["kind"])].add(name or "uten navn")
                    continue                         # not a person (R20): no mapping at all
                if pid:
                    pid_names[pid].add(name)
                    name_pids[name].add(pid)
                    eid = by_pid.get(pid)
                    if eid is None:
                        unlinked = [e for e in by_name.get(name, [])
                                    if not employees[e]["person_id"]]
                        if len(unlinked) == 1:
                            eid = unlinked[0]
                            employees[eid]["person_id"] = pid
                            by_pid[pid] = eid
                            conn.execute("UPDATE employees SET person_id = ? WHERE employee_id = ?",
                                         (pid, eid))
                        else:
                            eid = create(name, pid)
                    mapping[key] = eid
                else:
                    names_without_pid.add(name)
                    candidates = by_name.get(name, [])
                    if len(candidates) == 1:
                        mapping[key] = candidates[0]
                    elif not candidates:
                        mapping[key] = create(name, None)
                    else:
                        mapping[key] = None
        if skipped:
            parts = [f"{kind}: {', '.join(sorted(names)[:8])}{' …' if len(names) > 8 else ''}"
                     for kind, names in sorted(skipped.items())]
            count = sum(len(n) for n in skipped.values())
            self.find("warn", "identitet",
                      f"{count} rad{'er' if count != 1 else ''} med PersonID 0 er hoppet over (regnes ikke "
                      f"som ansatte) – {'; '.join(parts)}.")
        self.drop_placeholders()
        for pid, names in pid_names.items():
            if len(names) > 1:
                self.find("alert", "identitet",
                          f"PersonID {pid} har ulike navn i filene: {', '.join(sorted(names))}. "
                          "Sjekk om det er en navneendring – turnusrader med det gamle navnet "
                          "knyttes ikke til personen.")
        for name, pids in name_pids.items():
            if len(pids) < 2:
                continue
            if name in names_without_pid:
                self.find("alert", "identitet",
                          f"Navnet «{name}» har flere PersonID-er ({', '.join(sorted(pids))}). "
                          "Rader med dette navnet uten PersonID kan ikke knyttes sikkert og holdes "
                          "utenfor planen.")
            else:
                self.find_at("N3", "identitet",
                          f"To ansatte heter «{name}» (PersonID {', '.join(sorted(pids))}) – de "
                          "skilles på PersonID; på tavlen står PersonID bak navnet.")
        # Temps: in an ukeplan but in no active turnus — the turnus holds every
        # regular employee (D97). Without any turnus nobody is called a temp.
        kinds = {f["file_id"]: f["kind"] for f in files}
        in_plan = {e for (fid, _), e in mapping.items() if e and kinds[fid] == "plan"}
        in_week = {e for (fid, _), e in mapping.items() if e and kinds[fid] == "ajourhold"}
        self.temps = (in_week - in_plan) if in_plan else set()
        conn.execute("UPDATE employees SET is_temp = 0 WHERE origin = 'import'")
        conn.executemany("UPDATE employees SET is_temp = 1 WHERE employee_id = ?",
                         [(e,) for e in self.temps])
        return mapping

    def drop_placeholders(self) -> None:
        """An «employee» made from a PersonID-0 row before R20 goes – unless
        something kept refers to it (an old plan), then it is only hidden."""
        conn = self.conn
        for (eid,) in conn.execute(
                f"SELECT employee_id FROM employees WHERE origin = 'import' AND {PLACEHOLDER_SQL}").fetchall():
            conn.execute("SAVEPOINT placeholder")
            try:
                for table in ("employee_competencies", "roster", "roster_pending", "employee_names"):
                    conn.execute(f"DELETE FROM {table} WHERE employee_id = ?", (eid,))
                conn.execute("DELETE FROM employees WHERE employee_id = ?", (eid,))
                conn.execute("RELEASE placeholder")
            except sqlite3.IntegrityError:
                conn.execute("ROLLBACK TO placeholder")
                conn.execute("RELEASE placeholder")

    # -- the shift-code master list and legend drift (D103) ---------------
    def legends(self, plan_files) -> None:
        conn = self.conn
        defs = {r["code"]: r for r in conn.execute("SELECT * FROM shift_code_defs")}
        legend = newest_legend(conn, plan_files)
        for code, (start, end) in legend.items():
            known = defs.get(code)
            if known is None:
                s, e = domain.parse_time(start), domain.parse_time(end)
                conn.execute(
                    """INSERT INTO shift_code_defs (code, kind, start, end, category, utpost_code,
                           comment, source, reviewed, updated_at)
                       VALUES (?, 'vanlig', ?, ?, ?, ?, 'Lært fra turnusens forklaring', 'turnus', 0, ?)""",
                    (code, f"{s:%H:%M}", f"{e:%H:%M}", suggest_category(start, end),
                     "yes" if code.upper().startswith("U") else "no", _now()))
                log(conn, f"Ny vaktkode {code} ({start}–{end}) lært fra turnusen.", "vaktkode")
            elif known["deleted_at"] is None and known["kind"] == "vanlig" \
                    and (known["start"], known["end"]) != (start, end) \
                    and known["legend_ack"] != f"{start}-{end}":
                self.find("warn", "vaktkode",
                          f"Vaktkoden {code} er {start}–{end} i turnusen, men "
                          f"{known['start']}–{known['end']} i appen – sjekk under "
                          "Administrasjon → Vaktkoder.")
        db.sync_shift_codes(conn)
        for row in conn.execute("SELECT * FROM shift_code_defs WHERE reviewed = 0 "
                                "AND deleted_at IS NULL ORDER BY code"):
            self.find("info", "vaktkode",
                      f"Ny vaktkode {row['code']} ({row['start']}–{row['end']}) er tatt i bruk som "
                      f"{row['category']}{' (utpost)' if row['utpost_code'] == 'yes' else ''} – "
                      "bekreft eller endre under Administrasjon → Vaktkoder.")

    # -- the roster -------------------------------------------------------
    def roster(self, plans, weeks, mapping, cutoff: dt.date) -> None:
        conn = self.conn
        codes = {r["code"]: r for r in conn.execute("SELECT * FROM shift_codes")}
        rules = {r["title"]: r["rule"] for r in conn.execute("SELECT title, rule FROM positions")}

        def plan_for(day: str):
            for f in plans:
                if f["first_date"] <= day <= f["last_date"]:
                    return f
            return None

        rows = {}
        cells: dict[tuple[int, int], dict[str, str]] = defaultdict(dict)
        for f in plans + list(weeks.values()):
            for r in conn.execute("SELECT * FROM import_rows WHERE file_id = ?", (f["file_id"],)):
                if not placeholder(r["person_id"]):             # PersonID 0: not a person (R20)
                    rows[(f["file_id"], r["row_no"])] = r
            for c in conn.execute("SELECT * FROM import_cells WHERE file_id = ? AND export_date >= ?",
                                  (f["file_id"], cutoff.isoformat())):
                if (f["file_id"], c["row_no"]) in rows:
                    cells[(f["file_id"], c["row_no"])][c["export_date"]] = c["raw"]

        # Titles new to the app wait for an admin (D87): «uavklart».
        for (file_id, _), r in rows.items():
            if r["title"] and r["title"] not in rules:
                conn.execute("INSERT OR IGNORE INTO positions (title, rule, first_seen) "
                             "VALUES (?, 'uavklart', ?)", (r["title"], self.today.isoformat()))
                rules[r["title"]] = "uavklart"
                log(conn, f"Ny stillingsbetegnelse «{r['title']}» – må klassifiseres.", "stilling")

        # Precedence, in export-date space (before nights are moved).
        effective: dict[tuple[str, str], tuple[str, str, tuple[int, int]]] = {}
        conflicts: set[tuple[str, str]] = set()
        unmatched: dict[str, int] = defaultdict(int)
        for f in plans:
            for key, day_cells in cells.items():
                if key[0] != f["file_id"]:
                    continue
                eid = mapping.get(key)
                for day, raw in day_cells.items():
                    if plan_for(day) is not f:
                        continue
                    if eid is None:
                        unmatched[rows[key]["full_name"]] += 1
                        continue
                    if (eid, day) in effective:
                        conflicts.add((eid, day))
                    effective[(eid, day)] = (raw, "plan", key)
        listed_weeks: dict[str, set[str]] = defaultdict(set)
        had_turnus: dict[str, set[str]] = {}
        for monday, f in weeks.items():
            days = [(dt.date.fromisoformat(monday) + dt.timedelta(days=i)).isoformat()
                    for i in range(7)]
            week_rows = [k for k in rows if k[0] == f["file_id"]]
            listed = {mapping[k] for k in week_rows if mapping.get(k)}
            listed_weeks[monday] = listed
            # Who has turnus shifts this week – counted before the ukeplan takes
            # over for the people it lists (R21: «x av y» compares with this).
            had_turnus[monday] = {eid for (eid, day), (_, source, _) in effective.items()
                                  if source == "plan" and day in days}
            for eid in listed:  # the ukeplan overrules the turnus for these people
                for day in days:
                    effective.pop((eid, day), None)
                    conflicts.discard((eid, day))
            seen: set[tuple[str, str]] = set()
            for key in week_rows:
                eid = mapping.get(key)
                for day, raw in cells.get(key, {}).items():
                    if (eid, day) in seen:
                        conflicts.add((eid, day))
                    seen.add((eid, day))
                    effective[(eid, day)] = (raw, "ajourhold", key)

        names = {r["employee_id"]: r["display_name"] for r in conn.execute(
            "SELECT employee_id, display_name FROM employees")}
        for monday, listed in listed_weeks.items():
            days = {(dt.date.fromisoformat(monday) + dt.timedelta(days=i)).isoformat()
                    for i in range(7)}
            in_turnus = had_turnus.get(monday, set())
            absent_ids = {eid for (eid, day), (_, source, _) in effective.items()
                          if source == "plan" and day in days} - listed
            missing = sorted(names.get(eid, eid) for eid in absent_ids)
            first = dt.date.fromisoformat(monday)
            week = first.isocalendar().week
            span = f"Uke {week} ({first:%d.%m}–{first + dt.timedelta(days=6):%d.%m})"
            shown = f"{', '.join(missing[:8])}{' …' if len(missing) > 8 else ''}"
            stop = "" if shown.endswith(".") else "."            # «Siri V.» already ends one
            # The rest of the week loop decides what to do with them; past weeks
            # need no notice – there is nothing left to plan (R21).
            past = first + dt.timedelta(days=6) < self.today
            if not missing:
                continue
            if self.choice["S2"] == "turnus":
                if not past:
                    self.find("warn", "ukeplan",
                              f"{span}: {shown} har vakter i turnusen, men står ikke i ukeplanen – "
                              "turnusen brukes for dem. Sjekk at ukeplanen er komplett.")
                continue
            # The ukeplan is the truth for the week (S2): not in it = not working.
            for key in [k for k, (_, source, _) in effective.items()
                        if source == "plan" and k[1] in days and k[0] in absent_ids]:
                effective.pop(key)
                conflicts.discard(key)
            if past:
                continue
            # «Ukeplanen stemmer» (D128): confirmed for this export and these people.
            key = ",".join(sorted(absent_ids))
            exported = weeks[monday]["exported_at"]
            ack = conn.execute("SELECT * FROM coverage_acks WHERE week = ?", (monday,)).fetchone()
            if ack and ack["exported"] == exported and ack["missing"] in (None, key):
                if ack["missing"] is None:                # confirmed just now: remember who it was
                    conn.execute("UPDATE coverage_acks SET missing = ? WHERE week = ?", (key, monday))
                by = f" av {ack['who']}" if ack["who"] else ""
                self.find("info", "ukeplan_ok",
                          f"{span}: ukeplanen er bekreftet riktig{by} – {shown} regnes som ikke på jobb "
                          "den uken.", first)
                continue
            n, total = len(absent_ids), len(in_turnus)
            choices = ("Er ukeplanen feil? Sjekk den i turnussystemet og eksporter uken på nytt. "
                       "Er den riktig? Trykk «Ukeplanen stemmer».")
            if n > total / 2:
                who = (f"Ingen av de {total} som har vakter i turnusen denne uken, står i ukeplanen" if n == total
                       else f"{n} av de {total} som har vakter i turnusen denne uken, står ikke i ukeplanen")
                self.find("alert", "ukeplan_mangler",
                          f"{span}: ukeplanen kan være ufullstendig. {who}: {shown}{stop} Appen følger "
                          "ukeplanen og regner dem som ikke på "
                          f"jobb. {choices}", first)
            else:
                self.find("info", "ukeplan_mangler",
                          f"{span}: {shown} har vakter i turnusen, men står ikke i ukeplanen – regnet som ikke "
                          f"på jobb. {choices}", first)
        for name, count in sorted(unmatched.items()):
            self.find("alert", "identitet",
                      f"{count} turnusvakter for «{name}» kan ikke knyttes til én person og "
                      "holdes utenfor planen.")

        def title_for(eid: str, day: str, source: str, key) -> tuple[str | None, bool]:
            """(title, ambiguous). A ukeplan has no titles: take the person's
            turnus row active that day (Q41)."""
            if source == "plan":
                return rows[key]["title"], False
            plan = plan_for(day)
            if plan is None:
                return None, False
            mine = [r for k, r in rows.items() if k[0] == plan["file_id"] and mapping.get(k) == eid]
            active = {r["title"] for r in mine
                      if r["first_date"] and r["first_date"] <= day <= r["last_date"]}
            if len(active) > 1:
                return None, True
            if active:
                return active.pop(), False
            titles = {r["title"] for r in mine}
            if len(titles) == 1:
                return titles.pop(), False
            return None, len(titles) > 1

        conn.execute("DELETE FROM roster")
        conn.execute("DELETE FROM roster_pending")
        self.away: dict[tuple[str, str], str] = {}
        manual = {(r["employee_id"], r["export_date"]): r for r in conn.execute(
            "SELECT * FROM manual_shift_times")}
        placed: set[tuple[str, str]] = set()
        pending: list[tuple] = []
        not_in_plan: set[str] = set()
        for (eid, day), (raw, source, key) in sorted(effective.items()):
            if (eid, day) in conflicts:
                pending.append((day, eid, without_leave_codes(raw, codes),
                                "to rader har vakt samme dag (D80)", source, 0))
                continue
            code, end_override, problem, leave = parse_cell(raw)
            starred = with_star(raw)
            if starred and starred in codes:            # a code that ends in «*» itself (R32)
                code = starred
            raw = without_leave_codes(raw, codes)       # what the app keeps (R19)
            if code is None and problem is None:
                continue                       # only overtime (M): no shift (Q34)
            shift = codes.get(code) if not problem else None
            if not problem and shift is None:
                problem = f"ukjent vaktkode «{code}» – definer den under Administrasjon → Vaktkoder"
            if shift is not None and shift["kind"] in LEAVE_KINDS:
                # Away the whole day (R19): no shift, and no record of the code.
                self.away[(eid, day)] = "permisjon" if shift["kind"] == "permisjon" else "fravær"
                continue
            fixable = False
            if not problem and leave:
                leave_def = codes.get(leave)
                if leave_def is None:
                    problem = (f"ukjent kode i parentes «{leave}» – definer den under "
                               "Administrasjon → Vaktkoder")
                elif leave_def["kind"] not in LEAVE_KINDS:
                    problem = f"«{leave}» i parentes er ikke en permisjons- eller fraværskode"
                elif shift["kind"] != "ignoreres":
                    # Partial leave: the shift is shortened, but the export doesn't
                    # say how – the real time is entered per shift, like DX/AX.
                    problem, fixable = f"delvis permisjon («{code}») – angi faktisk tid", True
            if not problem and shift["kind"] == "egen_tid":
                problem, fixable = f"tid angis per vakt («{code}»)", True
            start_override = category_override = None
            if problem:
                entry = manual.get((eid, day))
                if not (fixable and entry and entry["raw"] == raw):
                    pending.append((day, eid, raw, problem, source, int(fixable)))
                    continue
                # A manager gave this exact cell its times (D95).
                code, shift = "MAN", codes["MAN"]
                start_override, end_override = entry["start"], entry["end"]
                category_override = suggest_category(entry["start"], entry["end"])
            elif end_override and shift["start"] >= end_override:
                pending.append((day, eid, raw, "F3 på en vakt som starter etter kl. 12", source, 0))
                continue
            date = dt.date.fromisoformat(day)
            crosses = ((end_override or "") <= (start_override or "") if start_override
                       else shift["crosses_midnight"] == "yes")
            if crosses:
                date -= dt.timedelta(days=1)   # exported on the morning it ends (Q33)
            title, ambiguous = title_for(eid, day, source, key)
            hold = None
            if shift["kind"] == "ignoreres":
                hold = "kode"                  # e.g. DMT/DMK: never planned (R9)
            elif ambiguous:
                hold = "tvetydig"
            elif title:
                rule = rules.get(title, "uavklart")
                held_rules = ("aldri", "uavklart") if self.choice["S1"] == "hold" else ("aldri",)
                hold = rule if rule in held_rules else None
            elif source == "ajourhold":
                not_in_plan.add(eid)
            if (eid, date.isoformat()) in placed:
                pending.append((date.isoformat(), eid, raw, "to vakter samme dag", source, 0))
                continue
            placed.add((eid, date.isoformat()))
            conn.execute(
                """INSERT INTO roster (date, employee_id, shift_code, hold, end_override, title,
                       source, raw, start_override, category_override)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (date.isoformat(), eid, code, hold, end_override, title, source, raw,
                 start_override, category_override))
        conn.executemany(
            "INSERT OR REPLACE INTO roster_pending (date, employee_id, raw, reason, source, fixable) "
            "VALUES (?, ?, ?, ?, ?, ?)", pending)
        self.apply_overrides(codes, rules)
        pending = [p for p in pending if (p[1], p[0]) not in self.overridden]

        horizon = (self.today + dt.timedelta(days=LOOKAHEAD_DAYS)).isoformat()
        # Flagged as soon as found, however far ahead (S5): red for the next
        # days, yellow for later ones.
        red_until = (self.today + dt.timedelta(days=int(self.choice["S5"]))).isoformat()
        grouped: dict[tuple[bool, str], list[str]] = defaultdict(list)
        missing_time = []                       # DX/AX and partial leave: only the time is missing
        for day, eid, raw, reason, _, fixable in pending:
            if day < self.today.isoformat():
                continue
            if fixable:
                missing_time.append((day, names.get(eid, eid)))
                continue
            grouped[(day > red_until, reason)].append(
                f"{names.get(eid, eid)} {dt.date.fromisoformat(day):%d.%m}")
        for (later, reason), who in sorted(grouped.items()):
            self.find("warn" if later else "alert", "vakt",
                      f"Kan ikke planlegges{' (lenger frem)' if later else ''} – {reason}: "
                      f"{', '.join(who[:12])}{' …' if len(who) > 12 else ''}.")
        if missing_time:
            # One line, however many: the list is on «Vakter uten tid» (R21).
            missing_time.sort()
            first_day, first_name = missing_time[0]
            n = len(missing_time)
            soon = sum(1 for day, _ in missing_time if day <= red_until)
            when = dt.date.fromisoformat(first_day)
            self.find("alert" if soon else "warn", "vakttid",
                      f"{n} vakt{'er' if n != 1 else ''} mangler tid (DX/AX eller delvis permisjon) og holdes "
                      f"utenfor planen til tiden er angitt"
                      + (f" – {soon} av dem de nærmeste dagene" if soon and soon != n else "")
                      + f". Første: {first_name} {WEEKDAYS[when.weekday()]} {when:%d.%m}.")
        held = defaultdict(int)
        for r in conn.execute("SELECT title, COUNT(*) AS n FROM roster WHERE hold = 'uavklart' "
                              "AND date BETWEEN ? AND ? GROUP BY title",
                              (self.today.isoformat(), horizon)):
            held[r["title"]] = r["n"]
        for title in sorted(t for t, rule in rules.items() if rule == "uavklart"):
            consequence = (f"{held.get(title, 0)} vakter de neste fire ukene holdes utenfor planen "
                           "til da." if self.choice["S1"] == "hold" else
                           "Vaktene planlegges som «vanlig» i mellomtiden (Avvik og tiltak, S1).")
            self.find("alert", "stilling",
                      f"Stillingen «{title}» er ny og må klassifiseres under Administrasjon → "
                      f"Stillinger. {consequence}")
        if not_in_plan:
            self.find("info", "ukeplan",
                      f"Vikarer (i ukeplanen, ikke i turnusen): "
                      f"{', '.join(sorted(names.get(e, e) for e in not_in_plan))}. "
                      "Planlegges med standardkompetansen for vikarer, om de ikke har egen.")

    def apply_overrides(self, codes, rules) -> None:
        """Changes a manager recorded (D119) win over turnus and ukeplan: the
        day's shift is replaced by another code, own times, or none."""
        conn = self.conn
        self.overridden: set[tuple[str, str]] = set()
        for o in conn.execute("SELECT * FROM roster_overrides WHERE date >= ?",
                              ((self.today - dt.timedelta(days=retention_days(conn))).isoformat(),)).fetchall():
            eid, day = o["employee_id"], o["date"]
            before = conn.execute(
                """SELECT r.shift_code, COALESCE(r.start_override, s.start) AS start,
                          COALESCE(r.end_override, s.end) AS end, r.title FROM roster r
                   JOIN shift_codes s ON s.code = r.shift_code WHERE r.employee_id = ? AND r.date = ?""",
                (eid, day)).fetchone()
            pending = conn.execute("SELECT raw FROM roster_pending WHERE employee_id = ? AND date = ?",
                                   (eid, day)).fetchone()
            away = getattr(self, "away", {}).get((eid, day))
            replaced = (f"{before['shift_code']} {before['start']}–{before['end']}" if before
                        else f"«{pending['raw']}» (kunne ikke planlegges)" if pending
                        else away if away else "ingen vakt")
            conn.execute("UPDATE roster_overrides SET replaced = ? WHERE employee_id = ? AND date = ?",
                         (replaced, eid, day))
            conn.execute("DELETE FROM roster WHERE employee_id = ? AND date = ?", (eid, day))
            conn.execute("DELETE FROM roster_pending WHERE employee_id = ? AND date = ?", (eid, day))
            self.overridden.add((eid, day))
            if o["kind"] == "fri":
                continue
            title = before["title"] if before else (conn.execute(
                "SELECT title FROM roster WHERE employee_id = ? AND title IS NOT NULL "
                "ORDER BY date DESC LIMIT 1", (eid,)).fetchone() or [None])[0]
            rule = rules.get(title) if title else None
            hold = rule if rule in ("aldri", "uavklart") else None
            if o["kind"] == "tid":
                code, start, end = "MAN", o["start"], o["end"]
                category = suggest_category(start, end)
                kept = codes.get(o["code"]) if o["code"] else None
                if kept is not None and kept["kind"] not in LEAVE_KINDS + ("egen_tid",):
                    code = o["code"]                  # own hours, same shift (R41: «Endre arbeidstid»)
                    if kept["kind"] == "ignoreres":
                        hold = "kode"
                    if category == kept["category"]:
                        category = None
            else:
                code, start, end, category = o["code"], None, None, None
                if code not in codes:
                    continue                  # the code was removed since; the page says so
                if codes[code]["kind"] == "ignoreres":
                    hold = "kode"
            conn.execute(
                """INSERT INTO roster (date, employee_id, shift_code, hold, end_override, title, source,
                       raw, start_override, category_override)
                   VALUES (?, ?, ?, ?, ?, ?, 'manuell', ?, ?, ?)""",
                (day, eid, code, hold, end, title, o["code"] or "", start, category))

    # -- competencies ----------------------------------------------------
    def competencies(self) -> None:
        """employee_competencies = each person's own rows (by export name);
        a temp without own rows gets the standard set, marked 'standard' (D97)."""
        conn = self.conn
        conn.execute("DELETE FROM employee_competencies")
        conn.execute(
            """INSERT INTO employee_competencies (employee_id, competency_id, status)
               SELECT e.employee_id, c.competency_id, c.status FROM employees e
               JOIN competency_rows c ON c.full_name = e.full_name WHERE e.origin = 'import'""")
        own = {r[0] for r in conn.execute("SELECT DISTINCT employee_id FROM employee_competencies")}
        standard = list(conn.execute("SELECT competency_id, status FROM standard_competencies"))
        for eid in sorted(getattr(self, "temps", set()) - own):
            conn.executemany(
                "INSERT INTO employee_competencies (employee_id, competency_id, status, source) "
                "VALUES (?, ?, ?, 'standard')", [(eid, r[0], r[1]) for r in standard])
        for row in conn.execute("SELECT filename FROM competency_imports WHERE status = 'venter'"):
            self.find_at("S7", "kompetanse",
                      f"Kompetansefilen {row['filename']} venter på gjennomgang under "
                      "Administrasjon → Kompetanse – ingenting er endret ennå.")
        horizon = (self.today + dt.timedelta(days=14)).isoformat()
        on_duty = {r["employee_id"]: (r["display_name"], r["is_temp"]) for r in conn.execute(
            """SELECT DISTINCT r.employee_id, e.display_name, e.is_temp FROM roster r
               JOIN employees e ON e.employee_id = r.employee_id
               WHERE r.hold IS NULL AND r.date BETWEEN ? AND ?""",
            (self.today.isoformat(), horizon))}
        if not on_duty:
            return
        if any(temp for _, temp in on_duty.values()) and not standard:
            self.find_at("S7", "kompetanse",
                      "Standardkompetansen for vikarer er ikke satt – vikarer kan ikke plasseres "
                      "automatisk. Sett den nederst under Administrasjon → Kompetanse.")
        if not conn.execute("SELECT COUNT(*) FROM competency_rows").fetchone()[0]:
            self.find_at("S7", "kompetanse",
                      "Ingen kompetanse er registrert ennå – ingen kan plasseres automatisk. "
                      "Importer kompetansefilen eller fyll ut under Administrasjon → Kompetanse.")
            return
        with_comp = {r[0] for r in conn.execute(
            "SELECT DISTINCT employee_id FROM employee_competencies")}
        lacking = sorted(name for eid, (name, temp) in on_duty.items()
                         if eid not in with_comp and not temp)
        if lacking:
            self.find_at("S7", "kompetanse",
                      f"Ingen kompetanse registrert for {', '.join(lacking)} – kan ikke plasseres "
                      "automatisk. Fyll ut under Administrasjon → Kompetanse.")

    # -- plans that no longer match the roster ---------------------------
    def reconcile_plans(self) -> None:
        conn = self.conn
        names = {r["employee_id"]: r["display_name"] for r in conn.execute(
            "SELECT employee_id, display_name FROM employees")}
        for row in conn.execute("SELECT plan_date FROM assignments WHERE plan_date >= ? UNION "
                                "SELECT plan_date FROM ansvar_assignments WHERE plan_date >= ?",
                                (self.today.isoformat(), self.today.isoformat())).fetchall():
            date = dt.date.fromisoformat(row["plan_date"])
            shifts = planner.day_shifts(conn, date)
            on_duty = set(shifts) | set(planner.utpost_shifts(conn, date))
            marks = ','.join('?' * len(on_duty)) or 'NULL'
            conn.execute(f"DELETE FROM oncall WHERE plan_date = ? AND employee_id NOT IN ({marks})",
                         (row["plan_date"], *on_duty))
            gone = sorted({r["employee_id"] for r in conn.execute(
                "SELECT employee_id FROM assignments WHERE plan_date = ?", (row["plan_date"],))}
                - on_duty)
            # R37 sweep: an ansvarsvakt no longer on duty – or whose hold now reaches outside
            # their shift – must not stay red on the board; the chain is drawn again
            holds = conn.execute("SELECT employee_id, start, end FROM ansvar_assignments WHERE plan_date = ?",
                                 (row["plan_date"],)).fetchall()
            stale = [h for h in holds if h["employee_id"] not in shifts
                     or not _within(date, h["start"], h["end"], shifts[h["employee_id"]])]
            cut = [e for e in trim_to_shifts(conn, date, {**planner.utpost_shifts(conn, date), **shifts})
                   if e not in gone]
            if cut:
                self.touched.add(row["plan_date"])
                log(conn, f"Plan {date:%d.%m.%Y}: arbeidstiden er endret for "
                          f"{', '.join(names.get(e, e) for e in cut)} – plasseringen er tilpasset "
                          "(nyeste turnus/ukeplan eller endring i vaktlisten).", "plan")
            if not gone and not stale:
                continue
            conn.executemany("DELETE FROM assignments WHERE plan_date = ? AND employee_id = ?",
                             [(row["plan_date"], eid) for eid in gone])
            conn.executemany("DELETE FROM ansvar_assignments WHERE plan_date = ? AND employee_id = ? AND start = ?",
                             [(row["plan_date"], h["employee_id"], h["start"]) for h in stale])
            planner.plan_ansvar(conn, date, shifts)
            self.touched.add(row["plan_date"])
            if gone:
                log(conn, f"Plan {date:%d.%m.%Y}: {', '.join(names.get(e, e) for e in gone)} tatt ut – "
                          "ikke lenger på vakt ifølge nyeste turnus/ukeplan.", "plan")
            if stale:
                log(conn, f"Plan {date:%d.%m.%Y}: ansvarsvakten er satt på nytt – "
                          f"{', '.join(sorted({names.get(h['employee_id'], h['employee_id']) for h in stale}))} "
                          "er ikke lenger på vakt hele den tiden.", "plan")

    # -- coverage and file-level findings --------------------------------
    def coverage(self, plans, weeks) -> None:
        conn = self.conn
        today = self.today
        if not plans:
            self.find("alert", "dekning", "Ingen turnus er importert. Legg turnusfilen "
                      "(Utskrift_fleksiplan_….csv) i data/import/.")
        else:
            gaps = []
            day = today
            while day <= today + dt.timedelta(days=int(self.choice["S4"]) - 1):
                if not any(f["first_date"] <= day.isoformat() <= f["last_date"] for f in plans):
                    gaps.append(day)
                day += dt.timedelta(days=1)
            if gaps:
                self.find("alert", "dekning",
                          f"Turnus mangler fra {gaps[0]:%d.%m.%Y}"
                          f"{f' til {gaps[-1]:%d.%m.%Y}' if len(gaps) > 1 else ''} – eksporter "
                          "en ny turnus.", gaps[0])
            if len(plans) > 1 and plans[1]["person_count"]:
                change = abs(plans[0]["person_count"] - plans[1]["person_count"]) / plans[1]["person_count"]
                if change > int(self.choice["S6"]) / 100:
                    self.find("warn", "fil",
                              f"Nyeste turnus har {plans[0]['person_count']} personrader, forrige "
                              f"hadde {plans[1]['person_count']} – sjekk at eksporten er komplett.")
            if len({f["fingerprint"] for f in plans}) > 1:
                self.find("warn", "fil", "Kolonnene foran dagene i turnusen er endret siden "
                          "forrige eksport – sjekk eksportinnstillingene.")
        monday = today - dt.timedelta(days=today.weekday())
        for offset, level in ((0, "warn"), (7, "info")):
            week_start = monday + dt.timedelta(days=offset)
            if week_start.isoformat() not in weeks:
                when = "denne uken" if offset == 0 else "neste uke"
                self.find(level, "dekning",
                          f"Ingen ukeplan for {when} (uke {week_start.isocalendar().week}) – "
                          "turnusen brukes uten siste endringer (fravær, bytter).", week_start)
        # A rejected file alerts for as long as it lies in avvist/ — moving or
        # deleting it there is how a manager says "dealt with".
        for row in conn.execute(
                "SELECT filename, reason, stored_path FROM import_files WHERE status = 'rejected' "
                "ORDER BY file_id DESC"):
            if not row["stored_path"] or not Path(row["stored_path"]).exists():
                continue
            first = (row["reason"] or "").splitlines()[0] if row["reason"] else ""
            self.find("alert", "fil", f"{row['filename']} ble avvist: {first} "
                                      "(se data/import/avvist/).")
        for row in conn.execute("SELECT filename, reason FROM import_files WHERE status = 'active' "
                                "AND kind IN ('plan', 'ajourhold') AND reason IS NOT NULL"):
            for line in row["reason"].splitlines():
                self.find("info", "fil", f"{row['filename']}: {line}")

    def overlaps(self, files) -> None:
        """D80: one person, two rows with a shift the same day, in one file."""
        conn = self.conn
        for f in files:
            for r in conn.execute(
                    """SELECT MIN(r.full_name) AS full_name, c.export_date, COUNT(*) AS n
                       FROM import_cells c
                       JOIN import_rows r ON r.file_id = c.file_id AND r.row_no = c.row_no
                       WHERE c.file_id = ? AND NOT (r.person_id IS NOT NULL AND r.person_id <> ''
                             AND CAST(r.person_id AS INTEGER) = 0)
                       GROUP BY COALESCE(r.person_id, r.full_name), c.export_date HAVING n > 1
                       ORDER BY c.export_date LIMIT 5""", (f["file_id"],)):
                settled = conn.execute(
                    """SELECT 1 FROM roster_overrides o JOIN employees e USING (employee_id)
                       WHERE e.full_name = ? AND o.date = ?""",
                    (r["full_name"], r["export_date"])).fetchone()
                self.find("info" if settled else "alert", "identitet",
                          f"«{r['full_name']}» har vakt på to rader {dt.date.fromisoformat(r['export_date']):%d.%m.%Y} "
                          f"i {f['filename']} – feil i turnusen?"
                          + (" Avklart under Endringer i vaktlisten." if settled else ""))


def display_names(conn: sqlite3.Connection) -> None:
    """Board names for imported people: «Fornavn E.», the surname prefix
    lengthened until unique. The exports write names surname first (D82).
    Someone with a visningsnavn (D160, R41) is shown by exactly that; the
    others' names grow away from it, so the board never shows two alike."""
    people = list(conn.execute(
        "SELECT employee_id, full_name, person_id FROM employees WHERE origin = 'import'"))
    chosen = names.preferred(conn)
    fixed = {chosen[r["employee_id"]].casefold() for r in people if r["employee_id"] in chosen}
    auto = [r for r in people if r["employee_id"] not in chosen]
    full = {r["employee_id"]: r["full_name"] for r in auto}
    pids = {r["employee_id"]: r["person_id"] for r in auto}

    def parts(eid: str) -> tuple[str, str]:
        tokens = full[eid].split()
        if len(tokens) < 2:
            return full[eid], ""
        return tokens[1], tokens[0]

    length = {r["employee_id"]: 1 for r in auto}
    labels: dict[str, str] = {}
    for _ in range(30):
        labels = {}
        for r in auto:
            given, surname = parts(r["employee_id"])
            n = length[r["employee_id"]]
            labels[r["employee_id"]] = (given if not surname else
                                        f"{given} {surname[:n]}{'.' if n < len(surname) else ''}")
        clashes = defaultdict(list)
        for eid, label in labels.items():
            clashes[label].append(eid)
        grew = False
        for label, eids in clashes.items():
            # Identical full names can't be told apart by a longer surname –
            # they keep the short form and get their PersonID instead. A name
            # someone else has chosen as visningsnavn is taken too.
            if (len(eids) > 1 and len({full[e] for e in eids}) > 1) or label.casefold() in fixed:
                for eid in eids:
                    surname = parts(eid)[1]
                    if length[eid] < len(surname):
                        length[eid] += 1
                        grew = True
        if not grew:
            break
    seen: dict[str, int] = defaultdict(int)
    for eid, label in sorted(labels.items()):
        seen[label] += 1
        twins = sum(1 for other in labels.values() if other == label) > 1 or label.casefold() in fixed
        final = (label if not twins else
                 f"{label} ({pids[eid]})" if pids.get(eid) else f"{label} ({seen[label]})")
        conn.execute("UPDATE employees SET display_name = ? WHERE employee_id = ?", (final, eid))
    for eid, name in chosen.items():
        conn.execute("UPDATE employees SET display_name = ? WHERE employee_id = ? AND origin = 'import'",
                     (name, eid))


def rebuild(conn: sqlite3.Connection, today: dt.date | None = None) -> None:
    """Everything derived from the stored files, recomputed in one transaction."""
    today = today or domain.operational_today()
    cutoff = today - dt.timedelta(days=retention_days(conn))
    with conn:
        _supersede(conn, cutoff)
        files = list(conn.execute(
            "SELECT * FROM import_files WHERE status = 'active' AND kind IN ('plan', 'ajourhold') "
            "ORDER BY exported_at DESC, file_id DESC"))
        plans = [f for f in files if f["kind"] == "plan"]
        weeks = {f["first_date"]: f for f in files if f["kind"] == "ajourhold"}
        work = Rebuild(conn, today)
        mapping = work.identities(files)
        display_names(conn)
        work.legends(plans)
        work.overlaps(files)
        work.roster(plans, weeks, mapping, cutoff)
        work.competencies()
        work.reconcile_plans()
        work.coverage(plans, weeks)
        conn.execute("DELETE FROM import_findings")
        order = {"alert": 0, "warn": 1, "info": 2}
        conn.executemany(
            "INSERT INTO import_findings (level, kind, text, date) VALUES (?, ?, ?, ?)",
            sorted(work.findings, key=lambda f: order[f[0]]))
        conn.execute("INSERT INTO app_settings (key, value) VALUES ('roster_built_at', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (_now(),))
    # P8 «utkast»: unpublished plans that no longer match the roster are remade;
    # published ones keep their warning («lag forslag på nytt»).
    if work.choice["P8"] == "utkast":
        redone = planner.redo_changed_drafts(conn, today, work.touched)
        if redone:
            log(conn, "Utkast laget på nytt etter endret vaktliste: "
                      + ", ".join(f"{d:%d.%m}" for d in redone) + ".", "plan")


def purge(conn: sqlite3.Connection, today: dt.date | None = None) -> int:
    """Delete what is older than the retention period (D94): roster imports,
    raw files, plans, absences and notices. Returns rows of files removed."""
    today = today or domain.operational_today()
    cutoff = (today - dt.timedelta(days=retention_days(conn))).isoformat()
    with conn:
        old = list(conn.execute(
            "SELECT * FROM import_files WHERE (last_date IS NOT NULL AND last_date < ?) "
            "OR (status = 'rejected' AND imported_at < ?) "
            "OR (status = 'superseded' AND kind = 'kompetanse' AND imported_at < ?)",
            (cutoff, cutoff, cutoff)))
        for f in old:
            for table in ("import_cells", "import_rows", "import_legend"):
                conn.execute(f"DELETE FROM {table} WHERE file_id = ?", (f["file_id"],))
            conn.execute("DELETE FROM import_files WHERE file_id = ?", (f["file_id"],))
            _unlink(f["stored_path"])
            if f["stored_path"]:
                _unlink(f["stored_path"] + ".txt")
        conn.execute("DELETE FROM import_cells WHERE export_date < ?", (cutoff,))
        for table, column in (("roster", "date"), ("roster_pending", "date"),
                              ("assignments", "plan_date"), ("ansvar_assignments", "plan_date"), ("oncall", "plan_date"), ("plan_edits", "plan_date"),
                              ("plan_days", "plan_date"),
                              ("absences", "date"), ("day_info", "plan_date")):
            conn.execute(f"DELETE FROM {table} WHERE {column} < ?", (cutoff,))
        conn.execute("DELETE FROM manual_shift_times WHERE export_date < ?", (cutoff,))
        conn.execute("DELETE FROM roster_overrides WHERE date < ?", (cutoff,))
        conn.execute("DELETE FROM competency_imports WHERE status <> 'venter' AND uploaded_at < ?",
                     (cutoff,))
        applog.purge(conn, today)
        if old:
            log(conn, f"Sletting etter {retention_days(conn)} dager: {len(old)} gamle filer fjernet.")
    return len(old)


def refresh(conn: sqlite3.Connection, force: bool = False, inbox: Path | None = None) -> list[str]:
    """Pick up new files and rebuild when something changed. Cheap enough to
    call on every page load: it does real work at most every 30 seconds, and
    never twice at once. A no-op in demo mode."""
    global _last_scan, _last_purge, last_error
    if db.is_demo():
        return []
    if not force and time.time() - _last_scan < SCAN_INTERVAL_SECONDS:
        return []
    if not _lock.acquire(blocking=force):
        return []
    try:
        _last_scan = time.time()
        today = domain.operational_today()
        try:
            messages = scan_inbox(conn, inbox)
            purged = 0
            if _last_purge != today:
                purged = purge(conn, today)
                _last_purge = today
            if messages or purged or force or not _setting(conn, "roster_built_at", ""):
                rebuild(conn, today)
            last_error = None
        except Exception as exc:  # noqa: BLE001 - pages must keep working
            # The transaction was rolled back: the previous roster stands.
            last_error = f"{exc.__class__.__name__}: {exc}"
            return []
        return messages
    finally:
        _lock.release()


def last_refresh() -> dt.datetime | None:
    return dt.datetime.fromtimestamp(_last_scan) if _last_scan else None
