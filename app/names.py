"""Visningsnavn: the name shown on the plan instead of the usual one (R40, D160).

Some employees prefer to be shown with another name than the first name in
the HR exports. It is stored per employee in `employee_names` and shown
exactly as written – no surname initial is added (R41). Two people can't have
the same: saving one that another employee already has, as visningsnavn or as
their name on the plan, is refused.

Real mode: `hr_import.display_names` builds every board name; the others'
names grow away from a visningsnavn. Demo mode: the seed's board name, or the
visningsnavn.
"""
from __future__ import annotations

import datetime as dt
import re
import sqlite3

from app import applog, db

MAX_LENGTH = 30
# Letters, with single spaces, hyphens, apostrophes or full stops between
# them («Anne-Lise», «Mo», «O'Neil», «J. P.»). No digits or symbols.
_VALID = re.compile(r"^[^\W\d_]+(?:(?:[ '\-]|\. ?)[^\W\d_]+)*\.?$")


class Invalid(ValueError):
    pass


def clean(text: str) -> str:
    return " ".join(str(text or "").split())


def validate(text: str) -> str:
    """The name as stored, or Invalid with a reason. '' means «use the first name»."""
    text = clean(text)
    if not text:
        return ""
    if len(text) > MAX_LENGTH:
        raise Invalid(f"Visningsnavnet kan være høyst {MAX_LENGTH} tegn.")
    if not _VALID.match(text):
        raise Invalid("Visningsnavnet kan bare ha bokstaver – gjerne med mellomrom, bindestrek, "
                      "apostrof eller punktum mellom.")
    return text


def preferred(conn: sqlite3.Connection) -> dict[str, str]:
    return {r[0]: r[1] for r in conn.execute("SELECT employee_id, preferred FROM employee_names")}


def given_name(row) -> str:
    """The first name as HR has it: the second word of «Etternavn Fornavn …»
    in real mode, the seed's first name in demo."""
    row = dict(row)
    if row.get("origin") == "import" and row.get("full_name"):
        tokens = row["full_name"].split()
        return tokens[1] if len(tokens) > 1 else row["full_name"]
    return row.get("first_name") or ""


def _demo_names(conn: sqlite3.Connection) -> None:
    """Demo: the seed's board name, or the visningsnavn."""
    from app.importer import read_csv
    base = {r["employee_id"]: (r["first_name"], r["display_name"]) for r in read_csv("employees.csv")}
    chosen = preferred(conn)
    for eid, (first, board) in base.items():
        board = chosen.get(eid) or board
        conn.execute("UPDATE employees SET display_name = ? WHERE employee_id = ? AND display_name <> ?",
                     (board, eid, board))


def apply(conn: sqlite3.Connection) -> None:
    """Recompute the board names after a change (or a reload of the seed)."""
    if db.is_demo():
        _demo_names(conn)
    else:
        from app import hr_import
        hr_import.display_names(conn)


def set_preferred(conn: sqlite3.Connection, employee_id: str, text: str) -> str:
    """Store someone's visningsnavn (empty: back to the usual name), rebuild
    the board names and log it. Returns a message for the page."""
    person = conn.execute("SELECT * FROM employees WHERE employee_id = ?", (employee_id,)).fetchone()
    if person is None:
        raise Invalid("Fant ikke den ansatte.")
    name = validate(text)                           # (the first name alone is a choice too: «Kari», not «Kari H.»)
    before = preferred(conn).get(employee_id, "")
    if name and name != before:
        key = name.casefold()                        # (SQLite's lower() leaves Æ/Ø/Å alone)
        taken = next((r for r in conn.execute(
            """SELECT e.full_name, e.first_name, e.last_name, e.display_name, n.preferred FROM employees e
               LEFT JOIN employee_names n USING (employee_id) WHERE e.employee_id <> ?""", (employee_id,))
            if key in ((r["preferred"] or "").casefold(), (r["display_name"] or "").casefold())), None)
        if taken is not None:
            who = taken["full_name"] or f"{taken['last_name']} {taken['first_name']}".strip()
            raise Invalid(f"«{name}» er allerede {'visningsnavnet' if taken['preferred'] else 'navnet på planen'} "
                          f"til {who}. To ansatte kan ikke ha samme navn på planen – velg et annet.")
    label = person["full_name"] or f"{person['last_name']} {person['first_name']}".strip()
    if name == before:
        return f"Ingen endring for {label}."
    with conn:
        if name:
            conn.execute(
                "INSERT INTO employee_names (employee_id, preferred, set_at, set_by) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(employee_id) DO UPDATE SET preferred = excluded.preferred, "
                "set_at = excluded.set_at, set_by = excluded.set_by",
                (employee_id, name, dt.datetime.now().isoformat(timespec="seconds"), applog.CURRENT_USER.get()))
        else:
            conn.execute("DELETE FROM employee_names WHERE employee_id = ?", (employee_id,))
        apply(conn)
        board = conn.execute("SELECT display_name FROM employees WHERE employee_id = ?",
                             (employee_id,)).fetchone()[0]
        message = (f"{label}: visningsnavn «{name}» – på planen som «{board}»." if name else
                   f"{label}: visningsnavnet er fjernet – på planen som «{board}».")
        applog.log(conn, "kompetanse", message)
    return message
