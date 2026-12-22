"""R43: a helgevakt code (H1/H2) on a weekday – julaften, nyttårsaften – is
planned like any shift, in the group its hours say (or Vaktkoder's choice);
weekends and holidays keep the weekend rule. The side box beside the grid is
titled by who is in it, not «Nattevakt» by default."""
import datetime as dt
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import db, demo, domain, importer, plangrid, planner, shift_codes  # noqa: E402


class WeekdayGroupTest(unittest.TestCase):
    def test_the_hours_decide(self):
        self.assertEqual(planner.weekday_group("08:00", "16:00"), "tidligvakt")
        self.assertEqual(planner.weekday_group("07:00", "15:00"), "tidligvakt")
        self.assertEqual(planner.weekday_group("10:00", "18:00"), "mellomvakt")
        self.assertEqual(planner.weekday_group("12:00", "20:00"), "mellomvakt")
        self.assertEqual(planner.weekday_group("14:00", "22:00"), "senvakt")
        self.assertEqual(planner.weekday_group("22:00", "07:00"), "nattevakt")


class WeekdayHTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = (db.DEMO_DB_PATH, db.MODE)
        db.DEMO_DB_PATH = self.tmp / "demo.db"
        db.set_mode("demo")
        self.conn = db.get_conn()
        db.init_schema(self.conn)
        self.conn.execute("PRAGMA foreign_keys = OFF")
        with self.conn:
            importer.import_seed(self.conn, people=True)
        self.conn.execute("PRAGMA foreign_keys = ON")
        demo.ensure(self.conn)
        self.day = dt.date.today() + dt.timedelta(days=15)
        while domain.day_kind(self.day) != "weekday":
            self.day += dt.timedelta(days=1)
        # Two day-shift people get H codes that day, as on julaften.
        shifts = planner.day_shifts(self.conn, self.day)
        day_people = sorted(e for e, s in shifts.items() if s["category"] == "tidligvakt")
        self.h1, self.h2 = day_people[:2]
        with self.conn:
            for eid, code in ((self.h1, "H1"), (self.h2, "H2")):
                self.conn.execute("UPDATE roster SET shift_code = ?, start_override = NULL, end_override = NULL, "
                                  "category_override = NULL WHERE date = ? AND employee_id = ?",
                                  (code, self.day.isoformat(), eid))

    def tearDown(self):
        self.conn.close()
        db.DEMO_DB_PATH, mode = self.saved
        db.set_mode(mode)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def placed(self, day=None):
        return {r[0] for r in self.conn.execute("SELECT employee_id FROM assignments WHERE plan_date = ?",
                                                ((day or self.day).isoformat(),))}

    def test_h_codes_on_a_weekday_are_planned_in_the_grid(self):
        shifts = planner.day_shifts(self.conn, self.day)
        self.assertEqual(shifts[self.h1]["category"], "tidligvakt")     # H1 08–16
        self.assertEqual(shifts[self.h2]["category"], "mellomvakt")     # H2 10–18
        planner.suggest_day(self.conn, self.day)
        self.assertTrue({self.h1, self.h2} <= self.placed())
        g = plangrid.build(self.conn, self.day)
        self.assertFalse({p["employee_id"] for p in g["crew"]} & {self.h1, self.h2})

    def test_vaktkoder_can_say_how_a_code_counts_on_weekdays(self):
        shift_codes.save(self.conn, {"code": "H2", "existing": "1", "kind": "vanlig", "start": "10:00",
                                     "end": "18:00", "category": "helgevakt", "weekday_category": "senvakt"})
        self.assertEqual(planner.day_shifts(self.conn, self.day)[self.h2]["category"], "senvakt")
        row = next(c for c in shift_codes.overview(self.conn, dt.date.today())["codes"] if c["code"] == "H2")
        self.assertEqual(row["weekday_label"], "aftenvakt")
        # Back to «from the times»
        shift_codes.save(self.conn, {"code": "H2", "existing": "1", "kind": "vanlig", "start": "10:00",
                                     "end": "18:00", "category": "helgevakt", "weekday_category": ""})
        self.assertEqual(planner.day_shifts(self.conn, self.day)[self.h2]["category"], "mellomvakt")

    def test_weekends_keep_the_weekend_rule(self):
        saturday = self.day + dt.timedelta(days=(5 - self.day.weekday()) % 7)
        shifts = planner.day_shifts(self.conn, saturday)
        self.assertTrue(shifts)
        self.assertTrue(all(s["category"] == "helgevakt" for s in shifts.values()
                            if s["code"] in ("H1", "H2")))
        planner.suggest_day(self.conn, saturday)
        g = plangrid.build(self.conn, saturday)
        self.assertEqual(g["crew_title"], "På jobb i dag")

    def test_the_side_box_is_titled_by_who_is_in_it(self):
        planner.suggest_day(self.conn, self.day)
        g = plangrid.build(self.conn, self.day)
        cats = {p["shift_category"] for p in g["crew"]}
        if cats == {"nattevakt"}:
            self.assertEqual(g["crew_title"], "Nattevakt")
            self.assertFalse(g["crew_mixed"])
        self.assertNotIn("Helgevakt", g["crew_title"])


if __name__ == "__main__":
    unittest.main()
