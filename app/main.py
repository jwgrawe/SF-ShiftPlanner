"""SF-Planlegger web app (M2 in progress).

Run:  python run.py   (or python -m uvicorn app.main:app --reload)

Views (D2/D3/D23): /display (wall screen, portrait, published plans only),
/plan (manager: overview -> week -> day -> edit, generate/publish),
/import (the data the roster rests on: files, coverage, findings),
/admin (settings, job titles, learned codes, master data browser). PINs and absence registration come next;
until then the editing endpoints are open on the trusted machine (D25/D31).
Preview any moment with ?date=YYYY-MM-DD&time=HH:MM on /display.
"""
from __future__ import annotations

import contextvars
import datetime as dt
import json
import os
import sqlite3
import time as time_module
from urllib.parse import quote, urlencode
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import absences as absences_mod
from app import ansvar, applog, auth, checks, editor, optimiser, explain, plangrid, staffing, competency, contingency, db, domain, exposure, folder_check, hr_import, planner, printout, roster_changes, rulebook, rules, workload, service, shift_codes, winauth
from app.hr_export import Rejected

TZ = domain.TZ

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
# Browsers cache /static/app.css heuristically (it is served without a
# Cache-Control header), which would leave a pulled restyle invisible until a
# hard refresh. Stamping the URL with the file's mtime makes every change a
# new URL, so the browser fetches it.
_STATIC = Path(__file__).parent / "static"
TEMPLATES.env.globals["static_version"] = max(
    (int(p.stat().st_mtime) for p in _STATIC.glob("*.*")), default=0)
TEMPLATES.env.globals["is_demo"] = db.is_demo
TEMPLATES.env.globals["current_user"] = lambda: CURRENT_USER.get()
TEMPLATES.env.globals["access_open"] = lambda: not db.is_demo() and not _access_set_up()
TEMPLATES.env.globals["kind_label"] = hr_import.kind_label
# Where a notice from the import is dealt with, by its kind.
TEMPLATES.env.globals["finding_links"] = {
    "vakttid": ("/import/ukjente", "Angi tid"),
    "vaktkode": ("/admin/vaktkoder", "Vaktkoder"),
    "stilling": ("/admin/stillinger", "Stillinger"),
    "kompetanse": ("/admin/kompetanse", "Kompetanse"),
    "ukeplan": ("/import#dekning", "Dekning per uke"),
    "vakt": ("/import#utenfor", "Se vaktene"),
    "ukeplan_mangler": ("/import#dekning", "Dekning per uke"),
}
TEMPLATES.env.globals["folder_text"] = folder_check.describe


def _unknown_shift_count() -> int:
    """Open unknown-code days (D101), for the badge in the menu."""
    if db.is_demo():
        return 0
    try:
        conn = db.get_conn()
        try:
            db.init_schema(conn)
            return service.unknown_shift_count(conn, domain.operational_day(local_now()))
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - a badge must never break a page
        return 0


TEMPLATES.env.globals["unknown_shift_count"] = _unknown_shift_count

app = FastAPI(title="SF-Planlegger", docs_url=None, redoc_url=None)
app.mount(
    "/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static"
)


# --------------------------------------------------------------------------
# Login (D121). Middleware defined first runs innermost: the board lock
# (below) is checked before this gate.
CURRENT_USER: "contextvars.ContextVar[dict | None]" = contextvars.ContextVar("user", default=None)


def _access_set_up() -> bool:
    try:
        conn = db.get_conn()
        try:
            return auth.is_set_up(conn)
        finally:
            conn.close()
    except sqlite3.OperationalError:             # first start: tables not made yet
        return False


def _safe_next(target: str | None) -> str:
    target = target or "/"
    return target if target.startswith("/") and not target.startswith("//") else "/"


@app.middleware("http")
async def login_gate(request: Request, call_next):
    applog.CURRENT_USER.set(None)
    CURRENT_USER.set(None)
    if db.is_demo():                              # the demo needs no login
        CURRENT_USER.set(auth.DEMO_USER)
        applog.CURRENT_USER.set(auth.DEMO_USER["name"])
        return await call_next(request)
    user = auth.session_user(request.cookies.get(auth.SESSION_COOKIE))
    if user:
        CURRENT_USER.set(user)
        applog.CURRENT_USER.set(user["name"])
        return await call_next(request)
    path = request.url.path
    if auth.is_public(path) or not _access_set_up():
        return await call_next(request)
    if request.method == "GET":
        target = path + (f"?{request.url.query}" if request.url.query else "")
    else:                                         # a form after the session ran out: back to its page
        referer = request.headers.get("referer", "")
        target = "/" + referer.split("/", 3)[3] if referer.count("/") >= 3 else "/"
    return RedirectResponse(f"/logginn?neste={quote(_safe_next(target))}", status_code=303)


def _login_page(request: Request, state: str, message: str = "", status: int = 200,
                headers: dict | None = None, neste: str = "/"):
    return TEMPLATES.TemplateResponse(request, "login.html", {"state": state, "message": message,
                                      "neste": neste}, status_code=status, headers=headers)


@app.get("/logginn", response_class=HTMLResponse)
async def login_page(request: Request, neste: str | None = None):
    """Single sign-on with the Windows login (or the app's Windows user,
    method «prosess»); then a session cookie for this browser."""
    neste = _safe_next(neste)
    if db.is_demo():
        return RedirectResponse(neste, status_code=303)
    conn = get_conn()
    try:
        if not auth.is_set_up(conn):
            return _login_page(request, "ikke_oppsatt", neste=neste)
        if auth.method(conn) == "prosess":
            token, message = auth.login(conn, auth.process_account())
            out = None
        else:
            header = request.headers.get("authorization", "")
            if not header.lower().startswith("negotiate "):
                # Ask the browser to prove the Windows login. A browser that
                # does so never shows this page; one that doesn't, does.
                return _login_page(request, "venter", status=401, neste=neste,
                                   headers={"WWW-Authenticate": "Negotiate"})
            client = request.client
            try:
                done, out, user = winauth.handshakes().step(
                    (client.host, client.port) if client else ("?", 0), header[len("negotiate "):])
            except winauth.AuthError as error:
                return _login_page(request, "feil", str(error), status=403, neste=neste)
            if not done:
                return _login_page(request, "venter", status=401, neste=neste,
                                   headers={"WWW-Authenticate": f"Negotiate {out}" if out else "Negotiate"})
            token, message = auth.login(conn, user)
    finally:
        conn.close()
    if token is None:
        return _login_page(request, "nekt", message, status=403, neste=neste)
    response = RedirectResponse(neste, status_code=303)
    if out:
        response.headers["WWW-Authenticate"] = f"Negotiate {out}"
    response.set_cookie(auth.SESSION_COOKIE, token, httponly=True, samesite="strict")
    return response


@app.get("/loggut", response_class=HTMLResponse)
def logout(request: Request):
    user = auth.session_user(request.cookies.get(auth.SESSION_COOKIE))
    auth.end_session(request.cookies.get(auth.SESSION_COOKIE))
    if user:
        applog.CURRENT_USER.set(user["name"])
        conn = get_conn()
        try:
            applog.write(conn, "tilgang", f"{user['name']} logget ut.")
        finally:
            conn.close()
    response = _login_page(request, "utlogget")
    response.delete_cookie(auth.SESSION_COOKIE)
    return response


