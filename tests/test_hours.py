"""R41: «Endre arbeidstid» from the plan editor – other hours this day than
turnus and ukeplan say. Kept as an «Endring i vaktlisten» with own times (the
shift code stays), the plan follows, undo puts everything back."""
import datetime as dt
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db, demo, domain, editor, hr_import, importer, planner  # noqa: E402
from test_access import call  # noqa: E402
from test_competency import TODAY, RealModeBase  # noqa: E402


def rows(conn, day, eid):
    return [tuple(r) for r in conn.execute(
        "SELECT function_id, start, end FROM assignments WHERE plan_date = ? AND employee_id = ? ORDER BY start",
        (day.isoformat(), eid))]


def span(conn, day, eid):
    got = rows(conn, day, eid)
    return (min(r[1] for r in got), max(r[2] for r in got)) if got else None


class DemoHoursTest(unittest.TestCase):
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
        planner.suggest_day(self.conn, self.day)
        shifts = planner.day_shifts(self.conn, self.day)
        placed = {r[0] for r in self.conn.execute("SELECT employee_id FROM assignments WHERE plan_date = ?",
                                                  (self.day.isoformat(),))}
        self.eid = next(e for e, s in sorted(shifts.items())
                        if (s["start"], s["end"]) == ("07:00", "15:00") and e in placed)
        self.code = self.conn.execute("SELECT shift_code FROM roster WHERE date = ? AND employee_id = ?",
                                      (self.day.isoformat(), self.eid)).fetchone()[0]
        self.adhoc = planner.plan_structure(self.conn)["adhoc"]

    def tearDown(self):
        self.conn.close()
        db.DEMO_DB_PATH, mode = self.saved
        db.set_mode(mode)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def shift(self):
        s = planner.day_shifts(self.conn, self.day)[self.eid]
        return s["start"], s["end"]

    def test_shorter_hours_cut_the_plan_and_keep_the_code(self):
        message = editor.set_hours(self.conn, self.day, self.eid, "7", "12")
        self.assertIn("07–12", message)
        self.assertIn("var 07–15", message)
        self.assertEqual(self.shift(), ("07:00", "12:00"))
        self.assertEqual(self.conn.execute("SELECT shift_code FROM roster WHERE date = ? AND employee_id = ?",
                                           (self.day.isoformat(), self.eid)).fetchone()[0], self.code)
        self.assertLessEqual(span(self.conn, self.day, self.eid)[1], "12:00")
        self.assertFalse(self.conn.execute(
            "SELECT 1 FROM ansvar_assignments WHERE plan_date = ? AND employee_id = ? AND end > '12:00'",
            (self.day.isoformat(), self.eid)).fetchone())
        self.assertIn(self.eid, editor.own_hours(self.conn, self.day))

    def test_longer_hours_wait_in_fleksibel(self):
        editor.set_hours(self.conn, self.day, self.eid, "6", "15")
        got = rows(self.conn, self.day, self.eid)
        self.assertIn((self.adhoc, "06:00", "07:00"), got)
        self.assertEqual(span(self.conn, self.day, self.eid), ("06:00", "15:00"))

    def test_undo_and_back_to_the_roster(self):
        before = rows(self.conn, self.day, self.eid)
        editor.set_hours(self.conn, self.day, self.eid, "9", "13")
        editor.undo(self.conn, self.day)
        self.assertEqual(self.shift(), ("07:00", "15:00"))
        self.assertEqual(rows(self.conn, self.day, self.eid), before)
        self.assertNotIn(self.eid, editor.own_hours(self.conn, self.day))
        editor.set_hours(self.conn, self.day, self.eid, "7", "12")
        message = editor.set_hours(self.conn, self.day, self.eid, reset=True)
        self.assertIn("igjen 07–15", message)
        self.assertEqual(self.shift(), ("07:00", "15:00"))
        with self.assertRaises(editor.EditError):
            editor.set_hours(self.conn, self.day, self.eid, reset=True)          # nothing to go back from

    def test_bad_input_and_someone_off_duty_are_refused(self):
        for a, b in (("x", "12"), ("7", "7")):
            with self.assertRaises(editor.EditError):
                editor.set_hours(self.conn, self.day, self.eid, a, b)
        off = self.conn.execute("SELECT employee_id FROM employees WHERE employee_id NOT IN "
                                "(SELECT employee_id FROM roster WHERE date = ?) LIMIT 1",
                                (self.day.isoformat(),)).fetchone()[0]
        with self.assertRaises(editor.EditError):
            editor.set_hours(self.conn, self.day, off, "7", "12")

    def test_the_editor_offers_it(self):
        self.conn.close()
        _, _, text, _ = call("GET", f"/plan/dag?date={self.day}")
        self.assertIn("data-work-hours=", text)
        body = urlencode({"date": self.day.isoformat(), "op": "arbeidstid", "ansatt": self.eid,
                          "fra": "07:00", "til": "12:00"}).encode()
        status, _, text, _ = call("POST", "/plan/dag/rutenett/endre", body=body)
        self.assertEqual(status, 200)
        res = json.loads(text)
        self.assertTrue(res["ok"], res["message"])
        self.assertIn("pe-own-hours", res["html"])
        self.conn = db.get_conn()


