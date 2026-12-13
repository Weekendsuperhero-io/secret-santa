"""The Secret Santa sign-up site. Python standard library only.

Pages:
  /          Sign up: name, email, kid or adult, wish list, who not to draw.
  /reveal    After the draw: enter your email, get your own private 1Password link.
  /admin     Organizer only (secret token): add or remove people, draw, remake links.

The site's data file is a normal Secret Santa config, so every `secret-santa`
command (check, draw, share, gift) also works on it. The site never shows,
stores or logs who drew whom: matches go straight into 1Password.
"""

from __future__ import annotations

import datetime as _dt
import hmac
import html
import json
import os
import re
import secrets
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urlparse

from santa_elf.secret_santa.config import ConfigError, blocked_pairs, parse_config
from santa_elf.secret_santa.draw import NoValidDraw, check_feasible
from santa_elf.secret_santa.vault import OpCli, OpError

MAX_BODY = 32 * 1024
MAX_NAME = 40
MAX_WISHES = 10
MAX_WISH = 200
EMAIL_RE = re.compile(r"^[^@\s<>\"']{1,64}@[^@\s<>\"']{1,190}\.[A-Za-z]{2,}$")
NAME_RE = re.compile(r"^[\w][\w .'\-]*$", re.UNICODE)

DEFAULT_SITE = {
    "kid_budget": 30,
    "adult_budget": 100,
    "budget": 100,
    "vault": "Secret Santa",
    "last_year": "1password",
    "participants": [],
    "exclusions": [],
}


def new_site_data(year: Optional[int] = None) -> Dict[str, Any]:
    data = json.loads(json.dumps(DEFAULT_SITE))
    data["year"] = year or _dt.date.today().year
    return data


# ---------------------------------------------------------------- data store

class Store:
    """The site's JSON file, read and written under one lock."""

    def __init__(self, path: str, year: Optional[int] = None):
        self.path = path
        self.lock = threading.Lock()
        if not os.path.exists(path):
            self._write(new_site_data(year))

    def read(self) -> Dict[str, Any]:
        with open(self.path, encoding="utf-8") as fh:
            return json.load(fh)

    def _write(self, data: Dict[str, Any]) -> None:
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, self.path)

    def update(self, fn: Callable[[Dict[str, Any]], Any]) -> Any:
        with self.lock:
            data = self.read()
            result = fn(data)
            self._write(data)
            return result


# ---------------------------------------------------------------- sign-up logic

class FormError(ValueError):
    """Something the person typed needs fixing. Safe to show them."""


def _clean_lines(text: str, limit: int, each: int) -> List[str]:
    lines = [ln.strip(" -•\t") for ln in (text or "").replace("\r", "").split("\n")]
    lines = [ln for ln in lines if ln]
    if len(lines) > limit:
        raise FormError(f"Keep the wish list to {limit} lines.")
    if any(len(ln) > each for ln in lines):
        raise FormError(f"Keep each wish under {each} characters.")
    return lines


def parse_signup(form: Dict[str, str]) -> Dict[str, Any]:
    name = " ".join((form.get("name") or "").split())
    if not name or len(name) > MAX_NAME or not NAME_RE.match(name):
        raise FormError(f"Add a name (letters, spaces, apostrophes or dashes, up to {MAX_NAME} characters).")
    email = (form.get("email") or "").strip()
    if not EMAIL_RE.match(email):
        raise FormError("Add an email address. Your private link will only open for that email.")
    group = form.get("group")
    if group not in {"kid", "adult"}:
        raise FormError("Pick kid or adult.")
    wishes = _clean_lines(form.get("wishlist", ""), MAX_WISHES, MAX_WISH)
    avoid = [" ".join(a.split()) for a in (form.get("avoid") or "").split(",")]
    avoid = [a for a in avoid if a and len(a) <= MAX_NAME][:5]
    own = re.compile(r"(?<!\w)" + re.escape(name) + r"(?!\w)", re.IGNORECASE)
    if any(own.search(w) for w in wishes):
        raise FormError("Leave your own name out of the wish list, so the gift elf can't give you away.")
    return {"name": name, "email": email, "kid": group == "kid", "wishlist": wishes, "avoid": avoid}


