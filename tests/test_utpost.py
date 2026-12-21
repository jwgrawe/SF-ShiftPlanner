"""R37: utposter by hand. An utpost shift waits in «Fleksibel – utposter» and
is dragged onto an utpost for the whole shift; anyone else can work on an
utpost for part of the shift (time away from the department's plan) or be
on call to one (☎) from where they stand. The planner never places anyone
on an utpost, and keeps what a manager put there."""
import datetime as dt
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import checks, db, demo, domain, editor, evaluate, importer, planner, plangrid, problem, service  # noqa: E402


class UtpostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = (db.DEMO_DB_PATH, db.MODE)
        db.DEMO_DB_PATH = self.tmp / "demo.db"
        db.set_mode("demo")
        self.conn = db.get_conn()
        db.init_schema(self.conn)
        self.conn.execute("PRAGMA foreign_keys = OFF")
        with self.conn:
            importer.import_seed(self.conn, people=True)
        self.conn.execute("PRAGMA foreign_keys = ON")
        demo.ensure(self.conn)
        self.day = dt.date.today() + dt.timedelta(days=15)
        while domain.day_kind(self.day) != "weekday":
            self.day += dt.timedelta(days=1)
        planner.suggest_day(self.conn, self.day)

    def tearDown(self):
        self.conn.close()
        db.DEMO_DB_PATH, mode = self.saved
        db.set_mode(mode)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def someone_on(self, function_id):
        return self.conn.execute("SELECT employee_id FROM assignments WHERE plan_date = ? AND function_id = ? "
                                 "ORDER BY start LIMIT 1", (self.day.isoformat(), function_id)).fetchone()[0]

    def cells_of(self, g, employee_id):
        return {(r["row_id"], k): p for z in g["zones"] for r in z["rows"] for k, ps in r["cells"].items()
                for p in ps if p["employee_id"] == employee_id}

    def test_part_of_a_shift_on_an_utpost_is_time_away_and_survives_a_new_proposal(self):
        remainder = planner.plan_structure(self.conn)["remainder"]
        who = self.someone_on(remainder)
        g = plangrid.build(self.conn, self.day)
        first = next(c["key"] for c in g["columns"] if c["key"] in plangrid.spans_of(self.conn, self.day, who))
        editor.move(self.conn, self.day, who, first, "utpost_gastrolab")
        day = problem.build(self.conn, self.day)
        placement = evaluate.placement_from_rows(day, service.day_assignments(self.conn, self.day))
        self.assertNotIn("utpost_gastrolab", placement.values())          # not a post the planner knows
        self.assertTrue(all(h.index != 0 for h in day.halves_of(who)))   # that half is away
        planner.suggest_day(self.conn, self.day)                          # «Nytt forslag»
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM assignments WHERE plan_date = ? AND employee_id = ? "
                                           "AND function_id = 'utpost_gastrolab'", (self.day.isoformat(), who)
                                           ).fetchone()[0], 1)
        cells = self.cells_of(plangrid.build(self.conn, self.day), who)
        self.assertIn(("utpost_gastrolab", first), cells)
        self.assertFalse([k for k in cells if k[1] == first and k[0] != "utpost_gastrolab"])  # nowhere else then

    def test_the_planner_never_puts_anyone_on_an_utpost(self):
        for d in range(5):
            day = self.day + dt.timedelta(days=d)
            if domain.day_kind(day) != "weekday":
                continue
            planner.suggest_day(self.conn, day)
            self.assertFalse(self.conn.execute(
                "SELECT 1 FROM assignments a JOIN functions f USING (function_id) WHERE a.plan_date = ? "
                "AND f.zone_id = 'utpost'", (day.isoformat(),)).fetchone())

    def test_on_call_marks_the_person_everywhere_and_can_be_undone(self):
        who = self.someone_on(planner.plan_structure(self.conn)["remainder"])
        message = editor.set_oncall(self.conn, self.day, who, "utpost_kir_pol")
        self.assertIn("kan tilkalles til Kir. Pol.", message)
        g = plangrid.build(self.conn, self.day)
        cells = self.cells_of(g, who)
        here = [p for (row, _), p in cells.items() if row != "utpost_kir_pol"]
        self.assertTrue(here and all(p["oncall"] == "Kir. Pol." for p in here))   # ☎ beside the name
        self.assertTrue([p for (row, _), p in cells.items() if row == "utpost_kir_pol" and p.get("oncall_only")])
        self.assertEqual(g["utpost_side"][0]["name"], "Kir. Pol.")
        self.assertEqual(len(g["utpost_side"][0]["oncall"]), 1)
        # the plan is unchanged: on call is not a placement
        self.assertFalse(self.conn.execute("SELECT 1 FROM assignments WHERE plan_date = ? AND employee_id = ? AND "
                                           "function_id = 'utpost_kir_pol'", (self.day.isoformat(), who)).fetchone())
        editor.undo(self.conn, self.day)
        self.assertFalse(self.conn.execute("SELECT 1 FROM oncall").fetchone())
        editor.set_oncall(self.conn, self.day, who, "utpost_kir_pol")
        editor.set_oncall(self.conn, self.day, who, "")
        self.assertFalse(self.conn.execute("SELECT 1 FROM oncall").fetchone())
        with self.assertRaises(editor.EditError):
            editor.set_oncall(self.conn, self.day, who, "ren_kontrollsone")         # not an utpost

    def test_an_utpost_shift_waits_in_its_pool_and_goes_to_an_utpost_for_the_whole_shift(self):
        someone = self.someone_on(planner.plan_structure(self.conn)["remainder"])
        with self.conn:
            self.conn.execute("UPDATE roster SET shift_code = 'U16' WHERE date = ? AND employee_id = ?",
                              (self.day.isoformat(), someone))
        planner.suggest_day(self.conn, self.day)
        g = plangrid.build(self.conn, self.day)
        self.assertEqual({row for row, _ in self.cells_of(g, someone)}, {"utpost-pool"})
        with self.assertRaises(editor.EditError):
            editor.place_utpost(self.conn, self.day, self.someone_on("ren_kontrollsone"), "utpost_kop_barn")
        editor.place_utpost(self.conn, self.day, someone, "utpost_kop_barn")
        rows = self.conn.execute("SELECT function_id, start, end FROM assignments WHERE plan_date = ? AND employee_id = ?",
                                 (self.day.isoformat(), someone)).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("utpost_kop_barn", "09:00", "16:00")])
        editor.place_utpost(self.conn, self.day, someone, "utpost-pool")       # back to the pool
        self.assertEqual({row for row, _ in self.cells_of(plangrid.build(self.conn, self.day), someone)}, {"utpost-pool"})

    def test_an_utpost_shift_can_be_put_in_a_department_row_and_the_planner_counts_it(self):
        """R38: now and then someone on an utpost shift helps in the department."""
        someone = self.someone_on(planner.plan_structure(self.conn)["remainder"])
        with self.conn:
            self.conn.execute("UPDATE roster SET shift_code = 'U16' WHERE date = ? AND employee_id = ?",
                              (self.day.isoformat(), someone))
        planner.suggest_day(self.conn, self.day)
        spans = plangrid.spans_of(self.conn, self.day, someone)
        self.assertEqual(len(spans), 2)                                     # 09–11 and 11–16
        first, second = sorted(spans, key=lambda k: spans[k][0])
        editor.move(self.conn, self.day, someone, first, "ren_kontrollsone")
        cells = self.cells_of(plangrid.build(self.conn, self.day), someone)
        self.assertEqual(set(cells), {("ren_kontrollsone", first), ("utpost-pool", second)})
        # «Nytt forslag» keeps it, counts it and doesn't place the rest of the shift
        day = problem.build(self.conn, self.day)
        self.assertEqual([h.key for h in day.halves_of(someone)], [(someone, 0)])
        self.assertIn((someone, 0), day.locked)
        self.assertNotIn(someone, day.ansvar_people)
        planner.suggest_day(self.conn, self.day)
        rows = self.conn.execute("SELECT function_id, start, end, locked FROM assignments WHERE plan_date = ? "
                                 "AND employee_id = ?", (self.day.isoformat(), someone)).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("ren_kontrollsone", "09:00", "11:00", 1)])
        self.assertFalse(planner.plan_out_of_date(self.conn, self.day))
        self.assertFalse({f["kind"] for f in checks.day_checks(self.conn, self.day)} & {"off_duty", "shift_changed"})
        # the whole shift there; then onto an utpost after all – the department rows go
        editor.move(self.conn, self.day, someone, second, "ren_kontrollsone", whole=True)
        self.assertEqual({row for row, _ in self.cells_of(plangrid.build(self.conn, self.day), someone)},
                         {"ren_kontrollsone"})
        editor.place_utpost(self.conn, self.day, someone, "utpost_kir_pol")
        self.assertEqual({row for row, _ in self.cells_of(plangrid.build(self.conn, self.day), someone)},
                         {"utpost_kir_pol"})
        # from the utpost into a department row for one half: the utpost keeps the other
        editor.move(self.conn, self.day, someone, second, "ren_kontrollsone")
        rows = self.conn.execute("SELECT function_id, start, end FROM assignments WHERE plan_date = ? AND "
                                 "employee_id = ? ORDER BY start", (self.day.isoformat(), someone)).fetchall()
        self.assertEqual([tuple(r) for r in rows], [("utpost_kir_pol", "09:00", "11:00"),
                                                    ("ren_kontrollsone", "11:00", "16:00")])
        planner.suggest_day(self.conn, self.day)
        rows2 = self.conn.execute("SELECT function_id, start, end FROM assignments WHERE plan_date = ? AND "
                                  "employee_id = ? ORDER BY start", (self.day.isoformat(), someone)).fetchall()
        self.assertEqual([tuple(r) for r in rows2], [tuple(r) for r in rows])

    def test_the_board_shows_the_phone_and_the_utpost_beside_the_plan(self):
        who = self.someone_on(planner.plan_structure(self.conn)["remainder"])
        editor.set_oncall(self.conn, self.day, who, "utpost_kir_pol")
        with self.conn:
            self.conn.execute("UPDATE plan_days SET status = 'published' WHERE plan_date = ?", (self.day.isoformat(),))
        start = self.conn.execute("SELECT MIN(start) FROM assignments WHERE plan_date = ? AND employee_id = ?",
                                  (self.day.isoformat(), who)).fetchone()[0]
        now = dt.datetime.combine(self.day, domain.parse_time(start)) + dt.timedelta(minutes=30)
        model = service.build_display_model(self.conn, now)
        name = self.conn.execute("SELECT display_name FROM employees WHERE employee_id = ?", (who,)).fetchone()[0]
        mine = [p for z in model["zones"] for f in z["functions"] for p in f["people"] if p["display_name"] == name]
        self.assertTrue(any(p.get("oncall") == "Kir. Pol." for p in mine))
        utpost = next(z for z in model["zones"] if z["zone_id"] == "utpost")
        self.assertTrue(utpost["side"])
        self.assertEqual([(f["function_name"], [p["display_name"] for p in f["people"]]) for f in utpost["functions"]],
                         [("Kir. Pol.", [name])])

    def test_the_editor_shows_the_utposter_in_a_box_beside_the_plan(self):
        """R39: not rows in the plan – a box to the right, every utpost a place to drop someone."""
        from tests.test_access import call
        who = self.someone_on(planner.plan_structure(self.conn)["remainder"])
        editor.set_oncall(self.conn, self.day, who, "utpost_kir_pol")
        status, _, body, _ = call("GET", f"/plan/dag?date={self.day}")
        self.assertEqual(status, 200)
        self.assertNotIn('class="pg-zone utpost"', body)
        box = body[body.index('class="pg-box pe-upbox"'):]
        self.assertGreater(body.index('class="pg-box pe-upbox"'), body.index('class="pg-zone uren"'))
        for f in planner.utposts(self.conn):                             # all three, even the empty ones
            self.assertIn(f'data-row="{f["function_id"]}"', box)
        self.assertIn('data-kind="utpost"', box)
        self.assertIn("pe-callchip", box)                               # ☎ shown there, with its ×
        g = plangrid.build(self.conn, self.day)
        kir = next(u for u in g["utpost_box"] if u["function_id"] == "utpost_kir_pol")
        self.assertEqual([p["employee_id"] for p in kir["oncall"]], [who])

    def test_a_half_on_an_utpost_shows_its_own_hours_in_the_box(self):
        who = self.someone_on(planner.plan_structure(self.conn)["remainder"])
        spans = plangrid.spans_of(self.conn, self.day, who)
        first = min(spans, key=lambda k: spans[k][0])
        editor.move(self.conn, self.day, who, first, "utpost_gastrolab")
        g = plangrid.build(self.conn, self.day)
        there = next(u for u in g["utpost_box"] if u["function_id"] == "utpost_gastrolab")["people"]
        a, b = spans[first]
        self.assertEqual([(p["employee_id"], p["stint"]) for p in there],
                         [(who, f"{plangrid.short(a)}–{plangrid.short(b)}")])
        # and from the box (no column) to another utpost for the whole shift
        editor.move(self.conn, self.day, who, "", "utpost_kop_barn", whole=True)
        rows = {r[0] for r in self.conn.execute("SELECT function_id FROM assignments WHERE plan_date = ? AND "
                                                "employee_id = ?", (self.day.isoformat(), who))}
        self.assertEqual(rows, {"utpost_kop_barn"})


if __name__ == "__main__":
    unittest.main()
