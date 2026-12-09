"""Planning rules managed in the app (D108): Administrasjon → Planregler.

Three kinds, all seeded from data/seed/ and then owned by the app (an edited
row keeps its value when the seed changes):
  rotation_roles    what each function does at the rotation point (D146)
  rotation_rules    the rotation point per shift category (D35)
  planner_settings  the weekly heavy-work numbers (D51/D106)
Every change is logged under «Planregler».
"""
from __future__ import annotations

import sqlite3

from . import applog, domain, importer, service

SETTINGS = {
    # key: (label, help, kind, min, max)
    "heavy_occurrence_hard_cap_per_week": (
        "Grense for tunge økter per uke",
        "Hard grense per ansatt. Planleggeren går bare over når ingen andre kan ta "
        "arbeidet – og da varsles det i dagens kontroller (D51/D53).",
        int, 0, 7),
    "heavy_occurrence_target_per_week": (
        "Mål for tunge økter per uke",
        "Mykt mål per ansatt: planleggeren velger helst noen under målet, men rullering og "
        "faste plasser går foran.", int, 0, 7),
    "heavy_occurrence_intensity_threshold": (
        "Hva som teller som en tung økt",
        "Intensitet fra og med denne verdien. 1,0 = bare full intensitet (i dag Kontrollsone "
        "etter kl. 12); 0,5 tar med de moderat tunge funksjonene.", float, 0.1, 1.0),
    "intensity_ledger_window_days": (
        "Utjevningsvindu (dager)",
        "Hvor mange dager bakover belastningen telles. Tungt arbeid går til den med lavest "
        "andel belastningstimer per time på jobb i vinduet, lett arbeid til den med høyest (D118).", int, 7, 90),
}
CATEGORY_LABELS = service.SHIFT_CATEGORY_LABELS


class Invalid(ValueError):
    pass


def overview(conn: sqlite3.Connection) -> dict:
    roles = service.rotation_roles(conn)
    edited = {r[0] for r in conn.execute("SELECT function_id FROM rotation_roles WHERE edited = 1")}
    zones = list(conn.execute(
        """SELECT z.zone_id, z.name FROM zones z WHERE EXISTS (SELECT 1 FROM functions f
           WHERE f.zone_id = z.zone_id AND f.active = 'yes' AND f.staffing_mode <> 'adhoc')
           ORDER BY z.sort_order"""))
    functions = [{**dict(r), "role": roles.get(r["function_id"], "blir"), "edited": r["function_id"] in edited}
                 for r in conn.execute("SELECT function_id, name, zone_id, lead_codes FROM functions "
                                       "WHERE active = 'yes' AND staffing_mode <> 'adhoc' ORDER BY sort_order")]
    settings = []
    values = {r["key"]: r for r in conn.execute("SELECT * FROM planner_settings")}
    for key, (label, help_text, kind, low, high) in SETTINGS.items():
        row = values.get(key)
        if row is None:
            continue
        value = row["value"]
        settings.append({"key": key, "label": label, "help": help_text,
                         "value": int(value) if kind is int else value,
                         "step": "1" if kind is int else "0.1", "min": low, "max": high,
                         "edited": row["edited"]})
    rotation = [dict(r) for r in conn.execute(
        "SELECT * FROM rotation_rules ORDER BY CASE category WHEN 'tidligvakt' THEN 0 "
        "WHEN 'mellomvakt' THEN 1 WHEN 'senvakt' THEN 2 WHEN 'nattevakt' THEN 3 ELSE 4 END")]
    for r in rotation:
        r["label"] = CATEGORY_LABELS.get(r["category"], r["category"])
    intensity = list(conn.execute(
        """SELECT i.*, f.name AS function_name FROM function_intensity i
           JOIN functions f ON f.function_id = i.function_id ORDER BY f.sort_order, i.start"""))
    return {"zones": zones, "functions": functions, "roles": service.ROTATION_ROLES, "settings": settings,
            "rotation": rotation, "intensity": intensity}


