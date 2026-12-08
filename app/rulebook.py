"""The rule catalogue (R31, D148): every rule the planner follows, once.

Each rule belongs to one of eight families, in the order the planner thinks,
and is written as a plain Norwegian sentence *from the current settings* –
change a setting and the sentence changes with it. The Planregler overview,
the editor's «Hvorfor?» panel and the docs use these entries, so they can't
drift apart. A test checks that every hard check and weight in
app.evaluate has an entry here, and that every entry points at one that
exists.

Kinds:
  absolutt  the planner never breaks it (a manual edit can, and is flagged)
  avveies   weighed against the other considerations (see family 8)
  valg      a manager chooses what happens (Avvik og tiltak)
  info      how the day is set up
"""
from __future__ import annotations

import datetime as dt
import sqlite3
from dataclasses import dataclass, field
from typing import Callable

from app import contingency, evaluate, service

FAMILIES = [
    (1, "Hvem kan stå hvor", "Kompetanse, stilling, fritak og faste plasser avgjør hvilke funksjoner hver ansatt kan stå på."),
    (2, "Hvem er på jobb når", "Vakttidene, fravær og permisjon avgjør hvem planen har å fordele, og når."),
    (3, "Hvor mange som trengs", "Grunnbemanningen sier hvor mange som trengs hvor, time for time."),
    (4, "Hvordan funksjonene bemannes", "For hver funksjon og vaktgruppe: settes bestemte ansatte på, eller deles arbeidet i sonen?"),
    (5, "Rullering", "Hvem som bytter plass midt i vakten, og når."),
    (6, "Ansvarsvakt", "Hvem som har ansvarsvakten gjennom døgnet, og hvor den står."),
    (7, "Tungt arbeid", "Hvor tungt arbeidet er, og hvordan det fordeles over uken."),
    (8, "Når ikke alt går opp", "Hvilke hensyn som veier mest når planen ikke kan oppfylle alt."),
]
FAMILY_NAMES = {n: name for n, name, _ in FAMILIES}

KIND_LABELS = {
    "absolutt": "Brytes aldri",
    "avveies": "Veies mot andre hensyn",
    "valg": "Du velger",
    "info": "",
}

GROUP_NAMES = {"tidligvakt": "dagvakt", "mellomvakt": "mellomvakt", "senvakt": "aftenvakt",
               "nattevakt": "nattevakt", "helgevakt": "helgevakt"}
MODE_COLUMNS = {"tidligvakt": "på dagvakt", "mellomvakt": "på mellomvakt", "senvakt": "på aftenvakt",
                "nattevakt": "om natten", "helgevakt": "i helgene"}


def join(items: list[str], word: str = "og") -> str:
    """«a, b og c»."""
    items = [i for i in items if i]
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + f" {word} " + items[-1]


def first_upper(text: str) -> str:
    return text[:1].upper() + text[1:]


def place(c: dict, f: str) -> str:
    """A function named so it reads well in a sentence: «Produksjon i uren
    sone» rather than «Produksjon, uren sone»."""
    name = c["names"].get(f, f)
    zone = c["zones"].get(c["functions"].get(f, {}).get("zone_id"), "")
    short = service.label_in_zone(name, zone)
    return f"{short} i {zone.lower()}" if short != name and zone else name


def clock(t) -> str:
    """11:00 → «11», 11:30 → «11.30»."""
    return f"{t.hour:02d}" if not t.minute else f"{t.hour:02d}.{t.minute:02d}"


@dataclass(frozen=True)
class Rule:
    id: str
    family: int
    title: str
    kind: str
    text: Callable[[dict], str]
    edit: tuple[str, str] | None = None            # (link text, url)
    enforced_by: tuple[str, ...] = field(default=())  # evaluator hard checks / weights


# --------------------------------------------------------------- the context

