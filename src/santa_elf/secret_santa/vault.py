"""Private matches in 1Password, through the `op` CLI.

Each giver's match becomes its own Secure Note, created from a JSON template
piped on stdin, so the recipient's name never appears in a command line
(1Password's docs warn that arguments are visible to other processes).

Nothing here prints what `op` returns. Errors are reported as short strings
with every participant name scrubbed out.
"""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

Runner = Callable[..., "subprocess.CompletedProcess[str]"]

OP_TIMEOUT = 60
RECIPIENT_FIELD = "recipient"


class OpError(RuntimeError):
    """An `op` call failed. The message never contains a match."""


def item_title(year: int, giver: str) -> str:
    return f"Secret Santa {year} - {giver}"


def year_tag(year: int) -> str:
    return f"secret-santa-{year}"


def match_template(year: int, giver: str, recipient: str, budget: float, wishlist: Sequence[str]) -> Dict[str, Any]:
    """The 1Password item for one giver. The giver's name is in the title; the match is concealed."""
    wishes = "\n".join(f"- {w}" for w in wishlist) or "- (no wish list yet: ask around, quietly!)"
    note = (
        f"Ho ho ho, {giver}! You're someone's Secret Santa for {year}.\n"
        f"Reveal the '{RECIPIENT_FIELD}' field to see who. Their wish list is in 'wish list'.\n"
        f"Budget: ${budget:.0f}. Keep it secret, keep it safe."
    )
    return {
        "title": item_title(year, giver),
        "category": "SECURE_NOTE",
        "tags": ["secret-santa", year_tag(year)],
        "fields": [
            {"id": "notesPlain", "type": "STRING", "purpose": "NOTES", "label": "notesPlain", "value": note},
            {"id": RECIPIENT_FIELD, "type": "CONCEALED", "label": RECIPIENT_FIELD, "value": recipient},
            {"id": "budget", "type": "STRING", "label": "budget", "value": f"${budget:.0f}"},
            {"id": "wishlist", "type": "CONCEALED", "label": "wish list", "value": wishes},
        ],
    }


def _scrub(text: str, names: Iterable[str]) -> str:
    for name in sorted({n for n in names if n}, key=len, reverse=True):
        text = re.sub(r"(?<!\w)" + re.escape(name) + r"(?!\w)", "***", text, flags=re.IGNORECASE)
    return text


class OpCli:
    """A thin wrapper around `op`. Pass `runner` in tests to avoid the real CLI."""

    def __init__(self, runner: Optional[Runner] = None, op_path: str = "op", scrub_names: Sequence[str] = ()):
        self._run = runner or subprocess.run
        self._op = op_path
        self._scrub_names = list(scrub_names)

    def _call(self, args: List[str], what: str, stdin: Optional[str] = None) -> str:
        try:
            proc = self._run(
                [self._op, *args],
                input=stdin,
                capture_output=True,
                text=True,
                timeout=OP_TIMEOUT,
            )
        except FileNotFoundError:
            raise OpError("The 1Password CLI (op) isn't installed or isn't on your PATH.") from None
        except subprocess.TimeoutExpired:
            raise OpError(f"{what} timed out. Is the 1Password app unlocked?") from None
        if proc.returncode != 0:
            first = (proc.stderr or "").strip().splitlines()[:1]
            detail = _scrub(first[0], self._scrub_names)[:200] if first else f"exit code {proc.returncode}"
            raise OpError(f"{what} failed: {detail}")
        return proc.stdout or ""

    # ------------------------------------------------------------ reads

    def existing_titles(self, vault: str, tag: str) -> List[str]:
        out = self._call(["item", "list", "--vault", vault, "--tags", tag, "--format", "json"], "Listing items")
        try:
            items = json.loads(out or "[]")
        except json.JSONDecodeError:
            raise OpError("Listing items returned something that isn't JSON.") from None
        return [str(i.get("title", "")) for i in items if isinstance(i, dict)]

    def read_recipient(self, vault: str, year: int, giver: str) -> str:
        """Read one giver's match into memory. The caller must never print it."""
        out = self._call(
            ["item", "get", item_title(year, giver), "--vault", vault,
             "--fields", f"label={RECIPIENT_FIELD}", "--reveal", "--format", "json"],
            f"Reading the {year} match for {giver}",
        )
        try:
            data = json.loads(out)
        except json.JSONDecodeError:
            raise OpError("Reading the match returned something that isn't JSON.") from None
        if isinstance(data, list):
            data = data[0] if data else {}
        value = str((data or {}).get("value", "")).strip()
        if not value:
            raise OpError(f"The {year} item for {giver} has no recipient field.")
        return value

    # ------------------------------------------------------------ writes

    def create_match(self, vault: str, template: Dict[str, Any]) -> str:
        """Create one match item from a template on stdin. Returns the item ID only."""
        out = self._call(
            ["item", "create", "--vault", vault, "--format", "json", "-"],
            f"Creating '{template.get('title', 'item')}'",
            stdin=json.dumps(template),
        )
        try:
            item_id = str(json.loads(out).get("id", ""))
        except (json.JSONDecodeError, AttributeError):
            item_id = ""
        if not item_id:
            raise OpError("1Password created the item but didn't return its ID.")
        return item_id

    def share(self, item: str, vault: str, emails: Sequence[str], expires_in: str, view_once: bool) -> str:
        """Make a share link. With emails, only those addresses can open it."""
        args = ["item", "share", item, "--vault", vault, "--expires-in", expires_in]
        if emails:
            args += ["--emails", ",".join(emails)]
        if view_once:
            args.append("--view-once")
        out = self._call(args, "Sharing an item")
        match = re.search(r"https://\S+", out)
        if not match:
            raise OpError("1Password didn't return a share link.")
        return match.group(0)

    def archive(self, item_id: str, vault: str) -> None:
        """Move an item this tool just created to the Archive (used to undo a half-finished draw)."""
        self._call(["item", "delete", item_id, "--vault", vault, "--archive"], "Archiving an item")
