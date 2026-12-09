"""Every page opens (R25). A sweep through all of the app's GET routes, in
demo mode and in real mode with imported files, entered times and a roster
change – so a page that breaks on some combination of data fails a test
instead of showing up on the hospital PC. A route added later is swept
automatically; one that needs parameters must be given them in PARAMS."""
import datetime as dt
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import hr_fixtures as fx  # noqa: E402
from test_access import call  # noqa: E402
from app import auth, db, demo, domain, hr_import, importer  # noqa: E402

MON = dt.date(2027, 1, 4)
NOW = dt.datetime(2027, 1, 6, 10, 0)
EXPORTED = dt.datetime(2027, 1, 3, 12, 0)
SKIP = {"/openapi.json", "/loggut", "/rot", "/tavle", "/tavle/av", "/logginn"}   # login/kiosk: test_access


def params(eid):
    day = (MON + dt.timedelta(days=2)).isoformat()
    return {
        "/plan/uke": [f"start={MON}", f"start={MON - dt.timedelta(days=7)}", f"start={MON + dt.timedelta(days=21)}"],
        "/plan/dag": [f"date={day}", f"date={day}&visning=tidslinje", f"date={day}&visning=blokker", f"date={MON}",
                      f"date={MON + dt.timedelta(days=5)}", "date=2030-01-01"],
        "/plan/dag/rutenett": [f"date={day}"],
        "/plan/dag/hvorfor": [f"date={day}&ansatt={eid or 'X'}", f"date={MON}&ansatt=finnesikke"],
        "/plan/ansatt": [f"id={eid}", f"id={eid}&fra={MON}"],
        "/plan/utskrift": ["", f"fra={MON}&dager=7", "fra=tull", "fra=2030-01-01&dager=3", f"fra={MON}&ark=a4"],
        "/display": ["", f"date={day}&time=08:00", f"date={day}&time=23:00", "tema=lys"],
        "/import/ukjente": ["", "tidligere=1"],
        "/import/endringer": ["", "tidligere=1"],
    }


def get_routes():
    from app.main import app
    return sorted(r.path for r in app.routes
                  if getattr(r, "methods", None) and "GET" in r.methods and "{" not in r.path
                  and r.path not in SKIP)


class Sweep:
    def sweep(self, eid):
        extra = params(eid)
        broken = []
        for path in get_routes():
            if path == "/plan/ansatt" and eid is None:
                continue                                    # nobody to show: «not found» is right
            for query in extra.get(path, [""]):
                url = f"{path}?{query}" if query else path
                status, _, text, _ = call("GET", url)
                if status >= 400 or "Traceback" in text or "Internal Server Error" in text:
                    broken.append(f"{url} → {status}")
        self.assertFalse(broken, "Pages that don't open:\n" + "\n".join(broken))