@app.get("/rot", response_class=HTMLResponse)
def root_mode(request: Request, nokkel: str | None = None):
    """The one-time key from `python run.py --rotadmin` → this browser is root."""
    token = auth.use_root_key(nokkel)
    if token is None:
        return _login_page(request, "rot_feil", status=403)
    applog.CURRENT_USER.set(auth.ROOT_USER["name"])
    conn = get_conn()
    try:
        applog.write(conn, "tilgang", "Rotmodus åpnet (python run.py --rotadmin).")
    finally:
        conn.close()
    response = RedirectResponse("/admin/tilgang", status_code=303)
    response.set_cookie(auth.SESSION_COOKIE, token, httponly=True, samesite="strict")
    return response


# --------------------------------------------------------------------------
# The board window (D120): a browser that opened /tavle is «the board» and is
# only ever shown the board – whatever is clicked or typed there. The admin
# browser never has this cookie (the kiosk window has its own profile).
BOARD_COOKIE = "sf_tavle"


def _board_path(path: str) -> bool:
    return path == "/display" or path.startswith("/static/") or path.startswith("/tavle")


@app.middleware("http")
async def board_lock(request: Request, call_next):
    if request.cookies.get(BOARD_COOKIE) == "1" and not _board_path(request.url.path):
        return RedirectResponse("/display", status_code=303)
    return await call_next(request)


@app.get("/tavle")
def board_mode():
    """Make this browser the board (the kiosk window opens this)."""
    response = RedirectResponse("/display", status_code=303)
    response.set_cookie(BOARD_COOKIE, "1", max_age=10 * 365 * 24 * 3600, httponly=True, samesite="strict")
    return response


@app.get("/tavle/av")
def board_mode_off():
    """Undo /tavle in a browser that got it by mistake."""
    response = RedirectResponse("/", status_code=303)
    response.delete_cookie(BOARD_COOKIE)
    return response


def get_conn(refresh: bool = False):
    """A connection; with refresh=True, new files in data/import/ are picked
    up first (at most every 30 s, D91) — so pages stay current by themselves."""
    conn = db.get_conn()
    db.init_schema(conn)
    if refresh:
        hr_import.refresh(conn)
    return conn


def local_now() -> dt.datetime:
    return domain.local_now()


def resolve_now(date: str | None, time: str | None) -> dt.datetime:
    now = local_now()
    if date:
        parsed_time = domain.parse_time(time) if time else now.time()
        return dt.datetime.combine(dt.date.fromisoformat(date), parsed_time)
    if time:
        return dt.datetime.combine(now.date(), domain.parse_time(time))
    return now


@app.get("/", response_class=HTMLResponse)
def today_page(request: Request):
    """The manager's morning page: today's state, what needs attention, and
    the way into the coming weeks."""
    now = local_now()
    conn = get_conn(refresh=True)
    try:
        today = domain.operational_day(now)
        horizon = []
        for offset in range(3):
            date = today + dt.timedelta(days=offset)
            status = service.day_status(conn, date)
            status["checks"] = checks.day_checks(conn, date)
            horizon.append(status)
        model = {
            "now": now,
            "today": today,
            "tomorrow": today + dt.timedelta(days=1),
            "horizon": horizon,
            "weeks": service.build_overview_model(conn, today, n_weeks=3)["weeks"],
            "display": service.build_display_model(conn, now),
            "absences": absences_mod.day_absences(conn, today),
            "import_findings": [] if db.is_demo() else service.import_findings(conn),
        }
    finally:
        conn.close()
    return TEMPLATES.TemplateResponse(request, "today.html", model)


@app.get("/display", response_class=HTMLResponse)
def display(request: Request, date: str | None = None, time: str | None = None,
            tema: str | None = None):
    """The wall board. The palette comes from the admin setting; `tema=lys`
    or `tema=mork` overrides it for a one-off preview (D69)."""
    now = resolve_now(date, time)
    conn = get_conn(refresh=True)
    try:
        model = service.build_display_model(conn, now)
        stored = service.get_setting(conn, "display_theme", "mork")
    finally:
        conn.close()
    model["preview"] = bool(date or time)
    model["theme"] = tema if tema in ("lys", "mork") else stored
    return TEMPLATES.TemplateResponse(request, "display.html", model)


# ---------------------------------------------------------------------------
# Planning (manager)

@app.get("/plan", response_class=HTMLResponse)
def plan_overview(request: Request):
    conn = get_conn(refresh=True)
    try:
        model = service.build_overview_model(conn, local_now().date())
    finally:
        conn.close()
    return TEMPLATES.TemplateResponse(request, "plan_overview.html", model)


@app.get("/plan/uke", response_class=HTMLResponse)
def plan_week(request: Request, start: str):
    monday = service.monday_of(dt.date.fromisoformat(start))
    conn = get_conn()
    try:
        model = service.build_week_model(conn, monday)
        # The same count as the menu and «Vakter uten tid» (R25): from today on;
        # earlier days of the week are mentioned apart, with their own link.
        model["missing"] = service.missing_times(conn, domain.operational_today(), monday,
                                                 monday + dt.timedelta(days=6))
        model["fleksibel"] = service.fleksibel_people(conn, monday, 7)
    finally:
        conn.close()
    return TEMPLATES.TemplateResponse(request, "plan_week.html", model)


@app.get("/plan/utskrift", response_class=HTMLResponse)
def plan_print(request: Request, fra: str | None = None, dager: int = 1, skriv: int = 0,
               tilbake: str | None = None, ark: str = "a3"):
    """The daily plan to hang up (D123/D134): one landscape sheet per day, A3 or A4."""
    try:
        first = dt.date.fromisoformat(fra) if fra else domain.operational_day(local_now())
    except ValueError:
        first = domain.operational_day(local_now())
    conn = get_conn()
    try:
        sheets = printout.sheets(conn, first, dager)
    finally:
        conn.close()
    paper = "a4" if ark == "a4" else "a3"
    back = _safe_next(tilbake or f"/plan/dag?date={first}")
    links = {k: "/plan/utskrift?" + urlencode({"fra": first.isoformat(), "dager": dager, "ark": k, "tilbake": back})
             for k in ("a3", "a4")}
    return TEMPLATES.TemplateResponse(request, "print.html", {
        "sheets": sheets, "printed_at": local_now(), "autoprint": bool(skriv),
        "paper": paper, "paper_links": links, "back": back})


@app.get("/plan/dag", response_class=HTMLResponse)
def plan_day(request: Request, date: str, visning: str | None = None,
             feil: str | None = None):
    """A day's plan. By default the editor (the day as the printed grid, D135),
    with absences below it (R29); «Tidslinje» and «Tidsblokker» as before."""
    plan_date = dt.date.fromisoformat(date)
    conn = get_conn()
    try:
        model = service.build_day_model(conn, plan_date)
        model["checks"] = checks.day_checks(conn, plan_date)
        model["absences"] = absences_mod.day_absences(conn, plan_date)
        model["employee_options"] = service.employee_options(conn, plan_date)
        model["ansvar"] = ansvar.stored(conn, plan_date)
        model["crew"] = service.unplaced_crew(conn, plan_date)
        model["fleksibel"] = service.fleksibel_people(conn, plan_date)
        if visning not in ("tidslinje", "blokker"):
            visning = None
            model.update(_grid_model(conn, plan_date))
    finally:
        conn.close()
    model["prev_date"] = (plan_date - dt.timedelta(days=1)).isoformat()
    model["next_date"] = (plan_date + dt.timedelta(days=1)).isoformat()
    model["visning"] = visning
    model["is_today"] = plan_date == domain.operational_day(local_now())
    model["today_date"] = domain.operational_day(local_now())
    model["feil"] = feil
    return TEMPLATES.TemplateResponse(request, "plan_day.html", model)


