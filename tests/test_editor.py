"""The plan editor (D135): every change saved at once, locked, undoable."""
import datetime as dt
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import domain, ansvar, db, demo, editor, importer, planner, plangrid  # noqa: E402
from tests.test_access import call  # noqa: E402


def next_weekday(day: dt.date) -> dt.date:
    while domain.day_kind(day) != "weekday":          # also skips public holidays
        day += dt.timedelta(days=1)
    return day


class EditorTest(unittest.TestCase):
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
        self.day = next_weekday(dt.date.today() + dt.timedelta(days=15))   # a draft day in the demo roster
        planner.suggest_day(self.conn, self.day)

    def tearDown(self):
        self.conn.close()
        db.DEMO_DB_PATH, mode = self.saved
        db.set_mode(mode)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers
    def grid(self):
        return plangrid.build(self.conn, self.day)

    def row(self, row_id, grid=None):
        return next(r for z in (grid or self.grid())["zones"] for r in z["rows"] if r["row_id"] == row_id)

    def segments(self, employee_id):
        return [tuple(r) for r in self.conn.execute(
            "SELECT function_id, worktable_id, start, end, locked, source FROM assignments "
            "WHERE plan_date = ? AND employee_id = ? ORDER BY start", (self.day.isoformat(), employee_id))]

    def everything(self):
        d = self.day.isoformat()
        return (sorted(tuple(r) for r in self.conn.execute(
                    "SELECT employee_id, function_id, worktable_id, start, end, locked, source FROM assignments "
                    "WHERE plan_date = ?", (d,))),
                sorted(tuple(r) for r in self.conn.execute(
                    "SELECT employee_id, start, end, locked FROM ansvar_assignments WHERE plan_date = ?", (d,))))

    def someone(self, row_id="ren_sterrad", column="tidligvakt:0"):
        return self.row(row_id)["cells"][column][0]["employee_id"]

    def test_the_ansvarsvakt_reset_is_offered_only_after_a_choice_by_hand(self):
        from app.main import _grid_model
        self.assertEqual(_grid_model(self.conn, self.day)["ansvar_manual"], [])
        e = self.someone()
        editor.set_ansvar(self.conn, self.day, e)
        self.assertEqual(len(_grid_model(self.conn, self.day)["ansvar_manual"]), 1)
        self.assertIn("fjernet", editor.reset_ansvar(self.conn, self.day))
        self.assertEqual(_grid_model(self.conn, self.day)["ansvar_manual"], [])

    # -- moving
    def test_moving_half_a_shift_leaves_the_other_half_and_locks_the_change(self):
        e = self.someone()
        after = self.segments(e)[-1]
        message = editor.move(self.conn, self.day, e, "tidligvakt:0", "ren_kontrollsone")
        self.assertIn("Kontrollsone", message)
        segs = self.segments(e)
        self.assertEqual(segs[0][:4], ("ren_kontrollsone", None, "07:00", "11:00"))
        self.assertEqual(segs[0][4:], (1, "manuell"))
        self.assertEqual(segs[-1], after)                                   # after 11: untouched
        self.assertIn(e, {p["employee_id"] for p in self.row("ren_kontrollsone")["cells"]["tidligvakt:0"]})
        self.assertEqual(self.conn.execute("SELECT manually_edited FROM plan_days WHERE plan_date = ?",
                                           (self.day.isoformat(),)).fetchone()[0], 1)

    def test_moving_the_whole_shift_onto_a_worktable(self):
        e = self.someone()
        editor.move(self.conn, self.day, e, "tidligvakt:0", "bord:hlop_nop", whole=True)
        segs = self.segments(e)
        self.assertTrue(all(s[0] == "ren_arbeidsbord" and s[1] == "hlop_nop" for s in segs))
        grid = self.grid()
        self.assertIn(e, {p["employee_id"] for p in self.row("bord:hlop_nop", grid)["cells"]["tidligvakt:1"]})

    def test_what_cant_be_done_is_refused_and_changes_nothing(self):
        e = self.someone()
        before = self.everything()
        for args in (("senvakt:0", "ren_kontrollsone"), ("tullevakt:0", "ren_kontrollsone"),
                     ("tidligvakt:0", "finnes_ikke"), ("tidligvakt:0", "bord:finnes_ikke")):
            with self.assertRaises(editor.EditError):
                editor.move(self.conn, self.day, e, *args)
        with self.assertRaises(editor.EditError):
            editor.swap(self.conn, self.day, e, e)
        self.assertEqual(self.everything(), before)
        self.assertIsNone(editor.last_edit(self.conn, self.day))

    # -- swapping
    def test_swapping_two_people_for_the_whole_day(self):
        a = self.someone("ren_sterrad")
        partners = editor.swap_partners(self.conn, self.day, a)
        shifts = planner.day_shifts(self.conn, self.day)
        self.assertTrue(partners)
        self.assertTrue(all(shifts[p["employee_id"]]["category"] == shifts[a]["category"] for p in partners))
        b = next(p["employee_id"] for p in partners
                 if [s[:2] for s in self.segments(p["employee_id"])] != [s[:2] for s in self.segments(a)])
        mine, theirs = self.segments(a), self.segments(b)
        editor.swap(self.conn, self.day, a, b)
        self.assertEqual([s[:4] for s in self.segments(a)], [s[:4] for s in theirs])
        self.assertEqual([s[:4] for s in self.segments(b)], [s[:4] for s in mine])

    def test_no_segment_is_split_at_another_groups_times(self):
        a = self.someone("ren_sterrad")
        b = editor.swap_partners(self.conn, self.day, a)[0]["employee_id"]
        editor.swap(self.conn, self.day, a, b)
        rotations = {t.strftime("%H:%M") for t in plangrid.service.rotation_times(self.conn).values() if t}
        shifts = planner.day_shifts(self.conn, self.day)
        for who in (a, b):
            allowed = rotations | {shifts[who]["start"]}
            for s in self.segments(who):
                self.assertIn(s[2], allowed, s)

    # -- the ansvarsvakt
    def test_choosing_the_ansvarsvakt_keeps_one_at_a_time(self):
        shifts = planner.day_shifts(self.conn, self.day)
        holder = ansvar.stored(self.conn, self.day)[0]["employee_id"]
        other = next(e for e, s in shifts.items() if s["category"] == "tidligvakt" and e != holder
                     and self.segments(e))
        message = editor.set_ansvar(self.conn, self.day, other)
        self.assertIn("ansvarsvakt", message)
        holds = ansvar.stored(self.conn, self.day)
        self.assertEqual(holds[0]["employee_id"], other)
        self.assertEqual(holds[0]["locked"], 1)
        # one at a time: no overlaps, and the day is still covered
        spans = []
        for h in holds:
            a = dt.datetime.combine(self.day, dt.time.fromisoformat(h["start"]))
            if a.time() < dt.time(7):
                a += dt.timedelta(days=1)
            b = dt.datetime.combine(self.day, dt.time.fromisoformat(h["end"]))
            if b <= a:
                b += dt.timedelta(days=1)
            spans.append((a, b))
        for (a1, b1), (a2, b2) in zip(spans, spans[1:]):
            self.assertLessEqual(b1, a2)
        self.assertEqual(ansvar.gaps(self.conn, self.day, shifts), [])
        # a new proposal keeps the choice; «etter reglene» undoes it
        editor.repropose(self.conn, self.day)
        self.assertEqual(ansvar.stored(self.conn, self.day)[0]["employee_id"], other)
        editor.reset_ansvar(self.conn, self.day)
        self.assertEqual(ansvar.stored(self.conn, self.day)[0]["employee_id"], holder)

    def test_a_new_proposal_keeps_what_was_changed_by_hand(self):
        e = self.someone()
        editor.move(self.conn, self.day, e, "tidligvakt:0", "ren_kontrollsone")
        editor.repropose(self.conn, self.day)
        self.assertEqual(self.segments(e)[0][0], "ren_kontrollsone")
        editor.set_lock(self.conn, self.day, e, False)
        self.assertTrue(all(s[4] == 0 for s in self.segments(e)))

    # -- undo
    def test_undo_puts_everything_back_step_by_step(self):
        original = self.everything()
        e = self.someone()
        editor.move(self.conn, self.day, e, "tidligvakt:0", "ren_kontrollsone")
        after_move = self.everything()
        editor.set_ansvar(self.conn, self.day, e)
        editor.swap(self.conn, self.day, e, editor.swap_partners(self.conn, self.day, e)[0]["employee_id"])
        self.assertEqual(editor.last_edit(self.conn, self.day).split()[0], "Bytte")
        editor.undo(self.conn, self.day)
        editor.undo(self.conn, self.day)
        self.assertEqual(self.everything(), after_move)
        editor.undo(self.conn, self.day)
        self.assertEqual(self.everything(), original)
        with self.assertRaises(editor.EditError):
            editor.undo(self.conn, self.day)

    def test_the_undo_history_is_bounded(self):
        e = self.someone()
        for i in range(editor.KEEP_UNDO + 5):
            editor.set_lock(self.conn, self.day, e, i % 2 == 0)
        n = self.conn.execute("SELECT COUNT(*) FROM plan_edits WHERE plan_date = ?", (self.day.isoformat(),)).fetchone()[0]
        self.assertEqual(n, editor.KEEP_UNDO)

    # -- what the editor shows
    def test_counts_flag_too_few_and_too_many(self):
        before = editor.editor_extras(self.conn, self.day, self.grid())["counts"]
        self.assertNotIn("ren_kontrollsone|tidligvakt:0", before)           # the proposal fits there
        self.assertNotIn("ren_sterrad|tidligvakt:0", before)
        e = self.someone()
        editor.move(self.conn, self.day, e, "tidligvakt:0", "ren_kontrollsone")
        counts = editor.editor_extras(self.conn, self.day, self.grid())["counts"]
        self.assertEqual(counts["ren_kontrollsone|tidligvakt:0"]["state"], "over")
        self.assertEqual(counts["ren_sterrad|tidligvakt:0"]["state"], "short")
        self.assertIn("kl. 07–11", counts["ren_sterrad|tidligvakt:0"]["tip"])

    def test_the_page_and_the_change_endpoint(self):
        status, _, text, _ = call("GET", f"/plan/dag?date={self.day}")          # the editor is the day view (R29)
        self.assertEqual(status, 200)
        self.assertIn('class="pg pe-grid"', text)
        e = self.someone()
        body = f"date={self.day}&op=flytt&ansatt={e}&kolonne=tidligvakt:0&rad=ren_kontrollsone".encode()
        status, _, text, _ = call("POST", "/plan/dag/rutenett/endre", body=body)
        result = json.loads(text)
        self.assertTrue(result["ok"], result["message"])
        self.assertIn("Kontrollsone", result["message"])
        self.assertIn('data-op="angre"', result["html"])
        self.assertNotIn("disabled", result["html"].split('data-op="angre"')[1].split(">")[0])
        status, _, text, _ = call("POST", "/plan/dag/rutenett/endre", body=f"date={self.day}&op=tull".encode())
        self.assertFalse(json.loads(text)["ok"])
        status, _, text, _ = call("POST", "/plan/dag/rutenett/endre", body=f"date={self.day}&op=angre".encode())
        self.assertTrue(json.loads(text)["ok"])
        self.assertEqual(self.segments(e)[0][4], 0)


    # -- absences in the editor (R29/E)
    def test_an_hour_away_shortens_their_place_and_says_so_plainly(self):
        shifts = planner.day_shifts(self.conn, self.day)
        e = next(x for x, sh in sorted(shifts.items()) if (sh["start"], sh["end"]) == ("07:00", "15:00")
                 and sh["code"] not in ("DK", "DKK") and self.segments(x))
        name = self.conn.execute("SELECT display_name FROM employees WHERE employee_id = ?", (e,)).fetchone()[0]
        before = self.everything()
        message = editor.register_absence(self.conn, self.day, e, "14:00", "15:00")
        self.assertTrue(message.startswith(f"{name} er borte 14–15 og står i planen 07–14 fra nå av."), message)
        self.assertNotIn("kortet inn", message)
        self.assertEqual(self.segments(e)[-1][3], "14:00")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM absences WHERE employee_id = ?", (e,)).fetchone()[0], 1)
        editor.undo(self.conn, self.day)                                  # undo takes the absence back too
        self.assertEqual(self.everything(), before)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM absences WHERE employee_id = ?", (e,)).fetchone()[0], 0)

    def test_a_whole_shift_away_and_removing_the_absence(self):
        e = self.someone()
        message = editor.register_absence(self.conn, self.day, e, None, None)
        self.assertIn("borte hele vakten", message)
        self.assertEqual(self.segments(e), [])
        absence = self.conn.execute("SELECT absence_id FROM absences WHERE employee_id = ?", (e,)).fetchone()[0]
        self.assertIn("er fjernet", editor.remove_absence(self.conn, self.day, absence))
        with self.assertRaises(editor.EditError):
            editor.register_absence(self.conn, self.day, e, "23:00", "23:30")   # outside the shift

    def test_absence_through_the_endpoint(self):
        e = self.someone()
        body = f"date={self.day}&op=fravaer&ansatt={e}&fra=09:00&til=10:00".encode()
        result = json.loads(call("POST", "/plan/dag/rutenett/endre", body=body)[2])
        self.assertTrue(result["ok"], result["message"])
        self.assertIn("borte 09–10", result["message"])
        self.assertIn('id="pe-away"', result["html"])
        self.assertIn("09:00–10:00", result["html"])


if __name__ == "__main__":
    unittest.main()
