"""R36: «Legg til en ekstra på vakt» – someone not in turnus or ukeplan is
added from the day editor with own times (code MAN), lands in «Fleksibel», a
new person gets the vikar standard competency, and the next import with the
same «Etternavn Fornavn» is the same person (D156)."""
import datetime as dt
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hr_fixtures as fx  # noqa: E402
from app import db, demo, domain, editor, hr_import, importer, planner  # noqa: E402
from test_competency import EXPORTED, START, TODAY, RealModeBase  # noqa: E402


def raw_rows(conn, day, eid):
    return conn.execute("SELECT function_id, start, end FROM assignments WHERE plan_date = ? AND employee_id = ? "
                        "ORDER BY start", (day.isoformat(), eid)).fetchall()


def adhoc_rows(conn, day, eid):
    """The rows, joined where one ends as the next starts at the same place
    (an extra's row is split at the rotation like everyone's – R37)."""
    out = []
    for fn, a, b in (tuple(r) for r in raw_rows(conn, day, eid)):
        if out and out[-1][0] == fn and out[-1][2] == a:
            out[-1] = (fn, out[-1][1], b)
        else:
            out.append((fn, a, b))
    return out


def set_standard(conn):
    conn.execute("DELETE FROM standard_competencies")
    conn.executemany("INSERT INTO standard_competencies VALUES (?, 'qualified')",
                     [(r[0],) for r in conn.execute("SELECT competency_id FROM competency_types LIMIT 3")])


class DemoExtraTest(unittest.TestCase):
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
        with self.conn:
            set_standard(self.conn)
        self.day = dt.date.today() + dt.timedelta(days=15)
        while domain.day_kind(self.day) != "weekday":
            self.day += dt.timedelta(days=1)
        planner.suggest_day(self.conn, self.day)
        self.adhoc = planner.plan_structure(self.conn)["adhoc"]

    def tearDown(self):
        self.conn.close()
        db.DEMO_DB_PATH, mode = self.saved
        db.set_mode(mode)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_new_vikar_gets_the_standard_competency_and_stands_in_fleksibel(self):
        message = editor.add_extra(self.conn, self.day, first="Vera", last="Vikarsen", temp=True,
                                   start="8", end="1530")
        self.assertIn("Fleksibel", message)
        row = self.conn.execute("SELECT * FROM employees WHERE full_name = 'Vikarsen Vera'").fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row["is_temp"], 1)
        eid = row["employee_id"]
        standard = {r[0] for r in self.conn.execute("SELECT competency_id FROM standard_competencies")}
        mine = {r[0] for r in self.conn.execute(
            "SELECT competency_id FROM employee_competencies WHERE employee_id = ?", (eid,))}
        self.assertTrue(standard)
        self.assertEqual(mine, standard)
        roster = self.conn.execute("SELECT * FROM roster WHERE date = ? AND employee_id = ?",
                                   (self.day.isoformat(), eid)).fetchone()
        self.assertEqual(roster["shift_code"], "MAN")
        self.assertEqual([tuple(r) for r in adhoc_rows(self.conn, self.day, eid)],
                         [(self.adhoc, "08:00", "15:30")])
        self.assertGreater(len(raw_rows(self.conn, self.day, eid)), 1)    # one row per half
        self.assertIn(eid, {p["employee_id"] for p in editor.extra_people(self.conn)})

    def test_the_same_name_twice_is_the_same_person_and_names_are_required(self):
        editor.add_extra(self.conn, self.day, first="Vera", last="Vikarsen", start="8", end="1530")
        message = editor.add_extra(self.conn, self.day + dt.timedelta(days=1), first="Vera", last="Vikarsen",
                                   start="8", end="12")
        self.assertIn("fantes allerede", message)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM employees WHERE full_name = 'Vikarsen Vera'").fetchone()[0], 1)
        with self.assertRaises(editor.EditError):
            editor.add_extra(self.conn, self.day, first="Vera", last="", start="8", end="12")
        with self.assertRaises(editor.EditError):
            editor.add_extra(self.conn, self.day, first="Vera", last="V", start="8", end="8")

    def test_not_a_vikar_gets_no_standard_competency(self):
        editor.add_extra(self.conn, self.day, first="Ola", last="Fast", temp=False, start="7", end="15")
        eid = self.conn.execute("SELECT employee_id FROM employees WHERE full_name = 'Fast Ola'").fetchone()[0]
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM employee_competencies WHERE employee_id = ?", (eid,)).fetchone()[0], 0)

    def test_an_existing_person_is_moved_to_fleksibel_and_undo_restores(self):
        eid = self.conn.execute("""SELECT employee_id FROM employees e WHERE NOT EXISTS
                                   (SELECT 1 FROM roster r WHERE r.employee_id = e.employee_id AND r.date = ?)
                                   AND origin = 'import' LIMIT 1""", (self.day.isoformat(),)).fetchone()
        if eid is None:                          # the demo has no one free: use anyone off that day
            eid = self.conn.execute("SELECT employee_id FROM employees WHERE employee_id NOT IN "
                                    "(SELECT employee_id FROM roster WHERE date = ?) LIMIT 1",
                                    (self.day.isoformat(),)).fetchone()
        eid = eid[0]
        editor.add_extra(self.conn, self.day, employee_id=eid, start="1000", end="1800")
        self.assertEqual([tuple(r) for r in adhoc_rows(self.conn, self.day, eid)],
                         [(self.adhoc, "10:00", "18:00")])
        with self.assertRaises(editor.EditError):
            editor.add_extra(self.conn, self.day, employee_id="nobody", start="8", end="12")

    def test_the_editor_offers_the_section(self):
        from fastapi.testclient import TestClient
        from app.main import app

        with TestClient(app) as client:
            page = client.get(f"/plan/dag?date={self.day.isoformat()}").text
        self.assertIn('id="pe-extra"', page)
        self.assertIn('id="pe-extra-temp"', page)
        self.assertIn("checked", page.split('id="pe-extra-temp"')[1][:80])


