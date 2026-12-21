#!/usr/bin/env python3
"""Make an anonymised copy of the planner's database, to share for analysis.

Runs on the PC that holds the real database. Nothing is sent anywhere. The
real database is opened read-only and never changed.

  python scripts/anonymise_db.py
  python scripts/anonymise_db.py --db data/sf_planlegger.db

Writes:
  data/private/anonymisert/sf_planlegger_anonym.db   the copy to share
  data/private/anonymisert/sf_planlegger_anonym.txt  what was done, and every
                                                     remaining text value for a
                                                     read-through before sharing
  data/private/db_nokkel.json                        invented → real names.
                                                     Personal data: NEVER share.
                                                     Lets you look up who «Ansatt 07»
                                                     is when we discuss a plan.

What the copy keeps: the structure of the work – who (by invented name) is
rostered when, on which shift code, with which competencies, preferences and
restrictions; the plans, the ansvarsvakt chains, the rules and numbers. What
it drops or replaces:

  - names, visningsnavn, PersonID, → «Ansatt 07», id anon007 (consistent across
    employee ids                     every table, new on every run)
  - job titles                     → «Stilling 03 (begrenset)» – the rule kept
  - absence types and notes,       → «Fravær», no notes
    leave/absence codes in the roster (the day is simply «not on duty»)
  - every free-text field          → removed (notes, Diverse info, raw cells,
                                     change history, logs, admins, accounts)
  - raw HR imports, competency     → removed entirely
    import rows, undo snapshots

Finally every text value left in the copy is checked against every real
name, name part, PersonID, title and account in the original. If anything
is found the copy is deleted and the script says where it was.

Note: anonymised is not the same as anonymous – someone who knows the
department's roster could still recognise a person by their shift pattern.
Share it only for analysis of the planner, and delete it afterwards.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


# Tables emptied completely: free text, raw imports, histories, accounts.
WIPE = ["import_log", "import_files", "import_rows", "import_cells", "import_legend", "import_findings",
        "competency_rows", "competency_aliases", "competency_imports", "admins", "plan_edits", "day_info",
        "coverage_acks", "manual_shift_times", "employee_names"]
# Free-text columns set to NULL where they exist.
BLANK = {"absences": ["note"], "assignments": ["note"], "plan_days": ["note"], "roster": ["raw"],
         "roster_overrides": ["note"], "roster_pending": ["raw"], "employee_preferences": ["note"],
         "employee_restrictions": ["note"], "employees": ["source_label", "person_id"]}


def columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def tables(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                       "AND name NOT LIKE 'sqlite_%' ORDER BY name")]


def secrets(src: sqlite3.Connection) -> tuple[set[str], set[str]]:
    """(words, phrases) that must not appear in the copy: every name part,
    whole name, PersonID, account and title of the original."""
    words, phrases = set(), set()
    names = []
    if "employees" in tables(src):
        for r in src.execute("SELECT * FROM employees"):
            r = dict(r)
            names += [r.get("first_name"), r.get("last_name"), r.get("display_name"), r.get("full_name"),
                      r.get("person_id"), r.get("employee_id")]
    for table, cols in (("import_rows", ("full_name", "person_id")), ("competency_rows", ("full_name",)),
                        ("competency_aliases", ("alias", "full_name")), ("admins", ("account", "name")),
                        ("roster", ("title",)), ("positions", ("title",)),
                        ("employee_names", ("preferred",))):
        if table in tables(src):
            have = set(columns(src, table))
            for col in cols:
                if col in have:
                    names += [r[0] for r in src.execute(f"SELECT DISTINCT {col} FROM {table}")]
    for value in names:
        if not value:
            continue
        value = str(value).strip()
        if " " in value or len(value) >= 6:
            phrases.add(value.lower().rstrip("."))
        for part in re.split(r"[\s,\\/]+", value):
            part = part.strip(".()")
            if len(part) >= 3 and not part.isdigit():
                words.add(part.lower())
            elif part.isdigit() and len(part) >= 4:
                words.add(part)                              # PersonIDs and the like
    return words, phrases


def shipped_texts() -> set[str]:
    """Every text that ships with the app (data/seed, except the invented
    demo people): a comment or note identical to one of these was written by
    us, not about anyone – «Gjelder også fredag kveld» is not about a Dag."""
    import csv
    out = set()
    for path in (ROOT / "data" / "seed").glob("*.csv"):
        if path.name.startswith("employee"):
            continue
        with path.open(encoding="utf-8-sig", newline="") as f:
            for row in csv.reader(f, delimiter=";"):
                out.update(v.strip() for v in row if v and v.strip())
    return out


def anonymise(source: Path, target: Path, key_path: Path, report_path: Path,
              allow: set[str] = frozenset()) -> list[str]:
    src = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)   # read only (spaces, C:\ …)
    src.row_factory = sqlite3.Row
    work = target.with_suffix(".tmp")
    for p in (work, target):
        if p.exists():
            p.unlink()
    dst = sqlite3.connect(work)
    src.backup(dst)
    dst.row_factory = sqlite3.Row
    dst.execute("PRAGMA foreign_keys = OFF")
    words, phrases = secrets(src)
    words -= {w.lower() for w in allow}                    # checked by hand: ordinary words here
    # the copy's own vocabulary: a title «Ledig stilling» must not make «Stilling 03» a leak
    words -= {"ansatt", "stilling", "vanlig", "aldri", "begrenset", "uavklart"}
    shipped = shipped_texts()
    log: list[str] = []
    have = set(tables(dst))

    # -- people: new ids and invented names, the same in every table
    rng = random.SystemRandom()
    people = [dict(r) for r in dst.execute("SELECT * FROM employees")]
    rng.shuffle(people)
    mapping, key = {}, {}
    for n, person in enumerate(people, 1):
        new_id = f"anon{n:03d}"
        display = f"Ansatt {n:02d}"            # plainly invented: never mistaken for (or matching) a real name
        mapping[person["employee_id"]] = new_id
        key[display] = {"navn": person.get("full_name") or f"{person.get('first_name', '')} {person.get('last_name', '')}".strip(),
                        "visningsnavn": person.get("display_name")}
        dst.execute("UPDATE employees SET employee_id = ?, first_name = ?, last_name = ?, display_name = ?, "
                    "full_name = ? WHERE employee_id = ?",
                    (f"tmp:{new_id}", "Ansatt", f"{n:02d}", display, display, person["employee_id"]))
    dst.execute("UPDATE employees SET employee_id = substr(employee_id, 5) WHERE employee_id LIKE 'tmp:%'")
    for table in have - {"employees"}:
        if "employee_id" in columns(dst, table):
            for old, new in mapping.items():
                dst.execute(f"UPDATE {table} SET employee_id = ? WHERE employee_id = ?", (new, old))
    log.append(f"{len(mapping)} ansatte fikk nye id-er og oppdiktede navn.")

    # -- job titles → «Stilling NN (regel)», the rule kept
    if "positions" in have:
        titles = [dict(r) for r in dst.execute("SELECT title, rule FROM positions ORDER BY title")]
        extra = {r[0] for r in dst.execute("SELECT DISTINCT title FROM roster WHERE title IS NOT NULL")} - {
            t["title"] for t in titles}
        titles += [{"title": t, "rule": None} for t in sorted(extra)]
        rng.shuffle(titles)
        for n, t in enumerate(titles, 1):
            new = f"Stilling {n:02d}" + (f" ({t['rule']})" if t["rule"] else "")
            for table in ("positions", "position_exclusions", "roster"):
                if table in have:
                    dst.execute(f"UPDATE {table} SET title = ? WHERE title = ?", (new, t["title"]))
        dst.execute("UPDATE positions SET notes = NULL, first_seen = NULL, classified_at = NULL")
        log.append(f"{len(titles)} stillingstitler erstattet (regelen beholdt).")

    # -- absences: no types, no notes; leave codes in the roster → not on duty
    if "absences" in have:
        dst.execute("UPDATE absences SET type = 'Fravær', note = NULL")
    if "shift_codes" in have and "roster" in have:
        leave = [r[0] for r in dst.execute("SELECT code FROM shift_codes WHERE kind IN ('fravaer', 'permisjon')")]
        n = 0
        for code in leave:
            n += dst.execute("DELETE FROM roster WHERE shift_code = ?", (code,)).rowcount
        log.append(f"{n} vaktlisterader med fravær-/permisjonskode fjernet (dagen er bare «ikke på jobb»).")

    for table in WIPE:
        if table in have:
            dst.execute(f"DELETE FROM {table}")
    log.append("Tømt: " + ", ".join(t for t in WIPE if t in have) + ".")
    for table, cols in BLANK.items():
        if table in have:
            # NULL where allowed, '' where the column is NOT NULL (roster_pending.raw)
            notnull = {r[1]: r[3] for r in dst.execute(f"PRAGMA table_info({table})")}
            present = [c for c in cols if c in notnull]
            if present:
                dst.execute(f"UPDATE {table} SET " + ", ".join(
                    f"{c} = ''" if notnull[c] else f"{c} = NULL" for c in present))
    if "app_settings" in have:
        dst.execute("DELETE FROM app_settings WHERE lower(key) LIKE '%account%' OR lower(key) LIKE '%user%' "
                    "OR lower(key) LIKE '%bruker%' OR lower(key) LIKE '%konto%' OR lower(key) LIKE '%path%'")
    dst.commit()

    # -- check every text value that is left
    found, review = [], {}
    word_re = re.compile(r"[\wæøåÆØÅ]+", re.UNICODE)
    for table in tables(dst):
        for col in columns(dst, table):
            for (value,) in dst.execute(f"SELECT DISTINCT {col} FROM {table} WHERE typeof({col}) = 'text'"):
                if value.strip() in shipped:
                    continue
                low = value.lower()
                hits = {w for w in word_re.findall(low) if w in words}
                hits |= {p for p in phrases if p in low}
                if hits:
                    found.append(f"{table}.{col}: «{value[:60]}» ({', '.join(sorted(hits))[:80]})")
                elif col not in ("employee_id", "date", "plan_date", "start", "end"):
                    review.setdefault(f"{table}.{col}", set()).add(value)
    dst.close()
    src.close()
    if found:
        work.unlink()
        raise SystemExit("STOPPET – fant noe som kan være ekte navn/id i kopien (ingenting er lagret):\n  "
                         + "\n  ".join(found[:40])
                         + "\n\nEr et treff bare et vanlig ord (f.eks. «per» i «per uke»), kan du kjøre på nytt med"
                           "\n  --tillat per,dag   (ordene i parentes over, adskilt med komma)."
                           "\nEr det et navn, si fra – så legger vi feltet til i det som slettes.")

    final = sqlite3.connect(work)
    final.execute("VACUUM INTO ?", (str(target),))            # a clean file: no left-over pages
    final.close()
    work.unlink()
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_text(json.dumps(key, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    lines = ["Anonymisert kopi av planleggerens database", "=" * 44, *log, "",
             "Kontrollert: ingen ekte navn, navnedeler, PersonID, stillingstitler eller kontoer funnet.", "",
             "Alle tekstverdier som er igjen (les gjennom før du deler):", ""]
    for col, values in sorted(review.items()):
        shown = sorted(values)
        lines.append(f"{col} ({len(shown)}): " + " · ".join(v.replace("\n", " ")[:50] for v in shown[:60])
                     + (" …" if len(shown) > 60 else ""))
    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return log


def main() -> None:
    from app import db
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default=str(db.REAL_DB_PATH), help="the real database (read only)")
    parser.add_argument("--tillat", default="", help="ord som er sjekket for hånd og er vanlige ord, adskilt med komma")
    args = parser.parse_args()
    source = Path(args.db)
    if not source.exists():
        raise SystemExit(f"Fant ikke databasen: {source}")
    out = ROOT / "data" / "private" / "anonymisert"
    out.mkdir(parents=True, exist_ok=True)
    target = out / "sf_planlegger_anonym.db"
    log = anonymise(source, target, ROOT / "data" / "private" / "db_nokkel.json",
                    out / "sf_planlegger_anonym.txt", {w.strip() for w in args.tillat.split(",") if w.strip()})
    print("\n".join(log))
    print(f"\nFerdig: {target}\nLes gjennom {target.with_suffix('.txt').name} før du deler kopien."
          f"\nNøkkelen (data/private/db_nokkel.json) er personopplysninger – del den aldri.")


if __name__ == "__main__":
    main()