def add_person(data: Dict[str, Any], person: Dict[str, Any]) -> str:
    """Add or update one person. Returns 'added' or 'updated'."""
    if data.get("drawn"):
        raise FormError("Names have already been drawn. Ask the organizer to add you by hand next time.")
    people = data.setdefault("participants", [])
    for i, p in enumerate(people):
        if str(p.get("name", "")).lower() == person["name"].lower():
            if str(p.get("email", "")).lower() != person["email"].lower():
                raise FormError(f"Someone already signed up as {person['name']} with another email. "
                                "Add a last initial, or use the same email to update.")
            people[i] = person
            return "updated"
    people.append(person)
    return "added"


def remove_person(data: Dict[str, Any], name: str) -> bool:
    if data.get("drawn"):
        raise FormError("Names have already been drawn.")
    people = data.get("participants", [])
    keep = [p for p in people if str(p.get("name", "")).lower() != name.strip().lower()]
    data["participants"] = keep
    return len(keep) != len(people)


def draw_status(data: Dict[str, Any]) -> Tuple[bool, str]:
    """(ready, message) for the organizer page. Never draws."""
    try:
        cfg = parse_config(data)
        check_feasible(cfg.names, blocked_pairs(cfg))
    except (ConfigError, NoValidDraw) as exc:
        return False, str(exc)
    return True, f"Ready: a valid draw exists for {len(cfg.people)} people."


def run_draw(store: Store, op_factory: Callable[[List[str]], OpCli], expires_in: str = "7d") -> List[str]:
    """Draw, seal in 1Password, make links, and record only the links. Returns log lines (no matches)."""
    # Late import: cli imports agent, which imports openai; keep the site light.
    from santa_elf.secret_santa.cli import DrawError, make_links, seal_matches

    log: List[str] = []
    with store.lock:
        data = store.read()
        if data.get("drawn"):
            return ["Names were already drawn."]
        try:
            cfg = parse_config(data)
        except ConfigError as exc:
            return [str(exc)]
        op = op_factory(cfg.names)
        try:
            items = seal_matches(cfg, op, say=log.append)
        except (DrawError, OpError) as exc:
            log.append(str(exc))
            return log
        links, problems = make_links(cfg, op, items, expires_in, True, False)
        data["drawn"] = True
        data["drawn_at"] = _dt.datetime.now().isoformat(timespec="minutes")
        data["links"] = links
        data["link_expires_in"] = expires_in
        store._write(data)
    log.append(f"Made {len(links)} private link(s). Everyone can pick theirs up on the reveal page.")
    for giver, problem in problems.items():
        log.append(f"No link for {giver}: {problem}")
    return log


def remake_links(store: Store, op_factory: Callable[[List[str]], OpCli], expires_in: str = "7d") -> List[str]:
    from santa_elf.secret_santa.cli import make_links

    with store.lock:
        data = store.read()
        if not data.get("drawn"):
            return ["Draw names first."]
        cfg = parse_config(data)
        links, problems = make_links(cfg, op_factory(cfg.names), {}, expires_in, True, False)
        data.setdefault("links", {}).update(links)
        data["link_expires_in"] = expires_in
        store._write(data)
    return [f"Remade {len(links)} link(s)."] + [f"No link for {g}: {p}" for g, p in problems.items()]


def links_for_email(data: Dict[str, Any], email: str) -> List[Tuple[str, str]]:
    """Links for everyone who signed up with this email (a parent may hold a kid's)."""
    email = email.strip().lower()
    links = data.get("links") or {}
    out = []
    for p in data.get("participants", []):
        if str(p.get("email", "")).lower() == email and p.get("name") in links:
            out.append((p["name"], links[p["name"]]))
    return out


# ---------------------------------------------------------------- HTML