def _grid_model(conn, plan_date: dt.date) -> dict:
    """The plan editor (D135): the day grid plus what only managers see."""
    grid = plangrid.build(conn, plan_date)
    status = service.day_status(conn, plan_date)
    shifts = planner.day_shifts(conn, plan_date)
    names = {r[0]: r[1] for r in conn.execute("SELECT employee_id, display_name FROM employees")}
    return {
        "g": grid, "x": editor.editor_extras(conn, plan_date, grid),
        "plan_date": plan_date, "weekday": service.WEEKDAYS_NB[plan_date.weekday()],
        "status": status["status"], "checks": checks.day_checks(conn, plan_date),
        "undo": editor.last_edit(conn, plan_date),
        "has_roster": bool(planner.day_roster(conn, plan_date)),
        "is_today": plan_date == domain.operational_day(local_now()),
        # who can be reported away, with their hours (R29/E8)
        "away_people": sorted(({"employee_id": e, "name": names.get(e, e), "start": s["start"], "end": s["end"]}
                               for e, s in shifts.items()), key=lambda p: p["name"].lower()),
        "away": absences_mod.day_absences(conn, plan_date),
        "extra_people": editor.extra_people(conn, plan_date),
        "no_optimiser": planner.ENGINE == "optimal" and not optimiser.available(),
        "utposts": [{"id": f["function_id"], "name": f["name"]} for f in planner.utposts(conn)],
        "summary": _plan_summary(conn, plan_date),
        # ansvarsvakt chosen by hand in the editor (R33: the reset is only offered then)
        "ansvar_manual": [r[0] for r in conn.execute(
            "SELECT DISTINCT e.display_name FROM ansvar_assignments a JOIN employees e USING (employee_id) "
            "WHERE a.plan_date = ? AND a.locked = 1 ORDER BY e.display_name", (plan_date.isoformat(),))],
    }


def _plan_summary(conn, plan_date: dt.date) -> dict | None:
    try:
        return explain.summary(conn, plan_date)
    except Exception as error:                       # a summary must never break the editor
        applog.write(conn, "plan", f"Plan {plan_date:%d.%m.%Y}: oppsummeringen feilet – {type(error).__name__}: {error}")
        return None


@app.get("/plan/dag/hvorfor")
def plan_why(date: str, ansatt: str):
    """«Hvorfor?» (D149): why one person stands where they do – managers only (JSON)."""
    conn = get_conn()
    try:
        return JSONResponse(explain.person(conn, dt.date.fromisoformat(date), ansatt))
    except Exception as error:
        return JSONResponse({"name": "", "hours": "", "lines": [
            {"text": f"Kunne ikke forklare plasseringen ({type(error).__name__}).", "rule": None, "title": None}]})
    finally:
        conn.close()


@app.get("/plan/dag/rutenett")
def plan_grid(date: str):
    """The editor is the day view now (R29)."""
    return RedirectResponse(f"/plan/dag?date={dt.date.fromisoformat(date)}", status_code=303)


@app.post("/plan/dag/rutenett/endre")
async def plan_grid_change(request: Request):
    """One change from the editor; answers with the redrawn editor (JSON)."""
    form = await request.form()
    plan_date = dt.date.fromisoformat(str(form["date"]))
    op = str(form.get("op", ""))
    who, other = str(form.get("ansatt", "")), str(form.get("med", ""))
    conn = get_conn()
    try:
        ok = True
        try:
            if op == "flytt":
                message = editor.move(conn, plan_date, who, str(form.get("kolonne", "")), str(form.get("rad", "")),
                                      whole=form.get("hele") == "1")
            elif op == "bytt":
                message = editor.swap(conn, plan_date, who, other)
            elif op == "ansvar":
                message = editor.set_ansvar(conn, plan_date, who)
            elif op == "ansvar-forslag":
                message = editor.reset_ansvar(conn, plan_date)
            elif op in ("laas", "laas-opp"):
                message = editor.set_lock(conn, plan_date, who, op == "laas")
            elif op == "forslag":
                message = editor.repropose(conn, plan_date)
            elif op == "forslag-alt":
                message = editor.repropose(conn, plan_date, fresh=True)
            elif op == "fravaer":
                message = editor.register_absence(conn, plan_date, who, str(form.get("fra", "")).strip() or None,
                                                  str(form.get("til", "")).strip() or None)
            elif op == "ekstra":
                message = editor.add_extra(conn, plan_date, str(form.get("ansatt", "")).strip(),
                                           str(form.get("fornavn", "")), str(form.get("etternavn", "")),
                                           form.get("vikar") == "1", str(form.get("fra", "")), str(form.get("til", "")))
            elif op == "utpost":
                message = editor.place_utpost(conn, plan_date, who, str(form.get("rad", "")).strip())
            elif op == "tilkalling":
                message = editor.set_oncall(conn, plan_date, who, str(form.get("utpost", "")).strip())
            elif op == "fravaer-fjern":
                message = editor.remove_absence(conn, plan_date, int(str(form.get("fravaer", "0")) or 0))
            elif op == "angre":
                message = f"Angret: {editor.undo(conn, plan_date).rstrip('.')}."
            else:
                raise editor.EditError("Ukjent endring.")
            applog.write(conn, "plan", f"Plan {plan_date:%d.%m.%Y} (rutenett): {message}")
        except editor.EditError as error:
            ok, message = False, str(error)
        except Exception as error:                   # show it, don't crash the page
            import traceback
            traceback.print_exc()
            if conn.in_transaction:
                conn.rollback()
            ok, message = False, f"Noe gikk galt ({type(error).__name__}: {error}). Ingenting er endret – send gjerne feilen videre."
            applog.write(conn, "plan", f"Plan {plan_date:%d.%m.%Y} (rutenett): feil – {type(error).__name__}: {error}")
        model = _grid_model(conn, plan_date)
    finally:
        conn.close()
    html = TEMPLATES.get_template("_plan_editor.html").render(model)
    return JSONResponse({"ok": ok, "message": message, "html": html})


@app.post("/plan/generer")
async def plan_generate(request: Request):
    form = await request.form()
    start = dt.date.fromisoformat(str(form["start"]))
    days = int(str(form.get("days", "7")))
    conn = get_conn()
    failed = []
    try:
        made = []
        for offset in range(days):
            date = start + dt.timedelta(days=offset)
            if planner.day_roster(conn, date):
                try:
                    planner.suggest_day(conn, date)
                    made.append(date)
                except Exception as error:          # one bad day must not stop the week
                    import traceback
                    traceback.print_exc()
                    if conn.in_transaction:
                        conn.rollback()
                    failed.append(date)
                    applog.write(conn, "plan", f"Forslag for {date:%d.%m.%Y} feilet: {type(error).__name__}: {error}")
        if made:
            applog.write(conn, "plan", f"Forslag laget for {made[0]:%d.%m.%Y}"
                                       f"{f'–{made[-1]:%d.%m.%Y}' if len(made) > 1 else ''}.")
    finally:
        conn.close()
    target = str(form.get("back", f"/plan/uke?start={service.monday_of(start)}"))
    if failed:
        return back(target, "Kunne ikke lage forslag for " + ", ".join(f"{d:%d.%m}" for d in failed)
                    + ". Feilen står i terminalvinduet og i loggen (Administrasjon) – send den gjerne videre.")
    return RedirectResponse(target, status_code=303)


