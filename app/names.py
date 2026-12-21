"""Visningsnavn: the name shown on the board instead of the first name (R40, D160).

Some employees prefer to be shown with another name than the first name in
the HR exports. It is stored per employee in `employee_names` and replaces
the first name in the board name; the surname initial – lengthened until
unique – stays, so the board still tells people apart («Kari H.» → «Kia H.»).

Real mode: `hr_import.display_names` builds every board name and takes the
first part from `preferred()`. Demo mode: the seed's board name is the base
and only its first name is swapped.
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
    """Demo: the seed's board name with the first name swapped."""
    from app.importer import read_csv
    base = {r["employee_id"]: (r["first_name"], r["display_name"]) for r in read_csv("employees.csv")}
    chosen = preferred(conn)
    for eid, (first, board) in base.items():
        name = chosen.get(eid)
        if name:
            board = (name + board[len(first):] if board.startswith(first)
                     else " ".join([name] + board.split()[1:]))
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
    """Store someone's visningsnavn (empty: back to the first name), rebuild
    the board names and log it. Returns a message for the page."""
    person = conn.execute("SELECT * FROM employees WHERE employee_id = ?", (employee_id,)).fetchone()
    if person is None:
        raise Invalid("Fant ikke den ansatte.")
    name = validate(text)
    if name == given_name(person):
        name = ""                                   # the same as the first name: nothing to store
    before = preferred(conn).get(employee_id, "")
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
