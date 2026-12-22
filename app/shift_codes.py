"""The shift-code master list (D103): Administrasjon → Vaktkoder.

The app owns the list (table shift_code_defs). It starts from
data/seed/shift_codes.csv, learns codes from the turnus legend, and is then
edited here: add, change, ignore or remove a code. shift_codes, which the
rest of the app joins against, is derived from it by db.sync_shift_codes().

Five kinds of code:
  vanlig     fixed times (D 07:00–15:00) – planned as usual
  egen_tid   no fixed times (DX/AX) – the time is entered per shift
  ignoreres  never planned (DMT/DMK) – the day is shown but held out
  fravaer    absence (SE …): away the whole day (R19)
  permisjon  leave (PLB …): alone, away the whole day; in parentheses after a
             shift («A (PLB)»), the shift is shortened – its time is entered
             per shift, like DX/AX (R19)
For fravær and permisjon the app keeps no record of which code it was.
"""
from __future__ import annotations

import datetime as dt
import re
import sqlite3

from . import applog, csvfile, db, domain, hr_import

KINDS = {
    "vanlig": "Fast tid",
    "egen_tid": "Tid per vakt",
    "ignoreres": "Ignoreres",
    "permisjon": "Permisjon",
    "fravaer": "Fravær",
}
KIND_HELP = {
    "vanlig": "Vakten har faste tider og planlegges som vanlig.",
    "egen_tid": "Ingen faste tider (f.eks. DX/AX fra vikarenheten). Tiden angis for hver vakt "
                "under Datagrunnlag → Vakter uten fast tid.",
    "ignoreres": "Vakten planlegges aldri (f.eks. DMT/DMK). Dagen vises, men holdes utenfor.",
    "permisjon": "Permisjonskode. Alene (f.eks. PLB): borte hele vakten. I parentes etter en vakt "
                 "(f.eks. A (PLB)): vakten er kortere – tiden angis per vakt under Datagrunnlag → "
                 "Vakter uten fast tid. Appen lagrer ikke hvilken kode det var.",
    "fravaer": "Fraværskode (f.eks. SE): alene borte hele dagen. I parentes etter en vakt: delvis fravær – "
               "tiden angis per vakt. Appen lagrer ikke hvilken kode det var.",
}
SOURCES = {"standard": "standard", "turnus": "fra turnusen", "manuell": "lagt til her"}
# Letters and digits, plus %, + and * (absence codes such as «UF%» exist, R32);
# at least one letter or digit. Never «,», «/», «(», «)» or spaces: the
# roster cells use those to separate codes.
CODE = re.compile(r"^(?=.*[A-ZÆØÅ0-9])[A-ZÆØÅ0-9%+*]{1,8}$")
# What a kept partial-leave cell says in place of the code (R19) – not a code.
GENERIC = {"PERMISJON", "FRAVÆR", "FRAVAER"}
RESERVED = {"MAN": "MAN er reservert for vakter med manuelt angitt tid.",
            "M": "M betyr overtid og leses aldri som en vakt."}
CSV_COLUMNS = ["code", "kind", "start", "end", "crosses_midnight", "category", "utpost_code",
               "duration_hours", "comment"]


class Invalid(ValueError):
    pass


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def _time(value: str, label: str) -> str:
    value = (value or "").strip()
    try:
        return domain.parse_clock(value).strftime("%H:%M")
    except ValueError:
        raise Invalid(f"{label} må være et klokkeslett (TT:MM), ikke «{value}».") from None


WEEKDAY_CHOICES = ("tidligvakt", "mellomvakt", "senvakt")


def weekday_label(row) -> str:
    """How a helgevakt code counts on a weekday (R43), in words."""
    from .planner import weekday_group
    from .service import SHIFT_CATEGORY_LABELS
    chosen = row["weekday_category"] if "weekday_category" in row.keys() else None
    group = chosen or weekday_group(row["start"], row["end"])
    text = SHIFT_CATEGORY_LABELS.get(group, group).lower()
    return text if chosen else f"{text} ut fra tidene"


def _describe(row) -> str:
    if row is None:
        return "–"
    if row["kind"] == "vanlig":
        text = f"{row['start']}–{row['end']}, {row['category']}"
        if row["category"] == "helgevakt":
            text += f" (på hverdager {weekday_label(row)})"
        return text + (", utpost" if row["utpost_code"] == "yes" else "")
    return KINDS[row["kind"]].lower()