def context(conn: sqlite3.Connection, today: dt.date | None = None) -> dict:
    """Everything the sentences need, read once."""
    today = today or dt.date.today()
    fns = {r["function_id"]: dict(r) for r in conn.execute("SELECT * FROM functions WHERE active = 'yes'")}
    names = {f: r["name"] for f, r in fns.items()}
    zones = {r["zone_id"]: r["name"] for r in conn.execute("SELECT zone_id, name FROM zones")}
    grid = service.grid_functions(conn)
    modes = service.function_modes(conn)
    restrictions = conn.execute(
        "SELECT COUNT(DISTINCT employee_id) FROM employee_restrictions WHERE (valid_from IS NULL OR valid_from <= ?) "
        "AND (valid_to IS NULL OR valid_to = '' OR valid_to >= ?)", (today.isoformat(), today.isoformat())).fetchone()[0]
    return {
        "names": names, "functions": fns, "zones": zones,
        "grid": [dict(r) for r in grid],
        "modes": {(f["function_id"], c): modes.get((f["function_id"], c), "navngitt")
                  for f in grid for c in service.MODE_GROUPS},
        "roles": service.rotation_roles(conn),
        "times": service.rotation_times(conn),
        "ansvar_posts": service.ansvar_posts(conn),
        "ansvar_groups": service.ansvar_groups(conn),
        "lead": {f: [c for c in (r["lead_codes"] or "").split(";") if c] for f, r in fns.items() if r["lead_codes"]},
        "choice": contingency.values(conn),
        "settings": {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM planner_settings")},
        "intensity": [dict(r) for r in conn.execute(
            "SELECT i.function_id, i.start, i.end, i.intensity FROM function_intensity i "
            "JOIN functions f ON f.function_id = i.function_id WHERE f.active = 'yes' ORDER BY f.sort_order, i.start")],
        "exclusions": [tuple(r) for r in conn.execute("SELECT title, function_id FROM position_exclusions ORDER BY title")],
        "restrictions": restrictions,
        "preferences": conn.execute("SELECT COUNT(DISTINCT employee_id) FROM employee_preferences").fetchone()[0],
        "zone_totals": sorted({r[0] for r in conn.execute(
            "SELECT zone_id FROM staffing_demand WHERE row_type = 'zone_total' AND required > 0")}),
        "codes": conn.execute("SELECT COUNT(*) FROM shift_codes WHERE kind = 'vanlig'").fetchone()[0],
    }


# --------------------------------------------------------------- sentences

def _exclusions(c: dict) -> str:
    if not c["exclusions"]:
        return "Ingen stillinger er utelukket fra noen funksjon nå."
    by_title: dict[str, list[str]] = {}
    for title, f in c["exclusions"]:
        if f in c["names"]:
            by_title.setdefault(title, []).append(c["names"][f])
    examples = [f"{title} står ikke på {join(fs)}" for title, fs in list(by_title.items())[:2]]
    more = f" (og {len(by_title) - 2} stillinger til)" if len(by_title) > 2 else ""
    return f"Noen stillinger kan ikke stå på bestemte funksjoner: {join(examples)}{more}."


def _lead(c: dict) -> str:
    if not c["lead"]:
        return "Ingen vaktkode gir fast plass."
    parts = [f"den med vaktkode {join(codes, 'eller')} står som {c['names'][f].lower()}" for f, codes in c["lead"].items()]
    return first_upper(join(parts)) + " hele vakten."


def _restrictions(c: dict) -> str:
    n = c["restrictions"]
    tail = "Ingen har fritak nå." if not n else f"Nå gjelder det {n} ansatt{'e' if n != 1 else ''}."
    return "Den som har fritak fra en funksjon eller fra tungt arbeid, settes ikke der. " + tail


def _preferences(c: dict) -> str:
    n = c["preferences"]
    tail = "Ingen er satt opp slik nå." if not n else f"Nå gjelder det {n} ansatt{'e' if n != 1 else ''}."
    return "Den som er satt opp til å jobbe bare på bestemte funksjoner, settes bare der. " + tail


def _zone_totals(c: dict) -> str:
    order = list(dict.fromkeys(f["zone_id"] for f in c["grid"]))
    zones = [c["zones"].get(z, z).lower() for z in order if z in c["zone_totals"]]
    if not zones:
        return "Ingen soner har et totalt antall."
    return (f"For {join(zones)} gjelder også et totalt antall for hele sonen. "
            "Det er et minimum: sonen kan ha flere når folk ikke trengs andre steder.")


def _modes(c: dict) -> str:
    """Per shift-group column: what is «etter behov»."""
    ids = [f["function_id"] for f in c["grid"]]
    sentences, quiet = [], []
    same: dict[tuple, list[str]] = {}                 # groups with the same «etter behov» functions together
    for group in service.MODE_GROUPS:
        shared = tuple(f for f in ids if c["modes"][(f, group)] == "etter_behov")
        if len(shared) == len(ids):
            quiet.append(MODE_COLUMNS[group])
        elif shared:
            same.setdefault(shared, []).append(group)
    for shared, groups in same.items():
        when = join([GROUP_NAMES[g] for g in groups])
        sentences.append(f"På {when} fordeles {join([place(c, f) for f in shared])} etter behov; "
                         "resten navngis.")
    if quiet:
        sentences.append(f"{first_upper(join(quiet))} plasseres bare ansvarsvakten. De andre står i planen med "
                         "sine tider, og arbeidet fordeles etter behov.")
    return " ".join(sentences) or "Alle funksjoner navngis i alle vaktgrupper."


def _roles(c: dict) -> str:
    parts = []
    for f in c["grid"]:
        role, fid = f["staffing_mode"], f["function_id"]
        zone = c["zones"].get(f["zone_id"], "").lower()
        if role == "remainder":
            parts.append(f"I {zone} går de som ikke trengs på de andre funksjonene, til "
                         f"{service.label_in_zone(f['name'], c['zones'].get(f['zone_id'], ''))}.")
        elif role == "rest":
            parts.append(f"{f['name']} får alle i avdelingen som ikke trengs andre steder.")
    zones = []
    for f in c["grid"]:
        if f["staffing_mode"] == "adhoc_zone" and f["zone_id"] not in zones:
            zones.append(f["zone_id"])
    for z in zones:
        parts.append(f"I {c['zones'].get(z, z).lower()} teller bare antallet for hele sonen, og de som er der, "
                     "fordeler arbeidet selv.")
    return " ".join(parts) + " De andre funksjonene får det antallet grunnbemanningen sier."


P5_TEXT = {"adhoc": "settes de på «Ad hoc» og avklarer med leder",
           "sone": "settes de i en sone de er kvalifisert for",
           "ingen": "står de uten plassering, med en merknad"}


def _unplaced(c: dict) -> str:
    rest = next((f["name"] for f in c["grid"] if f["staffing_mode"] == "rest"), "restfunksjonen")
    return (f"Kan noen ikke stå på {rest}, og ingen annen funksjon mangler folk, "
            f"{P5_TEXT.get(c['choice']['P5'], P5_TEXT['adhoc'])}.")


def _times(c: dict) -> str:
    on = [(g, t) for g, t in c["times"].items() if t]
    off = [GROUP_NAMES.get(g, g) for g, t in c["times"].items() if not t]
    order = {g: i for i, g in enumerate(service.SHIFT_CATEGORY_ORDER)}
    on.sort(key=lambda x: order.get(x[0], 9))
    first = join([f"{GROUP_NAMES.get(g, g)} kl. {clock(t)}" for g, t in on])
    text = f"Vaktene rullerer midt i vakten: {first}." if on else "Ingen vaktgrupper rullerer."
    if off:
        text += f" {join(off).capitalize()} rullerer ikke."
    return text


def _swap(c: dict) -> str:
    rot = [f for f, r in c["roles"].items() if r == "roterer"]
    res = [f for f, r in c["roles"].items() if r == "reserve"]
    if not rot or not res:
        return "Ingen bytter plass ved rulleringen."
    zones = {c["functions"][f]["zone_id"] for f in rot}
    zone_all = [z for z in zones if all(c["roles"].get(f) == "roterer" for f in c["functions"]
                                        if c["functions"][f]["zone_id"] == z and f in c["roles"])]
    who = [f"alle i {c['zones'][z].lower()}" for z in zone_all]
    who += [c["names"][f] for f in rot if c["functions"][f]["zone_id"] not in zone_all]
    return (f"Ved rulleringen bytter {join(who)} plass med dem på {c['names'][res[0]]}. "
            "Den som ikke kan stå på den andre plassen, blir stående.")


def _reserve(c: dict) -> str:
    res = [f for f, r in c["roles"].items() if r == "reserve"]
    if not res:
        return "Ingen funksjon er reserve."
    name = c["names"][res[0]]
    return (f"{name} er også reserve. Trenger en funksjon flere etter rulleringen, hentes de derfra. "
            f"Trenger en funksjon færre, går de som blir til overs, dit.")


def _stays(c: dict) -> str:
    grid = [g for g in c["grid"]]
    stay = [g for g in grid if c["roles"].get(g["function_id"]) == "blir"]
    if not stay:
        return "Alle funksjoner er med i byttet."
    parts = []
    for z in dict.fromkeys(g["zone_id"] for g in grid):
        in_zone = [x for x in grid if x["zone_id"] == z]
        staying = [x for x in in_zone if c["roles"].get(x["function_id"]) == "blir"]
        if len(staying) == len(in_zone) and len(in_zone) > 1:
            parts.append(f"alle i {c['zones'].get(z, z).lower()}")
        else:
            parts += [place(c, x["function_id"]) for x in staying]
    return (f"De andre blir på samme funksjon hele vakten: {join(parts)}. "
            "Utenom byttet og reserven flytter ingen midt i vakten.")


P1_TEXT = {"dekk": "dekkes behovet først, og de som ikke får byttet, blir stående",
           "roter": "rullerer alle likevel, selv om en funksjon da står med for få"}


def _stay(c: dict) -> str:
    res = next((c["names"][f] for f, r in c["roles"].items() if r == "reserve"), "reserven")
    return (f"Er det flere som skal bytte enn det er plass til på {res}, "
            f"{P1_TEXT.get(c['choice']['P1'], P1_TEXT['dekk'])}.")


def _dk(c: dict) -> str:
    if not c["lead"]:
        return "Ingen vaktkode gir ansvarsvakten på dagtid."
    f, codes = next(iter(c["lead"].items()))
    return f"Når det er en {c['names'][f].lower()} på jobb (vaktkode {join(codes, 'eller')}), har den ansvarsvakten."


def _holder(c: dict) -> str:
    groups = [GROUP_NAMES.get(g, g) for g in service.SHIFT_CATEGORY_ORDER if g in c["ansvar_groups"]]
    never = [GROUP_NAMES.get(g, g) for g in service.SHIFT_CATEGORY_ORDER if g not in c["ansvar_groups"]]
    text = ("Resten av døgnet har en av de andre som er på jobb, ansvarsvakten. Den som har den, må ha kompetanse "
            f"som ansvarsvakt eller driftskoordinator og være på {join(groups, 'eller')}")
    return text + (f" – ikke {join(never, 'eller')}." if never else ".")


def _post(c: dict) -> str:
    posts = sorted(c["ansvar_posts"].items(), key=lambda x: x[1])
    first = [c["names"][f] for f, r in posts if r == 1]
    other = [c["names"][f] for f, r in posts if r == 2]
    text = ("Den som har ansvarsvakten, står på samme funksjon hele vakten og rullerer ikke: "
            f"helst på {join(first, 'eller')}")
    return text + (f", ellers på {join(other, 'eller')}." if other else ".")


def _chain(c: dict) -> str:
    return ("Når ingen av de planlagte kan ha den (om natten og i helgene), velges ansvarsvakten blant alle på jobb: "
            "den som er på jobb lengst, går foran, og ellers den som har hatt den sjeldnest de siste fire ukene.")


def _intensity(c: dict) -> str:
    full, moderate = [], []
    for r in c["intensity"]:
        span = f"{place(c, r['function_id'])} kl. {r['start'][:2]}–{r['end'][:2]}"
        (full if r["intensity"] >= 1 else moderate).append(span)
    parts = []
    if full:
        parts.append(f"Tungt arbeid er {join(full)}.")
    if moderate:
        parts.append(f"Moderat tungt er {join(moderate)}.")
    return " ".join(parts) or "Ingen funksjoner er registrert som tunge."


def _cap(c: dict) -> str:
    cap = int(c["settings"].get("heavy_occurrence_hard_cap_per_week", 3))
    then = {"over": "går planleggeren over grensen for den som må, og varsler",
            "kort": "står funksjonen heller med for få, og det varsles"}
    return (f"Ingen skal ha mer enn {cap} tunge økter i uken. Kan grensen ikke holdes fordi ingen andre "
            f"kvalifiserte er ledige, {then.get(c['choice']['P2'], then['over'])}.")


def _target(c: dict) -> str:
    target = int(c["settings"].get("heavy_occurrence_target_per_week", 1))
    first = {"struktur": "Rulleringen og faste plasser går foran målet.",
             "maal": "Målet går foran rulleringen og faste plasser."}
    return (f"Helst skal ingen ha mer enn {target} tung{'e' if target != 1 else ''} økt{'er' if target != 1 else ''} "
            f"i uken. {first.get(c['choice']['P3'], first['struktur'])}")


def _balance(c: dict) -> str:
    days = int(c["settings"].get("intensity_ledger_window_days", 28))
    return (f"Mellom ellers like valg går tungt arbeid til den som har hatt minst av det de siste {days} dagene, "
            "målt mot hvor mye de har jobbet.")


RULES: list[Rule] = [
    # 1 -- who can be where
    Rule("1.1", 1, "Kompetanse", "absolutt",
         lambda c: "En ansatt settes bare på funksjoner de er kvalifisert for i kompetanseoversikten.",
         ("Kompetanse", "/admin/kompetanse"), ("competency",)),
    Rule("1.2", 1, "Stilling", "absolutt", _exclusions, ("Stillinger", "/admin/stillinger"), ("competency",)),
    Rule("1.3", 1, "Fritak og tilrettelegging", "absolutt", _restrictions, ("Grunndata", "/admin/grunndata"), ("competency",)),
    Rule("1.4", 1, "Faste arbeidssteder", "absolutt", _preferences, ("Grunndata", "/admin/grunndata"), ("competency",)),
    Rule("1.5", 1, "Vaktkode med fast plass", "absolutt", _lead, None, ("lead",)),
    # 2 -- who is at work when
    Rule("2.1", 2, "Vakttider", "info",
         lambda c: (f"Vakttidene kommer fra vaktkodene i turnusen og ukeplanen ({c['codes']} vaktkoder med faste tider). "
                    "Endringer i vaktlisten går foran begge."), ("Vaktkoder", "/admin/vaktkoder")),
    Rule("2.2", 2, "Fravær og permisjon", "info",
         lambda c: ("Den som er borte, er ute av planen så lenge fraværet varer. Er noen borte bare en del av vakten, "
                    "står de i planen resten av tiden.")),
    Rule("2.3", 2, "Vakter uten fast tid", "info",
         lambda c: "Vakter uten faste tider, for eksempel fra vikarenheten, holdes utenfor planen til tiden er lagt inn.",
         ("Vakter uten fast tid", "/import/ukjente")),
    # 3 -- how many are needed
    Rule("3.1", 3, "Grunnbemanning", "avveies",
         lambda c: ("Planen prøver å ha så mange på hver funksjon som grunnbemanningen sier, time for time. "
                    "Både for få og for mange teller, men for få teller mest."),
         ("Grunnbemanning", "/admin/bemanning#antall"), ("short", "excess")),
    Rule("3.2", 3, "Totalt for sonen", "avveies", _zone_totals, ("Grunnbemanning", "/admin/bemanning#antall"),
         ("zone_short", "zone_excess")),
    Rule("3.3", 3, "Vaktskiftet", "info",
         lambda c: ("I timen der to vaktgrupper er på jobb samtidig, regnes det ikke som for mange at begge er der.")),
    # 4 -- how each function is staffed
    Rule("4.1", 4, "Navngis eller etter behov", "absolutt", _modes,
         ("Grunnbemanning", "/admin/bemanning#bemanningsmate"), ("etter_behov",)),
    Rule("4.2", 4, "Hvem funksjonene får", "info", _roles, ("Grunnbemanning", "/admin/bemanning#bemanningsmate")),
    Rule("4.3", 4, "Når noen ikke passer noe sted", "valg", _unplaced,
         ("Avvik og tiltak", "/admin/regler/avvik#P5"), ("unplaced",)),
    # 5 -- rotation
    Rule("5.1", 5, "Når det rulleres", "info", _times, ("Rullering", "/admin/regler/rullering")),
    Rule("5.2", 5, "Hvem som bytter", "absolutt", _swap, ("Rullering", "/admin/regler/rullering"), ("move",)),
    Rule("5.3", 5, "Reserven", "absolutt", _reserve, ("Rullering", "/admin/regler/rullering"), ("move", "pool")),
    Rule("5.4", 5, "De som blir", "absolutt", _stays, ("Rullering", "/admin/regler/rullering"), ("move",)),
    Rule("5.5", 5, "Når ikke alle får byttet", "valg", _stay, ("Avvik og tiltak", "/admin/regler/avvik#P1"), ("stay",)),
    # 6 -- the ansvarsvakt
    Rule("6.1", 6, "På dagtid", "absolutt", _dk, None, ("lead",)),
    Rule("6.2", 6, "Resten av døgnet", "avveies", _holder, ("Ansvarsvakt", "/admin/regler/ansvarsvakt"),
         ("ansvar_gap", "ansvar_holder")),
    Rule("6.3", 6, "Hvor ansvarsvakten står", "avveies", _post, ("Ansvarsvakt", "/admin/regler/ansvarsvakt"),
         ("ansvar_fallback",)),
    Rule("6.4", 6, "Når ingen av de planlagte kan", "info", _chain),
    # 7 -- heavy work
    Rule("7.1", 7, "Hvor tungt arbeidet er", "info", _intensity, ("Tungt arbeid", "/admin/regler/tungt-arbeid")),
    Rule("7.2", 7, "Grense per uke", "valg", _cap, ("Tungt arbeid", "/admin/regler/tungt-arbeid"), ("cap",)),
    Rule("7.3", 7, "Mål per uke", "valg", _target, ("Tungt arbeid", "/admin/regler/tungt-arbeid"),
         ("target", "target_first")),
    Rule("7.4", 7, "Jevn fordeling", "avveies", _balance, ("Tungt arbeid", "/admin/regler/tungt-arbeid"), ("balance",)),
    # 8 -- when not everything fits
    Rule("8.1", 8, "Nytt forslag for en dag som er planlagt", "avveies",
         lambda c: "Lager du forslag på nytt, flytter planleggeren helst ikke dem som allerede står greit.",
         None, ("churn",)),
    Rule("8.2", 8, "Avvik og tiltak", "valg",
         lambda c: "Hva planleggeren gjør i bestemte situasjoner, og hva som varsles, velger du under Avvik og tiltak.",
         ("Avvik og tiltak", "/admin/regler/avvik")),
]
BY_ID = {r.id: r for r in RULES}


# --------------------------------------------------------------- the priority ladder

LADDER = [
    ("ansvar_gap", "En time uten ansvarsvakt"),
    ("short", "En time med én for lite på en funksjon eller i en sone"),
    ("stay", "En ansatt blir i uren sone hele vakten"),
    ("cap", "En tung økt over grensen per uke"),
    ("excess", "En time med én for mye"),
    ("ansvar_holder", "Enda en person får ansvarsvakten samme dag"),
    ("target", "En tung økt over målet per uke"),
    ("unplaced", "En halv vakt uten plassering"),
    ("ansvar_fallback", "Ansvarsvakten står på sin andre plass"),         # named from the settings below
    ("pool", "En ansatt flyttes via reserven ved rulleringen"),
    ("churn", "En ansatt flyttes fra forrige forslag"),
]


def _as_minutes(weight: float) -> str:
    """Weight in «minutes with one too few» (100 = an hour)."""
    minutes = round(weight / evaluate.WEIGHTS["short"] * 60)
    if minutes >= 60:
        h, m = divmod(minutes, 60)
        return f"{h} time" + (f" og {m} minutter" if m else "")
    return f"{max(minutes, 1)} minutt{'er' if minutes != 1 else ''}"


def ladder(c: dict) -> list[dict]:
    """The considerations from the most to the least important, each as long
    as a bar, with what it weighs in minutes with one too few."""
    choice = c["choice"]
    posts = sorted(c["ansvar_posts"].items(), key=lambda x: x[1])
    first = next((c["names"][f] for f, r in posts if r == 1), "")
    other = next((c["names"][f] for f, r in posts if r == 2), "")
    labels = {"ansvar_fallback": f"Ansvarsvakten står på {other} i stedet for {first}" if first and other else None}
    w = dict(evaluate.WEIGHTS)
    if choice.get("P3") == "maal":
        w["target"] = w["target_first"]
    top = max(w[k] for k, _ in LADDER)
    rows = []
    for key, label in sorted(LADDER, key=lambda kv: -w[kv[0]]):
        rows.append({"key": key, "label": labels.get(key) or label, "weight": w[key], "width": round(w[key] / top * 100, 1),
                     "same_as": ("Alt annet sammenlignes med denne" if key == "short" else
                             f"Veier like mye som {_as_minutes(w[key])} med én for lite")})
    rows.append({"key": "balance", "label": "Tungt arbeid fordeles jevnt", "weight": w["balance"],
                 "width": round(w["balance"] / top * 100, 1), "same_as": "Avgjør bare mellom ellers like valg"})
    return rows


# --------------------------------------------------------------- the model

def model(conn: sqlite3.Connection, today: dt.date | None = None) -> dict:
    c = context(conn, today)
    families = []
    for number, name, lead in FAMILIES:
        rules = [{"id": r.id, "title": r.title, "kind": r.kind, "kind_label": KIND_LABELS[r.kind],
                  "text": r.text(c), "edit": r.edit} for r in RULES if r.family == number]
        edits = list(dict.fromkeys(r["edit"] for r in rules if r["edit"]))
        families.append({"number": number, "name": name, "lead": lead, "rules": rules, "edits": edits})
    return {"families": families, "context": c, "ladder": ladder(c), "figures": figures(conn, c),
            "grid": [{"name": f["name"], "zone_id": f["zone_id"],
                      "modes": [c["modes"][(f["function_id"], g)] for g in service.MODE_GROUPS]} for f in c["grid"]],
            "grid_groups": ["Dagvakt", "Mellomvakt", "Aftenvakt", "Natt", "Helg"]}


# --------------------------------------------------------------- figures

DAY_START = 7          # the figures' clock runs 07 → 07, like the planning day


def _pos(hhmm: str) -> float:
    """«14:30» → % along a 24-hour axis starting at 07."""
    h, m = int(hhmm[:2]), int(hhmm[3:5])
    return round(((h - DAY_START) % 24 + m / 60) / 24 * 100, 2)


def typical_shifts(conn: sqlite3.Connection) -> dict[str, dict]:
    """The most used shift code per shift group (or the shortest code when
    there's no roster yet): its start and end, for the timelines."""
    used = {r[0]: r[1] for r in conn.execute("SELECT shift_code, COUNT(*) FROM roster GROUP BY shift_code")}
    best: dict[str, tuple] = {}
    for r in conn.execute("SELECT code, start, end, category FROM shift_codes WHERE kind = 'vanlig' "
                          "AND utpost_code = 'no' AND start IS NOT NULL AND start <> ''"):
        key = (used.get(r["code"], 0), -len(r["code"]), r["code"])
        if r["category"] and (r["category"] not in best or key > best[r["category"]][0]):
            best[r["category"]] = (key, dict(r))
    return {c: v[1] for c, v in best.items()}


def _hm(hhmm: str) -> str:
    """«07:00» → «07», «13:30» → «13.30»."""
    return hhmm[:2] if hhmm[3:5] == "00" else f"{hhmm[:2]}.{hhmm[3:5]}"


def _bar(start: str, end: str) -> dict:
    left = _pos(start)
    right = _pos(end) if _pos(end) > left else 100.0
    return {"left": left, "width": round(right - left, 2), "start": _hm(start), "end": _hm(end)}


def figures(conn: sqlite3.Connection, c: dict) -> dict:
    shifts = typical_shifts(conn)
    order = [("tidligvakt", "Dagvakt"), ("mellomvakt", "Mellomvakt"), ("senvakt", "Aftenvakt"), ("nattevakt", "Nattevakt")]

    # rotation timeline: each group's usual shift, split at its rotation time
    timeline = []
    for g, label in order:
        s = shifts.get(g)
        if not s:
            continue
        row = {"label": label, "code": s["code"], **_bar(s["start"], s["end"]), "split": None}
        t = c["times"].get(g)
        if t:
            row["split"] = _pos(t.strftime("%H:%M"))
            row["time"] = clock(t)
        timeline.append(row)

    # rotation diagram: zones with their functions and roles
    diagram = []
    for z in dict.fromkeys(f["zone_id"] for f in c["grid"]):
        posts = []
        for f, codes in c["lead"].items():
            if c["functions"][f]["zone_id"] == z:
                posts.append({"name": c["names"][f], "role": "fast", "note": "/".join(codes)})
        for f in c["grid"]:
            if f["zone_id"] == z:
                posts.append({"name": service.label_in_zone(f["name"], c["zones"].get(z, "")),
                              "role": c["roles"].get(f["function_id"], "blir"), "note": ""})
        diagram.append({"zone_id": z, "name": c["zones"].get(z, z), "posts": posts,
                        "all_rotate": all(p["role"] == "roterer" for p in posts)})

    # the ansvarsvakt through a weekday
    ansvar = []
    lead_codes = [code for codes in c["lead"].values() for code in codes]
    dk = next((dict(r) for r in conn.execute("SELECT code, start, end FROM shift_codes WHERE code IN (%s) ORDER BY code"
                                             % ",".join("?" * len(lead_codes)), lead_codes)), None) if lead_codes else None
    evening, night = shifts.get("senvakt"), shifts.get("nattevakt")
    first = next((service.label_in_zone(c["names"][f], c["zones"].get(c["functions"][f]["zone_id"], ""))
                  for f, r in sorted(c["ansvar_posts"].items(), key=lambda x: x[1])), "")
    if dk:
        ansvar.append({**_bar(dk["start"], dk["end"]), "label": "Driftskoordinator", "short": "DK", "kind": "dk"})
    if evening and "senvakt" in c["ansvar_groups"]:
        start = dk["end"] if dk else evening["start"]
        ansvar.append({**_bar(start, evening["end"]), "label": f"En på aftenvakt, som står på {first} hele vakten"
                       if first else "En på aftenvakt", "short": "Aftenvakt", "kind": "holder"})
    if night:
        start = evening["end"] if evening else night["start"]
        ansvar.append({**_bar(start, night["end"]), "label": "En av dem på nattevakt", "short": "Nattevakt", "kind": "chain"})

    # heavy work through the day
    heavy = []
    for r in c["intensity"]:
        heavy.append({"name": place(c, r["function_id"]), **_bar(r["start"], r["end"]),
                      "level": "full" if r["intensity"] >= 1 else "moderat"})

    ticks = [{"pos": _pos(f"{h:02d}:00"), "label": f"{h:02d}"} for h in (7, 10, 13, 16, 19, 22, 1, 4)]
    ticks.append({"pos": 100.0, "label": "07"})
    return {"timeline": timeline, "diagram": diagram, "ansvar": ansvar, "heavy": heavy, "ticks": ticks}
