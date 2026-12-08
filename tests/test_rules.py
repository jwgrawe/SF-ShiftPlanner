"""The planning rules from the managers' review of week 49 (R26, D131):
one ansvarsvakt at a time as a marking on top of the plan, nights and
weekends «fordeles etter behov», manuell rengjøring and gangen named only on
aftenvakt, no moves inside uren, the new staffing numbers."""
import datetime as dt
import shutil
import sys
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import ansvar, checks, db, demo, importer, planner, service  # noqa: E402

D = dt.date(2027, 3, 2)          # a Tuesday


def shift(code, start, end, category):
    return {"code": code, "start": start, "end": end, "category": category}


class ChainTest(unittest.TestCase):
    """The ansvarsvakt chain on its own, with hand-made shifts."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        db.set_mode("demo")
        self.conn = db.get_conn(self.tmp / "t.db")
        db.init_schema(self.conn)
        self.conn.execute("PRAGMA foreign_keys = OFF")
        with self.conn:
            importer.import_seed(self.conn, people=True)
            # E001–E004 may hold it; E005 may not.
            self.conn.execute("DELETE FROM employee_competencies WHERE competency_id IN ('ansvarsvakt', 'driftskoordinator')")
            for e in ("E001", "E002", "E003", "E004"):
                self.conn.execute("INSERT INTO employee_competencies (employee_id, competency_id, status) "
                                  "VALUES (?, 'ansvarsvakt', 'qualified')", (e,))

    def tearDown(self):
        self.conn.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_chain(self, shifts, fixed=()):
        held, gaps = ansvar.chain(self.conn, D, shifts, fixed)
        return [(e, f"{a:%H:%M}", f"{b:%H:%M}") for e, a, b in held], [(f"{a:%H:%M}", f"{b:%H:%M}") for a, b in gaps]

    def test_dk_by_day_one_person_for_the_evening_never_mellomvakt(self):
        held, gaps = self.run_chain({
            "E001": shift("D", "07:00", "15:00", "tidligvakt"),
            "E002": shift("DK", "07:00", "15:00", "tidligvakt"),      # the driftskoordinator
            "E003": shift("ME", "12:00", "20:00", "mellomvakt"),      # never holds it
            "E004": shift("A", "14:00", "22:00", "senvakt"),
            "E005": shift("A1", "13:30", "21:00", "senvakt"),         # not qualified
        })
        self.assertEqual(held, [("E002", "07:00", "15:00"), ("E004", "15:00", "22:00")])
        self.assertEqual(gaps, [])

    def test_the_one_who_stays_longest_takes_over(self):
        held, _ = self.run_chain({
            "E001": shift("D", "07:00", "15:00", "tidligvakt"),
            "E002": shift("A1", "13:30", "21:00", "senvakt"),
            "E003": shift("A", "14:00", "22:00", "senvakt"),
        })
        self.assertEqual(held, [("E001", "07:00", "15:00"), ("E003", "15:00", "22:00")])

    def test_a_gap_is_reported_with_whom_to_ask(self):
        shifts = {"E001": shift("D", "07:00", "15:00", "tidligvakt"),
                  "E005": shift("A", "14:00", "22:00", "senvakt"),        # not qualified
                  "E003": shift("ME", "12:00", "20:00", "mellomvakt")}
        held, gaps = self.run_chain(shifts)
        self.assertEqual(held, [("E001", "07:00", "15:00")])
        self.assertEqual(gaps, [("15:00", "22:00")])
        text = ansvar.describe_gap(self.conn, D, shifts, ansvar.chain(self.conn, D, shifts)[1][0])
        self.assertIn("Ingen ansvarsvakt 15:00–22:00", text)
        self.assertIn("(slutter 15:00)", text)                       # E001 could stay longer
        self.assertIn("på jobb 12:00–20:00", text)                    # the mellomvakt is there

    def test_a_locked_hold_stays_and_the_rest_is_planned_around_it(self):
        start = dt.datetime.combine(D, dt.time(15)); end = dt.datetime.combine(D, dt.time(18))
        held, _ = self.run_chain({
            "E001": shift("D", "07:00", "15:00", "tidligvakt"),
            "E003": shift("A", "14:00", "22:00", "senvakt"),
            "E004": shift("A", "14:00", "22:00", "senvakt"),
        }, fixed=[("E004", start, end)])
        self.assertEqual(held[1], ("E004", "15:00", "18:00"))
        self.assertEqual(held[2][1:], ("18:00", "22:00"))

    def test_ties_go_to_whoever_held_it_least_lately(self):
        with self.conn:
            for i in range(3):
                self.conn.execute("INSERT INTO ansvar_assignments (plan_date, employee_id, start, end) "
                                  "VALUES (?, 'E003', '15:00', '22:00')", ((D - dt.timedelta(days=i + 1)).isoformat(),))
        held, _ = self.run_chain({
            "E001": shift("D", "07:00", "15:00", "tidligvakt"),
            "E003": shift("A", "14:00", "22:00", "senvakt"),
            "E004": shift("A", "14:00", "22:00", "senvakt"),
        })
        self.assertEqual(held[1][0], "E004")


class PlannedDaysTest(unittest.TestCase):
    """The planner on the demo week."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp())
        db.set_mode("demo")
        cls.conn = db.get_conn(cls.tmp / "t.db")
        db.init_schema(cls.conn)
        cls.conn.execute("PRAGMA foreign_keys = OFF")
        with cls.conn:
            importer.import_seed(cls.conn, people=True)
        cls.conn.execute("PRAGMA foreign_keys = ON")
        demo.ensure(cls.conn)
        today = dt.date.today()
        cls.tuesday = today + dt.timedelta(days=(7 - today.weekday()) % 7 + 1)
        cls.saturday = cls.tuesday + dt.timedelta(days=4)
        for day in (cls.tuesday, cls.saturday):
            planner.suggest_day(cls.conn, day)
        cls.rows = service.day_assignments(cls.conn, cls.tuesday)

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def coverage(self, function_ids):
        hours = defaultdict(int)
        for r in self.rows:
            if r["function_id"] in function_ids:
                a, b = int(r["start"][:2]), int(r["end"][:2])
                for h in range(a, b if b > a else 24):
                    hours[h] += 1
        return hours

    def test_exactly_one_ansvarsvakt_every_hour_of_the_day(self):
        holds = ansvar.stored(self.conn, self.tuesday)
        self.assertGreaterEqual(len(holds), 3)
        spans = []
        for h in holds:
            a = dt.datetime.combine(self.tuesday, dt.time.fromisoformat(h["start"]))
            b = dt.datetime.combine(self.tuesday, dt.time.fromisoformat(h["end"]))
            spans.append((a, b if b > a else b + dt.timedelta(days=1)))
        spans.sort()
        for (a1, b1), (a2, _) in zip(spans, spans[1:]):
            self.assertEqual(b1, a2)                                   # no overlap, no gap
        self.assertEqual(ansvar.gaps(self.conn, self.tuesday, planner.day_shifts(self.conn, self.tuesday)), [])
        dk = [r["employee_id"] for r in self.rows if r["function_id"] == "ren_dk_ansvarsvakt"]
        self.assertEqual(holds[0]["employee_id"], dk[0])               # by day: the driftskoordinator

    def test_the_ansvarsvakt_stays_in_ren_sone(self):
        """R29: whoever holds it is placed in ren sone the whole time they hold it;
        it moves on when they leave ren. At night nobody is placed: someone ad hoc holds it."""
        where = ansvar.placements_of(self.conn, self.tuesday)
        ren = ansvar.lead_zone(self.conn)
        self.assertEqual(ren, "ren")
        night = False
        for h in ansvar.stored(self.conn, self.tuesday):
            a = dt.datetime.combine(self.tuesday, dt.time.fromisoformat(h["start"]))
            if a.time() < dt.time(7):
                a += dt.timedelta(days=1)
            b = dt.datetime.combine(self.tuesday, dt.time.fromisoformat(h["end"]))
            if b <= a:
                b += dt.timedelta(days=1)
            segs = where.get(h["employee_id"], [])
            if not segs:                                               # the night crew: nobody placed
                night = True
                continue
            t = a
            while t < b:                                               # every half hour of the hold
                zone = next((z for x, y, z in segs if x <= t < y), None)
                self.assertEqual(zone, "ren", f"{h['display_name']} holds it at {t:%H:%M} but is in {zone}")
                t += dt.timedelta(minutes=30)
        self.assertTrue(night)

    def test_the_evening_ansvarsvakt_stays_put_on_sterrad(self):
        """R29: outside the DK's hours the ansvarsvakt is someone who stays in ren
        sone all shift on the same post – Sterrad + poliklinikker/løspakk if possible,
        else Arbeidsbord – and doesn't rotate."""
        holds = ansvar.stored(self.conn, self.tuesday)
        evening = next(h for h in holds if h["start"] >= "14:00" and h["start"] < "22:00")
        posts = [r[0] for r in self.conn.execute(
            "SELECT function_id FROM assignments WHERE plan_date = ? AND employee_id = ? ORDER BY start",
            (self.tuesday.isoformat(), evening["employee_id"]))]
        self.assertGreaterEqual(len(posts), 2)                       # a shift across the rotation …
        self.assertEqual(len(set(posts)), 1, posts)                  # … on one post all along
        self.assertIn(posts[0], ("ren_sterrad", "ren_arbeidsbord"))
        qualified = {r[0] for r in self.conn.execute(
            "SELECT employee_id FROM employee_competencies WHERE competency_id = 'sterrad' AND status = 'qualified'")}
        if evening["employee_id"] in qualified:
            self.assertEqual(posts[0], "ren_sterrad")                # the preferred post when they can

    def test_nobody_moves_against_the_rotation_rule(self):
        """R29/A1–A2: at a rotation point people stay, swap uren ↔ Arbeidsbord,
        or go to/from Arbeidsbord – never ren ↔ steril, nor within uren."""
        from app import evaluate, problem
        day = problem.build(self.conn, self.tuesday)
        ev = evaluate.evaluate(day, evaluate.placement_from_rows(day, self.rows))
        self.assertEqual(ev.hard, [])
        for person, before, after in ev.moves:
            self.assertTrue(day.move_allowed(before, after), (person, before, after))

    def test_nights_and_weekends_are_not_placed_but_listed(self):
        self.assertFalse([r for r in self.rows if r["shift_category"] == "nattevakt"])
        crew = service.unplaced_crew(self.conn, self.tuesday)
        self.assertTrue(crew and all(p["category"] == "nattevakt" for p in crew))
        self.assertEqual(service.day_assignments(self.conn, self.saturday), [])
        self.assertTrue(ansvar.stored(self.conn, self.saturday))       # but the ansvarsvakt is
        kinds = [f["kind"] for f in checks.day_checks(self.conn, self.saturday)]
        self.assertNotIn("no_plan", kinds)
        self.assertNotIn("unplanned", kinds)

    def test_manuell_and_gangen_are_named_on_aftenvakt_only(self):
        named = {(r["shift_category"], r["function_id"]) for r in self.rows
                 if r["function_id"] in ("uren_manuell_rengjoring", "uren_gangen")}
        self.assertEqual({c for c, _ in named}, {"senvakt"})

    def test_nobody_moves_between_functions_inside_uren(self):
        per = defaultdict(list)
        for r in self.rows:
            per[r["employee_id"]].append(r["function_id"])
        for e, functions in per.items():
            uren = [f for f in functions if f.startswith("uren_")]
            if len(uren) > 1:
                self.assertEqual(len(set(uren)), 1, e)

    def test_the_numbers_outside_the_handover_hour(self):
        kontroll = self.coverage({"ren_kontrollsone"})
        steril = self.coverage({"steril_produksjon", "steril_gang_vognvask"})
        uren = self.coverage({f for f in {r["function_id"] for r in self.rows} if f.startswith("uren_")})
        for h in range(7, 22):
            if h == 14:
                continue                                               # both crews are there
            self.assertEqual(kontroll[h], 1 if h < 11 else 2, f"kontrollsone kl. {h}")
            self.assertEqual(steril[h], 1 if h < 11 else 2, f"steril kl. {h}")
        self.assertEqual([uren[h] for h in range(7, 11)], [4, 4, 4, 4])

    def test_the_names_the_department_uses(self):
        self.assertEqual(service.SHIFT_CATEGORY_LABELS["tidligvakt"], "Dagvakt")
        self.assertEqual(service.SHIFT_CATEGORY_LABELS["senvakt"], "Aftenvakt")

    def test_an_edited_mode_survives_the_seed(self):
        with self.conn:
            self.conn.execute("UPDATE function_modes SET mode = 'navngitt', edited = 1 "
                              "WHERE category = 'nattevakt' AND function_id = 'ren_kontrollsone'")
            importer.seed_rules(self.conn)
        self.assertEqual(service.function_modes(self.conn)[("ren_kontrollsone", "nattevakt")], "navngitt")
        with self.conn:
            self.conn.execute("UPDATE function_modes SET mode = 'etter_behov', edited = 0 WHERE category = 'nattevakt'")


if __name__ == "__main__":
    unittest.main()
