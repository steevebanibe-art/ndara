"""web/server.py on a public address: who may place calls, and which files it gives.

Real requests on 127.0.0.1, and an operator that only writes down what it is asked. Nothing to
install.
"""
from __future__ import annotations

import http.client
import importlib.util
import json
import os
import re
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from ndara.providers.telephony import CallResult, NullTelephony  # noqa: E402

TOKEN = "a-long-test-token-0001"
NUMBER = "+237600000000"
CALL, CAMPAIGN, STOP = "/api/appel", "/api/campagne", "/api/campagne/arret"


class Operator:
    """In the place of Twilio."""

    name = "fake"

    def __init__(self) -> None:
        self.called: list[str] = []

    def place_call(self, msisdn: str, **_: Any) -> CallResult:
        self.called.append(msisdn)
        return CallResult(ok=True, provider_call_id="CAfake")


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("server_access", ROOT / "web" / "server.py")
        cls.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.module)
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        cls.addClassCleanup(folder.cleanup)
        cls.app = cls.module.APP = cls.module.App(str(Path(folder.name) / "t.db"))
        cls.addClassCleanup(cls.app.store.close)
        server = ThreadingHTTPServer(("127.0.0.1", 0), cls.module.Handler)
        cls.port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        cls.addClassCleanup(server.server_close)
        cls.addClassCleanup(server.shutdown)

    def setUp(self):
        self.operator = self.app.tel = Operator()
        self.app.campagne["arret"] = False
        # A campaign draws numbers in a thread, slowly. Here it only matters that it is asked for.
        start = mock.patch.object(self.app, "start_campagne", return_value={"lance": True})
        self.campaign = start.start()
        self.addCleanup(start.stop)

    def token(self, value: str | None) -> None:
        """Set NDARA_ADMIN_TOKEN on the server, for this test only."""
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("NDARA_ADMIN_TOKEN", None)
        if value is not None:
            os.environ["NDARA_ADMIN_TOKEN"] = value

    def ask(self, method: str, path: str, body: Any = None,
            **headers: str) -> tuple[int, bytes, http.client.HTTPMessage]:
        """The path is sent as it is written: a browser would clean it first."""
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        self.addCleanup(connection.close)
        sent = json.dumps(body).encode() if body is not None else b""
        connection.putrequest(method, path)
        connection.putheader("Content-Length", str(len(sent)))
        for name, value in headers.items():
            connection.putheader(name.replace("_", "-"), value)
        connection.endheaders(sent)
        answer = connection.getresponse()
        return answer.status, answer.read(), answer.headers

    def order(self, path: str, body: Any = None, **headers: str) -> tuple[int, dict[str, Any]]:
        status, answer, _ = self.ask("POST", path, body, **headers)
        return status, json.loads(answer)

    def assertNothingHappened(self):
        self.assertEqual(self.operator.called, [])
        self.campaign.assert_not_called()
        self.assertFalse(self.app.campagne["arret"])


class WhoMayCall(ServerCase):
    ORDERS = ((CALL, {"numero": NUMBER}), (CAMPAIGN, {"n": 5}), (STOP, {}), (STOP, None))

    def test_nobody_without_a_token_on_the_server(self):
        """The flaw: with the keys of an operator, any visitor could place paid calls."""
        for unset in (None, "", "   ", "too-short"):
            self.token(unset)
            for path, body in self.ORDERS:
                for given in ({}, {"X_NDARA_Admin_Token": ""},
                              {"X_NDARA_Admin_Token": unset or "x"}):
                    with self.subTest(path, server=unset, given=given):
                        status, answer = self.order(path, body, **given)
                        self.assertEqual(status, 403)
                        self.assertIn("NDARA_ADMIN_TOKEN", answer["raison"])
                        self.assertFalse(answer["lance"] or answer["arret"])
        self.assertNothingHappened()

    def test_nobody_without_the_right_token(self):
        self.token(TOKEN)
        for path, body in self.ORDERS:
            for given in ({}, {"X_NDARA_Admin_Token": ""}, {"X_NDARA_Admin_Token": TOKEN[:-1]},
                          {"X_NDARA_Admin_Token": TOKEN.upper()}, {"X_NDARA_Admin_Token": "\u00e9"},
                          {"Authorization": f"Bearer {TOKEN}"}):
                with self.subTest(path, given=given):
                    status, answer = self.order(path, body, **given)
                    self.assertEqual(status, 401)
                    self.assertFalse(answer["lance"] or answer["arret"])
                    self.assertNotIn(TOKEN, answer["raison"])
            # Not in the address, which ends up in logs, nor in the body.
            for where, more in ((f"{path}?token={TOKEN}&X-NDARA-Admin-Token={TOKEN}", {}),
                                (path, {"token": TOKEN, "X-NDARA-Admin-Token": TOKEN})):
                self.assertEqual(self.order(where, {**(body or {}), **more})[0], 401)
        self.assertNothingHappened()

    def test_the_owner(self):
        self.token(f" {TOKEN}\n")                    # as pasted in the settings of a host
        key = {"X_NDARA_Admin_Token": TOKEN}
        status, answer = self.order(CALL, {"numero": NUMBER}, **key)
        self.assertEqual((status, answer["lance"]), (200, True))
        self.assertEqual(self.operator.called, [NUMBER])
        self.assertEqual(self.order(CAMPAIGN, {"n": 5}, **key), (200, {"lance": True}))
        self.campaign.assert_called_once()
        status, answer = self.order(STOP, {}, **key)
        self.assertEqual((status, answer["arret"]), (200, True))
        self.assertTrue(self.app.campagne["arret"])

    def test_the_simulation_asks_for_nothing(self):
        """Without an operator, every route answers as before, whatever the token."""
        self.app.tel = NullTelephony()
        for value in (None, TOKEN):
            self.token(value)
            with self.subTest(value):
                status, answer = self.order(CALL, {"numero": NUMBER})
                self.assertEqual((status, answer["raison"]), (400, "téléphonie non configurée"))
                self.assertEqual(self.order(CAMPAIGN, {"n": 5})[0], 200)
                self.assertEqual(self.order(STOP)[1]["arret"], True)

    def test_the_other_routes_ask_for_nothing(self):
        self.token(TOKEN)
        with mock.patch.object(self.app, "start_wave", return_value=True) as wave:
            self.assertEqual(self.order("/api/wave", {"n": 10})[0], 200)
            wave.assert_called_once()
        status, answer = self.order("/api/start", {"language": "fr"})
        self.assertEqual((status, bool(answer["interview_id"])), (200, True))

    def test_the_dashboard_knows_what_to_ask(self):
        for value, ready in ((None, False), ("too-short", False), (TOKEN, True)):
            self.token(value)
            shown = self.ask("GET", "/api/capabilities")[1].decode()
            state = json.loads(shown)["telephonie"]
            self.assertEqual((state["cle_exigee"], state["cle_reglee"]), (True, ready))
            self.assertNotIn(value or TOKEN, shown)
        self.app.tel = NullTelephony()
        self.assertFalse(self.app.telephony_state()["cle_exigee"])


