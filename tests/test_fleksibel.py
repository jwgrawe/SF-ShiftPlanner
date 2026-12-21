"""R36: Arbeidsbord gets no more people than it has stations; the rest are in
«Fleksibel» (the ad hoc placement), at the top of the editor, at the bottom on
paper, and asked about before publishing."""
import datetime as dt
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db, demo, domain, evaluate, importer, planner, plangrid, problem, service  # noqa: E402


class FleksibelTest(unittest.TestCase):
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
            conn.execute("UPDATE worktables SET active = 0 WHERE row_id NOT IN "
                         "(SELECT row_id FROM worktables ORDER BY sort_order LIMIT 3)")   # few stations
        conn.execute("PRAGMA foreign_keys = ON")
        demo.ensure(conn)
        cls.day = dt.date.today() + dt.timedelta(days=15)          # a draft (the demo publishes this week)
        while domain.day_kind(cls.day) != "weekday":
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

    def test_arbeidsbord_never_has_more_than_its_stations_and_the_rest_are_fleksibel(self):
        day = problem.build(self.conn, self.day)
        self.assertGreater(day.bord_capacity, 0)
        placement = evaluate.placement_from_rows(day, service.day_assignments(self.conn, self.day))
        cov = evaluate.coverage(day, placement)
        # (the handover hour – two crews at once – isn't counted, as for «too many»: R37 sweep)
        self.assertLessEqual(max(v for t, v in cov[day.remainder].items() if t not in day.handover),
                             day.bord_capacity + 1e-6)
        self.assertTrue(any(p == day.adhoc for p in placement.values()), "the overflow is in Fleksibel")
        self.assertEqual(evaluate.evaluate(day, placement).bord_over, {})

    def test_fleksibel_is_first_in_the_editor_and_asked_about_before_publishing(self):
        from tests.test_access import call
        status, _, body, _ = call("GET", f"/plan/dag?date={self.day}")
        self.assertEqual(status, 200)
        # R39: a strip of its own right above the plan's headings – not a zone
        self.assertLess(body.index('class="pe-flex"'), body.index('class="pg-groups"'))
        self.assertNotIn('class="pg-zone adhoc"', body)
        self.assertIn('data-row="adhoc"', body)                          # still a place to drop people
        # R39: «Planen og merknader» folded up – nothing is open until a manager asks
        self.assertRegex(body, r'<details class="pe-attention[^"]*" id="pe-attention">')
        # … and the «Ny person» part of «Legg til en ekstra» stays hidden until no one is found:
        # its own «display: flex» must not override the hidden attribute
        self.assertIn('id="pe-extra-new" hidden', body)
        css = (Path(__file__).resolve().parent.parent / "app" / "static" / "app.css").read_text(encoding="utf-8")
        self.assertIn("[hidden] { display: none !important; }", css)
        self.assertNotIn("dra dem dit de trengs", body)              # R37: managers know
        self.assertIn("fortsatt i Fleksibel", body)             # the confirm (tojson escapes «å»)
        self.assertTrue(service.fleksibel_people(self.conn, self.day))
        g = plangrid.build(self.conn, self.day)
        self.assertEqual(g["zones"][-1]["zone_id"], "adhoc")            # on paper: at the bottom


if __name__ == "__main__":
    unittest.main()