def save_roles(conn: sqlite3.Connection, form) -> str:
    """Form fields role_<function> = roterer | reserve | blir."""
    current = service.rotation_roles(conn)
    names = {r[0]: r[1] for r in conn.execute("SELECT function_id, name FROM functions")}
    wanted = {f: form.get(f"role_{f}", role) for f, role in current.items()}
    if any(r not in service.ROTATION_ROLES for r in wanted.values()):
        raise Invalid("Ukjent valg – last siden på nytt.")
    reserves = [f for f, r in wanted.items() if r == "reserve"]
    if len(reserves) > 1:
        raise Invalid("Bare én funksjon kan være reserve.")
    if any(r == "roterer" for r in wanted.values()) and not reserves:
        raise Invalid("Noen skal bytte, men ingen funksjon er reserve – velg én.")
    changed = []
    with conn:
        for f, role in wanted.items():
            if role == current[f]:
                continue
            conn.execute("INSERT INTO rotation_roles (function_id, role, edited) VALUES (?, ?, 1) "
                         "ON CONFLICT(function_id) DO UPDATE SET role = excluded.role, edited = 1", (f, role))
            changed.append(f"{names.get(f, f)}: {service.ROTATION_ROLES[role].lower()}")
        if changed:
            applog.log(conn, "regler", "Rullering endret: " + "; ".join(changed) + ".")
    return "Lagret: " + "; ".join(changed) + "." if changed else "Ingen endringer."


ANSVAR_RANKS = {"1": "Helst her", "2": "Ellers her", "": "–"}


def ansvar_model(conn: sqlite3.Connection) -> dict:
    posts = service.ansvar_posts(conn)
    groups = service.ansvar_groups(conn)
    ren = conn.execute("SELECT zone_id FROM functions WHERE COALESCE(lead_codes, '') <> '' LIMIT 1").fetchone()
    candidates = [{"function_id": r["function_id"], "name": r["name"], "rank": str(posts.get(r["function_id"], ""))}
                  for r in conn.execute("SELECT function_id, name FROM functions WHERE active = 'yes' AND zone_id = ? "
                                        "AND COALESCE(lead_codes, '') = '' AND staffing_mode <> 'adhoc' ORDER BY sort_order",
                                        (ren[0] if ren else "ren",))]
    return {"posts": candidates, "ranks": ANSVAR_RANKS,
            "groups": [{"category": c, "label": CATEGORY_LABELS.get(c, c), "on": c in groups}
                       for c in service.SHIFT_CATEGORY_ORDER]}


def save_ansvar(conn: sqlite3.Connection, form) -> str:
    """Where a holder who isn't the DK stands, and who may hold it (D147)."""
    model = ansvar_model(conn)
    posts = []
    for p in model["posts"]:
        rank = form.get(f"post_{p['function_id']}", p["rank"])
        if rank not in ANSVAR_RANKS:
            raise Invalid("Ukjent valg – last siden på nytt.")
        if rank:
            posts.append((p["function_id"], rank))
    if not posts:
        raise Invalid("Velg minst én funksjon ansvarsvakten kan stå på.")
    if not any(rank == "1" for _, rank in posts):
        raise Invalid("Velg hvor ansvarsvakten helst skal stå.")
    groups = [g["category"] for g in model["groups"] if form.get(f"group_{g['category']}")]
    if not groups:
        raise Invalid("Minst én vaktgruppe må kunne ha ansvarsvakten.")
    new_posts = ",".join(f"{f}={rank}" for f, rank in sorted(posts, key=lambda x: x[1]))
    new_groups = ",".join(groups)
    changed = []
    with conn:
        for key, value, text in (("ansvar_posts", new_posts, "hvor ansvarsvakten står"),
                                 ("ansvar_groups", new_groups, "hvem som kan ha ansvarsvakten")):
            if service.rule_setting(conn, key) != value:
                conn.execute("INSERT INTO rule_settings (key, value, edited) VALUES (?, ?, 1) "
                             "ON CONFLICT(key) DO UPDATE SET value = excluded.value, edited = 1", (key, value))
                changed.append(text)
        if changed:
            names = {r[0]: r[1] for r in conn.execute("SELECT function_id, name FROM functions")}
            detail = "; ".join(f"{names.get(f, f)} ({ANSVAR_RANKS[r].lower()})" for f, r in posts)
            who = ", ".join(CATEGORY_LABELS.get(c, c) for c in groups)
            applog.log(conn, "regler", f"Ansvarsvakt endret: står på {detail}; kan holdes av {who}.")
    return "Lagret: " + " og ".join(changed) + "." if changed else "Ingen endringer."