class WeekendMenuTest(DemoHoursTest):
    """R42: on a weekend (and for the night crew) nobody is in the grid – the
    «på jobb i dag» list carries the same double-click menu."""
    def setUp(self):
        super().setUp()
        self.day = dt.date.today() + dt.timedelta(days=9)
        while self.day.weekday() != 5:
            self.day += dt.timedelta(days=1)
        planner.suggest_day(self.conn, self.day)
        self.crew = sorted(planner.day_shifts(self.conn, self.day))

    def test_the_weekend_list_has_chips_and_its_actions_work(self):
        self.conn.close()
        _, _, text, _ = call("GET", f"/plan/dag?date={self.day}")
        self.assertIn('class="pe-chip pe-crewchip', text)
        for eid in self.crew:
            self.assertIn(f'data-emp="{eid}"', text)
        self.conn = db.get_conn()
        holder = self.conn.execute("SELECT employee_id FROM ansvar_assignments WHERE plan_date = ? ORDER BY start",
                                   (self.day.isoformat(),)).fetchone()
        other = next(e for e in self.crew if not holder or e != holder[0])
        self.conn.close()
        for fields in ({"op": "ansvar", "ansatt": other}, {"op": "arbeidstid", "ansatt": other, "fra": "", "til": "12"}):
            body = urlencode({"date": self.day.isoformat(), **fields}).encode()
            res = json.loads(call("POST", "/plan/dag/rutenett/endre", body=body)[2])
            if fields["op"] == "ansvar":
                self.assertTrue(res["ok"], res["message"])
                self.assertIn("ansvarsvakt", res["message"])
            else:
                self.assertFalse(res["ok"])                    # no «fra»: refused, nothing changed
        self.conn = db.get_conn()
        self.assertTrue(self.conn.execute("SELECT 1 FROM ansvar_assignments WHERE plan_date = ? AND employee_id = ? "
                                          "AND locked = 1", (self.day.isoformat(), other)).fetchone())

    # (the weekday tests of the parent class don't apply here)
    test_shorter_hours_cut_the_plan_and_keep_the_code = None
    test_longer_hours_wait_in_fleksibel = None
    test_undo_and_back_to_the_roster = None
    test_bad_input_and_someone_off_duty_are_refused = None
    test_the_editor_offers_it = None


class RealHoursTest(RealModeBase):
    def setUp(self):
        super().setUp()
        self.kari = self.conn.execute("SELECT employee_id FROM employees WHERE full_name = 'Hansen Kari'").fetchone()[0]
        planner.suggest_day(self.conn, TODAY)

    def roster(self):
        return tuple(self.conn.execute(
            "SELECT shift_code, start_override, end_override FROM roster WHERE date = ? AND employee_id = ?",
            (TODAY.isoformat(), self.kari)).fetchone())

    def test_a_change_in_the_roster_that_outlives_imports_and_undo(self):
        code = self.roster()[0]
        message = editor.set_hours(self.conn, TODAY, self.kari, "7", "12")
        self.assertIn("endring i vaktlisten", message)
        self.assertEqual(self.roster(), (code, "07:00", "12:00"))
        o = self.conn.execute("SELECT kind, code, start, end, note FROM roster_overrides WHERE employee_id = ?",
                              (self.kari,)).fetchone()
        self.assertEqual(tuple(o)[:4], ("tid", code, "07:00", "12:00"))
        self.assertIn("var 07–15", o["note"])
        hr_import.rebuild(self.conn, TODAY)                     # the next import keeps it
        self.assertEqual(self.roster(), (code, "07:00", "12:00"))
        self.assertLessEqual(span(self.conn, TODAY, self.kari)[1], "12:00")
        editor.undo(self.conn, TODAY)
        self.assertEqual(self.roster()[0], code)
        self.assertEqual(planner.day_shifts(self.conn, TODAY)[self.kari]["end"], "15:00")
        self.assertFalse(self.conn.execute("SELECT 1 FROM roster_overrides").fetchone())

    def test_back_to_the_roster_removes_the_change(self):
        editor.set_hours(self.conn, TODAY, self.kari, "8", "15")
        editor.set_hours(self.conn, TODAY, self.kari, reset=True)
        self.assertFalse(self.conn.execute("SELECT 1 FROM roster_overrides").fetchone())
        self.assertEqual(planner.day_shifts(self.conn, TODAY)[self.kari]["start"], "07:00")


if __name__ == "__main__":
    unittest.main()