CSS = """
:root{--red:#b3262e;--green:#1f6f43;--cream:#fff8ee;--ink:#2b2321;--muted:#6f625c;--line:#ead9c6}
*{box-sizing:border-box}body{margin:0;background:var(--cream);color:var(--ink);font:16px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
header{background:var(--red);color:#fff;padding:28px 20px 22px;text-align:center}
header h1{margin:0;font-size:28px}header p{margin:6px 0 0;opacity:.9}
main{max-width:640px;margin:0 auto;padding:20px}
.card{background:#fff;border:1px solid var(--line);border-radius:14px;padding:20px;margin:0 0 18px}
h2{margin:0 0 12px;font-size:20px;color:var(--green)}
label{display:block;font-weight:600;margin:14px 0 6px}
input[type=text],input[type=email],textarea{width:100%;padding:10px 12px;border:1px solid var(--line);border-radius:10px;font:inherit;background:#fffdfa}
textarea{min-height:110px}
.choices{display:flex;gap:10px}.choices label{flex:1;font-weight:500;border:1px solid var(--line);border-radius:10px;padding:10px;margin:0;cursor:pointer}
button{background:var(--green);color:#fff;border:0;border-radius:10px;padding:12px 18px;font:inherit;font-weight:600;margin-top:16px;cursor:pointer}
button.danger{background:var(--red)}button.small{padding:6px 10px;margin:0;font-size:14px}
.hint{color:var(--muted);font-size:14px;margin:4px 0 0}
.msg{border-radius:10px;padding:12px 14px;margin:0 0 18px}.ok{background:#e6f4ea}.err{background:#fde8e8}
ul.names{list-style:none;padding:0;margin:0;display:flex;flex-wrap:wrap;gap:8px}
ul.names li{background:#f5ece0;border-radius:999px;padding:4px 12px}
table{width:100%;border-collapse:collapse}td,th{text-align:left;padding:8px 6px;border-bottom:1px solid var(--line);vertical-align:top}
.tag{font-size:12px;background:#f5ece0;border-radius:6px;padding:1px 6px;margin-left:6px}
pre{white-space:pre-wrap;background:#f7f1e8;border-radius:10px;padding:12px;font-size:14px}
a{color:var(--green)}footer{text-align:center;color:var(--muted);font-size:13px;padding:10px 20px 30px}
"""


def esc(value: Any) -> str:
    return html.escape(str(value), quote=True)


def page(title: str, body: str, data: Dict[str, Any]) -> str:
    year = esc(data.get("year", ""))
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{esc(title)}</title>
<style>{CSS}</style></head><body>
<header><h1>🎅 Secret Santa {year}</h1><p>Kids ${esc(data.get('kid_budget', 30))} · Adults ${esc(data.get('adult_budget', 100))}</p></header>
<main>{body}</main>
<footer>Matches are sealed in 1Password. Nobody sees the full list, not even the organizer.</footer>
</body></html>"""


def message(text: str, ok: bool = True) -> str:
    return f'<div class="msg {"ok" if ok else "err"}">{esc(text)}</div>' if text else ""


def person_fields(prefill: Optional[Dict[str, str]] = None) -> str:
    f = prefill or {}
    kid = 'checked' if f.get("group") == "kid" else ""
    adult = 'checked' if f.get("group") == "adult" else ""
    return f"""
<label for="name">Name</label><input id="name" name="name" type="text" maxlength="{MAX_NAME}" required value="{esc(f.get('name', ''))}">
<label for="email">Email</label><input id="email" name="email" type="email" required value="{esc(f.get('email', ''))}">
<p class="hint">Your private link will only open for this email. A parent's email is fine for a kid.</p>
<label>Kid or adult?</label>
<div class="choices"><label><input type="radio" name="group" value="kid" {kid} required> Kid</label>
<label><input type="radio" name="group" value="adult" {adult}> Adult</label></div>
<label for="wishlist">Wish list</label>
<textarea id="wishlist" name="wishlist" placeholder="One idea per line, like: a cozy winter coat">{esc(f.get('wishlist', ''))}</textarea>
<p class="hint">Leave names out, so the gift elf never learns who it's for.</p>
<label for="avoid">Don't match me with (optional)</label>
<input id="avoid" name="avoid" type="text" placeholder="Your partner, or someone in your house" value="{esc(f.get('avoid', ''))}">
<p class="hint">Separate names with commas.</p>"""


def home_page(data: Dict[str, Any], note: str = "", ok: bool = True, prefill: Optional[Dict[str, str]] = None) -> str:
    names = "".join(f"<li>{esc(p.get('name'))}</li>" for p in data.get("participants", []))
    who = f'<ul class="names">{names}</ul>' if names else '<p class="hint">Nobody yet. Be the first!</p>'
    if data.get("drawn"):
        form = """<div class="card"><h2>Names are drawn! 🎁</h2>
<p>Pick up your private link on the <a href="/reveal">reveal page</a>. It opens for your email only.</p></div>"""
    else:
        form = f"""<div class="card"><h2>Put your name in the hat</h2>
<form method="post" action="/join">{person_fields(prefill)}<button type="submit">Join Secret Santa</button></form>
<p class="hint">Signed up already? Send the form again with the same name and email to update your wish list.</p></div>"""
    body = f"""{message(note, ok)}{form}