@app.post("/plan/publiser")
async def plan_publish(request: Request):
    form = await request.form()
    start = dt.date.fromisoformat(str(form["start"]))
    days = int(str(form.get("days", "1")))
    conn = get_conn()
    try:
        with conn:
            for offset in range(days):
                conn.execute(
                    "UPDATE plan_days SET status = 'published' WHERE plan_date = ?",
                    ((start + dt.timedelta(days=offset)).isoformat(),),
                )
            applog.log(conn, "plan", f"Publisert: {start:%d.%m.%Y}"
                                     f"{f' + {days - 1} dager' if days > 1 else ''}.")
    finally:
        conn.close()
    target = str(form.get("back", f"/plan/dag?date={start}"))
    return RedirectResponse(target, status_code=303)


@app.post("/plan/avpubliser")
async def plan_unpublish(request: Request):
    """Take a day off the wall display again, back to draft (D68)."""
    form = await request.form()
    plan_date = dt.date.fromisoformat(str(form["date"]))
    conn = get_conn()
    try:
        with conn:
            conn.execute(
                "UPDATE plan_days SET status = 'draft' WHERE plan_date = ? AND status = 'published'",
                (plan_date.isoformat(),),
            )
            applog.log(conn, "plan", f"Avpublisert: {plan_date:%d.%m.%Y}.")
    finally:
        conn.close()
    return RedirectResponse(str(form.get("back", f"/plan/dag?date={plan_date}")), status_code=303)


@app.post("/plan/dag/slett")
async def plan_delete(request: Request):
    """Delete a draft day outright, locked rows included (D68). A published
    plan must be unpublished first — checked here, not just hidden in the UI."""
    form = await request.form()
    plan_date = dt.date.fromisoformat(str(form["date"]))
    conn = get_conn()
    try:
        plan = conn.execute(
            "SELECT status FROM plan_days WHERE plan_date = ?", (plan_date.isoformat(),)
        ).fetchone()
        if plan is not None and plan["status"] == "published":
            return RedirectResponse(
                f"/plan/dag?date={plan_date}&feil=publisert", status_code=303)
        with conn:
            conn.execute("DELETE FROM assignments WHERE plan_date = ?", (plan_date.isoformat(),))
            conn.execute("DELETE FROM ansvar_assignments WHERE plan_date = ?", (plan_date.isoformat(),))
            conn.execute("DELETE FROM oncall WHERE plan_date = ?", (plan_date.isoformat(),))
            conn.execute("DELETE FROM plan_edits WHERE plan_date = ?", (plan_date.isoformat(),))
            conn.execute("DELETE FROM plan_days WHERE plan_date = ?", (plan_date.isoformat(),))
            applog.log(conn, "plan", f"Utkast slettet: {plan_date:%d.%m.%Y}.")
    finally:
        conn.close()
    return RedirectResponse(f"/plan/dag?date={plan_date}", status_code=303)


@app.post("/plan/dag/info")
async def plan_day_info(request: Request):
    form = await request.form()
    plan_date = dt.date.fromisoformat(str(form["date"]))
    conn = get_conn()
    try:
        service.set_day_info(conn, plan_date, str(form.get("info", "")))
        applog.write(conn, "plan", f"«Diverse info» for {plan_date:%d.%m.%Y} oppdatert.")
    finally:
        conn.close()
    return RedirectResponse(f"/plan/dag?date={plan_date}", status_code=303)


@app.post("/plan/dag/laas-opp")
async def plan_unlock(request: Request):
    form = await request.form()
    plan_date = dt.date.fromisoformat(str(form["date"]))
    conn = get_conn()
    try:
        with conn:
            conn.execute(
                "UPDATE assignments SET locked = 0 WHERE plan_date = ?",
                (plan_date.isoformat(),),
            )
            applog.log(conn, "plan", f"Alle rader låst opp: {plan_date:%d.%m.%Y}.")
    finally:
        conn.close()
    return RedirectResponse(f"/plan/dag?date={plan_date}", status_code=303)


@app.get("/plan/ansatt", response_class=HTMLResponse)
def plan_person(request: Request, id: str, fra: str | None = None):
    """One employee's period. Shows placements and heavy-work exposure —
    never preferences or fritak, which are admin-only (D32/D11)."""
    anchor = dt.date.fromisoformat(fra) if fra else local_now().date()
    first = service.monday_of(anchor) - dt.timedelta(days=7)
    last = first + dt.timedelta(days=27)
    conn = get_conn()
    try:
        model = service.build_person_model(conn, id, first, last)
        if model is None:
            return HTMLResponse("Ukjent ansatt", status_code=404)
        model["heavy_hours"] = checks.intensity_hours(conn, id, first, last)
        model["worked_hours"] = exposure.worked(conn, first, last).get(id, 0.0)
        model["heavy_week"] = checks.week_heavy_counts(
            conn, service.monday_of(anchor)).get(id, 0)
        settings = {row["key"]: row["value"] for row in conn.execute(
            "SELECT key, value FROM planner_settings")}
    finally:
        conn.close()
    model["heavy_cap"] = int(settings.get("heavy_occurrence_hard_cap_per_week", 3))
    model["heavy_target"] = int(settings.get("heavy_occurrence_target_per_week", 1))
    model["anchor"] = anchor
    return TEMPLATES.TemplateResponse(request, "person.html", model)


@app.post("/fravaer/ny")
async def absence_add(request: Request):
    form = await request.form()
    plan_date = dt.date.fromisoformat(str(form["date"]))
    conn = get_conn()
    try:
        try:                       # the same path as the editor's (R29): trims, moves the ansvarsvakt on, undoable
            editor.register_absence(conn, plan_date, str(form["employee_id"]),
                                    str(form.get("start", "")) or None, str(form.get("end", "")) or None)
        except editor.EditError:
            pass
        who = conn.execute("SELECT display_name FROM employees WHERE employee_id = ?",
                           (str(form["employee_id"]),)).fetchone()
        applog.write(conn, "fravaer", f"Fravær registrert: {who[0] if who else form['employee_id']} "
                                      f"{plan_date:%d.%m.%Y}.")
    finally:
        conn.close()
    return RedirectResponse(str(form.get("back", f"/plan/dag?date={plan_date}")), status_code=303)


@app.post("/fravaer/slett")
async def absence_delete(request: Request):
    form = await request.form()
    conn = get_conn()
    try:
        absences_mod.remove(conn, int(str(form["absence_id"])))
        applog.write(conn, "fravaer", f"Fravær fjernet (nr. {form['absence_id']}).")
    finally:
        conn.close()
    return RedirectResponse(str(form.get("back", "/")), status_code=303)


# ---------------------------------------------------------------------------
# Admin

def admin_page(request: Request, conn, tab: str, template: str, model: dict):
    """Shared frame for the Administrasjon tabs (D96)."""
    model.update({
        "tab": tab,
        "melding": request.query_params.get("melding"),
        "badge_positions": conn.execute(
            "SELECT COUNT(*) FROM positions WHERE rule = 'uavklart'").fetchone()[0],
        "badge_competency": competency.attention(conn),
        "badge_codes": shift_codes.attention(conn, local_now().date()),
    })
    return TEMPLATES.TemplateResponse(request, template, model)


def back(url: str, message: str | None = None) -> RedirectResponse:
    if message:
        anchor = ""
        if "#" in url:
            url, anchor = url.split("#", 1)
            anchor = "#" + anchor
        url = f"{url}{'&' if '?' in url else '?'}melding={quote(message)}{anchor}"
    return RedirectResponse(url, status_code=303)


@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request):
    conn = get_conn()
    try:
        return admin_page(request, conn, "innstillinger", "admin_settings.html", {
            "display_theme": service.get_setting(conn, "display_theme", "mork"),
            "retention": hr_import.retention_days(conn),
            "log": applog.entries(conn, limit=300),
        })
    finally:
        conn.close()