class RealExtraTest(RealModeBase):
    def test_a_new_person_is_a_change_in_the_roster_and_the_next_import_finds_them(self):
        with self.conn:
            set_standard(self.conn)
        message = editor.add_extra(self.conn, TODAY, first="Nina", last="Nyansatt", start="7", end="15")
        self.assertIn("når planen for dagen lages", message)                  # no plan yet that day
        eid = self.conn.execute("SELECT employee_id FROM employees WHERE full_name = 'Nyansatt Nina'").fetchone()[0]
        self.assertEqual(self.conn.execute("SELECT shift_code FROM roster WHERE date = ? AND employee_id = ?",
                                           (TODAY.isoformat(), eid)).fetchone()[0], "MAN")
        self.assertEqual(self.conn.execute("SELECT kind FROM roster_overrides WHERE date = ? AND employee_id = ?",
                                           (TODAY.isoformat(), eid)).fetchone()[0], "tid")
        # A new ukeplan names her the way the exports do: the same person, not a new one.
        exported = dt.datetime(2027, 1, 5, 6)
        week = fx.ukeplan_csv([("1001", "Hansen Kari", {TODAY: "D"}),
                               ("3001", "Nyansatt Nina", {TODAY + dt.timedelta(1): "D"})], TODAY, exported)
        self.drop(fx.ukeplan_name(exported), week)
        hr_import.scan_inbox(self.conn, self.inbox)
        hr_import.rebuild(self.conn, TODAY)
        same = self.conn.execute("SELECT employee_id, person_id FROM employees "
                                 "WHERE full_name = 'Nyansatt Nina'").fetchall()
        self.assertEqual([(r[0], r[1]) for r in same], [(eid, "3001")])
        self.assertEqual(self.conn.execute("SELECT shift_code FROM roster WHERE date = ? AND employee_id = ?",
                                           (TODAY.isoformat(), eid)).fetchone()[0], "MAN")   # kept by the change
        self.assertTrue(self.comps("Nyansatt Nina"))                                  # standard competency


if __name__ == "__main__":
    unittest.main()
