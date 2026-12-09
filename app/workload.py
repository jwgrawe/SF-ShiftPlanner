"""Arbeidsbelastning (R32, D151): how heavy each function is, hour by hour –
Administrasjon → Planregler → Arbeidsbelastning.

The planner reads intensity windows from `function_intensity` (exposure.py):
(function, start, end, intensity). They start from data/seed/function_intensity.csv;
a function changed in the app gets an hourly profile in `intensity_overrides`
(24 rows, one per clock hour), and after every seed reload those functions'
windows are rebuilt from the profile – so an edit here survives updates, and
the seed still decides for every function nobody has touched.

Three levels, as in D50: vanlig arbeid 0, moderat tungt 0.5, tungt 1.0.
"""
from __future__ import annotations

import sqlite3

from app import applog, service

LEVELS = {0.0: "Vanlig arbeid", 0.5: "Moderat tungt", 1.0: "Tungt"}
DAY_START = 7                                    # the page shows 07 → 07, like the planning day
HOURS = [(DAY_START + i) % 24 for i in range(24)]


class Invalid(ValueError):
    pass


def _hour(value: str) -> int:
    return 24 if value == "24:00" else int(value[:2])


def profiles(conn: sqlite3.Connection) -> dict[str, list[float]]:
    """function -> intensity per clock hour (index 0 = 00–01) from the windows."""
    out: dict[str, list[float]] = {}
    for r in conn.execute("SELECT function_id, start, end, intensity FROM function_intensity"):
        hours = out.setdefault(r["function_id"], [0.0] * 24)
        a, b = _hour(r["start"]), _hour(r["end"])
        span = range(a, b) if b > a else list(range(a, 24)) + list(range(0, b))
        for h in span:
            hours[h] = max(hours[h], float(r["intensity"]))
    return out


def windows_of(hours: list[float]) -> list[tuple[str, str, float]]:
    """Merge an hourly profile into windows (start, end, intensity), «24:00»
    for the end of the day; a stretch over midnight becomes two windows."""
    out, h = [], 0
    while h < 24:
        level = hours[h]
        if not level:
            h += 1
            continue
        start = h
        while h < 24 and hours[h] == level:
            h += 1
        out.append((f"{start:02d}:00", "24:00" if h == 24 else f"{h:02d}:00", level))
    return out


def apply_overrides(conn: sqlite3.Connection) -> None:
    """Rebuild the windows of every function changed in the app (after the
    seed reload, and after a save)."""
    owned: dict[str, list[float]] = {}
    for r in conn.execute("SELECT function_id, hour, intensity FROM intensity_overrides"):
        owned.setdefault(r["function_id"], [0.0] * 24)[r["hour"]] = r["intensity"]
    for f, hours in owned.items():
        conn.execute("DELETE FROM function_intensity WHERE function_id = ?", (f,))
        conn.executemany("INSERT INTO function_intensity (function_id, start, end, intensity, notes) "
                         "VALUES (?, ?, ?, ?, 'Endret under Arbeidsbelastning')",
                         [(f, a, b, level) for a, b, level in windows_of(hours)])


def model(conn: sqlite3.Connection) -> dict:
    prof = profiles(conn)
    edited = {r[0] for r in conn.execute("SELECT DISTINCT function_id FROM intensity_overrides")}
    zones = {r["zone_id"]: r["name"] for r in conn.execute("SELECT zone_id, name FROM zones")}
    groups: list[dict] = []
    for f in service.grid_functions(conn):
        group = next((g for g in groups if g["zone_id"] == f["zone_id"]), None)
        if group is None:
            group = {"zone_id": f["zone_id"], "name": zones.get(f["zone_id"], f["zone_id"]), "rows": []}
            groups.append(group)
        hours = prof.get(f["function_id"], [0.0] * 24)
        group["rows"].append({"function_id": f["function_id"],
                              "name": service.label_in_zone(f["name"], group["name"]),
                              "cells": [{"hour": h, "level": hours[h]} for h in HOURS],
                              "edited": f["function_id"] in edited})
    return {"groups": groups, "hours": HOURS, "levels": LEVELS}


def save(conn: sqlite3.Connection, changes: dict[str, dict]) -> str:
    """changes: {function_id: {hour: level}} – only the functions touched."""
    known = {f["function_id"]: f["name"] for f in service.grid_functions(conn)}
    prof = profiles(conn)
    changed = []
    with conn:
        for f, cells in changes.items():
            if f not in known:
                raise Invalid("Ukjent funksjon – last siden på nytt.")
            hours = list(prof.get(f, [0.0] * 24))
            for hour, level in cells.items():
                try:
                    h, v = int(hour), float(level)
                except (TypeError, ValueError):
                    raise Invalid("Ugyldig verdi – last siden på nytt.") from None
                if not 0 <= h < 24 or v not in LEVELS:
                    raise Invalid("Ugyldig verdi – last siden på nytt.")
                hours[h] = v
            if hours == prof.get(f, [0.0] * 24):
                continue
            conn.execute("DELETE FROM intensity_overrides WHERE function_id = ?", (f,))
            conn.executemany("INSERT INTO intensity_overrides (function_id, hour, intensity) VALUES (?, ?, ?)",
                             [(f, h, hours[h]) for h in range(24)])
            spans = [f"{a[:2]}–{b[:2]} {LEVELS[level].lower()}" for a, b, level in windows_of(hours)]
            changed.append(f"{known[f]}: {', '.join(spans) or 'vanlig arbeid hele døgnet'}")
        apply_overrides(conn)
        for line in changed:
            applog.log(conn, "regler", f"Arbeidsbelastning – {line}.")
    return "Lagret: " + "; ".join(changed) + "." if changed else "Ingen endringer."


def reset(conn: sqlite3.Connection) -> None:
    """Back to the seed (called from rules.reset inside its transaction)."""
    from app import importer
    conn.execute("DELETE FROM intensity_overrides")
    conn.execute("DELETE FROM function_intensity")
    importer.insert(conn, "function_intensity", ["function_id", "start", "end", "intensity", "notes"],
                    [(r["function_id"], r["start"], r["end"], float(r["intensity"]), r["notes"])
                     for r in importer.read_csv("function_intensity.csv")])
