"""The optimising planner (R29, D140) on days with the real mix of shift
times – the mix that made the step-by-step planner stack people at the edge
hours, skip the aftenvakt rotation and move people between ren and steril
(R29 points 5–8 and 10)."""
import datetime as dt
import shutil
import sys
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import domain, db, demo, evaluate, importer, optimiser, planner, problem, service  # noqa: E402

AFTEN = ["A", "A1", "A2", "A4"]          # 14–22, 13:30–21, 15–22, 14:30–22
DAG = ["D", "D1", "D2"]                  # 07–15, 07–14, 08–15


@unittest.skipUnless(optimiser.available(), "highspy is not installed")
class RealisticDaysTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        db.set_mode("demo")
        cls.conn = db.get_conn(cls.tmp / "t.db")
        db.init_schema(cls.conn)
        cls.conn.execute("PRAGMA foreign_keys = OFF")
        with cls.conn:
            importer.import_seed(cls.conn, people=True)
        cls.conn.execute("PRAGMA foreign_keys = ON")
        demo.ensure(cls.conn)
        today = dt.date.today()
        cls.days = [today - dt.timedelta(days=today.weekday()) + dt.timedelta(days=14 + i) for i in range(3)]
        c = cls.conn
        for i, day in enumerate(cls.days):
            d = day.isoformat()
            rows = c.execute("SELECT r.employee_id, s.category, r.shift_code FROM roster r "
                             "JOIN shift_codes s ON s.code = r.shift_code WHERE date = ?", (d,)).fetchall()
            with c:
                for j, r in enumerate(x for x in rows if x["category"] == "senvakt"):
                    c.execute("UPDATE roster SET shift_code = ? WHERE date = ? AND employee_id = ?",
                              (AFTEN[(i + j) % 4], d, r["employee_id"]))
                for j, r in enumerate(x for x in rows if x["category"] == "tidligvakt"
                                      and x["shift_code"] not in ("DK", "DKK")):
                    c.execute("UPDATE roster SET shift_code = ? WHERE date = ? AND employee_id = ?",
                              (DAG[(i + j) % 3], d, r["employee_id"]))
            planner.suggest_day(c, day)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def evaluated(self, day):
        p = problem.build(self.conn, day)
        rows = service.day_assignments(self.conn, day)
        return p, rows, evaluate.evaluate(p, evaluate.placement_from_rows(p, rows))

    def test_no_hard_rule_is_broken(self):
        for day in self.days:
            _, _, ev = self.evaluated(day)
            self.assertEqual(ev.hard, [], day)

    def test_no_stacking_for_an_edge_hour(self):
        """R29 point 7: never 4 in Kontrollsone because 18–21 and 18–22 were filled one after the other."""
        for day in self.days:
            p, _, ev = self.evaluated(day)
            for (posts, t), extra in ev.excess.items():
                self.assertTrue(t.hour == 14 or extra <= 1, f"{day} {sorted(posts)} kl. {t:%H}: {extra} for mange")
            self.assertLessEqual(sum(ev.excess.values()), 3, day)

    def test_aftenvakt_rotates_and_arbeidsbord_is_not_emptied(self):
        """R29 point 8: at 18:00 uren goes to Arbeidsbord and Arbeidsbord to uren."""
        for day in self.days:
            p, rows, ev = self.evaluated(day)
            moves18 = [(a, b) for person, a, b in ev.moves if p.people[person].category == "senvakt"]
            self.assertTrue(any(a in p.side_a and b in p.side_b for a, b in moves18), day)
            self.assertTrue(any(a in p.side_b and b in p.side_a for a, b in moves18), day)
            evening = defaultdict(float)
            for r in rows:
                s, e = service._to_datetimes(day, r)
                if r["function_id"] == "ren_arbeidsbord" and s.hour >= 18:
                    evening[r["employee_id"]] += 1
            self.assertGreaterEqual(len(evening), 2, day)

    def test_the_optimiser_beats_the_step_by_step_planner(self):
        day = self.days[0]
        _, _, best = self.evaluated(day)
        planner.ENGINE = "greedy"
        try:
            planner.suggest_day(self.conn, day)
            _, _, old = self.evaluated(day)
        finally:
            planner.ENGINE = "optimal"
            planner.suggest_day(self.conn, day)
        self.assertLess(best.score, old.score)
        self.assertLessEqual(len(best.hard), len(old.hard))

    def test_the_same_day_comes_out_the_same(self):
        day = self.days[1]
        first = sorted(tuple(r) for r in self.conn.execute(
            "SELECT employee_id, function_id, start, end FROM assignments WHERE plan_date = ?", (day.isoformat(),)))
        planner.suggest_day(self.conn, day)
        again = sorted(tuple(r) for r in self.conn.execute(
            "SELECT employee_id, function_id, start, end FROM assignments WHERE plan_date = ?", (day.isoformat(),)))
        self.assertEqual(first, again)


class FallbackTest(unittest.TestCase):
    def test_without_highs_the_step_by_step_planner_is_used(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            db.set_mode("demo")
            conn = db.get_conn(tmp / "t.db")
            db.init_schema(conn)
            conn.execute("PRAGMA foreign_keys = OFF")
            with conn:
                importer.import_seed(conn, people=True)
            conn.execute("PRAGMA foreign_keys = ON")
            demo.ensure(conn)
            day = dt.date.today() + dt.timedelta(days=15)
            while domain.day_kind(day) != "weekday":          # also skips public holidays
                day += dt.timedelta(days=1)
            saved = optimiser.available
            optimiser.available = lambda: False
            try:
                self.assertGreater(planner.suggest_day(conn, day), 0)
            finally:
                optimiser.available = saved
            conn.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class RobustnessTest(unittest.TestCase):
    """A solver that can't run (e.g. blocked on a locked-down PC) or a
    day that fails must never end in «Internal Server Error»."""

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
        while domain.day_kind(self.day) != "weekday":    # also skips public holidays
            self.day += dt.timedelta(days=1)

    def tearDown(self):
        self.conn.close()
        db.DEMO_DB_PATH, mode = self.saved
        db.set_mode(mode)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_a_solver_that_fails_falls_back_and_says_why(self):
        saved = optimiser.available, optimiser.solve
        optimiser.available = lambda: True

        def broken(_):
            raise PermissionError("[WinError 5] Ingen tilgang: _core.pyd")
        optimiser.solve = broken
        try:
            self.assertGreater(planner.suggest_day(self.conn, self.day), 0)       # a plan all the same
        finally:
            optimiser.available, optimiser.solve = saved
        log = [r[0] for r in self.conn.execute("SELECT text FROM import_log WHERE area = 'plan'")]
        self.assertTrue(any("Optimeringen virket ikke" in line and "_core.pyd" in line for line in log), log)

    def test_a_day_that_fails_is_reported_not_crashed(self):
        from tests.test_access import call
        saved = planner.suggest_day
        bad = self.day

        def flaky(conn, date, source="forslag"):
            if date == bad:
                raise ValueError("noe rart i dataene")
            return saved(conn, date, source)
        planner.suggest_day = flaky
        try:
            status, headers, _, _ = call("POST", "/plan/generer", body=f"start={bad}&days=2".encode())
        finally:
            planner.suggest_day = saved
        self.assertEqual(status, 303)
        location = headers.get("location", [""])[0]
        self.assertIn("melding=", location)
        status, _, text, _ = call("GET", location)
        self.assertEqual(status, 200)
        self.assertIn("Kunne ikke lage forslag for", text)


if __name__ == "__main__":
    unittest.main()
