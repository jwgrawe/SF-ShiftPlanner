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
        self.assertEqual(ran[0], "_m1_sterrad_poliklinikker")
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



class StaffingGridTest(unittest.TestCase):
    """Migration 2 (D145): «Vaktgrupper» and P6 become columns of the grid;
    only what a manager chose by hand is carried over."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        db.set_mode("real")
        self.conn = db.get_conn(self.tmp / "t.db")
        db.init_schema(self.conn)
        self.conn.execute("PRAGMA foreign_keys = OFF")
        with self.conn:
            importer.import_seed(self.conn, people=True)
            self.conn.execute("PRAGMA user_version = 1")
            self.conn.execute("CREATE TABLE shift_group_modes (category TEXT PRIMARY KEY, mode TEXT NOT NULL, "
                              "notes TEXT, edited INTEGER NOT NULL DEFAULT 0)")
            self.conn.executemany("INSERT INTO shift_group_modes (category, mode, edited) VALUES (?, ?, ?)",
                                  [("tidligvakt", "planlegg", 0), ("senvakt", "kun_ansvarsvakt", 1),
                                   ("nattevakt", "planlegg", 1), ("helgevakt", "kun_ansvarsvakt", 0)])
            self.conn.execute("INSERT INTO contingency_settings (rule_id, value) VALUES ('P6', 'full')")
        self.conn.execute("PRAGMA foreign_keys = ON")

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_hand_made_choices_become_grid_cells(self):
        self.assertEqual(db.migrate(self.conn)[0], "_m2_staffing_grid")
        self.conn.execute("PRAGMA foreign_keys = OFF")
        with self.conn:
            importer.import_seed(self.conn, people=False)        # the next start: edited rows are kept
        modes = {(r[0], r[1]): r[2] for r in self.conn.execute("SELECT function_id, category, mode FROM function_modes")}
        for f in ("ren_kontrollsone", "ren_arbeidsbord", "uren_produksjon"):
            self.assertEqual(modes[(f, "nattevakt")], "navngitt")     # «planlegg» at night, chosen by hand
            self.assertEqual(modes[(f, "helgevakt")], "navngitt")     # P6 «full»
            self.assertEqual(modes[(f, "senvakt")], "etter_behov")    # «kun ansvarsvakt» on aftenvakt
        self.assertNotIn(("ren_dk_ansvarsvakt", "nattevakt"), modes)  # the DK isn't in the grid
        self.assertIsNone(self.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'shift_group_modes'").fetchone())
        self.assertIsNone(self.conn.execute("SELECT 1 FROM contingency_settings WHERE rule_id = 'P6'").fetchone())



class RotationRolesTest(unittest.TestCase):
    """Migration 3 (D146): swap pairs become one role per function."""

    def make(self, swaps):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        db.set_mode("real")
        conn = db.get_conn(self.tmp / "t.db")
        self.addCleanup(conn.close)
        db.init_schema(conn)
        conn.execute("PRAGMA foreign_keys = OFF")
        with conn:
            importer.import_seed(conn, people=True)
            conn.execute("PRAGMA user_version = 2")
            conn.execute("CREATE TABLE rotation_swaps (swap_id TEXT PRIMARY KEY, name TEXT NOT NULL, side_a TEXT NOT NULL, "
                         "side_b TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, notes TEXT, edited INTEGER NOT NULL DEFAULT 0)")
            conn.executemany("INSERT INTO rotation_swaps (swap_id, name, side_a, side_b, active, edited) VALUES (?, ?, ?, ?, ?, ?)",
                             swaps)
        return conn

    def roles(self, conn):
        db.migrate(conn)
        with conn:
            importer.import_seed(conn, people=False)
        self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'rotation_swaps'").fetchone())
        return {r[0]: r[1] for r in conn.execute("SELECT function_id, role FROM rotation_roles")}

    def test_the_standard_rules_leave_the_seed_roles(self):
        conn = self.make([("uren_arbeidsbord", "U", "zone:uren", "ren_arbeidsbord", 1, 1),     # «edited», but the same
                          ("kontrollsone_arbeidsbord", "K", "ren_kontrollsone", "ren_arbeidsbord", 0, 0)])
        roles = self.roles(conn)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM rotation_roles WHERE edited = 1").fetchone()[0], 0)
        self.assertEqual((roles["uren_gangen"], roles["ren_arbeidsbord"], roles["ren_kontrollsone"]),
                         ("roterer", "reserve", "blir"))

    def test_a_rule_switched_on_by_hand_is_kept(self):
        conn = self.make([("uren_arbeidsbord", "U", "zone:uren", "ren_arbeidsbord", 1, 0),
                          ("kontrollsone_arbeidsbord", "K", "ren_kontrollsone", "ren_arbeidsbord", 1, 1)])
        roles = self.roles(conn)
        self.assertEqual((roles["uren_produksjon"], roles["ren_kontrollsone"], roles["ren_sterrad"]),
                         ("roterer", "roterer", "blir"))


if __name__ == "__main__":
    unittest.main()
