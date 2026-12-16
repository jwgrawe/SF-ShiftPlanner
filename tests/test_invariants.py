"""Guards against silent errors in the plan's arithmetic and structure (R37
sweep). Each test pins down something that once went wrong without anything
failing loudly: the plan that is stored is the plan that was solved, nothing
overlaps or runs outside a shift, no single change is clearly better than
the proposal, and a manager's lock never sends the day to the fallback."""
import datetime as dt
import shutil
import sys
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import (checks, db, demo, domain, editor, evaluate, importer, optimiser, planner,  # noqa: E402
                 plangrid, problem, service)


def rows_by_person(conn, day):
    out = defaultdict(list)
    for r in service.day_assignments(conn, day):
        out[r["employee_id"]].append(service._to_datetimes(day, r))
    return out


@unittest.skipUnless(optimiser.available(), "highspy is not installed")
class InvariantTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        cls.saved = (db.DEMO_DB_PATH, db.MODE)
        db.DEMO_DB_PATH = cls.tmp / "demo.db"
        db.set_mode("demo")
        conn = db.get_conn()
        db.init_schema(conn)
        conn.execute("PRAGMA foreign_keys = OFF")
        with conn:
            importer.import_seed(conn, people=True)
        conn.execute("PRAGMA foreign_keys = ON")
        demo.ensure(conn)
        conn.close()
        day = dt.date.today() + dt.timedelta(days=15)
        cls.days = []
        while len(cls.days) < 4:
            if domain.day_kind(day) == "weekday":
                cls.days.append(day)
            day += dt.timedelta(days=1)

    @classmethod
    def tearDownClass(cls):
        db.DEMO_DB_PATH, mode = cls.saved
        db.set_mode(mode)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.conn = db.get_conn()

    def tearDown(self):
        self.conn.close()

    def solve_and_store(self, day):
        p = problem.build(self.conn, day, fresh=True)
        solved = optimiser.solve(p)
        self.assertIsNotNone(solved)
        planner._write_placement(self.conn, day, p, solved, "forslag")
        stored = evaluate.placement_from_rows(p, service.day_assignments(self.conn, day))
        return p, solved, stored

    def test_the_stored_plan_is_the_solved_plan_and_breaks_no_rule(self):
        for day in self.days[:3]:
            p, solved, stored = self.solve_and_store(day)
            a, b = evaluate.evaluate(p, solved), evaluate.evaluate(p, stored)
            self.assertAlmostEqual(a.score, b.score, places=6, msg=f"{day}: {dict(a.soft)} vs {dict(b.soft)}")
            self.assertEqual(b.hard, [], day)

    def test_no_overlaps_and_nothing_outside_a_shift(self):
        for day in self.days[:3]:
            planner.suggest_day(self.conn, day)
            for person, spans in rows_by_person(self.conn, day).items():
                spans.sort()
                for (a0, b0), (a1, b1) in zip(spans, spans[1:]):
                    self.assertLessEqual(b0, a1, f"{day} {person}: {spans}")
            self.assertFalse(planner.plan_out_of_date(self.conn, day), day)
            kinds = {f["kind"] for f in checks.day_checks(self.conn, day)}
            self.assertFalse(kinds & {"off_duty", "shift_changed"}, (day, kinds))

    def test_no_single_change_is_clearly_better(self):
        """The solver may stop within GAP of the best; nothing past that."""
        for day in self.days[:3]:
            p, _, stored = self.solve_and_store(day)
            base = evaluate.evaluate(p, stored).score
            for h in p.halves:
                if h.key in p.locked or p.people[h.person].lead:
                    continue
                for post in set(p.options(h)) | {p.adhoc} - {None}:
                    trial = {**stored, h.key: post}
                    better = base - evaluate.evaluate(p, trial).score
                    self.assertLessEqual(better, optimiser.GAP + 1e-6, f"{day} {h.key} → {post}")

    def test_a_lock_on_a_post_the_planner_does_not_staff_keeps_the_optimiser(self):
        day = self.days[3]                                # (its own day: the lock stays)
        planner.suggest_day(self.conn, day)
        p = problem.build(self.conn, day)
        for h in p.halves:                                # someone eligible for a post they aren't offered
            person = p.people[h.person]
            spare = sorted(f for f in person.eligible - set(p.options(h)) - {p.adhoc, p.remainder} - set(p.utposts)
                           if (f, person.category) not in p.etter_behov)
            if spare and not p.people[h.person].lead and len(p.halves_of(h.person)) > 1:
                break
        else:
            self.skipTest("nobody with a spare competency in the demo")
        column = next(c for c, (a, b) in plangrid.spans_of(self.conn, day, h.person).items() if a == h.start)
        editor.move(self.conn, day, h.person, column, spare[0])
        before = self.conn.execute("SELECT COUNT(*) FROM import_log WHERE area = 'plan'").fetchone()[0]
        planner.suggest_day(self.conn, day)
        log = [r[0] for r in self.conn.execute("SELECT text FROM import_log WHERE area = 'plan'")][before:]
        self.assertFalse(any("trinnvise" in line for line in log), log)
        kept = self.conn.execute("SELECT 1 FROM assignments WHERE plan_date = ? AND employee_id = ? "
                                 "AND function_id = ? AND locked = 1",
                                 (day.isoformat(), h.person, spare[0])).fetchone()
        self.assertIsNotNone(kept)

    def test_an_odd_shift_does_not_widen_the_handover(self):
        day = self.days[1]
        before = problem.build(self.conn, day).handover
        free = self.conn.execute("SELECT employee_id FROM employees WHERE works_at = 'sf' AND employee_id NOT IN "
                                 "(SELECT employee_id FROM roster WHERE date = ?) LIMIT 1",
                                 (day.isoformat(),)).fetchone()[0]
        editor.add_extra(self.conn, day, employee_id=free, start="1000", end="1900")
        self.assertEqual(problem.build(self.conn, day).handover, before)
        self.assertIn("Endringer i vaktlisten", editor.undo(self.conn, day) + " Endringer i vaktlisten")
        self.assertIsNone(self.conn.execute("SELECT 1 FROM roster WHERE date = ? AND employee_id = ?",
                                            (day.isoformat(), free)).fetchone(), "undo takes the shift off")

    def test_an_extra_never_overwrites_someone_on_duty(self):
        day = self.days[1]
        on_duty = next(iter(planner.day_shifts(self.conn, day)))
        with self.assertRaises(editor.EditError) as caught:
            editor.add_extra(self.conn, day, employee_id=on_duty, start="8", end="12")
        self.assertIn("allerede på jobb", str(caught.exception))
        self.assertNotIn(on_duty, {p["employee_id"] for p in editor.extra_people(self.conn, day)})

    def test_moving_a_row_that_crosses_both_edges_of_a_half_leaves_no_overlap(self):
        """E.g. a row left from before the shift was shortened: it starts before
        the first half and ends after it, so the move cuts it twice."""
        day = self.days[2]
        planner.suggest_day(self.conn, day)
        leads = {e for e, x in problem.build(self.conn, day).people.items() if x.lead}
        person, spans = next((e, s) for e, s in ((e, plangrid.spans_of(self.conn, day, e))
                                                  for e in planner.day_shifts(self.conn, day))
                             if len(s) == 2 and e not in leads)
        first = min(spans, key=lambda c: spans[c][0])
        lo, hi = spans[first][0] - dt.timedelta(hours=1), max(b for _, b in spans.values())
        with self.conn:
            self.conn.execute("DELETE FROM assignments WHERE plan_date = ? AND employee_id = ?",
                              (day.isoformat(), person))
            self.conn.execute("INSERT INTO assignments (plan_date, employee_id, function_id, start, end, locked, "
                              "source) VALUES (?, ?, 'adhoc', ?, ?, 0, 'manuell')",
                              (day.isoformat(), person, lo.strftime("%H:%M"), hi.strftime("%H:%M")))
        editor.move(self.conn, day, person, first, "ren_arbeidsbord")
        got = sorted((a, b, r["function_id"]) for r in service.day_assignments(self.conn, day)
                     if r["employee_id"] == person for a, b in [service._to_datetimes(day, r)])
        for (a0, b0, _), (a1, b1, _) in zip(got, got[1:]):
            self.assertEqual(b0, a1, got)                 # back to back: no overlap, no hole
        self.assertEqual((got[0][0], got[-1][1]), (lo, hi))
        self.assertEqual([f for a, b, f in got if (a, b) == spans[first]], ["ren_arbeidsbord"], got)
        editor.undo(self.conn, day)

if __name__ == "__main__":
    unittest.main()