class RealModePagesTest(Sweep, unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = (db.REAL_DB_PATH, hr_import.INBOX, db.MODE, domain.local_now)
        db.REAL_DB_PATH = self.tmp / "t.db"
        hr_import.INBOX = self.tmp / "import"
        hr_import.INBOX.mkdir()
        db.set_mode("real")
        domain.local_now = lambda: NOW
        conn = db.get_conn()
        db.init_schema(conn)
        conn.execute("PRAGMA foreign_keys = OFF")
        with conn:
            importer.import_seed(conn, people=False)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.close()
        auth._sessions.clear()

    def tearDown(self):
        db.REAL_DB_PATH, hr_import.INBOX, mode, domain.local_now = self.saved
        db.set_mode(mode)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def drop(self, name, raw):
        path = hr_import.INBOX / name
        path.write_bytes(raw)
        os.utime(path, (0, 0))

    def test_every_page_opens_without_any_data(self):
        self.sweep(None)

    def test_every_page_opens_with_a_lived_in_database(self):
        self.sweep(self.make_lived_in())

    def make_lived_in(self):
        """Real mode after imports, entered times, a roster change and plans
        (also used by the database anonymiser's test)."""
        def weekdays(code):
            return {MON + dt.timedelta(days=7 * w + d): code for w in range(4) for d in range(5)}
        people = [("Hansen Kari", "Sterilforsyningstekniker", weekdays("D")),
                  ("Olsen Tor", "Sterilforsyningstekniker", weekdays("N")),
                  ("Berg Anne", "Ny stilling", weekdays("A")),                 # unclassified title
                  ("Ledig stilling", "Sterilforsyningstekniker", weekdays("D"), "0")]
        self.drop(fx.plan_name(EXPORTED), fx.plan_csv(people, MON, 4, EXPORTED))
        d = lambda i: MON + dt.timedelta(days=i)                               # noqa: E731
        self.drop(fx.ukeplan_name(EXPORTED), fx.ukeplan_csv([
            ("1001", "Hansen Kari", {d(0): "DX", d(1): "SE", d(2): "A (PLB)", d(3): "Q7", d(4): "D (XYZ)"}),
            ("1002", "Olsen Tor", {d(1): "N, M", d(2): "PLB", d(3): "AX"}),
            ("2001", "Vikar Vera", {d(2): "D", d(3): "DX"})], MON, EXPORTED))
        conn = db.get_conn()
        hr_import.scan_inbox(conn, hr_import.INBOX)
        hr_import.rebuild(conn)
        eid = conn.execute("SELECT employee_id FROM employees WHERE full_name = 'Hansen Kari'").fetchone()[0]
        conn.close()
        # A time entered, a roster change, a plan made and published.
        call("POST", "/import/ukjente/lagre",
             body=f"employee_id={eid}&date_1={d(0)}&raw_1=DX&start_1=8&end_1=15".encode())
        tor = None
        conn = db.get_conn()
        tor = conn.execute("SELECT employee_id FROM employees WHERE full_name = 'Olsen Tor'").fetchone()[0]
        conn.close()
        call("POST", "/import/endringer/lagre", body=f"employee_id={tor}&date={d(4)}&kind=fri".encode())
        call("POST", "/plan/generer", body=f"start={MON}&days=7".encode())
        call("POST", "/plan/publiser", body=f"start={MON}&days=3".encode())
        return eid


class DemoModePagesTest(Sweep, unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = (db.DEMO_DB_PATH, db.MODE)
        db.DEMO_DB_PATH = self.tmp / "demo.db"
        db.set_mode("demo")
        conn = db.get_conn()
        db.init_schema(conn)
        conn.execute("PRAGMA foreign_keys = OFF")
        with conn:
            importer.import_seed(conn, people=True)
        conn.execute("PRAGMA foreign_keys = ON")
        demo.ensure(conn)
        self.eid = conn.execute("SELECT employee_id FROM employees LIMIT 1").fetchone()[0]
        conn.close()

    def tearDown(self):
        db.DEMO_DB_PATH, mode = self.saved
        db.set_mode(mode)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_every_page_can_be_reached_from_the_menus(self):
        """R32: every page is found by clicking from the start page – through the
        top menu, the section tabs and the sub-tabs – not only through a link in
        a text. Pages behind a section's sub-tabs must be in those sub-tabs."""
        import re
        from urllib.parse import urlsplit
        from tests.test_access import call
        not_pages = {"/openapi.json", "/logginn", "/loggut", "/rot", "/tavle", "/tavle/av",   # login, kiosk
                     "/plan/dag/hvorfor",                                                    # JSON for the editor
                     "/plan/dag/rutenett", "/admin/regler/tungt-arbeid"}                      # old addresses → redirect
        menus = re.compile(r'<nav[^>]*>(.*?)</nav>', re.S)
        reached, queue, visited = set(), ["/"], set()
        while queue:
            url = queue.pop(0)
            if url in visited:
                continue
            visited.add(url)
            status, headers, body, _ = call("GET", url)
            if status != 200 or "text/html" not in ";".join(headers.get("content-type", [""])):
                continue
            for nav in menus.findall(body):
                for href in re.findall(r'href="(/[^"#?]*)', nav):
                    reached.add(href)
                    if href not in visited:
                        queue.append(href)
        missing = [r for r in get_routes() if r not in reached and r not in not_pages
                   and r not in {"/plan/ansatt", "/plan/utskrift", "/plan/uke", "/plan/dag",      # drill-down from the calendar
                                 "/admin/vaktkoder.csv", "/admin/kompetanse/skjema.xlsx"}]  # downloads
        self.assertEqual(missing, [], "Pages no menu leads to")

    def test_every_page_opens(self):
        global MON
        today = dt.date.today()
        saved, MON = MON, today - dt.timedelta(days=today.weekday())   # the demo covers this week on
        try:
            self.sweep(self.eid)
        finally:
            MON = saved


if __name__ == "__main__":
    unittest.main()
