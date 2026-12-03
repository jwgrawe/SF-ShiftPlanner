"""scripts/anonymise_db.py: the copy to share has no names, ids, titles or
free text from the original – and refuses to exist if anything slips through."""
import datetime as dt
import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import absences, db, demo, importer, planner  # noqa: E402
from scripts import anonymise_db  # noqa: E402


class AnonymiseDbTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = (db.DEMO_DB_PATH, db.MODE)
        db.DEMO_DB_PATH = self.tmp / "real.db"
        db.set_mode("demo")
        conn = db.get_conn()
        db.init_schema(conn)
        conn.execute("PRAGMA foreign_keys = OFF")
        with conn:
            importer.import_seed(conn, people=True)
        conn.execute("PRAGMA foreign_keys = ON")
        demo.ensure(conn)
        day = dt.date.today() + dt.timedelta(days=1)
        planner.suggest_day(conn, day)
        someone = conn.execute("SELECT employee_id FROM roster WHERE date = ? LIMIT 1", (day.isoformat(),)).fetchone()[0]
        absences.register(conn, someone, day, "Syk", note="lege kl. 14")
        with conn:
            conn.execute("UPDATE employees SET person_id = '12345678'")
            conn.execute("INSERT INTO day_info (plan_date, info, updated_at) VALUES (?, 'Ring Kari', '')", (day.isoformat(),))
            conn.execute("INSERT INTO import_log (at, text, area) VALUES ('', 'Importert for alle', 'import')")
        self.names = {r[0] for r in conn.execute("SELECT display_name FROM employees")} | {
            r[0] for r in conn.execute("SELECT full_name FROM employees WHERE full_name IS NOT NULL")}
        self.counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                       for t in ("employees", "assignments", "employee_competencies", "ansvar_assignments")}
        conn.close()
        self.out = self.tmp / "out" / "anonym.db"
        self.out.parent.mkdir()

    def tearDown(self):
        db.DEMO_DB_PATH, mode = self.saved
        db.set_mode(mode)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_it(self):
        return anonymise_db.anonymise(self.tmp / "real.db", self.out, self.tmp / "key.json", self.tmp / "report.txt")

    def test_the_copy_keeps_the_structure_and_loses_the_people(self):
        before = (self.tmp / "real.db").read_bytes()
        self.run_it()
        self.assertEqual((self.tmp / "real.db").read_bytes(), before)        # the original is untouched
        copy = sqlite3.connect(self.out)
        for table, n in self.counts.items():
            self.assertEqual(copy.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], n, table)
        ids = {r[0] for r in copy.execute("SELECT employee_id FROM employees")}
        self.assertTrue(all(i.startswith("anon") for i in ids))
        for table in ("assignments", "roster", "employee_competencies", "ansvar_assignments", "absences"):
            used = {r[0] for r in copy.execute(f"SELECT DISTINCT employee_id FROM {table}")}
            self.assertTrue(used <= ids, table)                                # consistent across tables
        raw = self.out.read_bytes()
        for name in self.names:
            self.assertNotIn(name.encode(), raw, name)
        self.assertNotIn(b"12345678", raw)
        self.assertNotIn("lege kl. 14".encode(), raw)
        self.assertNotIn(b"Syk", raw)
        self.assertNotIn(b"Ring Kari", raw)
        self.assertEqual(copy.execute("SELECT COUNT(*) FROM import_log").fetchone()[0], 0)
        key = json.loads((self.tmp / "key.json").read_text(encoding="utf-8"))
        self.assertEqual(len(key), self.counts["employees"])
        self.assertTrue((self.tmp / "report.txt").read_text(encoding="utf-8").startswith("Anonymisert"))

    def test_a_name_left_anywhere_stops_it(self):
        name = sorted(self.names)[0]
        conn = sqlite3.connect(self.tmp / "real.db")
        with conn:
            conn.execute("UPDATE zones SET notes = ? WHERE zone_id = 'uren'", (f"Spør {name} om nøkler",))
        conn.close()
        with self.assertRaises(SystemExit) as stop:
            self.run_it()
        self.assertIn("zones.notes", str(stop.exception))
        self.assertFalse(self.out.exists())
        self.assertFalse((self.tmp / "key.json").exists())


if __name__ == "__main__":
    unittest.main()