def unknown_codes(conn: sqlite3.Connection, today: dt.date) -> list[dict]:
    """What keeps shifts in the turnus/ukeplan (from today on) out of the
    plan because of a code (R32 – read from the same cells the import held):
      kind «unknown»   the list doesn't have the code
      kind «not_leave» the code stands in parentheses after a shift («A (SD)»)
                       but is defined as a shift code – in parentheses it must
                       be a leave or absence code."""
    defs = {r["code"]: r["kind"] for r in conn.execute("SELECT code, kind FROM shift_codes")}
    names = {r["employee_id"]: r["display_name"] for r in conn.execute(
        "SELECT employee_id, display_name FROM employees")}
    deleted = {r["code"] for r in conn.execute(
        "SELECT code FROM shift_code_defs WHERE deleted_at IS NOT NULL")}
    found: dict[str, dict] = {}
    for r in conn.execute("SELECT * FROM roster_pending WHERE date >= ? ORDER BY date",
                          (today.isoformat(),)):
        code, _, problem, leave = hr_import.parse_cell(r["raw"])
        starred = hr_import.with_star(r["raw"])
        if starred and starred in defs:
            code = starred
        if leave in GENERIC:
            leave = None
        issues = []
        if code and not problem and code not in defs:
            issues.append((code, "unknown", False))
        if leave and leave not in defs:
            issues.append((leave, "unknown", True))
        elif leave and defs[leave] not in hr_import.LEAVE_KINDS:
            issues.append((leave, "not_leave", True))
        for c, kind, in_parentheses in issues:
            entry = found.setdefault(c, {"code": c, "kind": kind, "count": 0, "examples": [],
                                         "deleted": c in deleted, "in_parentheses": False,
                                         "defined_as": KINDS.get(defs.get(c, ""), "")})
            entry["in_parentheses"] |= in_parentheses
            entry["count"] += 1
            if len(entry["examples"]) < 4:
                entry["examples"].append(
                    f"{names.get(r['employee_id'], r['employee_id'])} "
                    f"{dt.date.fromisoformat(r['date']):%d.%m}")
    return sorted(found.values(), key=lambda e: e["code"])


def other_held(conn: sqlite3.Connection, today: dt.date) -> int:
    """Shifts from today on that are held for a reason that isn't a code
    (two codes on one day, an unknown addition, two rows with a shift …) –
    so the page never says «all is well» while something is held."""
    issues = {(e["code"]) for e in unknown_codes(conn, today)}
    n = 0
    for r in conn.execute("SELECT raw FROM roster_pending WHERE date >= ? AND fixable = 0", (today.isoformat(),)):
        code, _, problem, leave = hr_import.parse_cell(r["raw"])
        if code not in issues and leave not in issues:
            n += 1
    return n


def attention(conn: sqlite3.Connection, today: dt.date) -> int:
    """What the tab badge counts: unknown codes, deviations, unreviewed."""
    model = overview(conn, today)
    return len(model["unknown"]) + model["counts"]["avvik"] + model["counts"]["nye"]


def overview(conn: sqlite3.Connection, today: dt.date) -> dict:
    legend = hr_import.newest_legend(conn)
    horizon = (today + dt.timedelta(days=hr_import.LOOKAHEAD_DAYS)).isoformat()
    used = {r["code"]: r["n"] for r in conn.execute(
        "SELECT shift_code AS code, COUNT(*) AS n FROM roster WHERE date BETWEEN ? AND ? "
        "GROUP BY shift_code", (today.isoformat(), horizon))}
    for r in conn.execute("SELECT raw FROM roster_pending WHERE date BETWEEN ? AND ?",
                          (today.isoformat(), horizon)):
        code = hr_import.parse_cell(r["raw"])[0]
        if code:
            used[code] = used.get(code, 0) + 1
    manual = conn.execute("SELECT COUNT(*) FROM roster WHERE shift_code = 'MAN' "
                          "AND date BETWEEN ? AND ?", (today.isoformat(), horizon)).fetchone()[0]
    codes, deleted = [], []
    # Shift codes first, then the leave and absence codes (R19).
    for r in conn.execute("SELECT * FROM shift_code_defs ORDER BY kind IN ('permisjon', 'fravaer'), "
                          "kind = 'fravaer', code"):
        item = dict(r)
        item["kind_label"] = KINDS.get(r["kind"], r["kind"])
        item["source_label"] = SOURCES.get(r["source"], r["source"])
        item["legend"] = legend.get(r["code"])
        item["deviation"] = bool(item["legend"] and r["kind"] == "vanlig"
                                 and item["legend"] != (r["start"], r["end"])
                                 and r["legend_ack"] != "-".join(item["legend"]))
        item["used"] = used.get(r["code"], 0)
        item["weekday_label"] = (weekday_label(r) if r["kind"] == "vanlig" and r["category"] == "helgevakt"
                                 and r["start"] and r["end"] else "")
        (deleted if r["deleted_at"] else codes).append(item)
    counts = {
        "alle": len(codes),
        "vanlig": sum(1 for c in codes if c["kind"] == "vanlig"),
        "egen_tid": sum(1 for c in codes if c["kind"] == "egen_tid"),
        "ignoreres": sum(1 for c in codes if c["kind"] == "ignoreres"),
        "permisjon": sum(1 for c in codes if c["kind"] == "permisjon"),
        "fravaer": sum(1 for c in codes if c["kind"] == "fravaer"),
        "utpost": sum(1 for c in codes if c["kind"] == "vanlig" and c["utpost_code"] == "yes"),
        "avvik": sum(1 for c in codes if c["deviation"]),
        "nye": sum(1 for c in codes if not c["reviewed"]),
    }
    return {"codes": codes, "deleted": deleted, "unknown": unknown_codes(conn, today),
            "other_held": other_held(conn, today),
            "counts": counts, "manual_count": manual, "has_turnus": bool(legend),
            "not_in_turnus": sorted(c["code"] for c in codes
                                    if legend and c["kind"] == "vanlig" and c["code"] not in legend)}