def save_rotation(conn: sqlite3.Connection, form) -> str:
    changed = []
    with conn:
        for row in conn.execute("SELECT * FROM rotation_rules").fetchall():
            raw = (form.get(f"time_{row['category']}") or "").strip()
            try:
                value = domain.parse_clock(raw).strftime("%H:%M") if raw else None
            except ValueError:
                raise Invalid(f"«{raw}» er ikke et klokkeslett ({row['category']}).") from None
            if value != row["rotation_time"]:
                conn.execute("UPDATE rotation_rules SET rotation_time = ?, edited = 1 "
                             "WHERE category = ?", (value, row["category"]))
                changed.append(f"{CATEGORY_LABELS.get(row['category'], row['category'])} "
                               f"{row['rotation_time'] or 'ingen'} → {value or 'ingen'}")
        if changed:
            applog.log(conn, "regler", "Rulleringstidspunkt endret: " + "; ".join(changed) + ".")
    return ("Rulleringstidspunktene er lagret: " + "; ".join(changed) + "."
            if changed else "Ingen endringer.")


def save_settings(conn: sqlite3.Connection, form) -> str:
    changed = []
    with conn:
        for key, (label, _, kind, low, high) in SETTINGS.items():
            raw = (form.get(key) or "").strip().replace(",", ".")
            if not raw:
                continue
            try:
                value = kind(float(raw))
            except ValueError:
                raise Invalid(f"{label}: «{raw}» er ikke et tall.") from None
            if not low <= value <= high:
                raise Invalid(f"{label}: må være mellom {low} og {high}.")
            if key == "intensity_ledger_window_days":
                from .hr_import import retention_days
                if value >= retention_days(conn):
                    raise Invalid(f"{label}: må være kortere enn hvor lenge data beholdes "
                                  f"({retention_days(conn)} dager, under Innstillinger).")
            row = conn.execute("SELECT value FROM planner_settings WHERE key = ?", (key,)).fetchone()
            if row is not None and float(row["value"]) != float(value):
                conn.execute("UPDATE planner_settings SET value = ?, edited = 1 WHERE key = ?",
                             (value, key))
                old = kind(row["value"])
                changed.append(f"{label} {old} → {value}")
        if changed:
            applog.log(conn, "regler", "Innstilling endret: " + "; ".join(changed) + ".")
    return ("Lagret: " + "; ".join(changed) + "." if changed else "Ingen endringer.")


def reset(conn: sqlite3.Connection) -> str:
    """Back to the seed's values for everything on this page."""
    with conn:
        conn.execute("UPDATE rotation_rules SET edited = 0")
        conn.execute("UPDATE planner_settings SET edited = 0")
        conn.execute("UPDATE rotation_roles SET edited = 0")
        conn.execute("UPDATE rule_settings SET edited = 0")
        from .workload import reset as reset_workload
        reset_workload(conn)
        conn.execute("DELETE FROM rotation_roles")
        importer.seed_rules(conn)
        from .contingency import reset as reset_contingency
        reset_contingency(conn)
        applog.log(conn, "regler", "Alle planregler satt tilbake til standard.")
    return "Alle planregler er satt tilbake til standard."