class Dashboard(unittest.TestCase):
    def setUp(self):
        self.script = (ROOT / "web" / "static" / "dashboard.js").read_text(encoding="utf-8")
        self.page = (ROOT / "web" / "static" / "dashboard.html").read_text(encoding="utf-8")

    def test_every_order_carries_the_token(self):
        for path in (CALL, CAMPAIGN, STOP):
            self.assertEqual(re.findall(rf'(\w+)\("{path}"', self.script), ["commander"])
        self.assertIn('"X-NDARA-Admin-Token": el("cle-admin").value', self.script)
        self.assertNotIn("localStorage", self.script)
        for name in ("cle-admin", "cle-bloc", "cle-etat"):
            self.assertEqual(self.page.count(f'id="{name}"'), 1)

    def test_what_a_visitor_sends_is_not_read_as_html(self):
        """/api/start takes any channel, and the dashboard now holds a secret."""
        rows = self.script.split("corps.innerHTML = lignes.map(", 1)[1].split(".join(", 1)[0]
        for name in ("canal", "strate", "etape", "methode"):
            self.assertIn(f"echapper(l.{name} ", rows)
            self.assertIsNone(re.search(rf"(?<!echapper\()\bl\.{name} \|\|", rows), name)


class Files(ServerCase):
    def test_nothing_outside_the_folders(self):
        """The flaw: /static/../../<file> gave any file of the computer, keys included."""
        with tempfile.TemporaryDirectory() as folder:
            outside = Path(folder, "outside.txt")
            outside.write_text("outside", encoding="utf-8")
            inside = Path(os.path.relpath(outside, ROOT / "web" / "static")).as_posix() \
                if outside.drive == ROOT.drive else "../server.py"
            for path in ("/static/../server.py", "/static/..\\server.py", "/static/../../README.md",
                         "/static/a/../../server.py", f"/static/{inside}", "/audio/../../README.md",
                         "/docs/../README.md", "/docs/..\\README.md", "/static/", "/static/..",
                         "/audio/", "/static/%2e%2e/server.py",
                         *(f"{route}/{name}" for route in ("/static", "/audio", "/docs")
                           for name in (outside.as_posix(), str(outside), f"/{outside}"))):
                with self.subTest(path):
                    status, body, _ = self.ask("GET", path.replace(" ", "%20"))
                    self.assertEqual((status, body), (404, b"not found"))

    def test_their_own_files(self):
        audio = next((ROOT / "data" / "audio").rglob("*.*"))
        for path, file in (("/static/style.css", ROOT / "web" / "static" / "style.css"),
                           ("/audio/" + audio.relative_to(ROOT / "data" / "audio").as_posix(), audio),
                           ("/docs/voice_design.md", ROOT / "docs" / "voice_design.md")):
            with self.subTest(path):
                status, body, _ = self.ask("GET", path)
                self.assertEqual((status, body), (200, file.read_bytes()))

    def test_only_our_scripts_run_in_a_page(self):
        for path in ("/", "/dashboard", "/nouvelle", "/static/dashboard.html"):
            status, body, headers = self.ask("GET", path)
            self.assertEqual(status, 200)
            self.assertIn("script-src 'self';", headers["Content-Security-Policy"])
            page = body.decode()
            self.assertIsNone(re.search(r"<script(?! src=\"/static/)|\son\w+=", page), path)


if __name__ == "__main__":
    unittest.main()
