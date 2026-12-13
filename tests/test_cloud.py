"""Tests for the Mac side of the Cloudflare site, with a fake Worker and a fake `op`."""

from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from typing import Any, Dict

from santa_elf.secret_santa import cloud
from santa_elf.secret_santa.config import blocked_pairs, parse_config
from santa_elf.secret_santa.draw import is_valid
from santa_elf.secret_santa.vault import OpCli

from test_secret_santa import FakeOp

TOKEN = "test-organizer-token"


class FakeResponse:
    def __init__(self, status: int, data: Dict[str, Any]):
        self.status_code = status
        self._data = data

    def json(self):
        return self._data


class FakeWorker:
    """Behaves like worker/src/index.js's /api routes."""

    def __init__(self):
        self.state = "open"
        self.links: Dict[str, str] = {}
        self.people = [
            {"name": "Ana", "email": "ana@example.com", "kid": False, "wishlist": ["a rain jacket"], "avoid": ["Ben"]},
            {"name": "Ben", "email": "ben@example.com", "kid": False, "wishlist": ["a USB drive"], "avoid": ["Ana"]},
            {"name": "Mia", "email": "ana@example.com", "kid": True, "wishlist": ["a silver ring"], "avoid": []},
            {"name": "Leo", "email": "leo@example.com", "kid": True, "wishlist": ["a t-shirt"], "avoid": []},
        ]

    def _auth(self, headers):
        return headers.get("Authorization") == f"Bearer {TOKEN}"

    def get(self, url, params=None, headers=None, timeout=None):
        if not self._auth(headers):
            return FakeResponse(401, {"error": "unauthorized"})
        if (params or {}).get("lock") == "1":
            if self.state == "drawn":
                return FakeResponse(409, {"error": "Names were already drawn."})
            self.state = "locked"
        return FakeResponse(200, {"year": 2026, "budget": 100, "kid_budget": 30, "adult_budget": 100,
                                  "vault": "Secret Santa", "last_year": "1password", "exclusions": [],
                                  "participants": self.people, "state": self.state})

    def post(self, url, json=None, headers=None, timeout=None):
        if not self._auth(headers):
            return FakeResponse(401, {"error": "unauthorized"})
        if url.endswith("/api/unlock"):
            if self.state == "locked":
                self.state = "open"
            return FakeResponse(200, {"state": self.state})
        if url.endswith("/api/links"):
            if self.state == "open":
                return FakeResponse(409, {"error": "Lock sign-ups first."})
            self.links.update(json["links"])
            self.state = "drawn"
            return FakeResponse(200, {"saved": len(json["links"]), "skipped": 0, "state": "drawn"})
        return FakeResponse(404, {"error": "not found"})


def quiet(fn, *a, **kw):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = fn(*a, **kw)
    return code, buf.getvalue()


class CloudTests(unittest.TestCase):
    def setUp(self):
        self.worker = FakeWorker()
        self.site = cloud.Site("https://secret-santa.example.workers.dev", TOKEN, session=self.worker)

    def test_draw_sends_only_links(self):
        fake = FakeOp()
        code, out = quiet(cloud.cloud_draw, self.site, lambda n: OpCli(runner=fake, scrub_names=n))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.worker.state, "drawn")
        self.assertEqual(sorted(self.worker.links), ["Ana", "Ben", "Leo", "Mia"])
        for link in self.worker.links.values():
            self.assertTrue(link.startswith("https://"))
        names = [p["name"] for p in self.worker.people]
        matches = {g: fake.recipient_of(g) for g in names}
        cfg = parse_config(self.worker.get("", {}, {"Authorization": f"Bearer {TOKEN}"}).json())
        self.assertTrue(is_valid(matches, names, blocked_pairs(cfg)))
        self.assertNotEqual(matches["Ana"], "Ben")
        for line in out.splitlines():
            self.assertLessEqual(sum(n in line for n in names), 1, line)
        # The kid's $30 budget reached the item of whoever drew Mia.
        giver = next(g for g, r in matches.items() if r == "Mia")
        item = next(i for i in fake.items.values() if i["title"].endswith(giver))
        self.assertEqual(next(f["value"] for f in item["fields"] if f["id"] == "budget"), "$30")

    def test_failed_draw_reopens_signups(self):
        fake = FakeOp(fail_create_after=1)
        code, out = quiet(cloud.cloud_draw, self.site, lambda n: OpCli(runner=fake, scrub_names=n))
        self.assertEqual(code, 1)
        self.assertEqual(self.worker.state, "open")
        self.assertIn("open again", out)

    def test_bad_token(self):
        site = cloud.Site("https://secret-santa.example.workers.dev", "wrong", session=self.worker)
        with self.assertRaises(cloud.CloudError) as ctx:
            site.pull(lock=True)
        self.assertNotIn("wrong", str(ctx.exception))
        self.assertEqual(self.worker.state, "open")

    def test_relink_and_pull(self):
        fake = FakeOp()
        factory = lambda n: OpCli(runner=fake, scrub_names=n)
        self.assertEqual(quiet(cloud.cloud_relink, self.site, factory)[0], 1)  # nothing drawn yet
        quiet(cloud.cloud_draw, self.site, factory)
        code, out = quiet(cloud.cloud_relink, self.site, factory, "14d")
        self.assertEqual(code, 0, out)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "family.json")
            quiet(cloud.cloud_pull, self.site, path)
            cfg = parse_config(json.load(open(path)))
            self.assertEqual(cfg.budget_for("Leo"), 30.0)
            self.assertEqual(cfg.budget_for("Ben"), 100.0)

    def test_needs_https(self):
        with self.assertRaises(cloud.CloudError):
            cloud.Site("http://secret-santa.example.com", TOKEN)


if __name__ == "__main__":
    unittest.main()
