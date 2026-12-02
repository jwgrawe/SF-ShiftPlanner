"""Administrasjon → Bemanning (R26, D132): the numbers per hour and the
modes are the app's – edited values survive the seed, wrong input is refused."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db, importer, service, staffing  # noqa: E402


class StaffingTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        db.set_mode("demo")
        self.conn = db.get_conn(self.tmp / "t.db")
        db.init_schema(self.conn)
        self.conn.execute("PRAGMA foreign_keys = OFF")
        with self.conn:
            importer.import_seed(self.conn, people=False)

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def row(self, label_start):
        return next(r for r in staffing.model(self.conn)["rows"] if r["label"].startswith(label_start))

    def test_the_model_shows_what_the_planner_uses(self):
        rows = staffing.model(self.conn)["rows"]
        self.assertTrue(rows[0]["label"].startswith("Uren sone – i alt"))
        self.assertTrue(all(r["row_type"] != "total_on_duty" for r in rows))
        self.assertEqual(self.row("Kontrollsone")["hours"][7:12], [1, 1, 1, 1, 2])
        self.assertEqual([b["label"] for b in staffing.model(self.conn)["blocks"]],
                         ["Natt", "Dag før", "Dag etter", "Aften før", "Aften etter", "Natt"])

    def test_edited_numbers_stay_when_the_seed_is_loaded_again(self):
        key = self.row("Kontrollsone")["key"]
        message = staffing.save_numbers(self.conn, [{"key": key, "hour": h, "value": 3} for h in (8, 9)])
        self.assertIn("2 timer endret", message)
        with self.conn:
            importer.import_seed(self.conn, people=False)               # a restart / an update
        row = self.row("Kontrollsone")
        self.assertEqual(row["hours"][7:11], [1, 3, 3, 1])
        self.assertTrue(row["edited"])
        self.assertFalse(self.row("Steril")["edited"])                    # others still follow the seed
        staffing.reset(self.conn)
        self.assertEqual(self.row("Kontrollsone")["hours"][8], 1)

    def test_wrong_input_is_refused(self):
        key = self.row("Kontrollsone")["key"]
        for change in ({"key": "tull", "hour": 8, "value": 1}, {"key": key, "hour": 24, "value": 1},
                       {"key": key, "hour": 8, "value": "x"}, {"key": key, "hour": 8, "value": 99}):
            with self.assertRaises(staffing.Invalid):
                staffing.save_numbers(self.conn, [change])

    def test_modes_are_saved_and_survive_the_seed(self):
        staffing.save_group_modes(self.conn, {"mode_nattevakt": "planlegg"})
        staffing.save_function_modes(self.conn, {"eb_ren_kontrollsone_mellomvakt": "1",
                                                 "eb_uren_manuell_rengjoring_tidligvakt": "1"})
        with self.conn:
            importer.seed_rules(self.conn)
        self.assertEqual(service.shift_group_modes(self.conn)["nattevakt"], "planlegg")
        modes = service.function_modes(self.conn)
        self.assertEqual(modes[("ren_kontrollsone", "mellomvakt")], "etter_behov")
        self.assertEqual(modes[("uren_gangen", "tidligvakt")], "navngitt")   # unticked → named
        with self.assertRaises(staffing.Invalid):
            staffing.save_group_modes(self.conn, {"mode_senvakt": "tull"})


if __name__ == "__main__":
    unittest.main()