<div class="card"><h2>Who's in ({len(data.get('participants', []))})</h2>{who}</div>"""
    return page("Secret Santa", body, data)


def reveal_page(data: Dict[str, Any], results: Optional[List[Tuple[str, str]]] = None, asked: str = "") -> str:
    if not data.get("drawn"):
        body = '<div class="card"><h2>Not yet!</h2><p>Names haven\'t been drawn. Check back soon.</p></div>'
        return page("Reveal", body, data)
    out = ""
    if results is not None:
        if results:
            rows = "".join(
                f'<p><b>{esc(n)}</b>: <a href="{esc(link)}" rel="noreferrer noopener" target="_blank">open your private 1Password link</a></p>'
                for n, link in results
            )
            out = f"""<div class="card"><h2>Here you go 🎄</h2>{rows}
<p class="hint">1Password will check your email before it shows anything. The link works once, so read it in a private moment.</p></div>"""
        else:
            out = message("No link for that email. Check the spelling, or ask the organizer.", ok=False)
    body = f"""{out}<div class="card"><h2>Find out who you're shopping for</h2>
<form method="post" action="/reveal"><label for="email">Your email</label>
<input id="email" name="email" type="email" required value="{esc(asked)}"><button type="submit">Get my link</button></form></div>"""
    return page("Reveal", body, data)


def admin_page(data: Dict[str, Any], token: str, log: Optional[List[str]] = None) -> str:
    t = esc(token)
    rows = []
    for p in data.get("participants", []):
        tag = '<span class="tag">kid</span>' if p.get("kid") else ""
        avoid = esc(", ".join(p.get("avoid") or [])) or "—"
        wishes = esc("; ".join(p.get("wishlist") or [])) or "—"
        remove = "" if data.get("drawn") else (
            f'<form method="post" action="/admin/remove"><input type="hidden" name="token" value="{t}">'
            f'<input type="hidden" name="name" value="{esc(p.get("name"))}"><button class="small danger">Remove</button></form>')
        rows.append(f"<tr><td><b>{esc(p.get('name'))}</b>{tag}<br><span class='hint'>{esc(p.get('email'))}</span></td>"
                    f"<td>{wishes}</td><td>{avoid}</td><td>{remove}</td></tr>")
    table = ("<table><tr><th>Who</th><th>Wish list</th><th>Not with</th><th></th></tr>" + "".join(rows) + "</table>") if rows \
        else '<p class="hint">Nobody yet. Share the site link, or add people below.</p>'
    log_html = f"<div class='card'><h2>What happened</h2><pre>{esc(chr(10).join(log))}</pre></div>" if log else ""

    if data.get("drawn"):
        links = data.get("links") or {}
        missing = [p.get("name") for p in data.get("participants", []) if p.get("name") not in links]
        extra = f"<p>No link yet for: {esc(', '.join(missing))}.</p>" if missing else ""
        action = f"""<div class="card"><h2>Drawn {esc(data.get('drawn_at', ''))} ✅</h2>
<p>{len(links)} private links are ready on the <a href="/reveal">reveal page</a>. Links expire in {esc(data.get('link_expires_in', '7d'))} and open once.</p>{extra}
<form method="post" action="/admin/relink"><input type="hidden" name="token" value="{t}">
<button type="submit">Remake everyone's links</button></form>
<p class="hint">Use this if links expired or someone already used theirs.</p></div>"""
    else:
        ready, status = draw_status(data)
        button = (f'<form method="post" action="/admin/draw"><input type="hidden" name="token" value="{t}">'
                  '<button type="submit" class="danger">Draw names now</button></form>'
                  '<p class="hint">Sign-ups close after the draw. Approve the 1Password prompts on this Mac.</p>') if ready else ""
        action = f'<div class="card"><h2>The draw</h2><p>{esc(status)}</p>{button}</div>'

    add = "" if data.get("drawn") else f"""<div class="card"><h2>Add someone</h2>
<form method="post" action="/admin/add"><input type="hidden" name="token" value="{t}">{person_fields()}
<button type="submit">Add</button></form></div>"""
    body = f"""{log_html}{action}<div class="card"><h2>Everyone ({len(data.get('participants', []))})</h2>{table}</div>{add}"""
    return page("Organizer", body, data)


# ---------------------------------------------------------------- server

