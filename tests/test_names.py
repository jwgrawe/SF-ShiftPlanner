"""Visningsnavn (R40, D160): a name shown on the plan instead of the first name."""
import shutil
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from app import applog, competency, db, demo, hr_import, importer, names  # noqa: E402
from scripts import anonymise_db  # noqa: E402
from test_access import call  # noqa: E402
from test_competency import TODAY, RealModeBase  # noqa: E402


def board(conn, full_name):
    return conn.execute("SELECT display_name FROM employees WHERE full_name = ?", (full_name,)).fetchone()[0]


def eid(conn, full_name):
    return conn.execute("SELECT employee_id FROM employees WHERE full_name = ?", (full_name,)).fetchone()[0]


class RealModeNamesTest(RealModeBase):
    def test_the_visningsnavn_replaces_the_first_name_and_outlives_a_rebuild(self):
        self.assertEqual(board(self.conn, "Hansen Kari"), "Kari H.")
        message = names.set_preferred(self.conn, eid(self.conn, "Hansen Kari"), "  Kia ")
        self.assertEqual(board(self.conn, "Hansen Kari"), "Kia H.")
        self.assertIn("«Kia H.»", message)
        hr_import.rebuild(self.conn, TODAY)                       # the next import keeps it
        self.assertEqual(board(self.conn, "Hansen Kari"), "Kia H.")
        log = applog.entries(self.conn, "kompetanse")
        self.assertTrue(any("visningsnavn «Kia»" in e["text"] for e in log), log)

    def test_names_stay_unique_with_a_visningsnavn(self):
        with self.conn:
            self.conn.execute("INSERT INTO employees (employee_id, display_name, works_at, full_name, origin) "
                              "VALUES ('X1', '', 'sf', 'Holm Kia', 'import')")
        names.set_preferred(self.conn, eid(self.conn, "Hansen Kari"), "Kia")
        self.assertEqual({board(self.conn, "Hansen Kari"), board(self.conn, "Holm Kia")}, {"Kia Ha.", "Kia Ho."})

    def test_empty_or_the_first_name_removes_it(self):
        kari = eid(self.conn, "Hansen Kari")
        names.set_preferred(self.conn, kari, "Kia")
        names.set_preferred(self.conn, kari, "")
        self.assertEqual(board(self.conn, "Hansen Kari"), "Kari H.")
        self.assertEqual(names.preferred(self.conn), {})
        names.set_preferred(self.conn, kari, "Kari")              # the first name itself: nothing stored
        self.assertEqual(names.preferred(self.conn), {})
        self.assertIn("Ingen endring", names.set_preferred(self.conn, kari, "Kari"))

    def test_only_a_name_is_accepted(self):
        kari = eid(self.conn, "Hansen Kari")
        for good in ("Anne-Lise", "O'Neil", "J. P.", "Åse Marie", "Kia"):
            self.assertEqual(names.validate(good), good)
        for bad in ("K1a", "<b>Kia</b>", "Kia!", "x" * 31, "Kia  -"):
            with self.assertRaises(names.Invalid, msg=bad):
                names.set_preferred(self.conn, kari, bad)
        with self.assertRaises(names.Invalid):
            names.set_preferred(self.conn, "finnesikke", "Kia")
        self.assertEqual(board(self.conn, "Hansen Kari"), "Kari H.")

    def test_the_matrix_shows_the_visningsnavn(self):
        names.set_preferred(self.conn, eid(self.conn, "Hansen Kari"), "Kia")
        rows = {r["full_name"]: r for r in competency.matrix(self.conn)["rows"]}
        self.assertEqual((rows["Hansen Kari"]["preferred"], rows["Hansen Kari"]["given"],
                          rows["Hansen Kari"]["display"]), ("Kia", "Kari", "Kia H."))
        self.assertEqual((rows["Olsen Tor"]["preferred"], rows["Olsen Tor"]["given"]), ("", "Tor"))


class DemoNamesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = (db.DEMO_DB_PATH, db.MODE)
        db.DEMO_DB_PATH = self.tmp / "demo.db"
        db.set_mode("demo")
        self.conn = db.get_conn()
        db.init_schema(self.conn)
        self.reload()
        demo.ensure(self.conn)
        self.first = self.conn.execute(
            "SELECT employee_id, first_name, display_name FROM employees WHERE works_at = 'sf' "
            "ORDER BY employee_id LIMIT 1").fetchone()

    def reload(self):
        self.conn.execute("PRAGMA foreign_keys = OFF")
        with self.conn:
            importer.import_seed(self.conn, people=True)
        self.conn.execute("PRAGMA foreign_keys = ON")

    def tearDown(self):
        self.conn.close()
        db.DEMO_DB_PATH, mode = self.saved
        db.set_mode(mode)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def shown(self):
        return self.conn.execute("SELECT display_name FROM employees WHERE employee_id = ?",
                                 (self.first["employee_id"],)).fetchone()[0]

    def test_the_seed_name_gets_the_visningsnavn_and_keeps_it_after_a_restart(self):
        expected = "Zara" + self.first["display_name"][len(self.first["first_name"]):]
        names.set_preferred(self.conn, self.first["employee_id"], "Zara")
        self.assertEqual(self.shown(), expected)
        self.reload()                                            # every start reloads the seed staff
        self.assertEqual(self.shown(), expected)
        names.set_preferred(self.conn, self.first["employee_id"], "")
        self.assertEqual(self.shown(), self.first["display_name"])

    def test_the_page_has_the_new_tab_name_and_the_dialog(self):
        self.conn.close()
        status, _, text, _ = call("GET", "/admin/kompetanse")
        self.assertEqual(status, 200)
        self.assertIn("Ansatte og kompetanse", text)
        self.assertIn('id="name-dialog"', text)
        self.assertIn(f'data-eid="{self.first["employee_id"]}"', text)
        body = urlencode({"employee_id": self.first["employee_id"], "visningsnavn": "Zara"}).encode()
        status, headers, _, _ = call("POST", "/admin/kompetanse/visningsnavn", body=body)
        self.assertEqual(status, 303)
        _, _, text, _ = call("GET", headers["location"][0])
        self.assertIn("visningsnavn «Zara»", text)
        self.assertIn('class="mx-rename is-set"', text)
        body = urlencode({"employee_id": self.first["employee_id"], "visningsnavn": "Zara", "fjern": "1"}).encode()
        call("POST", "/admin/kompetanse/visningsnavn", body=body)
        body = urlencode({"employee_id": self.first["employee_id"], "visningsnavn": "Z4ra"}).encode()
        _, headers, _, _ = call("POST", "/admin/kompetanse/visningsnavn", body=body)
        _, _, text, _ = call("GET", headers["location"][0])
        self.assertIn("bare ha bokstaver", text)
        self.conn = db.get_conn()
        self.assertEqual(self.shown(), self.first["display_name"])

    def test_the_anonymised_copy_has_no_visningsnavn(self):
        names.set_preferred(self.conn, self.first["employee_id"], "Zorbalina")
        self.conn.close()
        out = self.tmp / "out" / "anon.db"
        out.parent.mkdir()
        anonymise_db.anonymise(db.DEMO_DB_PATH, out, self.tmp / "key.json", self.tmp / "report.txt")
        self.assertNotIn(b"Zorbalina", out.read_bytes())
        copy = sqlite3.connect(out)
        self.assertEqual(copy.execute("SELECT COUNT(*) FROM employee_names").fetchone()[0], 0)
        copy.close()
        self.conn = db.get_conn()


if __name__ == "__main__":
    unittest.main()