@app.get("/admin/stillinger", response_class=HTMLResponse)
def admin_positions_page(request: Request):
    conn = get_conn(refresh=True)
    try:
        functions = list(conn.execute(
            "SELECT * FROM functions WHERE active = 'yes' ORDER BY sort_order"))
        return admin_page(request, conn, "stillinger", "admin_positions.html", {
            "positions": service.positions_model(conn), "all_functions": functions,
            "log": applog.entries(conn, "stilling"),
        })
    finally:
        conn.close()


@app.get("/admin/kompetanse", response_class=HTMLResponse)
def admin_competency(request: Request):
    conn = get_conn(refresh=True)
    try:
        model = competency.matrix(conn)
        model["pending_imports"] = competency.pending_imports(conn)
        model["log"] = applog.entries(conn, "kompetanse")
        return admin_page(request, conn, "kompetanse", "admin_competency.html", model)
    finally:
        conn.close()


@app.post("/admin/kompetanse/lagre")
async def admin_competency_save(request: Request):
    form = await request.form()
    try:
        changes = json.loads(str(form.get("changes", "[]")))
    except json.JSONDecodeError:
        changes = []
    conn = get_conn()
    try:
        applied, conflicts = competency.apply_changes(conn, changes if isinstance(changes, list) else [])
        if applied and not db.is_demo():
            hr_import.rebuild(conn)
    finally:
        conn.close()
    message = f"{applied} endring{'er' if applied != 1 else ''} lagret."
    if conflicts:
        message += " " + " ".join(conflicts[:3]) + (" …" if len(conflicts) > 3 else "")
    return back("/admin/kompetanse", message)


@app.post("/import/ukeplan-stemmer")
async def coverage_confirm(request: Request):
    """«Ukeplanen stemmer» (D128): the people missing from a week's ukeplan
    really aren't working – quiet the notice for this export of the week."""
    form = await request.form()
    target = _safe_next(str(form.get("back", "/import")))
    try:
        week = dt.date.fromisoformat(str(form.get("week", ""))).isoformat()
    except ValueError:
        return back(target, "Ukjent uke.")
    conn = get_conn()
    try:
        undo = form.get("angre") == "1"
        with conn:
            if undo:
                conn.execute("DELETE FROM coverage_acks WHERE week = ?", (week,))
                text = f"Uke {dt.date.fromisoformat(week).isocalendar().week}: «ukeplanen stemmer» er angret."
            else:
                row = conn.execute("SELECT exported_at FROM import_files WHERE kind = 'ajourhold' "
                                   "AND status = 'active' AND first_date = ? ORDER BY exported_at DESC LIMIT 1",
                                   (week,)).fetchone()
                if row is None:
                    return back(target, "Fant ingen ukeplan for uken.")
                user = CURRENT_USER.get() or {}
                conn.execute(
                    "INSERT INTO coverage_acks (week, exported, missing, at, who) VALUES (?, ?, NULL, ?, ?) "
                    "ON CONFLICT(week) DO UPDATE SET exported = excluded.exported, missing = NULL, "
                    "at = excluded.at, who = excluded.who",
                    (week, row["exported_at"], local_now().isoformat(timespec="seconds"), user.get("name")))
                text = (f"Uke {dt.date.fromisoformat(week).isocalendar().week}: ukeplanen er bekreftet riktig – "
                        "de som mangler i ukeplanen, regnes som ikke på jobb.")
            applog.log(conn, "import", text)
        hr_import.rebuild(conn)
    finally:
        conn.close()
    return back(target, text)


@app.post("/admin/kompetanse/fjern")
async def admin_competency_remove(request: Request):
    form = await request.form()
    conn = get_conn()
    try:
        competency.remove_person(conn, str(form["key"]))
        if not db.is_demo():
            hr_import.rebuild(conn)
    finally:
        conn.close()
    return back("/admin/kompetanse", "Kompetansen er fjernet.")


@app.post("/admin/kompetanse/last-opp")
async def admin_competency_upload(request: Request):
    form = await request.form()
    upload = form.get("fil")
    name = Path(getattr(upload, "filename", "") or "").name
    if not name.lower().endswith((".xlsx", ".csv")):
        return back("/admin/kompetanse", "Velg en Excel-fil (.xlsx) eller en CSV-fil (.csv).")
    raw = await upload.read()
    conn = get_conn()
    try:
        with conn:
            import_id = competency.stage(conn, name, raw)
    except Rejected as exc:
        return back("/admin/kompetanse", "Filen kan ikke leses: " + " ".join(exc.reasons))
    finally:
        conn.close()
    return RedirectResponse(f"/admin/kompetanse/import/{import_id}", status_code=303)


@app.get("/admin/kompetanse/import/{import_id}", response_class=HTMLResponse)
def admin_competency_review(request: Request, import_id: int):
    conn = get_conn()
    try:
        try:
            model = competency.review(conn, import_id)
        except KeyError:
            return back("/admin/kompetanse", "Fant ikke importen.")
        model["words"] = competency.WORDS
        model["feil"] = request.query_params.getlist("feil")
        return admin_page(request, conn, "kompetanse", "competency_review.html", model)
    finally:
        conn.close()


@app.post("/admin/kompetanse/import/{import_id}/koble")
async def admin_competency_link(request: Request, import_id: int):
    form = await request.form()
    choices = {}
    for key in [k for k in form.keys() if k.startswith("alias_")]:
        index = key.split("_", 1)[1]
        choices[str(form[key])] = str(form.get(f"target_{index}", ""))
    conn = get_conn()
    try:
        problems = competency.save_links(conn, choices)
    finally:
        conn.close()
    url = f"/admin/kompetanse/import/{import_id}"
    if problems:
        url += "?" + "&".join(f"feil={quote(p)}" for p in problems)
    return RedirectResponse(url, status_code=303)


@app.post("/admin/kompetanse/import/{import_id}/bruk")
async def admin_competency_apply(request: Request, import_id: int):
    form = await request.form()
    conn = get_conn()
    try:
        written = competency.apply_import(conn, import_id, bool(form.get("overskriv_konflikter")))
        if not db.is_demo():
            hr_import.rebuild(conn)
    finally:
        conn.close()
    return back("/admin/kompetanse", f"Importen er tatt i bruk – {written} celler oppdatert.")


@app.post("/admin/kompetanse/import/{import_id}/forkast")
async def admin_competency_discard(request: Request, import_id: int):
    conn = get_conn()
    try:
        competency.discard_import(conn, import_id)
        if not db.is_demo():
            hr_import.rebuild(conn)
    finally:
        conn.close()
    return back("/admin/kompetanse", "Filen er forkastet – ingenting ble endret.")


