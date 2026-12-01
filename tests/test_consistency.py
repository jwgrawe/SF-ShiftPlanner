"""Every place that reports shifts waiting for a time must tell the same
story (R25). Driven through the app's web interface with a fixed clock: the
menu badge, «I dag», the week plan, Datagrunnlag, its notice and «Vakter
uten tid» are read from the pages and compared – before and after times are
saved, after a newer ukeplan changes a cell, and in the night."""
import datetime as dt
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hr_fixtures as fx  # noqa: E402
from test_access import call  # noqa: E402
from app import auth, db, domain, hr_import, importer  # noqa: E402

MON = dt.date(2027, 1, 4)                         # a Monday
NOW = dt.datetime(2027, 1, 6, 10, 0)              # Wednesday morning
EXPORTED = dt.datetime(2027, 1, 3, 12, 0)


def weekdays(code):
    return {MON + dt.timedelta(days=7 * w + d): code for w in range(4) for d in range(5)}


class MissingTimesAgreeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = (db.REAL_DB_PATH, hr_import.INBOX, db.MODE, domain.local_now)
        db.REAL_DB_PATH = self.tmp / "t.db"
        hr_import.INBOX = self.tmp / "import"
        hr_import.INBOX.mkdir()
        db.set_mode("real")
        self.now = NOW
        domain.local_now = lambda: self.now          # the one clock (pages and rebuild)
        conn = db.get_conn()
        db.init_schema(conn)
        conn.execute("PRAGMA foreign_keys = OFF")
        with conn:
            importer.import_seed(conn, people=False)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.close()
        auth._sessions.clear()
        people = [("Hansen Kari", "Sterilforsyningstekniker", weekdays("D")),
                  ("Olsen Tor", "Sterilforsyningstekniker", weekdays("A"))]
        self.drop(fx.plan_name(EXPORTED), fx.plan_csv(people, MON, 4, EXPORTED))
        # Kari: DX on Monday (before «today»), DX Thursday, partial leave Friday.
        self.ukeplan(EXPORTED, {MON: "DX", MON + dt.timedelta(3): "DX", MON + dt.timedelta(4): "A (PLB)"})

    def tearDown(self):
        db.REAL_DB_PATH, hr_import.INBOX, mode, domain.local_now = self.saved
        db.set_mode(mode)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def drop(self, name, raw):
        import os
        path = hr_import.INBOX / name
        path.write_bytes(raw)
        os.utime(path, (0, 0))

    def ukeplan(self, exported, kari):
        self.drop(fx.ukeplan_name(exported), fx.ukeplan_csv(
            [("1001", "Hansen Kari", kari), ("1002", "Olsen Tor", {MON + dt.timedelta(1): "A"})],
            MON, exported))
        conn = db.get_conn()
        hr_import.scan_inbox(conn, hr_import.INBOX)
        hr_import.rebuild(conn)
        conn.close()

    # -- reading the pages ------------------------------------------------
    def page(self, path):
        status, _, text, _ = call("GET", path)
        self.assertEqual(status, 200, path)
        return text

    def numbers(self):
        """What each place says, as numbers."""
        today, week, data, open_page = (self.page("/"), self.page(f"/plan/uke?start={MON}"),
                                        self.page("/import"), self.page("/import/ukjente"))

        def first(pattern, text):
            m = re.search(pattern, text)
            return int(m.group(1)) if m else 0
        return {
            "menu": first(r'class="navbadge"[^>]*>(\d+)<', today),
            "i_dag": first(r"<strong>(\d+) vakt(?:er)? mangler tid</strong>", today),
            "uke": first(r"(\d+) vakt(?:er)? denne uken mangler tid", week),
            "datagrunnlag": first(r'badge alert">(\d+) mangler tid', data),
            "varsel": first(r"(\d+) vakt(?:er)? mangler tid \(DX/AX", data),
            "side": first(r'<span class="uk-big">(\d+)</span>', open_page),
            "side_rader": len(re.findall(r'class="uk-row open"', open_page)),
        }, week, open_page

    def assertAgree(self, expected):
        numbers, week, open_page = self.numbers()
        self.assertEqual(set(numbers.values()), {expected}, numbers)
        return week, open_page

    def save(self, day, start, end):
        _, open_page = self.numbers()[1:]
        row = re.search(r'name="date_(\d+)" value="' + day.isoformat() + r'">\s*<input type="hidden" '
                        r'name="raw_\1" value="([^"]*)"', open_page)
        self.assertIsNotNone(row, f"no open row for {day}")
        eid = re.search(r'name="employee_id" value="([^"]+)"', open_page).group(1)
        body = urlencode({"employee_id": eid, f"date_{row.group(1)}": day.isoformat(),
                          f"raw_{row.group(1)}": row.group(2), f"start_{row.group(1)}": start,
                          f"end_{row.group(1)}": end}).encode()
        status, _, _, _ = call("POST", "/import/ukjente/lagre", body=body)
        self.assertEqual(status, 303)

    # -- the story ----------------------------------------------------------
    def test_every_place_tells_the_same_story(self):
        # Wednesday: Thursday's DX and Friday's partial leave wait; Monday's is past.
        week, _ = self.assertAgree(2)
        self.assertIn("Også 1 tidligere i uken", week)
        self.assertIn('href="/import/ukjente?tidligere=1"', week)
        past = self.page("/import/ukjente?tidligere=1")
        self.assertIn(f'value="{MON.isoformat()}"', past)                # Monday can still be given a time

        self.save(MON + dt.timedelta(3), "8", "15")
        self.assertAgree(1)
        self.save(MON + dt.timedelta(4), "14", "18")
        week, open_page = self.assertAgree(0)                           # the reported bug: banner said 2
        self.assertNotIn("denne uken mangler tid", week)
        self.assertIn("1 vakt tidligere i uken fikk aldri tid", week)
        self.assertEqual(len(re.findall(r'class="uk-row done"', open_page)), 2)

    def test_a_changed_cell_asks_again_and_the_old_time_is_not_shown_as_done(self):
        self.save(MON + dt.timedelta(3), "8", "15")
        self.assertAgree(1)
        # A newer ukeplan: Thursday is now AX – the saved time was for «DX».
        self.ukeplan(EXPORTED + dt.timedelta(days=1),
                     {MON: "DX", MON + dt.timedelta(3): "AX", MON + dt.timedelta(4): "A (PLB)"})
        _, open_page = self.assertAgree(2)
        self.assertIn("Tidligere angitt 08:00–15:00 for «DX»", re.sub(r"\s+", " ", open_page))
        self.assertNotIn('class="uk-row done"', open_page)             # not shown as if it applied

    def test_at_night_today_is_still_yesterday_everywhere(self):
        self.now = dt.datetime(2027, 1, 7, 3, 0)                       # Thursday 03:00
        conn = db.get_conn()
        hr_import.rebuild(conn)
        conn.close()
        self.assertAgree(2)                                            # Thursday's DX still counts


if __name__ == "__main__":
    unittest.main()
