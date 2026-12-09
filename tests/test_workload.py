"""Arbeidsbelastning (D151): intensity painted per function and hour in the
app, kept through seed reloads, used by the planner, reset to the seed."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db, exposure, importer, rulebook, rules, workload  # noqa: E402


class WorkloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        db.set_mode("demo")
        self.conn = db.get_conn(self.tmp / "t.db")
        db.init_schema(self.conn)
        self.reload()

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def reload(self):
        self.conn.execute("PRAGMA foreign_keys = OFF")
        with self.conn:
            importer.import_seed(self.conn, people=True)
        self.conn.execute("PRAGMA foreign_keys = ON")

    def windows(self, f):
        return sorted((a, b, i) for a, b, i in workload.windows_of(workload.profiles(self.conn)[f]))

    def test_windows_round_trip_and_cross_midnight(self):
        hours = [0.0] * 24
        for h in (22, 23, 0, 1):
            hours[h] = 1.0
        hours[12] = 0.5
        self.assertEqual(workload.windows_of(hours), [("00:00", "02:00", 1.0), ("12:00", "13:00", 0.5),
                                                      ("22:00", "24:00", 1.0)])

    def test_a_painted_profile_is_used_and_survives_the_seed(self):
        text = workload.save(self.conn, {"uren_gangen": {str(h): 0.5 for h in range(7, 12)}})
        self.assertIn("Gangen: 07–22 moderat tungt", text)
        self.assertEqual(self.windows("uren_gangen"), [("07:00", "22:00", 0.5)])
        self.reload()                                                     # an update restarts the app
        self.assertEqual(self.windows("uren_gangen"), [("07:00", "22:00", 0.5)])
        self.assertTrue(any(w[0] == "uren_gangen" and w[1].hour == 7 for w in exposure.windows(self.conn)))
        seven_one = next(r["text"] for f in rulebook.model(self.conn)["families"] for r in f["rules"] if r["id"] == "7.1")
        self.assertIn("Gangen kl. 07–22", seven_one)
        rules.reset(self.conn)
        self.assertEqual(self.windows("uren_gangen"), [("12:00", "22:00", 0.5)])

    def test_bad_input_is_refused(self):
        for bad in ({"tull": {"8": 1.0}}, {"uren_gangen": {"25": 1.0}}, {"uren_gangen": {"8": 0.7}}):
            with self.assertRaises(workload.Invalid):
                workload.save(self.conn, bad)


if __name__ == "__main__":
    unittest.main()