@app.get("/admin/kompetanse/skjema.xlsx")
def admin_competency_form():
    conn = get_conn()
    try:
        data = competency.build_form(conn)
    finally:
        conn.close()
    stamp = local_now().strftime("%Y%m%d")
    return Response(
        data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="Kompetanse_utfylling_{stamp}.xlsx"'})


@app.get("/admin/vaktkoder", response_class=HTMLResponse)
def admin_codes(request: Request):
    conn = get_conn(refresh=True)
    try:
        model = shift_codes.overview(conn, local_now().date())
        model.update({
            "kinds": shift_codes.KINDS,
            "kind_help": shift_codes.KIND_HELP,
            "categories": service.SHIFT_CATEGORY_ORDER,
            "category_labels": service.SHIFT_CATEGORY_LABELS,
            "log": applog.entries(conn, "vaktkode"),
        })
        return admin_page(request, conn, "vaktkoder", "admin_codes.html", model)
    finally:
        conn.close()


def _codes_action(action) -> RedirectResponse:
    """Run one change to the shift-code list, rebuild the roster (real mode)
    and go back with the outcome."""
    conn = get_conn()
    try:
        try:
            message = action(conn)
        except shift_codes.Invalid as error:
            return back("/admin/vaktkoder", f"Ikke lagret: {error}")
        if not db.is_demo():
            hr_import.rebuild(conn)
    finally:
        conn.close()
    return back("/admin/vaktkoder", message)


@app.post("/admin/vaktkoder/lagre")
async def admin_codes_save(request: Request):
    form = {k: str(v) for k, v in (await request.form()).items()}
    return _codes_action(lambda conn: shift_codes.save(conn, form))


@app.post("/admin/vaktkoder/bekreft")
async def admin_codes_confirm(request: Request):
    codes = [str(c) for c in (await request.form()).getlist("code")]
    return _codes_action(lambda conn: f"{shift_codes.confirm(conn, codes)} vaktkode(r) bekreftet.")


@app.post("/admin/vaktkoder/bruk-turnus")
async def admin_codes_use_turnus(request: Request):
    code = str((await request.form()).get("code", ""))
    return _codes_action(lambda conn: shift_codes.use_turnus_time(conn, code))


@app.post("/admin/vaktkoder/behold")
async def admin_codes_keep(request: Request):
    code = str((await request.form()).get("code", ""))
    return _codes_action(lambda conn: shift_codes.keep_app_time(conn, code))


@app.post("/admin/vaktkoder/fjern")
async def admin_codes_delete(request: Request):
    code = str((await request.form()).get("code", ""))
    return _codes_action(lambda conn: shift_codes.delete(conn, code))


@app.post("/admin/vaktkoder/gjenopprett")
async def admin_codes_restore(request: Request):
    code = str((await request.form()).get("code", ""))
    return _codes_action(lambda conn: shift_codes.restore(conn, code))


@app.get("/admin/vaktkoder.csv")
def admin_codes_csv():
    conn = get_conn()
    try:
        data = shift_codes.export_csv(conn)
    finally:
        conn.close()
    stamp = local_now().strftime("%Y%m%d")
    return Response(data, media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="Vaktkoder_{stamp}.csv"'})


@app.get("/admin/bemanning", response_class=HTMLResponse)
def admin_staffing(request: Request):
    conn = get_conn()
    try:
        model = staffing.model(conn)
        model["log"] = [e for e in applog.entries(conn, "regler")
                        if e["text"].startswith(("Grunnbemanning", "Bemanning", "Vaktgruppe"))]
        return admin_page(request, conn, "bemanning", "admin_staffing.html", model)
    finally:
        conn.close()


@app.post("/admin/bemanning/antall")
async def admin_staffing_numbers(request: Request):
    form = await request.form()
    try:
        changes = json.loads(str(form.get("changes", "[]")))
    except ValueError:
        changes = None
    conn = get_conn()
    try:
        message = staffing.save_numbers(conn, changes if isinstance(changes, list) else [])
    except staffing.Invalid as error:
        message = f"Ikke lagret: {error}"
    finally:
        conn.close()
    return back("/admin/bemanning#antall", message)


@app.post("/admin/bemanning/bemanningsmate")
async def admin_staffing_modes(request: Request):
    form = await request.form()
    conn = get_conn()
    try:
        message = staffing.save_function_modes(conn, form)
    except staffing.Invalid as error:
        message = f"Ikke lagret: {error}"
    finally:
        conn.close()
    return back("/admin/bemanning#bemanningsmate", message)


@app.post("/admin/bemanning/bord")
async def admin_staffing_tables(request: Request):
    form = await request.form()
    conn = get_conn()
    try:
        message = staffing.save_worktables(conn, form)
    except staffing.Invalid as error:
        message = f"Ikke lagret: {error}"
    finally:
        conn.close()
    return back("/admin/bemanning#bord", message)


@app.post("/admin/bemanning/standard")
async def admin_staffing_reset(request: Request):
    conn = get_conn()
    try:
        message = staffing.reset(conn)
    finally:
        conn.close()
    return back("/admin/bemanning", message)


@app.get("/admin/regler", response_class=HTMLResponse)
def admin_rules(request: Request):
    """«Slik planlegges en dag»: every rule as a sentence from the current settings (D148)."""
    conn = get_conn()
    try:
        model = rulebook.model(conn, local_now().date())
        model["log"] = applog.entries(conn, "regler")
        return admin_page(request, conn, "regler", "admin_rules.html", model)
    finally:
        conn.close()


RULE_PAGES = {
    "rullering": ("Rullering", "#familie-5"),
    "ansvarsvakt": ("Ansvarsvakt", "#familie-6"),
    "arbeidsbelastning": ("Arbeidsbelastning", "#familie-7"),
    "avvik": ("Avvik og tiltak", "#familie-8"),
}


def _rules_edit_page(request: Request, page: str):
    conn = get_conn()
    try:
        model = rules.overview(conn)
        model.update({"page": page, "page_title": RULE_PAGES[page][0], "back_anchor": RULE_PAGES[page][1],
                      "ansvar": rules.ansvar_model(conn), "avvik": contingency.overview(conn),
                      "workload": workload.model(conn),
                      "log": applog.entries(conn, "regler")})
        return admin_page(request, conn, "regler", "admin_rules_edit.html", model)
    finally:
        conn.close()


@app.get("/admin/regler/rullering", response_class=HTMLResponse)
def admin_rules_rotation_page(request: Request):
    return _rules_edit_page(request, "rullering")


@app.get("/admin/regler/ansvarsvakt", response_class=HTMLResponse)
def admin_rules_ansvar_page(request: Request):
    return _rules_edit_page(request, "ansvarsvakt")


@app.get("/admin/regler/arbeidsbelastning", response_class=HTMLResponse)
def admin_rules_heavy_page(request: Request):
    return _rules_edit_page(request, "arbeidsbelastning")


@app.get("/admin/regler/tungt-arbeid")
def admin_rules_heavy_old():
    return RedirectResponse("/admin/regler/arbeidsbelastning", status_code=303)


@app.get("/admin/regler/avvik", response_class=HTMLResponse)
def admin_rules_contingency_page(request: Request):
    return _rules_edit_page(request, "avvik")


def _rules_action(action, page: str = "/admin/regler") -> RedirectResponse:
    conn = get_conn()
    try:
        try:
            message = action(conn)
        except (rules.Invalid, contingency.Invalid) as error:
            return back(page, f"Ikke lagret: {error}")
    finally:
        conn.close()
    if message != "Ingen endringer.":
        message += " Gjelder nye forslag – lag forslag på nytt for dager som alt er planlagt."
    return back(page, message)


@app.post("/admin/regler/rullering")
async def admin_rules_rotation(request: Request):
    form = await request.form()
    return _rules_action(lambda conn: rules.save_rotation(conn, form), "/admin/regler/rullering")


@app.post("/admin/regler/roller")
async def admin_rules_roles(request: Request):
    form = await request.form()
    return _rules_action(lambda conn: rules.save_roles(conn, form), "/admin/regler/rullering#roller")


@app.post("/admin/regler/ansvarsvakt")
async def admin_rules_ansvar(request: Request):
    form = await request.form()
    return _rules_action(lambda conn: rules.save_ansvar(conn, form), "/admin/regler/ansvarsvakt")


@app.post("/admin/regler/innstillinger")
async def admin_rules_settings(request: Request):
    form = await request.form()
    return _rules_action(lambda conn: rules.save_settings(conn, form), "/admin/regler/arbeidsbelastning")


@app.post("/admin/regler/arbeidsbelastning")
async def admin_rules_workload(request: Request):
    """The painted intensity grid (D151): {function: {hour: level}} as JSON."""
    form = await request.form()
    try:
        changes = json.loads(str(form.get("changes") or "{}"))
    except ValueError:
        changes = None

    def action(conn):
        if not isinstance(changes, dict):
            raise rules.Invalid("Fikk ikke lest endringene – last siden på nytt.")
        try:
            return workload.save(conn, changes)
        except workload.Invalid as error:
            raise rules.Invalid(str(error)) from None
    return _rules_action(action, "/admin/regler/arbeidsbelastning#belastning")


@app.post("/admin/regler/avvik")
async def admin_rules_contingency(request: Request):
    form = await request.form()
    return _rules_action(lambda conn: contingency.save(conn, form), "/admin/regler/avvik")


@app.post("/admin/regler/standard")
async def admin_rules_reset(request: Request):
    return _rules_action(rules.reset)


@app.get("/admin/tilgang", response_class=HTMLResponse)
def admin_access(request: Request):
    conn = get_conn()
    try:
        return admin_page(request, conn, "tilgang", "admin_access.html", {
            "admins": auth.admins(conn), "method": auth.method(conn), "methods": auth.METHODS,
            "is_root": (CURRENT_USER.get() or {}).get("role") == "root",
            "process_account": auth.process_account(), "log": applog.entries(conn, "tilgang"),
            "folders": folder_check.status(db.REPO_ROOT, db.DATA_DIR),
        })
    finally:
        conn.close()


def _root_action(action) -> RedirectResponse:
    if (CURRENT_USER.get() or {}).get("role") != "root":
        return back("/admin/tilgang", "Administratorer endres bare i rotmodus: start appen med "
                                      "python run.py --rotadmin.")
    conn = get_conn()
    try:
        try:
            message = action(conn)
        except auth.Invalid as error:
            return back("/admin/tilgang", f"Ikke lagret: {error}")
    finally:
        conn.close()
    return back("/admin/tilgang", message)


@app.post("/admin/tilgang/legg-til")
async def admin_access_add(request: Request):
    form = await request.form()
    return _root_action(lambda conn: auth.add_admin(conn, str(form.get("account", "")),
                                                    str(form.get("name", "")), CURRENT_USER.get()))


@app.post("/admin/tilgang/fjern")
async def admin_access_remove(request: Request):
    form = await request.form()
    return _root_action(lambda conn: auth.remove_admin(conn, str(form.get("account", ""))))


@app.post("/admin/tilgang/metode")
async def admin_access_method(request: Request):
    form = await request.form()
    return _root_action(lambda conn: auth.set_method(conn, str(form.get("method", ""))))


@app.get("/admin/grunndata", response_class=HTMLResponse)
def admin_master(request: Request):
    conn = get_conn()
    try:
        return admin_page(request, conn, "grunndata", "admin_master.html", {
            "functions": list(conn.execute(
                """SELECT f.*, z.name AS zone_name FROM functions f
                   JOIN zones z ON z.zone_id = f.zone_id ORDER BY f.sort_order""")),
            "preferences": list(conn.execute(
                """SELECT p.employee_id, e.display_name, f.name AS function_name, p.note
                   FROM employee_preferences p
                   JOIN employees e ON e.employee_id = p.employee_id
                   JOIN functions f ON f.function_id = p.function_id ORDER BY p.employee_id""")),
            "restrictions": list(conn.execute(
                """SELECT r.*, e.display_name, f.name AS function_name
                   FROM employee_restrictions r
                   JOIN employees e ON e.employee_id = r.employee_id
                   LEFT JOIN functions f ON f.function_id = r.function_id
                   ORDER BY r.employee_id""")),
        })
    finally:
        conn.close()


@app.post("/admin/innstillinger")
async def admin_settings(request: Request):
    """Admin-set app preferences: the wall board's palette and how long past
    data is kept (D94)."""
    form = await request.form()
    theme = str(form.get("display_theme", "mork"))
    conn = get_conn()
    try:
        theme = theme if theme in ("lys", "mork") else "mork"
        if theme != service.get_setting(conn, "display_theme", "mork"):
            service.set_setting(conn, "display_theme", theme)
            applog.write(conn, "innstilling", f"Tavlens fargevisning satt til «{theme}».")
        retention = str(form.get("retention_days", "")).strip()
        window = exposure.settings(conn)["window_days"]
        if retention.isdigit() and 14 <= int(retention) <= 730 and int(retention) <= window:
            # The «utjevningsvindu» counts past plans, so they must still exist (D110).
            return back("/admin", f"Ikke lagret: data må beholdes lenger enn utjevningsvinduet "
                                  f"({window} dager, under Planregler).")
        if (retention.isdigit() and 14 <= int(retention) <= 730
                and int(retention) != hr_import.retention_days(conn)):
            service.set_setting(conn, "retention_days", retention)
            applog.write(conn, "innstilling", f"Data beholdes i {retention} dager.")
    finally:
        conn.close()
    return back("/admin", "Innstillingene er lagret.")


@app.post("/admin/stillinger")
async def admin_positions(request: Request):
    """Classify job titles once (D87): planned normally, never, or not on
    some functions. Rebuilds the roster so held days are released at once."""
    form = await request.form()
    conn = get_conn()
    try:
        with conn:
            for key in [k for k in form.keys() if k.startswith("title_")]:
                index = key.split("_", 1)[1]
                title = str(form[key])
                rule = str(form.get(f"rule_{index}", "uavklart"))
                if rule not in ("vanlig", "aldri", "begrenset", "uavklart"):
                    continue
                current = conn.execute("SELECT rule FROM positions WHERE title = ?",
                                       (title,)).fetchone()
                if current is None:
                    continue
                if current["rule"] != rule:
                    conn.execute("UPDATE positions SET rule = ?, classified_at = ? WHERE title = ?",
                                 (rule, local_now().isoformat(timespec="seconds"), title))
                    hr_import.log(conn, f"Stillingen «{title}» satt til «{rule}».", "stilling")
                conn.execute("DELETE FROM position_exclusions WHERE title = ?", (title,))
                if rule == "begrenset":
                    conn.executemany(
                        "INSERT INTO position_exclusions (title, function_id) VALUES (?, ?)",
                        [(title, str(f)) for f in form.getlist(f"excl_{index}")])
        if not db.is_demo():
            hr_import.rebuild(conn)
    finally:
        conn.close()
    return back("/admin/stillinger", "Stillingene er lagret.")


# ---------------------------------------------------------------------------
# Data sources: imported turnus and ukeplan files (real mode)

@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request, melding: str | None = None):
    conn = get_conn(refresh=True)
    try:
        model = service.build_import_model(conn, domain.operational_day(local_now()))
        model["retention"] = hr_import.retention_days(conn)
        model["roster_changes"] = roster_changes.active_count(conn, domain.operational_day(local_now()))
    finally:
        conn.close()
    model["last_refresh"] = hr_import.last_refresh()
    model["last_error"] = hr_import.last_error
    model["inbox"] = hr_import.INBOX
    model["melding"] = melding
    return TEMPLATES.TemplateResponse(request, "import.html", model)


def _shift_time(start: str, end: str) -> tuple[str, str]:
    """Typed times for a per-shift code: forgiving format, whole or half
    hours (R9). Raises ValueError with the reason."""
    try:
        s, e = domain.parse_clock(start), domain.parse_clock(end)
    except ValueError:
        raise ValueError("start og slutt må være klokkeslett") from None
    if s.minute % 30 or e.minute % 30:
        raise ValueError("bruk hele eller halve timer")
    if s == e:
        raise ValueError("start og slutt kan ikke være like")
    return s.strftime("%H:%M"), e.strftime("%H:%M")


@app.post("/import/manuell-tid")
async def import_manual_time(request: Request):
    """A manager gives a held day (unknown code such as DX) its times."""
    form = await request.form()
    try:
        start, end = _shift_time(str(form.get("start", "")), str(form.get("end", "")))
    except ValueError as error:
        return back("/import#ventende", f"Ikke lagret: {error}.")
    conn = get_conn()
    try:
        with conn:
            conn.execute(
                """INSERT OR REPLACE INTO manual_shift_times
                   (employee_id, export_date, raw, start, end, entered_at) VALUES (?, ?, ?, ?, ?, ?)""",
                (str(form["employee_id"]), str(form["date"]), str(form["raw"]), start, end,
                 local_now().isoformat(timespec="seconds")))
            name = conn.execute("SELECT display_name FROM employees WHERE employee_id = ?",
                                (str(form["employee_id"]),)).fetchone()
            applog.log(conn, "import", f"Tid angitt for {name[0] if name else form['employee_id']} "
                                       f"{form['date']} («{form['raw']}»): {start}–{end}.")
        hr_import.rebuild(conn)
    finally:
        conn.close()
    return back("/import#ventende", "Tiden er lagret – vakten tas med i planleggingen.")


@app.post("/import/manuell-tid/slett")
async def import_manual_time_delete(request: Request):
    form = await request.form()
    conn = get_conn()
    try:
        with conn:
            conn.execute("DELETE FROM manual_shift_times WHERE employee_id = ? AND export_date = ?",
                         (str(form["employee_id"]), str(form["date"])))
            name = conn.execute("SELECT display_name FROM employees WHERE employee_id = ?",
                                (str(form["employee_id"]),)).fetchone()
            applog.log(conn, "import", f"Angitt tid fjernet for {name[0] if name else form['employee_id']} "
                                       f"{form['date']} – vakten må få tid på nytt.")
        hr_import.rebuild(conn)
    finally:
        conn.close()
    return back(str(form.get("back", "/import/ukjente")), "Den angitte tiden er fjernet.")


@app.get("/import/endringer", response_class=HTMLResponse)
def roster_changes_page(request: Request, tidligere: str | None = None):
    """Changes on the floor (D119): win over turnus and ukeplan."""
    conn = get_conn(refresh=True)
    try:
        model = roster_changes.model(conn, domain.operational_day(local_now()), show_past=bool(tidligere))
        model["log"] = applog.entries(conn, "vaktliste")
    finally:
        conn.close()
    model["melding"] = request.query_params.get("melding")
    return TEMPLATES.TemplateResponse(request, "roster_changes.html", model)


def _roster_change(action, back_url: str) -> RedirectResponse:
    if db.is_demo():
        return back(back_url, "I demoen er vaktlisten fast – endringer gjøres i den ekte planleggeren.")
    conn = get_conn()
    try:
        try:
            message = action(conn)
        except roster_changes.Invalid as error:
            return back(back_url, f"Ikke lagret: {error}")
        hr_import.rebuild(conn)
    finally:
        conn.close()
    return back(back_url, message)


@app.post("/import/endringer/lagre")
async def roster_changes_save(request: Request):
    form = await request.form()
    return _roster_change(lambda conn: roster_changes.save(conn, form), str(form.get("back") or "/import/endringer"))


@app.post("/import/endringer/fjern")
async def roster_changes_remove(request: Request):
    form = await request.form()
    return _roster_change(lambda conn: roster_changes.remove(conn, str(form.get("employee_id", "")),
                                                             str(form.get("date", ""))),
                          str(form.get("back") or "/import/endringer"))


@app.get("/import/ukjente", response_class=HTMLResponse)
def unknown_shifts_page(request: Request, tidligere: str | None = None):
    """Days with a code the app doesn't know (temps' DX/AX): one card per
    person, each day with the person's week for context (D101)."""
    conn = get_conn(refresh=True)
    try:
        model = service.unknown_shifts_model(conn, domain.operational_day(local_now()),
                                             show_past=bool(tidligere))
    finally:
        conn.close()
    model["melding"] = request.query_params.get("melding")
    return TEMPLATES.TemplateResponse(request, "unknown_shifts.html", model)


@app.post("/import/ukjente/lagre")
async def unknown_shifts_save(request: Request):
    """Save the times entered on one person's card: only rows with both
    times, and only those that changed."""
    form = await request.form()
    employee_id = str(form["employee_id"])
    rows, problems = [], []
    for key in [k for k in form.keys() if k.startswith("date_")]:
        i = key.split("_", 1)[1]
        start, end = str(form.get(f"start_{i}", "")).strip(), str(form.get(f"end_{i}", "")).strip()
        if not start and not end:
            continue
        day = str(form[key])
        try:
            start, end = _shift_time(start, end)
        except ValueError as error:
            problems.append(f"{dt.date.fromisoformat(day):%d.%m} ({error})")
            continue
        if (start, end) == (str(form.get(f"old_start_{i}", "")), str(form.get(f"old_end_{i}", ""))):
            continue
        rows.append((employee_id, day, str(form.get(f"raw_{i}", "")), start, end))
    conn = get_conn()
    try:
        if rows:
            name = conn.execute("SELECT display_name FROM employees WHERE employee_id = ?",
                                (employee_id,)).fetchone()
            label = name[0] if name else employee_id
            with conn:
                for eid, day, raw, start, end in rows:
                    conn.execute(
                        """INSERT OR REPLACE INTO manual_shift_times
                           (employee_id, export_date, raw, start, end, entered_at)
                           VALUES (?, ?, ?, ?, ?, ?)""",
                        (eid, day, raw, start, end, local_now().isoformat(timespec="seconds")))
                    applog.log(conn, "import", f"Tid angitt for {label} {day} («{raw}»): {start}–{end}.")
            hr_import.rebuild(conn)
    finally:
        conn.close()
    if problems:
        message = f"{len(rows)} lagret. Sjekk {', '.join(problems)}."
    elif rows:
        message = f"{len(rows)} vakt{'er' if len(rows) != 1 else ''} fikk tid og tas med i planleggingen."
    else:
        message = "Ingen endringer å lagre."
    return back("/import/ukjente", message)


@app.post("/import/sjekk")
async def import_check(request: Request):
    conn = get_conn()
    try:
        messages = hr_import.refresh(conn, force=True)
    finally:
        conn.close()
    note = "ingen nye filer" if not messages else f"{len(messages)} fil(er) behandlet"
    return RedirectResponse(f"/import?melding={note}", status_code=303)


@app.post("/import/last-opp")
async def import_upload(request: Request):
    """Put uploaded files in data/import/ — exactly as if copied there — and
    process them right away."""
    form = await request.form()
    saved = 0
    if not db.is_demo():
        hr_import.INBOX.mkdir(parents=True, exist_ok=True)
        for upload in form.getlist("filer"):
            name = Path(getattr(upload, "filename", "") or "").name
            if not name or Path(name).suffix.lower() not in (".csv", ".xlsx"):
                continue
            target = hr_import.INBOX / name
            target.write_bytes(await upload.read())
            past = time_module.time() - 10   # so the inbox doesn't take it as still copying
            os.utime(target, (past, past))
            saved += 1
    conn = get_conn()
    try:
        hr_import.refresh(conn, force=True)
    finally:
        conn.close()
    return RedirectResponse(f"/import?melding={saved} fil(er) lastet opp", status_code=303)