def save(conn: sqlite3.Connection, form: dict) -> str:
    """Add or change one code. Returns a message; raises Invalid."""
    code = (form.get("code") or "").strip().upper()
    is_new = not form.get("existing")
    if code in RESERVED:
        raise Invalid(RESERVED[code])
    if not CODE.match(code):
        raise Invalid("Koden kan ha bokstaver, tall og tegnene % + * (maks 8 tegn), men ikke mellomrom, "
                      "komma, skråstrek eller parentes.")
    kind = form.get("kind") or "vanlig"
    if kind not in KINDS:
        raise Invalid("Velg hva slags kode det er.")
    start = end = category = None
    utpost = "yes" if form.get("utpost") else "no"
    if kind == "vanlig":
        start = _time(form.get("start", ""), "Start")
        end = _time(form.get("end", ""), "Slutt")
        if start == end:
            raise Invalid("Start og slutt kan ikke være like.")
        category = form.get("category") or hr_import.suggest_category(start, end)
        from .service import SHIFT_CATEGORY_ORDER
        if category not in SHIFT_CATEGORY_ORDER:
            raise Invalid("Ukjent vaktkategori.")
    else:
        utpost = "no"
    # A helgevakt code worked on a weekday (julaften …) is planned as this
    # group there (R43); empty = from the times.
    weekday = (form.get("weekday_category") or "") if category == "helgevakt" else ""
    if weekday and weekday not in WEEKDAY_CHOICES:
        raise Invalid("Ukjent vaktkategori for hverdager.")
    before = conn.execute("SELECT * FROM shift_code_defs WHERE code = ?", (code,)).fetchone()
    # The quick buttons («Gjør til permisjonskode») send no comment: keep the one there is.
    comment = ((form.get("comment") or "") if "comment" in form else (before["comment"] if before else "") or "").strip()[:300]
    # Adding a code that is already there changes it (R32): e.g. «SD» from the
    # main list added as an absence code moves to the absence codes.
    if not is_new and before is None:
        raise Invalid(f"Fant ikke koden {code}.")
    with conn:
        if before is None:
            conn.execute(
                """INSERT INTO shift_code_defs (code, kind, start, end, category, utpost_code, comment,
                       weekday_category, source, reviewed, edited, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'manuell', 1, 1, ?)""",
                (code, kind, start, end, category, utpost, comment, weekday or None, _now()))
            text = f"Vaktkoden {code} lagt til: {_describe({'kind': kind, 'start': start, 'end': end, 'category': category, 'utpost_code': utpost})}."
        else:
            conn.execute(
                """UPDATE shift_code_defs SET kind = ?, start = ?, end = ?, category = ?,
                       utpost_code = ?, comment = ?, weekday_category = ?, reviewed = 1, edited = 1,
                       deleted_at = NULL, updated_at = ? WHERE code = ?""",
                (kind, start, end, category, utpost, comment, weekday or None, _now(), code))
            after = conn.execute("SELECT * FROM shift_code_defs WHERE code = ?", (code,)).fetchone()
            was = "slettet" if before["deleted_at"] else _describe(before)
            text = f"Vaktkoden {code} endret: {was} → {_describe(after)}."
            if is_new and not before["deleted_at"]:
                text = f"Koden {code} fantes allerede ({_describe(before)}) og er endret til {_describe(after)}."
        applog.log(conn, "vaktkode", text)
        db.sync_shift_codes(conn)
    return text


