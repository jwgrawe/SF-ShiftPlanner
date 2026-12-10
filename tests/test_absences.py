"""A partial absence (R29): «borte 14–15» on a 07–15 shift shortens the plan
to 07–14 – the rest of the plan stands, a new proposal keeps it, and the
warning only speaks up about a real clash."""
import datetime as dt
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import domain, absences, checks, db, demo, importer, planner, plangrid  # noqa: E402


def next_weekday(day: dt.date) -> dt.date:
    while domain.day_kind(day) != "weekday":          # also skips public holidays
        day += dt.timedelta(days=1)
    return day


class PartialAbsenceTest(unittest.TestCase):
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
        self.day = next_weekday(dt.date.today() + dt.timedelta(days=15))
        planner.suggest_day(self.conn, self.day)
        # someone on a 07–15 dagvakt, placed 07–11 and 11–15
        shifts = planner.day_shifts(self.conn, self.day)
        self.who = next(e for e, s in sorted(shifts.items())
                        if (s["start"], s["end"]) == ("07:00", "15:00") and s["code"] not in ("DK", "DKK"))

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def placements(self):
        return [tuple(r) for r in self.conn.execute(
            "SELECT start, end, function_id FROM assignments WHERE plan_date = ? AND employee_id = ? ORDER BY start",
            (self.day.isoformat(), self.who))]

    def kinds(self):
        return {f["kind"] for f in checks.day_checks(self.conn, self.day)}

    def test_the_last_hour_away_shortens_the_plan(self):
        before = self.placements()
        self.assertEqual([(a, b) for a, b, _ in before], [("07:00", "11:00"), ("11:00", "15:00")])
        absences.register(self.conn, self.who, self.day, "Annet", "14:00", "15:00")
        after = self.placements()
        self.assertEqual(after, [before[0], ("11:00", "14:00", before[1][2])])     # same places, shorter
        self.assertNotIn("absent_assigned", self.kinds())
        self.assertNotIn("off_duty", self.kinds())
        # the planner sees the shorter shift: a new proposal doesn't put them back until 15
        self.assertEqual(planner.day_shifts(self.conn, self.day)[self.who]["end"], "14:00")
        planner.suggest_day(self.conn, self.day)
        self.assertEqual(self.placements()[-1][1], "14:00")
        # board and paper show the hours they are there
        grid = plangrid.build(self.conn, self.day)
        hours = {p["hours"] for z in grid["zones"] for r in z["rows"] for c in r["cells"].values() for p in c
                 if p["employee_id"] == self.who}
        self.assertEqual(hours, {"07–14"})

    def test_an_hour_in_the_middle_splits_the_placement(self):
        before = self.placements()
        absences.register(self.conn, self.who, self.day, "Annet", "09:00", "10:00")
        self.assertEqual([(a, b) for a, b, _ in self.placements()],
                         [("07:00", "09:00"), ("10:00", "11:00"), ("11:00", "15:00")])
        self.assertEqual({f for _, _, f in self.placements()[:2]}, {before[0][2]})
        self.assertNotIn("absent_assigned", self.kinds())

    def test_a_whole_day_away_removes_them(self):
        absences.register(self.conn, self.who, self.day, "Annet")
        self.assertEqual(self.placements(), [])
        self.assertNotIn(self.who, planner.day_shifts(self.conn, self.day))

    def test_the_warning_is_for_a_real_clash_only(self):
        absences.register(self.conn, self.who, self.day, "Annet", "14:00", "15:00")
        with self.conn:                                   # someone puts the hour back by hand
            self.conn.execute("UPDATE assignments SET end = '15:00' WHERE plan_date = ? AND employee_id = ? "
                              "AND start = '11:00'", (self.day.isoformat(), self.who))
        found = [f for f in checks.day_checks(self.conn, self.day) if f["kind"] == "absent_assigned"]
        self.assertEqual(len(found), 1)
        self.assertIn("borte 14:00–15:00", found[0]["text"])
        self.assertIn("11:00–15:00", found[0]["text"])


if __name__ == "__main__":
    unittest.main()
