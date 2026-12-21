"""Who is using the app (D159: no login), driven through the app's ASGI interface."""
import asyncio
import shutil
import sys
import tempfile
import unittest
from http.cookies import SimpleCookie
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import auth, db, hr_import, importer  # noqa: E402


def call(method, path, cookies=None, headers=None, body=b"", client=("127.0.0.1", 50000)):
    """One request straight into the app → (status, headers dict(lists), body text, set cookies)."""
    from app.main import app
    parts = urlsplit(path)
    hdrs = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if cookies:
        hdrs.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    if body:
        hdrs.append((b"content-type", b"application/x-www-form-urlencoded"))
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "scheme": "http", "path": parts.path, "raw_path": parts.path.encode(),
             "query_string": parts.query.encode(), "headers": hdrs, "client": client,
             "server": ("127.0.0.1", 8000), "root_path": ""}
    messages, sent = [], False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        messages.append(message)

    asyncio.run(app(scope, receive, send))
    start = next(m for m in messages if m["type"] == "http.response.start")
    out_headers: dict[str, list[str]] = {}
    for k, v in start["headers"]:
        out_headers.setdefault(k.decode().lower(), []).append(v.decode())
    jar = {}
    for raw in out_headers.get("set-cookie", []):
        c = SimpleCookie()
        c.load(raw)
        jar.update({k: m.value for k, m in c.items()})
    text = b"".join(m.get("body", b"") for m in messages
                    if m["type"] == "http.response.body").decode("utf-8", errors="replace")   # .xlsx too
    return start["status"], out_headers, text, jar


class AccessTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.saved = (db.REAL_DB_PATH, hr_import.INBOX, db.MODE)
        db.REAL_DB_PATH = self.tmp / "t.db"
        hr_import.INBOX = self.tmp / "import"
        hr_import.INBOX.mkdir()
        db.set_mode("real")
        conn = db.get_conn()
        db.init_schema(conn)
        conn.execute("PRAGMA foreign_keys = OFF")
        with conn:
            importer.import_seed(conn, people=False)
        conn.close()
        auth.forget()

    def tearDown(self):
        db.REAL_DB_PATH, hr_import.INBOX, mode = self.saved
        db.set_mode(mode)
        auth.forget()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def conn(self):
        return db.get_conn()

    def log(self, area):
        conn = self.conn()
        rows = [tuple(r) for r in conn.execute("SELECT who, text FROM import_log WHERE area = ? ORDER BY rowid", (area,))]
        conn.close()
        return rows

    def test_everything_opens_without_a_login(self):
        for path in ("/", "/admin", "/admin/tilgang", "/plan/uke"):
            status, headers, _, _ = call("GET", path)
            self.assertNotEqual(status, 401, path)
            self.assertNotIn("/logginn", "".join(headers.get("location", [])), path)
        # old addresses from the login era go straight on
        self.assertEqual(call("GET", "/logginn?neste=/admin")[1]["location"], ["/admin"])
        self.assertEqual(call("GET", "/logginn?neste=//evil.example")[1]["location"], ["/"])
        self.assertEqual(call("GET", "/loggut")[1]["location"], ["/"])
        self.assertEqual(call("GET", "/rot?nokkel=x")[1]["location"], ["/admin/tilgang"])

    def test_the_log_says_who_by_the_windows_account(self):
        call("POST", "/admin/regler/avvik", body=b"N1=av")
        account = auth.process_account()
        who = [w for w, t in self.log("regler") if t.startswith("Avvik og tiltak")] or \
              [w for w, t in self.log("tilgang")]
        self.assertEqual(who[0], account.split("\\")[-1])                  # no name given: the user name
        self.assertEqual(sum("bruker appen" in t for _, t in self.log("tilgang")), 1)   # once per run
        call("POST", "/admin/tilgang/legg-til",
             body=f"account={account}&name=Driftsbruker".encode().replace(b"\\", b"%5C"))
        call("POST", "/admin/regler/avvik", body=b"N1=merknad")
        conn = self.conn()
        who = conn.execute("SELECT who FROM import_log WHERE text LIKE 'Avvik og tiltak%' "
                           "ORDER BY rowid DESC").fetchone()[0]
        conn.close()
        self.assertEqual(who, "Driftsbruker")
        status, _, body, _ = call("GET", "/admin/tilgang")
        self.assertEqual(status, 200)
        self.assertIn("Driftsbruker", body)
        self.assertNotIn("Logg ut", call("GET", "/admin")[2])

    def test_a_name_without_a_domain_matches_any_domain_and_can_be_removed(self):
        conn = self.conn()
        auth.add_user(conn, "kari", "Kari H.")
        self.assertEqual(auth.find_user(conn, "SYKEHUS\\Kari")["name"], "Kari H.")
        self.assertIsNone(auth.find_user(conn, "x\\y"))
        auth.remove_user(conn, "kari")
        self.assertIsNone(auth.find_user(conn, "SYKEHUS\\Kari"))
        conn.close()

    def test_the_board_window_stays_the_board(self):
        status, headers, _, _ = call("GET", "/admin", cookies={"sf_tavle": "1"})
        self.assertEqual((status, headers["location"]), (303, ["/display"]))

    def test_account_validation(self):
        conn = self.conn()
        for bad in ("", "a\\b\\c", "do main\\x", "\\x"):
            with self.assertRaises(auth.Invalid):
                auth.add_user(conn, bad, "Navn")
        conn.close()


if __name__ == "__main__":
    unittest.main()
