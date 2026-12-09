"""Administrasjon → Grunnbemanning (R26, D132, D137): the numbers per hour
and the modes are the app's – edited values survive the seed, wrong input is
refused; the table shows every function, zone by zone."""
import datetime as dt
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
        self.assertTrue(rows[0]["label"].startswith("Uren sone – totalt"))
        self.assertTrue(all(r["row_type"] != "total_on_duty" for r in rows))
        self.assertEqual(self.row("Kontrollsone")["hours"][7:12], [1, 1, 1, 1, 2])

    def test_the_columns_go_dagvakt_aftenvakt_nattevakt_split_at_the_rotation(self):
        model = staffing.model(self.conn)
        self.assertEqual(model["hours"], list(range(7, 24)) + list(range(0, 7)))
        groups = model["column_groups"]
        self.assertEqual([(g["label"], g["span"]) for g in groups],
                         [("Dagvakt", "07–15"), ("Aftenvakt", "15–22"), ("Nattevakt", "22–07")])
        self.assertEqual([[s["label"] for s in g["subs"]] for g in groups],
                         [["før 11", "etter 11"], ["før 18", "etter 18"], [""]])
        self.assertEqual(sum(g["width"] for g in groups), 24)
        self.assertEqual([(g["first"], g["last"]) for g in groups], [(0, 7), (8, 14), (15, 23)])
        self.assertTrue(model["night_unused"])                            # nights: only the ansvarsvakt

    def test_every_function_is_in_the_table(self):
        model = staffing.model(self.conn)
        listed = {(sec["zone_id"], r["label"]): r["kind"] for sec in model["sections"] for r in sec["rows"]}
        self.assertEqual([sec["name"] for sec in model["sections"]], ["Uren sone", "Ren sone", "Steril sone", "Utposter"])
        self.assertTrue(model["sections"][-1]["inactive"])                    # shown, not planned (R29/5)
        self.assertEqual(listed[("ren", "Ren sone – totalt")], "total")       # «totalt» for every zone
        shown = {f for sec in model["sections"] for r in sec["rows"] for f in r.get("function_ids", "").split(";")}
        active = {r[0] for r in self.conn.execute(
            "SELECT function_id FROM functions WHERE active = 'yes' AND staffing_mode <> 'adhoc'")}
        self.assertEqual(active - shown, set())                         # each one, under its zone's header
        self.assertEqual(listed[("uren", "Produksjon")], "rest")                    # uren: the rest of «totalt»
        self.assertEqual(listed[("ren", "Driftskoordinator")], "info")             # by its shift code
        self.assertEqual(listed[("ren", "Ansvarsvakt")], "info")
        self.assertEqual(listed[("ren", "Arbeidsbord/brikkelegging")], "rest")    # the department's rest, worked out (R32)
        self.assertEqual(listed[("steril", "Gang/vognvaskere")], "info")              # steril: ad hoc in the zone
        self.assertEqual(listed[("ren", "Sterrad + poliklinikker/løspakk")], "fn")    # one function (R29)
        self.assertEqual(listed[("steril", "Steril sone – totalt")], "total")
        self.assertEqual(listed[("steril", "Produksjon")], "info")

    def test_a_function_without_numbers_gets_them_when_saved(self):
        with self.conn:
            self.conn.execute("DELETE FROM staffing_demand WHERE function_ids = 'uren_gangen'")
        row = next(r for r in staffing.model(self.conn)["rows"] if r["function_ids"] == "uren_gangen")
        self.assertTrue(row["new"])
        staffing.save_numbers(self.conn, [{"key": row["key"], "hour": 16, "value": 2}])
        row = next(r for r in staffing.model(self.conn)["rows"] if r["function_ids"] == "uren_gangen")
        self.assertFalse(row["new"])
        self.assertEqual(row["hours"][16], 2)
        self.assertTrue(row["edited"])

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
        staffing.save_function_modes(self.conn, {"mode_ren_kontrollsone_nattevakt": "navngitt",
                                                 "mode_ren_kontrollsone_mellomvakt": "etter_behov",
                                                 "mode_uren_gangen_tidligvakt": "navngitt"})
        with self.conn:
            importer.seed_rules(self.conn)
        modes = service.function_modes(self.conn)
        self.assertEqual(modes[("ren_kontrollsone", "nattevakt")], "navngitt")
        self.assertEqual(modes[("ren_kontrollsone", "mellomvakt")], "etter_behov")
        self.assertEqual(modes[("uren_gangen", "tidligvakt")], "navngitt")
        self.assertEqual(modes[("uren_gangen", "nattevakt")], "etter_behov")     # untouched: the seed
        with self.assertRaises(staffing.Invalid):
            staffing.save_function_modes(self.conn, {"mode_ren_kontrollsone_senvakt": "tull"})

    def test_a_group_is_planned_when_something_is_named_in_it(self):
        monday, saturday = dt.date(2026, 11, 23), dt.date(2026, 11, 21)
        self.assertNotIn("nattevakt", service.planned_categories(self.conn, monday))
        self.assertEqual(service.planned_categories(self.conn, saturday), set())
        staffing.save_function_modes(self.conn, {"mode_ren_kontrollsone_nattevakt": "navngitt",
                                                 "mode_ren_arbeidsbord_helgevakt": "navngitt"})
        self.assertIn("nattevakt", service.planned_categories(self.conn, monday))
        self.assertIn("helgevakt", service.planned_categories(self.conn, saturday))
        self.assertIn(("ren_kontrollsone", "helgevakt"), service.etter_behov(self.conn, saturday))


if __name__ == "__main__":
    unittest.main()
