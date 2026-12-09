"""The rule catalogue (D148): every rule the planner enforces has a sentence,
and every sentence points at something the planner enforces – so the
Planregler page can't promise one thing while the planner does another."""
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db, demo, evaluate, importer, rulebook, rules, staffing  # noqa: E402


class CatalogueTest(unittest.TestCase):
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

    def test_every_hard_check_and_weight_has_a_rule_and_back(self):
        enforced = {key for r in rulebook.RULES for key in r.enforced_by}
        known = set(evaluate.HARD_CHECKS) | set(evaluate.WEIGHTS)
        self.assertEqual(known - enforced, set(), "enforced by the planner, but no sentence in the catalogue")
        self.assertEqual(enforced - known, set(), "the catalogue names something the planner doesn't have")

    def test_ids_families_and_kinds(self):
        ids = [r.id for r in rulebook.RULES]
        self.assertEqual(len(ids), len(set(ids)))
        families = {n for n, _, _ in rulebook.FAMILIES}
        for r in rulebook.RULES:
            self.assertIn(r.family, families)
            self.assertTrue(r.id.startswith(f"{r.family}."), r.id)
            self.assertIn(r.kind, rulebook.KIND_LABELS)

    def test_every_sentence_reads_as_a_sentence(self):
        for family in rulebook.model(self.conn)["families"]:
            self.assertTrue(family["rules"], family["name"])
            for r in family["rules"]:
                text = r["text"]
                self.assertTrue(text and text.lstrip("«")[0].isupper() and text.endswith("."), (r["id"], text))
                for bad in ("None", "  ", " ,", "{", "_"):
                    self.assertNotIn(bad, text, (r["id"], text))

    def test_sentences_follow_the_settings(self):
        text = lambda rid: next(r["text"] for f in rulebook.model(self.conn)["families"]  # noqa: E731
                                for r in f["rules"] if r["id"] == rid)
        self.assertIn("kl. 11", text("5.1"))
        rules.save_rotation(self.conn, {"time_tidligvakt": "11:30", "time_mellomvakt": "16:00",
                                        "time_senvakt": "18:00", "time_nattevakt": "", "time_helgevakt": ""})
        self.assertIn("dagvakt kl. 11.30", text("5.1"))
        self.assertIn("helst på Sterrad", text("6.3"))
        rules.save_ansvar(self.conn, {"post_ren_arbeidsbord": "1", "post_ren_sterrad": "",
                                      "group_tidligvakt": "1", "group_senvakt": "1"})
        self.assertIn("helst på Arbeidsbord", text("6.3"))
        self.assertIn("ikke er ført opp på mellomvakt, nattevakt eller helgevakt", text("6.2"))
        staffing.save_function_modes(self.conn, {"mode_ren_kontrollsone_nattevakt": "navngitt"})
        self.assertIn("På nattevakt navngis bare Kontrollsone", text("4.1"))
        self.assertIn("I helgene settes ingen på bestemte funksjoner", text("4.1"))

    def test_the_rotation_text_and_figures_follow_the_settings(self):
        """R32: nothing on the page lags behind Planregler → Rullering."""
        model = lambda: rulebook.model(self.conn)                                   # noqa: E731
        text = lambda rid: next(r["text"] for f in model()["families"] for r in f["rules"] if r["id"] == rid)  # noqa: E731
        self.assertNotIn("Kontrollsone plass", text("5.2"))
        rules.save_roles(self.conn, {"role_ren_kontrollsone": "roterer"})
        self.assertIn("Kontrollsone", text("5.2"))
        self.assertNotIn("Kontrollsone", text("5.4"))
        ren = next(z for z in model()["figures"]["diagram"] if z["zone_id"] == "ren")
        self.assertEqual(next(p["role"] for p in ren["posts"] if p["name"] == "Kontrollsone"), "roterer")
        before = next(r for r in model()["figures"]["timeline"] if r["label"] == "Dagvakt")["split"]
        rules.save_rotation(self.conn, {"time_tidligvakt": "12", "time_mellomvakt": "16:00", "time_senvakt": "18:00",
                                        "time_nattevakt": "", "time_helgevakt": ""})
        after = next(r for r in model()["figures"]["timeline"] if r["label"] == "Dagvakt")
        self.assertGreater(after["split"], before)
        self.assertEqual(after["time"], "12")
        self.assertEqual([r["label"] for r in model()["figures"]["ansvar"]],
                         ["Med driftskoordinator", "Uten driftskoordinator"])

    def test_the_ladder_goes_from_most_to_least_important(self):
        rows = rulebook.model(self.conn)["ladder"]
        weights = [r["weight"] for r in rows[:-1]]
        self.assertEqual(weights, sorted(weights, reverse=True))
        self.assertEqual(rows[0]["key"], "ansvar_gap")
        short = next(r for r in rows if r["key"] == "short")
        self.assertEqual(short["same_as"], "Alt annet sammenlignes med denne")
        excess = next(r for r in rows if r["key"] == "excess")
        self.assertEqual(excess["same_as"], "Som 24 minutter med én for lite")


class EditPagesTest(unittest.TestCase):
    """Every «Endre» link on the overview leads to a page that exists."""

    def test_links(self):
        from tests.test_access import call
        tmp = Path(tempfile.mkdtemp())
        saved = (db.DEMO_DB_PATH, db.MODE)
        try:
            db.DEMO_DB_PATH = tmp / "demo.db"
            db.set_mode("demo")
            conn = db.get_conn()
            db.init_schema(conn)
            conn.execute("PRAGMA foreign_keys = OFF")
            with conn:
                importer.import_seed(conn, people=True)
            conn.execute("PRAGMA foreign_keys = ON")
            demo.ensure(conn)
            conn.close()
            urls = {r.edit[1].split("#")[0] for r in rulebook.RULES if r.edit} | {"/admin/regler"}
            for url in sorted(urls):
                status, _, body, _ = call("GET", url)
                self.assertEqual(status, 200, url)
        finally:
            db.DEMO_DB_PATH, mode = saved
            db.set_mode(mode)
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