def make_handler(store: Store, admin_token: str, op_factory: Callable[[List[str]], OpCli]):
    class Handler(BaseHTTPRequestHandler):
        server_version = "SecretSanta"
        sys_version = ""

        def log_message(self, fmt: str, *args: Any) -> None:  # never log query strings (admin token)
            path = urlparse(self.path).path
            print(f"{self.command} {path} {args[1] if len(args) > 1 else ''}".rstrip())

        def _send(self, body: str, status: int = 200) -> None:
            raw = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def _redirect(self, location: str) -> None:
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _form(self) -> Optional[Dict[str, str]]:
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY:
                self._send(page("Too big", message("That form was too big.", ok=False), store.read()), 413)
                return None
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            return {k: v[0] for k, v in parse_qs(raw, keep_blank_values=True).items()}

        def _is_admin(self, token: Optional[str]) -> bool:
            return bool(token) and hmac.compare_digest(token.encode(), admin_token.encode())

        def do_GET(self) -> None:
            url = urlparse(self.path)
            data = store.read()
            if url.path == "/":
                q = parse_qs(url.query)
                note = {"added": "You're in! 🎉", "updated": "Updated your sign-up."}.get(q.get("ok", [""])[0], "")
                return self._send(home_page(data, note))
            if url.path == "/reveal":
                return self._send(reveal_page(data))
            if url.path == "/admin":
                token = parse_qs(url.query).get("token", [""])[0]
                if not self._is_admin(token):
                    return self._send(page("Organizer", message("This page needs the organizer link.", ok=False), data), 403)
                return self._send(admin_page(data, token))
            if url.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return None
            return self._send(page("Not found", message("Nothing here.", ok=False), data), 404)

        def do_POST(self) -> None:
            path = urlparse(self.path).path
            form = self._form()
            if form is None:
                return None
            if path == "/join":
                try:
                    person = parse_signup(form)
                    result = store.update(lambda d: add_person(d, person))
                except FormError as exc:
                    return self._send(home_page(store.read(), str(exc), ok=False, prefill=form), 400)
                return self._redirect("/?" + urlencode({"ok": result}))
            if path == "/reveal":
                email = (form.get("email") or "").strip()
                data = store.read()
                return self._send(reveal_page(data, links_for_email(data, email), email))
            if path.startswith("/admin/"):
                token = form.get("token", "")
                if not self._is_admin(token):
                    return self._send(page("Organizer", message("This needs the organizer link.", ok=False), store.read()), 403)
                log: List[str] = []
                try:
                    if path == "/admin/add":
                        person = parse_signup(form)
                        result = store.update(lambda d: add_person(d, person))
                        log = [f"{person['name']} {result}."]
                    elif path == "/admin/remove":
                        name = form.get("name", "")
                        removed = store.update(lambda d: remove_person(d, name))
                        log = [f"Removed {name}." if removed else f"No one called {name}."]
                    elif path == "/admin/draw":
                        log = run_draw(store, op_factory)
                    elif path == "/admin/relink":
                        log = remake_links(store, op_factory)
                    else:
                        return self._send(page("Not found", message("Nothing here.", ok=False), store.read()), 404)
                except FormError as exc:
                    log = [str(exc)]
                except (ConfigError, OpError) as exc:
                    log = [str(exc)]
                return self._send(admin_page(store.read(), token, log))
            return self._send(page("Not found", message("Nothing here.", ok=False), store.read()), 404)

    return Handler


def serve(path: str, host: str = "127.0.0.1", port: int = 8000, year: Optional[int] = None,
          admin_token: Optional[str] = None, op_factory: Optional[Callable[[List[str]], OpCli]] = None) -> None:
    store = Store(path, year)
    token = admin_token or os.environ.get("SANTA_ADMIN_TOKEN") or secrets.token_urlsafe(18)
    factory = op_factory or (lambda names: OpCli(scrub_names=names))
    httpd = ThreadingHTTPServer((host, port), make_handler(store, token, factory))
    shown = "localhost" if host in {"127.0.0.1", "0.0.0.0"} else host
    print(f"Secret Santa is running. Sign-up page: http://{shown}:{port}/")
    print(f"Organizer page (keep this link to yourself): http://{shown}:{port}/admin?token={token}")
    print(f"Saving sign-ups to {path}. Share it with the world: tailscale funnel {port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped. Sign-ups are saved.")
    finally:
        httpd.server_close()
