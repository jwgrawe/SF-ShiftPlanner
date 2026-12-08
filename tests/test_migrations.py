"""Numbered migrations (R29): each runs once, in order, and leaves runtime data
that fits the seed of the same version – so the seed reload that follows on
every start never finds a row pointing at something that is gone."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db, importer  # noqa: E402


class SterradPoliklinikkerTest(unittest.TestCase):
    """Migration 1: Poliklinikker/løspakk folds into «Sterrad + poliklinikker/løspakk»."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        db.set_mode("real")
        self.conn = db.get_conn(self.tmp / "t.db")
        db.init_schema(self.conn)
        self.conn.execute("PRAGMA foreign_keys = OFF")
        with self.conn:
            importer.import_seed(self.conn, people=True)
            # a database from before R29: what the old seed and planner wrote
            self.conn.execute("PRAGMA user_version = 0")
            self.conn.execute("INSERT INTO plan_days (plan_date, status) VALUES ('2026-12-01', 'published')")
            self.conn.executemany(
                "INSERT INTO assignments (plan_date, employee_id, function_id, start, end) VALUES (?, ?, ?, ?, ?)",
                [("2026-12-01", "E001", "ren_poliklinikker_lospakk", "07:00", "11:00"),
                 ("2026-12-01", "E002", "ren_sterrad", "07:00", "11:00")])
            self.conn.execute("DELETE FROM employee_competencies WHERE employee_id IN ('E001', 'E002', 'E003')")
            self.conn.executemany(
                "INSERT INTO employee_competencies (employee_id, competency_id, status) VALUES (?, ?, ?)",
                [("E001", "poliklinikker_lospakk", "qualified"),                  # only the old one
                 ("E002", "sterrad", "uncertain"), ("E002", "poliklinikker_lospakk", "qualified"),  # best wins
                 ("E003", "sterrad", "qualified"), ("E003", "poliklinikker_lospakk", "uncertain")])
            self.conn.execute("DELETE FROM staffing_demand WHERE function_ids = 'ren_sterrad'")
            self.conn.executemany(
                "INSERT INTO staffing_demand (row_type, zone_id, function_ids, category, day_type, hour, required, edited) "
                "VALUES ('function_group', 'ren', 'ren_sterrad;ren_poliklinikker_lospakk', 'normal', 'weekday', ?, ?, 1)",
                [(h, 3 if h == 9 else 0) for h in range(24)])
            self.conn.execute("INSERT INTO function_modes (function_id, category, mode, edited) "
                              "VALUES ('ren_poliklinikker_lospakk', 'senvakt', 'etter_behov', 1)")
        self.conn.execute("PRAGMA foreign_keys = ON")

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_everything_points_at_the_one_function_and_competency(self):
        ran = db.migrate(self.conn)
        self.assertEqual(ran, ["_m1_sterrad_poliklinikker"])
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], len(db.MIGRATIONS))
        # the seed reload on the next start finds nothing dangling
        self.conn.execute("PRAGMA foreign_keys = OFF")
        with self.conn:
            importer.import_seed(self.conn, people=False)
            self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.conn.execute("PRAGMA foreign_keys = ON")
        fns = {r[0] for r in self.conn.execute("SELECT function_id FROM assignments")}
        self.assertEqual(fns, {"ren_sterrad"})
        comps = {(r[0], r[1]): r[2] for r in self.conn.execute(
            "SELECT employee_id, competency_id, status FROM employee_competencies WHERE employee_id IN ('E001','E002','E003')")}
        self.assertEqual(comps, {("E001", "sterrad"): "qualified", ("E002", "sterrad"): "qualified",
                                 ("E003", "sterrad"): "qualified"})
        rows = self.conn.execute("SELECT row_type, required, edited FROM staffing_demand "
                                 "WHERE function_ids = 'ren_sterrad' AND hour = 9").fetchall()
        self.assertEqual([tuple(r) for r in rows], [("function", 3, 1)])          # the edited number is kept
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM staffing_demand WHERE function_ids LIKE '%poliklinikker%'")
                         .fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT mode FROM function_modes WHERE function_id = 'ren_sterrad' "
                                           "AND category = 'senvakt'").fetchone()[0], "etter_behov")
        self.assertEqual(self.conn.execute("SELECT name FROM functions WHERE function_id = 'ren_sterrad'").fetchone()[0],
                         "Sterrad + poliklinikker/løspakk")

    def test_each_step_runs_once(self):
        db.migrate(self.conn)
        self.assertEqual(db.migrate(self.conn), [])
        db.init_schema(self.conn)                                  # every start calls it again
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], len(db.MIGRATIONS))


if __name__ == "__main__":
    unittest.main()
