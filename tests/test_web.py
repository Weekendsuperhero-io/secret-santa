"""Tests for the sign-up site, with a real local server and a fake `op`."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from typing import Dict, Optional, Tuple
from urllib.parse import urlencode

from santa_elf.secret_santa import web
from santa_elf.secret_santa.config import blocked_pairs, parse_config
from santa_elf.secret_santa.draw import is_valid
from santa_elf.secret_santa.vault import OpCli

from test_secret_santa import FakeOp

TOKEN = "test-organizer-token"

FAMILY = [
    {"name": "Ana", "email": "ana@example.com", "group": "adult", "wishlist": "a warm rain jacket\nhiking socks", "avoid": "Ben"},
    {"name": "Ben", "email": "ben@example.com", "group": "adult", "wishlist": "a USB drive", "avoid": "Ana"},
    {"name": "Mia", "email": "ana@example.com", "group": "kid", "wishlist": "a silver ring"},
    {"name": "Leo", "email": "leo@example.com", "group": "kid", "wishlist": "a cotton t-shirt"},
    {"name": "Farah", "email": "farah@example.com", "group": "adult", "wishlist": "a cozy winter coat"},
]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None


class SiteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "family.json")
        self.store = web.Store(self.path, year=2026)
        self.fake = FakeOp()
        factory = lambda names: OpCli(runner=self.fake, scrub_names=names)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), web.make_handler(self.store, TOKEN, factory))
        self.httpd.RequestHandlerClass.log_message = lambda *a, **k: None
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.opener = urllib.request.build_opener(NoRedirect)

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def get(self, path: str) -> Tuple[int, str]:
        try:
            with self.opener.open(self.base + path) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def post(self, path: str, form: Dict[str, str]) -> Tuple[int, str]:
        req = urllib.request.Request(self.base + path, data=urlencode(form).encode(), method="POST")
        try:
            with self.opener.open(req) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def sign_up_family(self):
        for person in FAMILY:
            status, _ = self.post("/join", person)
            self.assertEqual(status, 303)

    def test_new_site_has_family_limits(self):
        data = self.store.read()
        self.assertEqual((data["kid_budget"], data["adult_budget"], data["year"]), (30, 100, 2026))
        status, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("Kids $30", body)
        self.assertIn("Adults $100", body)

    def test_sign_up_and_budgets(self):
        self.sign_up_family()
        status, body = self.get("/")
        for p in FAMILY:
            self.assertIn(p["name"], body)
        cfg = parse_config(self.store.read())
        self.assertEqual(cfg.budget_for("Mia"), 30.0)
        self.assertEqual(cfg.budget_for("Ana"), 100.0)
        self.assertIn(frozenset(("Ana", "Ben")), cfg.exclusions)

    def test_update_and_name_clash(self):
        self.sign_up_family()
        changed = dict(FAMILY[0], wishlist="a new scarf")
        self.assertEqual(self.post("/join", changed)[0], 303)
        self.assertEqual(parse_config(self.store.read()).person("Ana").wishlist, ["a new scarf"])
        status, body = self.post("/join", dict(FAMILY[0], email="someone@example.com"))
        self.assertEqual(status, 400)
        self.assertIn("already signed up", body)

    def test_bad_input_is_escaped_and_refused(self):
        status, body = self.post("/join", {"name": "<script>x</script>", "email": "a@example.com", "group": "kid"})
        self.assertEqual(status, 400)
        self.assertNotIn("<script>", body)
        self.assertIn("&lt;script&gt;", body)
        status, body = self.post("/join", {"name": "Zoe", "email": "zoe@example.com", "group": "kid", "wishlist": "something Zoe likes"})
        self.assertEqual(status, 400)
        self.assertIn("own name", body)

    def test_admin_needs_token(self):
        self.assertEqual(self.get("/admin")[0], 403)
        self.assertEqual(self.get("/admin?token=wrong")[0], 403)
        self.assertEqual(self.post("/admin/draw", {"token": "wrong"})[0], 403)
        status, body = self.get("/admin?token=" + TOKEN)
        self.assertEqual(status, 200)

    def test_draw_reveal_and_nothing_leaks(self):
        self.sign_up_family()
        self.post("/admin/add", {"token": TOKEN, "name": "Omar", "email": "omar@example.com", "group": "adult"})
        status, body = self.post("/admin/draw", {"token": TOKEN})
        self.assertEqual(status, 200)
        self.assertIn("Made 6 private link(s)", body)

        names = [p["name"] for p in FAMILY] + ["Omar"]
        matches = {g: self.fake.recipient_of(g) for g in names}
        cfg = parse_config(self.store.read())
        self.assertTrue(is_valid(matches, names, blocked_pairs(cfg)))
        self.assertNotEqual(matches["Ana"], "Ben")

        # The data file holds links, never matches.
        data = self.store.read()
        self.assertTrue(data["drawn"])
        raw = json.dumps(data)
        for giver, recipient in matches.items():
            self.assertNotIn(f'"{giver}": "{recipient}"', raw)

        # The kid's budget went into the item of whoever drew the kid.
        mia_giver = next(g for g, r in matches.items() if r == "Mia")
        item = next(i for i in self.fake.items.values() if i["title"].endswith(mia_giver))
        self.assertEqual(next(f["value"] for f in item["fields"] if f["id"] == "budget"), "$30")

        # Shares are email-locked and one-view.
        for args in self.fake.calls:
            if args[:2] == ["item", "share"]:
                self.assertIn("--emails", args)
                self.assertIn("--view-once", args)

        # A parent's email gets both their own link and their kid's; nobody gets a name.
        status, body = self.post("/reveal", {"email": "ANA@example.com"})
        self.assertIn("<b>Ana</b>", body)
        self.assertIn("<b>Mia</b>", body)
        self.assertNotIn("<b>Ben</b>", body)
        for recipient in (matches["Ana"], matches["Mia"]):
            if recipient not in ("Ana", "Mia"):
                self.assertNotIn(recipient, body)

        # Sign-ups close, the admin page shows no matches, and a second draw is refused.
        self.assertEqual(self.post("/join", {"name": "Late", "email": "l@example.com", "group": "kid"})[0], 400)
        _, admin = self.get("/admin?token=" + TOKEN)
        self.assertIn("Drawn", admin)
        _, again = self.post("/admin/draw", {"token": TOKEN})
        self.assertIn("already drawn", again)

    def test_too_few_people(self):
        self.post("/join", FAMILY[0])
        _, body = self.get("/admin?token=" + TOKEN)
        self.assertIn("at least 3", body)
        self.assertNotIn("Draw names now", body)


if __name__ == "__main__":
    unittest.main()
