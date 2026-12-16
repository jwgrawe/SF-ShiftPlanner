"""Worktable rows on Arbeidsbord (R26, D133): a fair random basis the
managers adjust – every row one before any gets two, the two-table rows
next, then doubling up; kept across the rotation; editable rows."""
import datetime as dt
import shutil
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db, demo, importer, planner, service, staffing  # noqa: E402

DAY = "2027-03-02"
T07, T11 = dt.datetime(2027, 3, 2, 7), dt.datetime(2027, 3, 2, 11)


class WorktableTest(unittest.TestCase):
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

    def assign(self, people, start=T07, day=DAY, fixed=None, extra=None):
        assigned = {(e, start): "ren_arbeidsbord" for e in people}
        assigned.update(extra or {})
        return planner.assign_worktables(self.conn, day, "ren_arbeidsbord", assigned, fixed or {})

    def counts(self, out, start=T07):
        return Counter(row for (e, s), row in out.items() if s == start)

    def test_every_row_one_then_the_two_table_rows_then_doubling_up(self):
        five = self.counts(self.assign([f"E{i:03d}" for i in range(1, 6)]))
        self.assertEqual(five, Counter({"orta_kopa": 1, "ort": 1, "oye_onh": 1, "kop": 1, "hlop_nop": 1}))
        seven = self.counts(self.assign([f"E{i:03d}" for i in range(1, 8)]))
        self.assertEqual((seven["ort"], seven["kop"]), (2, 2))          # the two-table rows next
        twelve = self.counts(self.assign([f"E{i:03d}" for i in range(1, 13)]))
        self.assertEqual(sum(twelve.values()), 12)
        # more than the stations (only by hand now – the planner sends the rest to Fleksibel, R36):
        # spread over the departments, not per station
        self.assertLessEqual(max(twelve.values()) - min(twelve.values()), 1)

    def test_few_people_fill_the_rows_at_the_top_first(self):
        three = self.counts(self.assign(["E001", "E002", "E003"]))
        self.assertEqual(set(three), {"orta_kopa", "ort", "oye_onh"})

    def test_the_order_of_people_varies_from_day_to_day(self):
        people = [f"E{i:03d}" for i in range(1, 6)]
        days = [self.assign(people, day=f"2027-03-{d:02d}") for d in range(2, 9)]
        seen = {tuple(sorted((e, row) for (e, _), row in d.items())) for d in days}
        self.assertGreater(len(seen), 1)

    def test_a_whole_shift_on_arbeidsbord_changes_row_once_and_locked_rows_stay(self):
        """R36: for some variation, whoever is on Arbeidsbord on both sides of the
        rotation changes row; a locked row stays."""
        people = ["E001", "E002", "E003", "E004", "E005"]
        after = {(e, T11): "ren_arbeidsbord" for e in people}
        out = self.assign(people, extra=after, fixed={("E001", T07): "hlop_nop"})
        self.assertEqual(out[("E001", T07)], "hlop_nop")
        changed = [e for e in people if out[(e, T07)] != out[(e, T11)]]
        self.assertEqual(changed, people)
        self.assertEqual(Counter(out[(e, T11)] for e in people),
                         Counter({"orta_kopa": 1, "ort": 1, "oye_onh": 1, "kop": 1, "hlop_nop": 1}))

    def test_no_row_doubled_while_another_is_empty_across_blocks(self):
        """R36: people already on a row from an earlier block count, so a later
        block fills the empty departments first."""
        t1330, t1400 = T07.replace(hour=13, minute=30), T07.replace(hour=14)
        assigned = {("A", t1330): "ren_arbeidsbord", ("B", t1330): "ren_arbeidsbord", ("C", t1400): "ren_arbeidsbord"}
        ends = {k: T07.replace(hour=18) for k in assigned}
        out = planner.assign_worktables(self.conn, DAY, "ren_arbeidsbord", assigned, {}, ends)
        self.assertEqual(len(set(out.values())), 3)

    def test_a_planned_day_gives_everyone_on_arbeidsbord_a_row(self):
        demo.ensure(self.conn)
        today = dt.date.today()
        tuesday = today + dt.timedelta(days=(7 - today.weekday()) % 7 + 1)
        planner.suggest_day(self.conn, tuesday)
        rows = [r for r in service.day_assignments(self.conn, tuesday) if r["function_id"] == "ren_arbeidsbord"]
        self.assertTrue(rows)
        self.assertTrue(all(r["worktable_name"] for r in rows))
        others = [r for r in service.day_assignments(self.conn, tuesday) if r["function_id"] != "ren_arbeidsbord"]
        self.assertFalse([r for r in others if r["worktable_id"]])

    def test_the_rows_can_be_edited_reordered_and_removed(self):
        rows = staffing.model(self.conn)["worktables"]
        form = {}
        for i, r in enumerate(reversed(rows), start=1):                  # reversed order
            form.update({f"id_{i}": r["row_id"], f"name_{i}": r["name"], f"tables_{i}": str(r["tables"]),
                         f"active_{i}": "1"})
        form.update({"remove_1": "1"})                                  # the last one (HLOP/NOP) goes
        n = len(rows) + 1
        form.update({f"id_{n}": "", f"name_{n}": "GYN", f"tables_{n}": "1", f"active_{n}": "1"})
        message = staffing.save_worktables(self.conn, form)
        self.assertIn("«GYN» lagt til", message)
        names = [r["name"] for r in staffing.model(self.conn)["worktables"]]
        self.assertEqual(names[0], "KOP/KVOP/ORTB/KOPB")
        self.assertEqual(names[-1], "GYN")
        self.assertNotIn("HLOP/NOP", names)
        with self.conn:
            importer.seed_rules(self.conn)                               # edits survive the seed
        self.assertEqual(staffing.model(self.conn)["worktables"][0]["name"], "KOP/KVOP/ORTB/KOPB")
        with self.assertRaises(staffing.Invalid):
            staffing.save_worktables(self.conn, {"id_1": "ort", "name_1": "ORT", "tables_1": "0"})


if __name__ == "__main__":
    unittest.main()
