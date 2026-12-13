"""Tests for Secret Santa. No real `op`, no real xAI: everything is faked.

Run: uv run python -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import itertools
import json
import os
import random
import subprocess
import unittest
from collections import Counter
from typing import Any, Dict, List, Optional
from unittest import mock

from santa_elf import agent
from santa_elf.secret_santa import cli
from santa_elf.secret_santa.config import ConfigError, blocked_pairs, parse_config
from santa_elf.secret_santa.draw import NoValidDraw, check_feasible, draw, is_valid
from santa_elf.secret_santa.vault import OpCli, OpError, item_title, match_template

EXAMPLE = os.path.join(os.path.dirname(__file__), "..", "examples", "family.example.json")


def example_data() -> Dict[str, Any]:
    with open(EXAMPLE, encoding="utf-8") as fh:
        return json.load(fh)


class FakeOp:
    """Pretends to be the `op` CLI, keeping items in memory."""

    def __init__(self, fail_create_after: Optional[int] = None):
        self.items: Dict[str, Dict[str, Any]] = {}
        self.calls: List[List[str]] = []
        self.stdins: List[Optional[str]] = []
        self.fail_create_after = fail_create_after
        self.archived: List[str] = []
        self._next = 1

    def __call__(self, cmd, input=None, capture_output=True, text=True, timeout=None):
        assert cmd[0] == "op"
        args = cmd[1:]
        self.calls.append(args)
        self.stdins.append(input)

        def ok(out: str = "") -> subprocess.CompletedProcess:
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        def fail(err: str) -> subprocess.CompletedProcess:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr=err)

        if args[:2] == ["item", "list"]:
            tag = args[args.index("--tags") + 1]
            found = [{"id": i, "title": it["title"]} for i, it in self.items.items()
                     if tag in it.get("tags", []) and i not in self.archived]
            return ok(json.dumps(found))
        if args[:2] == ["item", "create"]:
            if self.fail_create_after is not None and len(self.items) >= self.fail_create_after:
                return fail("[ERROR] something went wrong for Ana and Ben")
            item = json.loads(input)
            item_id = f"id{self._next}"
            self._next += 1
            self.items[item_id] = item
            return ok(json.dumps({"id": item_id, "title": item["title"], "fields": item["fields"]}))
        if args[:2] == ["item", "get"]:
            title = args[2]
            for item in self.items.values():
                if item["title"] == title:
                    field = next(f for f in item["fields"] if f["label"] == "recipient")
                    return ok(json.dumps({"label": "recipient", "value": field["value"]}))
            return fail(f'[ERROR] "{title}" isn\'t an item')
        if args[:2] == ["item", "share"]:
            return ok(f"https://share.1password.com/s#fake-{args[2]}\n")
        if args[:2] == ["item", "delete"]:
            self.archived.append(args[2])
            return ok()
        return fail("unknown command")

    def recipient_of(self, giver: str, year: int = 2026) -> str:
        for item in self.items.values():
            if item["title"] == item_title(year, giver):
                return next(f["value"] for f in item["fields"] if f["label"] == "recipient")
        raise KeyError(giver)


def run_quiet(fn, *a, **kw):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = fn(*a, **kw)
    return result, buf.getvalue()


def assert_no_pairing_in(test: unittest.TestCase, output: str, names: List[str]) -> None:
    """No output line may name two different participants (that would be a pairing)."""
    for line in output.splitlines():
        hits = {n for n in names if n.lower() in line.lower()}
        test.assertLessEqual(len(hits), 1, f"line names more than one person: {line!r}")


# ---------------------------------------------------------------- config

class ConfigTests(unittest.TestCase):
    def test_example_loads(self):
        cfg = parse_config(example_data())
        self.assertEqual(len(cfg.people), 6)
        self.assertEqual(cfg.budget_for("Ezra"), 75.0)
        self.assertEqual(cfg.budget_for("ana"), 50.0)
        blocked = blocked_pairs(cfg)
        self.assertIn(("Ana", "Ben"), blocked)
        self.assertIn(("Ben", "Ana"), blocked)
        self.assertIn(("Ana", "Chloe"), blocked)
        self.assertNotIn(("Chloe", "Ana"), blocked)  # last year is one-way

    def test_household_group_blocks_every_pair(self):
        cfg = parse_config({"year": 2026, "participants": ["A", "B", "C", "D", "E"], "exclusions": [["A", "B", "C"]]})
        blocked = blocked_pairs(cfg)
        for a, b in itertools.permutations(["A", "B", "C"], 2):
            self.assertIn((a, b), blocked)

    def test_bad_configs(self):
        with self.assertRaises(ConfigError):
            parse_config({"year": 2026, "participants": ["A", "B"]})
        with self.assertRaises(ConfigError):
            parse_config({"year": 2026, "participants": ["A", "b", "B"]})
        with self.assertRaises(ConfigError):
            parse_config({"year": 2026, "participants": ["A", "B", "C"], "exclusions": [["A", "Zed"]]})
        with self.assertRaises(ConfigError):
            parse_config({"year": "soon", "participants": ["A", "B", "C"]})


# ---------------------------------------------------------------- draw

class DrawTests(unittest.TestCase):
    def test_draw_respects_rules(self):
        cfg = parse_config(example_data())
        blocked = blocked_pairs(cfg)
        for seed in range(300):
            result = draw(cfg.names, blocked, rng=random.Random(seed))
            self.assertTrue(is_valid(result, cfg.names, blocked))

    def test_impossible_rules(self):
        names = ["A", "B", "C"]
        blocked = {("A", "B"), ("A", "C")}
        with self.assertRaises(NoValidDraw):
            draw(names, blocked)
        # Feasible per person but not as a whole: A and B can only give to C.
        blocked = {("A", "B"), ("B", "A"), ("A", "D"), ("B", "D")}
        with self.assertRaises(NoValidDraw):
            check_feasible(["A", "B", "C", "D"], blocked)

    def test_draw_is_uniform_over_valid_assignments(self):
        names = ["A", "B", "C", "D"]
        blocked = {("A", "B"), ("B", "A")}
        valid = [dict(zip(names, p)) for p in itertools.permutations(names)]
        valid = [v for v in valid if is_valid(v, names, blocked)]
        rng = random.Random(7)
        n = 6000
        counts = Counter(tuple(sorted(draw(names, blocked, rng=rng).items())) for _ in range(n))
        self.assertEqual(len(counts), len(valid))
        expected = n / len(valid)
        for c in counts.values():
            self.assertLess(abs(c - expected), expected * 0.15)

    def test_tight_rules_fall_back_to_search(self):
        names = ["A", "B", "C", "D"]
        blocked = {("A", "B"), ("B", "A"), ("A", "D"), ("C", "D")}
        result = draw(names, blocked, rng=random.Random(1), max_shuffles=0)
        self.assertTrue(is_valid(result, names, blocked))


# ---------------------------------------------------------------- 1Password

class VaultTests(unittest.TestCase):
    def test_template_hides_the_match(self):
        t = match_template(2026, "Ana", "Farah", 50, ["a cozy winter coat"])
        self.assertNotIn("Farah", t["title"])
        note = next(f for f in t["fields"] if f["id"] == "notesPlain")["value"]
        self.assertNotIn("Farah", note)
        rec = next(f for f in t["fields"] if f["id"] == "recipient")
        self.assertEqual(rec["type"], "CONCEALED")

    def test_errors_scrub_names(self):
        op = OpCli(runner=FakeOp(fail_create_after=0), scrub_names=["Ana", "Ben"])
        with self.assertRaises(OpError) as ctx:
            op.create_match("Secret Santa", match_template(2026, "Ana", "Ben", 50, []))
        self.assertNotIn("Ben", str(ctx.exception).split("failed:")[1])

    def test_missing_op(self):
        def runner(*a, **kw):
            raise FileNotFoundError("op")
        with self.assertRaises(OpError):
            OpCli(runner=runner).existing_titles("v", "t")


class DrawCommandTests(unittest.TestCase):
    def setUp(self):
        self.cfg = parse_config(example_data())
        self.fake = FakeOp()
        self.op = OpCli(runner=self.fake, scrub_names=self.cfg.names)

    def test_draw_seals_every_match_without_printing_it(self):
        code, out = run_quiet(cli.cmd_draw, self.cfg, self.op, True, "7d", True, False)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.fake.items), 6)
        matches = {g: self.fake.recipient_of(g) for g in self.cfg.names}
        self.assertTrue(is_valid(matches, self.cfg.names, blocked_pairs(self.cfg)))
        assert_no_pairing_in(self, out, self.cfg.names)

        for args in self.fake.calls:
            if args[:2] == ["item", "create"]:
                self.assertEqual(args[-1], "-")  # template on stdin, nothing secret in argv
        shares = [a for a in self.fake.calls if a[:2] == ["item", "share"]]
        self.assertEqual(len(shares), 6)
        for a in shares:
            self.assertIn("--view-once", a)
            self.assertIn("--emails", a)
        self.assertIn("only ana@example.com can open it", out)

    def test_refuses_to_redraw(self):
        run_quiet(cli.cmd_draw, self.cfg, self.op, False, "7d", True, False)
        code, out = run_quiet(cli.cmd_draw, parse_config(example_data()), self.op, False, "7d", True, False)
        self.assertEqual(code, 1)
        self.assertIn("already exist", out)
        self.assertEqual(len(self.fake.items), 6)

    def test_half_finished_draw_is_archived(self):
        fake = FakeOp(fail_create_after=3)
        op = OpCli(runner=fake, scrub_names=self.cfg.names)
        code, out = run_quiet(cli.cmd_draw, self.cfg, op, False, "7d", True, False)
        self.assertEqual(code, 1)
        self.assertEqual(sorted(fake.archived), sorted(fake.items))
        assert_no_pairing_in(self, out, self.cfg.names)

    def test_last_year_from_1password(self):
        data = example_data()
        data["last_year"] = "1password"
        last = parse_config(data)
        last.year = 2025
        # Seed 2025 items with a known valid draw.
        prev = {"Ana": "Chloe", "Ben": "Dev", "Chloe": "Ezra", "Dev": "Farah", "Ezra": "Ana", "Farah": "Ben"}
        for g, r in prev.items():
            self.op.create_match(last.vault, match_template(2025, g, r, 50, []))
        for seed in range(20):
            fake = FakeOp()
            fake.items = {k: v for k, v in self.fake.items.items()}
            op = OpCli(runner=fake, scrub_names=last.names)
            cfg = parse_config(data)
            with mock.patch("santa_elf.secret_santa.draw.random.SystemRandom", return_value=random.Random(seed)):
                code, out = run_quiet(cli.cmd_draw, cfg, op, False, "7d", True, False)
            self.assertEqual(code, 0, out)
            self.assertIn("for 6 of 6 people", out)
            for g in cfg.names:
                self.assertNotEqual(fake.recipient_of(g, 2026), prev[g])

    def test_share_skips_people_without_email(self):
        data = example_data()
        data["participants"][0]["email"] = ""
        cfg = parse_config(data)
        run_quiet(cli.cmd_draw, cfg, self.op, False, "7d", True, False)
        code, out = run_quiet(cli.cmd_share, cfg, self.op, "14d", False, False)
        self.assertEqual(code, 1)
        self.assertIn("Ana: skipped", out)
        shares = [a for a in self.fake.calls if a[:2] == ["item", "share"]]
        self.assertEqual(len(shares), 5)
        self.assertNotIn("--view-once", shares[0])
        self.assertIn("14d", shares[0])


# ---------------------------------------------------------------- gift elf

DUMMY_ENV = {name: f"dummy-{name.lower()}-for-tests" for name in agent.SECRET_NAMES}
DUMMY_ENV["CARD_NUMBER"] = "0000 1111 2222 3333"


class GiftTests(unittest.TestCase):
    def setUp(self):
        self.cfg = parse_config(example_data())
        self.fake = FakeOp()
        self.op = OpCli(runner=self.fake, scrub_names=self.cfg.names)
        run_quiet(cli.cmd_draw, self.cfg, self.op, False, "7d", True, False)

    def test_gift_reads_match_privately(self):
        recipient = self.fake.recipient_of("Ana")
        with mock.patch.dict(os.environ, DUMMY_ENV), mock.patch.object(agent, "run", return_value=0) as run:
            code, out = run_quiet(cli.cmd_gift, self.cfg, self.op, "Ana", None, "grok-test", 8, False)
        self.assertEqual(code, 0)
        self.assertNotIn(recipient, out)
        wish = run.call_args.args[0]
        for name in self.cfg.names:
            self.assertNotIn(name, wish)  # Grok gets the wish list and budget, no names
        self.assertIn(self.cfg.person(recipient).wishlist[0], wish)
        kw = run.call_args.kwargs
        self.assertEqual(kw["private_names"], [recipient])
        self.assertEqual(kw["approve_over"], self.cfg.budget_for(recipient))
        self.assertEqual(kw["ship_label"], cli.SHIP_LABEL)

    def test_gift_needs_op_run(self):
        env = {k: v for k, v in os.environ.items() if k not in agent.SECRET_NAMES}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(agent, "run") as run:
            code, out = run_quiet(cli.cmd_gift, self.cfg, self.op, "Ana", None, "grok-test", 8, False)
        self.assertEqual(code, 1)
        self.assertIn("op run", out)
        run.assert_not_called()


class LeakGuardTests(unittest.TestCase):
    def test_name_mentions(self):
        self.assertEqual(agent.count_name_mentions("A gift for farah!", ["Farah"]), 1)
        self.assertEqual(agent.count_name_mentions("Farahville trip", ["Farah"]), 0)
        self.assertEqual(agent.count_name_mentions("for José", ["José"]), 1)
        self.assertEqual(agent.count_name_mentions("anything", []), 0)

    def test_agent_refuses_to_send_a_private_name(self):
        with mock.patch.dict(os.environ, DUMMY_ENV), mock.patch.object(agent, "OpenAI") as client:
            with self.assertRaises(SystemExit) as ctx, contextlib.redirect_stdout(io.StringIO()):
                agent.run("Find a gift for Farah, budget $50", "grok-test", 8, None, private_names=["Farah"])
        self.assertIn("private name", str(ctx.exception.code))
        client.return_value.chat.completions.create.assert_not_called()

    def test_masked_ship_label(self):
        product = mock.Mock(**{"json.return_value": {"title": "Coat", "price": 40}})
        login = mock.Mock(**{"json.return_value": {"token": "t"}})
        cart = mock.Mock(**{"json.return_value": {"id": 11}})
        with mock.patch.object(agent.requests, "get", return_value=product), \
                mock.patch.object(agent.requests, "post", side_effect=[login, cart]), \
                contextlib.redirect_stdout(io.StringIO()):
            out = agent.buy_present(3, "Twinkle", "warm", dict(DUMMY_ENV), None, ship_label="kept private")
        self.assertEqual(out["ship_to"], "kept private")
        self.assertEqual(out["card"], "**** 3333")


if __name__ == "__main__":
    unittest.main()
