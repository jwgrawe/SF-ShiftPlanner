"""«Hvorfor?» and the plan summary in the editor (D149): explanations in the
catalogue's words, with rule numbers that exist on Planregler."""
import datetime as dt
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import domain, db, demo, explain, importer, planner, rulebook  # noqa: E402


class ExplainTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.saved = (db.DEMO_DB_PATH, db.MODE)
        db.DEMO_DB_PATH = cls.tmp / "demo.db"
        db.set_mode("demo")
        conn = db.get_conn()
        db.init_schema(conn)
        conn.execute("PRAGMA foreign_keys = OFF")
        with conn:
            importer.import_seed(conn, people=True)
        conn.execute("PRAGMA foreign_keys = ON")
        demo.ensure(conn)
        cls.day = dt.date.today() + dt.timedelta(days=2)
        while domain.day_kind(cls.day) != "weekday":      # also skips public holidays
            cls.day += dt.timedelta(days=1)
        planner.suggest_day(conn, cls.day)
        conn.close()

    @classmethod
    def tearDownClass(cls):
        db.DEMO_DB_PATH, mode = cls.saved
        db.set_mode(mode)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.conn = db.get_conn()

    def tearDown(self):
        self.conn.close()

    def explanations(self):
        return {e: explain.person(self.conn, self.day, e) for e in planner.day_shifts(self.conn, self.day)}

    def test_every_line_reads_well_and_points_at_a_real_rule(self):
        for e, r in self.explanations().items():
            self.assertTrue(r["lines"], e)
            for line in r["lines"]:
                self.assertTrue(line["text"][0].isupper() and line["text"].endswith("."), line["text"])
                self.assertNotIn("None", line["text"])
                if line["rule"]:
                    self.assertIn(line["rule"], rulebook.BY_ID, line)

    def test_the_rotation_and_the_night_are_explained(self):
        rules = {line["rule"] for r in self.explanations().values() for line in r["lines"]}
        self.assertIn("5.2", rules)                                 # someone swapped with the reserve
        night = [r for e, r in self.explanations().items()
                 if planner.day_shifts(self.conn, self.day)[e]["category"] == "nattevakt"]
        if night:
            self.assertEqual(night[0]["lines"][0]["rule"], "4.1")

    def test_summary(self):
        s = explain.summary(self.conn, self.day)
        self.assertEqual(s["parts"][0]["text"], "Ingen regler er brutt")
        for part in s["parts"][1:]:                        # R34: every chip has the cases behind it
            self.assertTrue(part["lines"], part["text"])
            self.assertTrue(part["tip"])
            for line in part["lines"]:
                self.assertTrue(line["what"] and line["when"].startswith("kl. "), line)
        self.assertNotIn("ble stående", " ".join(p["text"] for p in s["parts"]))
        stay = [p["text"] for p in s["parts"] if p["key"] == "stay"]
        self.assertTrue(all(t.endswith(" rullerer ikke") for t in stay), stay)   # R39: present tense
        self.assertIsNone(explain.summary(self.conn, self.day + dt.timedelta(days=60)))

    def test_a_fresh_plan_ignores_the_old_one_but_keeps_locks(self):
        from app import editor, problem as problem_mod
        self.assertTrue(problem_mod.build(self.conn, self.day).previous)
        self.assertEqual(problem_mod.build(self.conn, self.day, fresh=True).previous, {})
        text = editor.repropose(self.conn, self.day, fresh=True)
        self.assertIn("Hele planen er laget på nytt", text)
        self.assertEqual(editor.last_edit(self.conn, self.day), "Hele planen på nytt")

    def test_route(self):
        from tests.test_access import call
        e = next(iter(planner.day_shifts(self.conn, self.day)))
        status, _, body, _ = call("GET", f"/plan/dag/hvorfor?date={self.day}&ansatt={e}")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["lines"])
        status, _, body, _ = call("GET", f"/plan/dag?date={self.day}")
        self.assertIn("pe-summary", body)
        self.assertIn("Hvorfor står", body)                         # the menu item is in the editor's script


if __name__ == "__main__":
    unittest.main()
