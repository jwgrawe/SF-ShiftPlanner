"""Who is using the app (D121 → D159).

There is no login (D159). Everyone who runs the app on the PC can already
reach its files and database, so a login screen only gave a false sense of
security – and cost time every day. The app trusts the Windows user who
started it: that account is «the user», and every change in the log carries
its name.

The names come from a short list (Administrasjon → Brukere og logg): a
Windows account and the name to write in the log («DOMENE\\olanor» → «Ola
N.»). An account that isn't on the list is logged by its user name. The list
is kept in the `admins` table from the login era, so names given then still
apply – and login can be brought back later without losing them.

The board (/display) and its kiosk window (D120) are unchanged.
"""
from __future__ import annotations

import datetime as dt
import getpass
import os
import sqlite3
import threading

from app import applog

DEMO_USER = {"account": "demo", "name": "Demo", "role": "admin"}

_lock = threading.Lock()
_cache: dict | None = None            # the current user, until the names list changes
_announced = False                    # «… bruker appen» once per run


def normalise(account: str) -> str:
    return (account or "").strip().replace("/", "\\").lower()


def process_account() -> str:
    """The Windows account running the app («DOMENE\\bruker»)."""
    user = getpass.getuser()
    domain = os.environ.get("USERDOMAIN", "")
    return normalise(f"{domain}\\{user}" if domain else user)


def users(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM admins WHERE active = 1 ORDER BY name")]


def find_user(conn: sqlite3.Connection, account: str) -> dict | None:
    """An entry «DOMENE\\bruker» matches exactly; an entry without a domain
    matches that user name in any domain."""
    account = normalise(account)
    user = account.split("\\")[-1]
    for row in conn.execute("SELECT * FROM admins WHERE active = 1"):
        entry = row["account"]
        if entry == account or ("\\" not in entry and entry == user):
            return dict(row)
    return None


def current_user(conn: sqlite3.Connection | None = None) -> dict:
    """The Windows user running the app, with the name for the log."""
    global _cache, _announced
    with _lock:
        if _cache is not None and _announced:
            return dict(_cache)
    account = process_account()
    known = None
    if conn is not None:
        try:
            known = find_user(conn, account)
        except sqlite3.OperationalError:            # first start: tables not made yet
            known = None
    user = {"account": account, "name": known["name"] if known else account.split("\\")[-1], "role": "admin"}
    with _lock:
        _cache = user
        first = not _announced and conn is not None
        _announced = _announced or first
    if first:                                        # once per run: who is using the app
        try:
            applog.CURRENT_USER.set(user["name"])
            applog.write(conn, "tilgang", f"{user['name']} bruker appen (Windows-konto {account}).")
            if known:
                with conn:
                    conn.execute("UPDATE admins SET last_login = ? WHERE account = ?",
                                 (dt.datetime.now().isoformat(timespec="seconds"), known["account"]))
        except sqlite3.OperationalError:
            pass
    return dict(user)


def forget() -> None:
    """The names list changed (or a new run in the tests): look the name up again."""
    global _cache, _announced
    with _lock:
        _cache, _announced = None, False


class Invalid(ValueError):
    pass


def add_user(conn: sqlite3.Connection, account: str, name: str) -> str:
    account, name = normalise(account), (name or "").strip()[:80]
    if not account or not all(part for part in account.split("\\")) or account.count("\\") > 1 \
            or any(c.isspace() for c in account):
        raise Invalid("Skriv Windows-kontoen som DOMENE\\brukernavn (eller bare brukernavn).")
    if not name:
        raise Invalid("Skriv navnet til personen.")
    by = current_user(conn)["name"]
    with conn:
        conn.execute(
            """INSERT INTO admins (account, name, active, added_at, added_by) VALUES (?, ?, 1, ?, ?)
               ON CONFLICT(account) DO UPDATE SET name = excluded.name, active = 1""",
            (account, name, dt.datetime.now().isoformat(timespec="seconds"), by))
        applog.log(conn, "tilgang", f"Navn i loggen: {account} = {name}.")
    _refresh()
    return f"{account} står som «{name}» i loggen."


def remove_user(conn: sqlite3.Connection, account: str) -> str:
    with conn:
        row = conn.execute("SELECT name FROM admins WHERE account = ?", (normalise(account),)).fetchone()
        if row is None:
            raise Invalid("Fant ikke kontoen.")
        conn.execute("UPDATE admins SET active = 0 WHERE account = ?", (normalise(account),))
        applog.log(conn, "tilgang", f"Navn i loggen fjernet: {row['name']} ({normalise(account)}).")
    _refresh()
    return f"{row['name']} er fjernet fra listen – kontoen logges med brukernavnet."


def _refresh() -> None:
    global _cache
    with _lock:
        _cache = None
