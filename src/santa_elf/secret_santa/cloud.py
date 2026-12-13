"""Draw on the Mac for the sign-up site on Cloudflare.

The Worker keeps sign-ups and links. This side pulls the sign-ups (closing
sign-ups while it works), draws, seals each match in 1Password, makes the
email-locked share links, and sends back only the links. The Worker never
learns who drew whom.

The organizer token comes from SANTA_ADMIN_TOKEN (for example from the
1Password Environment through `op run`) or a hidden prompt. It is never printed.
"""

from __future__ import annotations

import getpass
import json
import os
import sys
from typing import Any, Callable, Dict, List, Optional

import requests

from santa_elf.secret_santa.config import ConfigError, parse_config
from santa_elf.secret_santa.vault import OpCli, OpError

HTTP_TIMEOUT = 20


class CloudError(RuntimeError):
    """Talking to the Worker failed. Safe to show."""


def get_token() -> str:
    token = os.environ.get("SANTA_ADMIN_TOKEN", "").strip()
    if token:
        return token
    if sys.stdin.isatty():
        token = getpass.getpass("Organizer token (hidden): ").strip()
    if not token:
        raise CloudError("Set SANTA_ADMIN_TOKEN (for example in your 1Password Environment) or type the token.")
    return token


class Site:
    def __init__(self, url: str, token: str, session: Optional[Any] = None):
        url = url.strip().rstrip("/")
        if not url.startswith("https://") and not url.startswith("http://localhost") and not url.startswith("http://127.0.0.1"):
            raise CloudError("Use the site's https:// address.")
        self.url = url
        self._headers = {"Authorization": f"Bearer {token}"}
        self._http = session or requests

    def _check(self, resp: Any, what: str) -> Dict[str, Any]:
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code == 401:
            raise CloudError(f"{what}: the site didn't accept the organizer token.")
        if resp.status_code >= 400:
            raise CloudError(f"{what}: {data.get('error') or f'HTTP {resp.status_code}'}")
        return data

    def pull(self, lock: bool) -> Dict[str, Any]:
        try:
            resp = self._http.get(f"{self.url}/api/config", params={"lock": "1"} if lock else {},
                                  headers=self._headers, timeout=HTTP_TIMEOUT)
        except requests.RequestException as exc:
            raise CloudError(f"Couldn't reach the site: {type(exc).__name__}") from None
        return self._check(resp, "Getting sign-ups")

    def unlock(self) -> None:
        try:
            resp = self._http.post(f"{self.url}/api/unlock", headers=self._headers, timeout=HTTP_TIMEOUT)
        except requests.RequestException as exc:
            raise CloudError(f"Couldn't reach the site: {type(exc).__name__}") from None
        self._check(resp, "Reopening sign-ups")

    def push_links(self, links: Dict[str, str], expires_in: str) -> Dict[str, Any]:
        try:
            resp = self._http.post(f"{self.url}/api/links", json={"links": links, "expires_in": expires_in},
                                   headers=self._headers, timeout=HTTP_TIMEOUT)
        except requests.RequestException as exc:
            raise CloudError(f"Couldn't reach the site: {type(exc).__name__}") from None
        return self._check(resp, "Sending links")


def cloud_draw(site: Site, op_factory: Callable[[List[str]], OpCli], expires_in: str = "7d", say=print) -> int:
    from santa_elf.secret_santa.cli import DrawError, make_links, seal_matches

    data = site.pull(lock=True)
    say(f"Sign-ups are closed while I draw ({len(data.get('participants', []))} people).")
    try:
        cfg = parse_config(data)
        op = op_factory(cfg.names)
        items = seal_matches(cfg, op, say=say)
    except (ConfigError, DrawError, OpError) as exc:
        say(str(exc))
        site.unlock()
        say("Sign-ups are open again.")
        return 1

    links, problems = make_links(cfg, op, items, expires_in, True, False)
    for giver, problem in problems.items():
        say(f"No link for {giver}: {problem}")
    try:
        result = site.push_links(links, expires_in)
    except CloudError as exc:
        say(str(exc))
        say("The matches are safe in 1Password. Run cloud-relink to make and send the links again.")
        return 1
    say(f"Sent {result.get('saved', 0)} private link(s) to the site. Everyone can pick theirs up on the reveal page.")
    return 1 if problems else 0


def cloud_relink(site: Site, op_factory: Callable[[List[str]], OpCli], expires_in: str = "7d", say=print) -> int:
    from santa_elf.secret_santa.cli import make_links

    data = site.pull(lock=False)
    if data.get("state") == "open":
        say("Names haven't been drawn yet. Run cloud-draw first.")
        return 1
    cfg = parse_config(data)
    links, problems = make_links(cfg, op_factory(cfg.names), {}, expires_in, True, False)
    for giver, problem in problems.items():
        say(f"No link for {giver}: {problem}")
    result = site.push_links(links, expires_in)
    say(f"Sent {result.get('saved', 0)} fresh link(s) to the site.")
    return 1 if problems else 0


def cloud_pull(site: Site, path: str, say=print) -> int:
    """Save the sign-ups as a local config (for check and gift). Holds no matches."""
    data = site.pull(lock=False)
    data.pop("state", None)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    say(f"Saved {len(data.get('participants', []))} sign-ups to {path}.")
    return 0