def confirm(conn: sqlite3.Connection, codes: list[str]) -> int:
    with conn:
        n = 0
        for code in codes:
            n += conn.execute("UPDATE shift_code_defs SET reviewed = 1, updated_at = ? "
                              "WHERE code = ? AND reviewed = 0", (_now(), code)).rowcount
            applog.log(conn, "vaktkode", f"Vaktkoden {code} bekreftet slik den kom fra turnusen.")
    return n


def use_turnus_time(conn: sqlite3.Connection, code: str) -> str:
    legend = hr_import.newest_legend(conn)
    if code not in legend:
        raise Invalid(f"Turnusen beskriver ikke koden {code}.")
    start, end = legend[code]
    before = conn.execute("SELECT * FROM shift_code_defs WHERE code = ?", (code,)).fetchone()
    if before is None:
        raise Invalid(f"Fant ikke koden {code}.")
    with conn:
        conn.execute("UPDATE shift_code_defs SET start = ?, end = ?, reviewed = 1, edited = 1, "
                     "updated_at = ? WHERE code = ?", (start, end, _now(), code))
        text = f"Vaktkoden {code} endret til turnusens tid: {before['start']}–{before['end']} → {start}–{end}."
        applog.log(conn, "vaktkode", text)
        db.sync_shift_codes(conn)
    return text


def keep_app_time(conn: sqlite3.Connection, code: str) -> str:
    legend = hr_import.newest_legend(conn)
    if code not in legend:
        raise Invalid(f"Turnusen beskriver ikke koden {code}.")
    row = conn.execute("SELECT * FROM shift_code_defs WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise Invalid(f"Fant ikke koden {code}.")
    start, end = legend[code]
    with conn:
        conn.execute("UPDATE shift_code_defs SET legend_ack = ?, reviewed = 1, updated_at = ? "
                     "WHERE code = ?", (f"{start}-{end}", _now(), code))
        text = (f"Vaktkoden {code} beholder appens tid {row['start']}–{row['end']} selv om turnusen "
                f"sier {start}–{end}. Endrer turnusen tiden igjen, varsles det på nytt.")
        applog.log(conn, "vaktkode", text)
    return text


def delete(conn: sqlite3.Connection, code: str) -> str:
    before = conn.execute("SELECT * FROM shift_code_defs WHERE code = ? AND deleted_at IS NULL",
                          (code,)).fetchone()
    if before is None:
        raise Invalid(f"Fant ikke koden {code}.")
    with conn:
        conn.execute("UPDATE shift_code_defs SET deleted_at = ?, updated_at = ? WHERE code = ?",
                     (_now(), _now(), code))
        text = f"Vaktkoden {code} fjernet (var {_describe(before)})."
        applog.log(conn, "vaktkode", text)
        db.sync_shift_codes(conn)
    return text


def restore(conn: sqlite3.Connection, code: str) -> str:
    with conn:
        n = conn.execute("UPDATE shift_code_defs SET deleted_at = NULL, updated_at = ? "
                         "WHERE code = ? AND deleted_at IS NOT NULL", (_now(), code)).rowcount
        if not n:
            raise Invalid(f"Fant ikke en fjernet kode {code}.")
        text = f"Vaktkoden {code} hentet tilbake."
        applog.log(conn, "vaktkode", text)
        db.sync_shift_codes(conn)
    return text


def export_csv(conn: sqlite3.Connection) -> bytes:
    """The list in the seed's format – a backup, and a file that can replace
    data/seed/shift_codes.csv if this list should become the standard."""
    rows = []
    for r in conn.execute("SELECT * FROM shift_codes WHERE code <> 'MAN' ORDER BY code"):
        timed = r["kind"] == "vanlig"
        rows.append([r["code"], r["kind"], r["start"] if timed else "", r["end"] if timed else "",
                     r["crosses_midnight"], r["category"] if timed else "", r["utpost_code"],
                     r["duration_hours"] if timed else "", r["comment"]])
    return csvfile.dumps(CSV_COLUMNS, rows)   # opens in columns in Excel (D112)
