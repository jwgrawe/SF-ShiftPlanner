"""R33: the Kompetanse page asks for what's missing – new people with nothing
filled in (they can't be placed), and «Ukjent» marks."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import competency, db, importer  # noqa: E402


class NoticesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        db.set_mode("demo")
        self.conn = db.get_conn(self.tmp / "t.db")
        db.init_schema(self.conn)
        self.conn.execute("PRAGMA foreign_keys = OFF")
        with self.conn:
            importer.import_seed(self.conn, people=True)
        self.conn.execute("PRAGMA foreign_keys = ON")

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_lacking_and_unknown(self):
        before = competency.matrix(self.conn)
        e1, e2 = [r["key"] for r in before["rows"][:2]]
        with self.conn:
            self.conn.execute("DELETE FROM employee_competencies WHERE employee_id = ?", (e1,))
            self.conn.execute("UPDATE employee_competencies SET status = 'uncertain' WHERE employee_id = ? "
                              "AND rowid IN (SELECT rowid FROM employee_competencies WHERE employee_id = ? LIMIT 2)",
                              (e2, e2))
        after = competency.matrix(self.conn)
        self.assertIn(e1, [r["key"] for r in after["lacking"]])
        self.assertGreaterEqual(after["unknown_people"], 1)
        self.assertGreaterEqual(after["unknown_marks"], 1)
        self.assertEqual(competency.attention(self.conn), len(after["lacking"]))


if __name__ == "__main__":
    unittest.main()
