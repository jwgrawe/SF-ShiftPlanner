"""scripts/anonymise_db.py: the copy to share has no names, ids, titles or
free text from the original – and refuses to exist if anything slips through."""
import datetime as dt
import json
import re
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import absences, db, demo, domain, hr_import, importer, planner  # noqa: E402
from scripts import anonymise_db  # noqa: E402
from tests import test_pages  # noqa: E402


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


class LivedInAnonymiseTest(unittest.TestCase):
    """The real pipeline's database – HR imports, pending cells, entered
    times, roster changes, published plans – the shape it has on the PC."""
    setUp = test_pages.RealModePagesTest.setUp
    tearDown = test_pages.RealModePagesTest.tearDown
    drop = test_pages.RealModePagesTest.drop
    make_lived_in = test_pages.RealModePagesTest.make_lived_in

    def test_a_lived_in_database(self):
        saved_now = domain.local_now
        domain.local_now = lambda: test_pages.NOW
        try:
            self.make_lived_in()
        finally:
            domain.local_now = saved_now
        real = db.REAL_DB_PATH
        conn = sqlite3.connect(real)
        filled = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                  for t in ("roster", "roster_pending", "roster_overrides", "assignments", "import_rows")}
        names = [r[0] for r in conn.execute("SELECT full_name FROM employees WHERE full_name IS NOT NULL")]
        conn.close()
        self.assertTrue(all(filled.values()), filled)                     # every kind of row is there
        out = self.tmp / "anon" / "copy.db"
        out.parent.mkdir()
        anonymise_db.anonymise(real, out, self.tmp / "key.json", self.tmp / "report.txt")
        raw = out.read_bytes()
        copy = sqlite3.connect(out)
        texts = []
        for (table,) in copy.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
            for col in [r[1] for r in copy.execute(f"PRAGMA table_info({table})")]:
                texts += [v for (v,) in copy.execute(f"SELECT DISTINCT {col} FROM {table} WHERE typeof({col}) = 'text'")]
        shipped = anonymise_db.shipped_texts()                   # the app's own texts («Vikar med …»)
        words = {w.lower() for v in texts if v.strip() not in shipped for w in re.findall(r"[\wæøåÆØÅ]+", v)}
        for name in names:
            self.assertNotIn(name.encode(), raw, name)                      # never the whole name
            for part in name.split():                                        # nor any part, as a word
                self.assertNotIn(part.lower(), words, part)
        self.assertEqual(copy.execute("SELECT COUNT(*) FROM import_rows").fetchone()[0], 0)
        self.assertEqual(copy.execute("SELECT COUNT(*) FROM roster_pending WHERE raw <> ''").fetchone()[0], 0)
        self.assertGreater(copy.execute("SELECT COUNT(*) FROM assignments").fetchone()[0], 0)
        copy.close()


if __name__ == "__main__":
    unittest.main()
