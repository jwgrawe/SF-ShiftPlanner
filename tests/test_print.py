"""The printed daily plan (D123/D134) hangs where everyone can see it, so it is
as public as the board: names, placements, times and «Diverse info» only.
It is the day grid of app.plangrid: Dagvakt | Mellomvakt | Aftenvakt across,
each split at its rotation time; the department's rows down."""
import datetime as dt
import re
import shutil
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import domain, ansvar, db, demo, importer, planner, plangrid, printout, service  # noqa: E402

SHEET_KEYS = {"date", "weekday", "weekend", "published", "has_plan", "columns", "zones", "crew", "utpost",
              "ansvar", "day_info", "fleksibel", "utpost_side", "utpost_box",
              "crew_title", "crew_mixed"}   # the side box is titled by its groups (R43)
# What the template may show of each person in a cell; the rest (ids, locks)
# is for the plan editor and must not reach the paper.
SHOWN_PERSON = {"name", "hours", "ansvar", "mellom",       # «M»: a shift fact, like the hours
                "oncall"}                                  # ☎: which utpost they can be called to (R37)
TEMPLATE_NAMES = SHEET_KEYS | {"sheets", "sheet", "g", "c", "zone", "row", "people", "p", "a", "grid", "side",
                               "section", "section_end",
                               "printed_at", "autoprint", "back", "paper", "paper_links", "loop", "strftime",
                               "selectattr", "list", "length", "endswith", "equalto", "macro", "endmacro",
                               "from", "import", "phone", "u"}


def next_weekday(day: dt.date) -> dt.date:
    while domain.day_kind(day) != "weekday":          # also skips public holidays
        day += dt.timedelta(days=1)
    return day


def people_in(sheet):
    for zone in sheet["zones"]:
        for row in zone["rows"]:
            for key, people in row["cells"].items():
                for p in people:
                    yield zone, row, key, p


class PrintSheetTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        db.set_mode("demo")
        self.conn = db.get_conn(self.tmp / "t.db")
        db.init_schema(self.conn)
        self.conn.execute("PRAGMA foreign_keys = OFF")
        with self.conn:
            importer.import_seed(self.conn, people=True)
        self.conn.execute("PRAGMA foreign_keys = ON")
        demo.ensure(self.conn)
        # Past the demo's published week (it publishes week 1), inside its four-week roster.
        self.day = next_weekday(dt.date.today() + dt.timedelta(days=15))
        planner.suggest_day(self.conn, self.day)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sheet(self, day=None):
        return printout.day_sheet(self.conn, day or self.day)

    def test_four_columns_and_the_mellomvakt_in_the_middle(self):
        """R36: Dagvakt FØR/ETTER, Aftenvakt FØR/ETTER – no clock times; a mellomvakt's
        halves sit in the middle two columns, marked «M»."""
        sheet = self.sheet()
        self.assertEqual(set(sheet), SHEET_KEYS)
        self.assertEqual([(c["group"], c["half"]) for c in sheet["columns"]],
                         [("Dagvakt", "FØR"), ("Dagvakt", "ETTER"), ("Aftenvakt", "FØR"), ("Aftenvakt", "ETTER")])
        mellom = [(key, p) for _, _, key, p in people_in(sheet) if p["mellom"]]
        self.assertTrue(mellom, "the demo has a mellomvakt")
        self.assertTrue({key for key, _ in mellom} <= {"dag:1", "aften:0"})

    def test_every_segment_is_in_its_cell_and_nobody_is_in_two_places_at_once(self):
        sheet = self.sheet()
        rows = service.day_assignments(self.conn, self.day)
        shifts = planner.day_shifts(self.conn, self.day)
        rotations = service.rotation_times(self.conn)
        placed = Counter()
        for zone, row, key, p in people_in(sheet):
            placed[(key, p["employee_id"])] += 1
        self.assertTrue(placed)
        double = [k for k, n in placed.items() if n > 1]
        self.assertEqual(double, [], "someone is on two rows in the same column (R26/Q17)")
        for r in rows:                                      # each segment lands in its half of the person's shift
            a, _ = service._to_datetimes(self.day, r)
            spans = plangrid.person_spans(self.day, shifts[r["employee_id"]], rotations)
            key = next(k for k, (x, y) in spans.items() if x <= a < y)
            self.assertIn((key, r["employee_id"]), placed)

    def test_hours_after_every_name(self):
        shifts = planner.day_shifts(self.conn, self.day)
        for _, _, _, p in people_in(self.sheet()):
            s = shifts[p["employee_id"]]
            self.assertEqual(p["hours"], f"{plangrid.short(s['start'])}–{plangrid.short(s['end'])}")

    def test_the_ansvarsvakt_is_red_while_they_hold_it(self):
        sheet = self.sheet()
        holds = ansvar.stored(self.conn, self.day)
        self.assertTrue(holds)
        self.assertEqual([a["name"] for a in sheet["ansvar"]], [h["display_name"] for h in holds])
        holders = {h["employee_id"] for h in holds}
        marked = {(key, p["employee_id"]) for _, _, key, p in people_in(sheet) if p["ansvar"]}
        self.assertTrue(marked)
        self.assertTrue({e for _, e in marked} <= holders)
        first = sheet["columns"][0]["key"]                  # the morning: exactly one, the DK
        self.assertEqual(len({e for k, e in marked if k == first}), 1)

    def test_rows_zones_tints_and_etter_behov(self):
        sheet = self.sheet()
        zones = {z["zone_id"]: z for z in sheet["zones"]}
        self.assertEqual(list(zones)[:3], ["uren", "ren", "steril"])
        self.assertEqual(list(zones)[3:], ["utpost", "adhoc"])     # in the model; on paper beside the grid (R37)
        ren = {r["row_id"]: r for r in zones["ren"]["rows"]}
        highlighted = [r["row_id"] for z in sheet["zones"] for r in z["rows"] if r["highlight"]]
        self.assertEqual(highlighted, ["ren_kontrollsone"])  # only kontrollsone is tinted (R27)
        self.assertFalse(ren["ren_sterrad"]["highlight"])
        tables = [r for r in zones["ren"]["rows"] if r["kind"] == "bord"]
        self.assertEqual([t["label"] for t in tables],      # the five worktable rows (R26/Q14), with slashes (R27)
                         ["ORTA/KOPA", "ORT", "ØYE/ØNH", "KOP/KVOP/ORTB/KOPB", "HLOP/NOP"])
        self.assertEqual([t["section"] for t in tables], ["Arbeidsbord", None, None, None, None])
        self.assertEqual([t["section_end"] for t in tables], [False, False, False, False, True])
        # under a zone's header the zone isn't repeated (R27)
        labels = {r["row_id"]: r["label"] for z in sheet["zones"] for r in z["rows"]}
        self.assertEqual(labels["uren_produksjon"], "Produksjon")
        self.assertEqual(labels["uren_daglige_rutiner"], "Ansvar daglige rutiner")
        self.assertEqual(labels["steril_produksjon"], "Produksjon")
        self.assertFalse([l for l in labels.values() if "sone" in l.lower() and l != "Kontrollsone"])
        manuell = next(r for r in zones["uren"]["rows"] if r["row_id"] == "uren_manuell_rengjoring")
        day_key = sheet["columns"][0]["key"]
        late_key = sheet["columns"][-1]["key"]
        self.assertTrue(manuell["behov"][day_key])          # fordeles etter behov by day
        self.assertFalse(manuell["behov"][late_key])        # named in aftenvakt
        self.assertEqual(manuell["cells"][day_key], [])
        self.assertTrue(manuell["cells"][late_key])

    def test_nights_are_listed_beside_the_grid(self):
        sheet = self.sheet()
        self.assertTrue(sheet["crew"])
        self.assertTrue(all(c["category"] == "Nattevakt" for c in sheet["crew"]))
        self.assertEqual(sum(c["ansvar"] for c in sheet["crew"]), 1)

    def test_weekends_have_no_grid_only_the_crew(self):
        saturday = self.day + dt.timedelta(days=(5 - self.day.weekday()) % 7)
        planner.suggest_day(self.conn, saturday)
        sheet = self.sheet(saturday)
        self.assertTrue(sheet["weekend"])
        self.assertTrue(sheet["has_plan"])
        self.assertEqual(sheet["columns"], [])
        self.assertTrue(sheet["crew"])
        self.assertTrue(any(c["ansvar"] for c in sheet["crew"]))

    def test_utposter_are_listed_with_their_hours_not_placed(self):
        someone = self.conn.execute(
            "SELECT employee_id FROM roster WHERE date = ? LIMIT 1", (self.day.isoformat(),)).fetchone()[0]
        with self.conn:
            self.conn.execute("UPDATE roster SET shift_code = 'U16' WHERE date = ? AND employee_id = ?",
                              (self.day.isoformat(), someone))
        planner.suggest_day(self.conn, self.day)
        sheet = self.sheet()
        name = self.conn.execute("SELECT display_name FROM employees WHERE employee_id = ?", (someone,)).fetchone()[0]
        shown = [{k: p[k] for k in ("name", "hours", "code")} for p in sheet["utpost"]]   # (the id is the editor's)
        self.assertIn({"name": name, "hours": "09–16", "code": "U16"}, shown)
        where = {(z["zone_id"], r["row_id"]) for z, r, _, p in people_in(sheet) if p["employee_id"] == someone}
        self.assertEqual({r for _, r in where}, {"utpost-pool"})          # R37: waiting in «Fleksibel – utposter»
        self.assertEqual(sheet["utpost_side"][-1], {"name": "Utpost ikke valgt", "oncall": [],
                                                    "people": [{"name": name, "hours": "09–16"}]})
        # put on an utpost by hand: there for the whole shift, and beside the grid on paper
        from app import editor
        editor.place_utpost(self.conn, self.day, someone, "utpost_gastrolab")
        sheet = self.sheet()
        self.assertEqual({r["row_id"] for z, r, _, p in people_in(sheet) if p["employee_id"] == someone}, {"utpost_gastrolab"})
        self.assertEqual(sheet["utpost_side"], [{"name": "Gastrolab.", "oncall": [],
                                                 "people": [{"name": name, "hours": "09–16"}]}])
        planner.suggest_day(self.conn, self.day)                          # a new proposal keeps it
        self.assertEqual(len(self.sheet()["utpost_side"]), 1)

    def test_draft_and_published(self):
        self.assertFalse(self.sheet()["published"])
        with self.conn:
            self.conn.execute("UPDATE plan_days SET status = 'published' WHERE plan_date = ?",
                              (self.day.isoformat(),))
        self.assertTrue(self.sheet()["published"])

    def test_days_without_a_plan_are_left_out_of_a_range(self):
        far = self.day + dt.timedelta(days=200)
        self.assertEqual(printout.sheets(self.conn, far, 7), [])
        self.assertEqual(len(printout.sheets(self.conn, far, 1)), 1)      # one day: say so instead
        self.assertEqual(len(printout.sheets(self.conn, self.day, 1)), 1)
        self.assertLessEqual(len(printout.sheets(self.conn, self.day, 99)), 14)

    def test_the_print_templates_use_nothing_else(self):
        for name in ("print.html", "_plangrid.html"):
            text = (ROOT / "app" / "templates" / name).read_text(encoding="utf-8")
            text = re.sub(r"{#.*?#}", "", text, flags=re.S)
            text = re.sub(r"<script>.*?</script>", lambda m: "".join(re.findall(r"{[{%].*?[}%]}", m.group(0),
                                                                                flags=re.S)), text, flags=re.S)
            names, person_fields = set(), set()
            for expr in re.findall(r"{[{%](.*?)[}%]}", text, flags=re.S):
                expr = re.sub(r"\"[^\"]*\"|'[^']*'", "", expr)
                person_fields.update(re.findall(r"(?<![\w.])p\.([a-z_]+)", expr))
                expr = re.sub(r"\|\s*[a-z_]+", "", expr)
                expr = re.sub(r"\.[a-z_][a-z0-9_]*", "", expr)             # attributes of allowed names
                names.update(re.findall(r"(?<![\w.])([a-z_][a-z0-9_]*)", expr))
            keywords = {"if", "else", "elif", "endif", "for", "in", "endfor", "not", "and", "or", "block",
                        "endblock", "extends", "set", "is", "none", "true", "false", "title", "body_class",
                        "header", "content"}
            unexpected = names - keywords - TEMPLATE_NAMES
            self.assertFalse(unexpected, f"{name} refers to {sorted(unexpected)} – is that public?")
            extra = person_fields - SHOWN_PERSON - {"category", "code"}
            self.assertFalse(extra, f"{name} shows {sorted(extra)} of a person – is that public?")


class LabelInZoneTest(unittest.TestCase):
    """Under a zone's header the zone isn't repeated (R27) – on the grid, the
    board and the board's rotation chips."""

    def test_the_zone_is_dropped_from_the_name(self):
        cases = {("Produksjon, uren sone", "Uren sone"): "Produksjon",
                 ("Ansvar daglige rutiner (uren sone)", "Uren sone"): "Ansvar daglige rutiner",
                 ("Produksjon, steril sone", "Steril sone"): "Produksjon",
                 ("Produksjon uren", "Uren sone"): "Produksjon",
                 ("Kontrollsone", "Ren sone"): "Kontrollsone",
                 ("Arbeidsbord/brikkelegging", "Ren sone"): "Arbeidsbord/brikkelegging",
                 ("Uren sone", "Uren sone"): "Uren sone",                 # never empty
                 ("Gangen", None): "Gangen"}
        for (name, zone), expected in cases.items():
            self.assertEqual(service.label_in_zone(name, zone), expected, name)


if __name__ == "__main__":
    unittest.main()
