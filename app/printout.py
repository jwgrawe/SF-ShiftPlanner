"""The daily plan on paper (D123, D134), until the board screen is in place.

One landscape sheet per day – A3 to hang on the wall (A4 works too, smaller)
– laid out like the plan the department used before: the shift groups across
(Dagvakt | Mellomvakt | Aftenvakt, each split at its rotation time), the
department's rows down, zone by zone, with the worktables as rows of their
own. Each person shows their hours; the ansvarsvakt is in red at the time
they hold it; uren sone and kontrollsone are tinted, as before. Beside the
grid: the ansvarsvakt through the day, the night crew, utposter and
«Diverse info». Weekends have no grid – only the ansvarsvakt is placed – so
the crew list takes its place.

The grid itself is app.plangrid, shared with the plan editor, so screen and
paper agree. Public content only, like the board (D46/D120). A clear
«UTKAST» mark when the day isn't published, and the time it was printed.
"""
from __future__ import annotations

import datetime as dt
import sqlite3

from app import plangrid


def day_sheet(conn: sqlite3.Connection, date: dt.date) -> dict:
    return plangrid.build(conn, date)


def sheets(conn: sqlite3.Connection, first: dt.date, days: int) -> list[dict]:
    """One sheet per day that has a plan (days without one are left out)."""
    out = []
    for offset in range(max(1, min(days, 14))):
        sheet = day_sheet(conn, first + dt.timedelta(days=offset))
        if sheet["has_plan"] or sheet["crew"] or days == 1:
            out.append(sheet)
    return out
