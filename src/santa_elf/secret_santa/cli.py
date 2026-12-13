"""`secret-santa`: draw, share, and shop, without anyone seeing the full list.

Commands:
  check  CONFIG                 Check the rules and prove a valid draw exists. No 1Password needed.
  draw   CONFIG [--share]       Draw and seal each match in its own 1Password item.
  share  CONFIG                 Make (or remake) each giver's private share link.
  gift   CONFIG --giver NAME    Grok shops for NAME's match using only the wish list and budget.
         CONFIG --for NAME      Same, when the giver already knows their match.
  serve  DATA [--port 8000]     The sign-up website. DATA is a config file it creates and fills.
  cloud-draw   URL              Draw for the Cloudflare site: pull sign-ups, seal in 1Password, send links back.
  cloud-relink URL              Make fresh links for an existing draw and send them to the site.
  cloud-unlock URL              Reopen sign-ups if a draw stopped partway.
  cloud-pull   URL FILE         Save the site's sign-ups as a local config (for check and gift).

The pairings never appear in output, logs or errors.
"""

from __future__ import annotations

import argparse
import os
import sys
from typing import Dict, List, Optional, Tuple

from santa_elf import agent
from santa_elf.secret_santa.config import Config, ConfigError, blocked_pairs, load_config
from santa_elf.secret_santa.draw import NoValidDraw, check_feasible, draw
from santa_elf.secret_santa.vault import OpCli, OpError, item_title, match_template, year_tag

GIFT_PROMPT = """You are a cheerful Secret Santa gift elf.
You are helping someone shop for their Secret Santa match. You never learn who the match is, and you never need to.
1. Read the wish list and the budget. Call search_gifts with a few simple keywords drawn from the wish list (for example: jacket, ring, shirt, drive) and the budget as max_price.
2. Pick your top 3 ideas under the budget. Then call buy_present once for the best one, with a festive elf name you make up and a one-sentence reason tied to the wish list.
3. You never see payment, address or name details. buy_present handles them and returns a masked receipt.
4. Finish with a short, cheerful summary: your 3 ideas with prices, which one you bought and why, the total and the masked card.
If nothing fits, try one or two other keywords before giving up. Never go over the budget."""

SHIP_LABEL = "the address on file (kept private)"


def _op(cfg: Config) -> OpCli:
    return OpCli(scrub_names=cfg.names)


def _load(path: str) -> Config:
    try:
        return load_config(path)
    except ConfigError as exc:
        sys.exit(f"Config problem: {exc}")


def _load_last_year(cfg: Config, op: OpCli, say=print) -> None:
    """Fill cfg.last_year from last year's 1Password items, in memory only."""
    prev = cfg.year - 1
    canonical = {n.lower(): n for n in cfg.names}
    found = 0
    for giver in cfg.names:
        try:
            recipient = op.read_recipient(cfg.vault, prev, giver)
        except OpError:
            continue  # new this year, or no item: no rule to add
        if recipient.strip().lower() in canonical:
            cfg.last_year[giver] = canonical[recipient.strip().lower()]
            found += 1
    say(f"Read last year's match for {found} of {len(cfg.names)} people from 1Password (not shown).")


# ---------------------------------------------------------------- commands

def cmd_check(cfg: Config) -> int:
    try:
        check_feasible(cfg.names, blocked_pairs(cfg))
    except NoValidDraw as exc:
        print(f"No valid draw: {exc}")
        return 1
    rules = len(cfg.exclusions)
    print(f"{len(cfg.people)} people, {rules} exclusion pair(s), {len(cfg.last_year)} last-year rule(s).")
    if cfg.last_year_from_vault:
        print("Last year's matches will be read from 1Password at draw time.")
    print("A valid draw exists. Nothing was drawn or saved.")
    return 0


class DrawError(RuntimeError):
    """The draw couldn't finish. The message never contains a match."""


def seal_matches(cfg: Config, op: OpCli, say=print) -> Dict[str, str]:
    """Draw and save each match as its own 1Password item. Returns {giver: item_id}.

    The full list exists only inside this function and is cleared before it returns.
    """
    existing = op.existing_titles(cfg.vault, year_tag(cfg.year))
    if existing:
        raise DrawError(f"{len(existing)} Secret Santa {cfg.year} item(s) already exist in the '{cfg.vault}' vault. "
                        "Archive them in 1Password first if you really want to redraw.")
    if cfg.last_year_from_vault:
        _load_last_year(cfg, op, say)
    try:
        matches = draw(cfg.names, blocked_pairs(cfg))
    except NoValidDraw as exc:
        raise DrawError(f"No valid draw: {exc}") from None
    say(f"Drew matches for {len(matches)} people. Sealing each one in 1Password...")

    created: Dict[str, str] = {}
    try:
        for giver in cfg.names:
            recipient = cfg.person(matches[giver])
            template = match_template(cfg.year, giver, recipient.name, cfg.budget_for(recipient.name), recipient.wishlist)
            created[giver] = op.create_match(cfg.vault, template)
            say(f"  sealed: {item_title(cfg.year, giver)}")
    except OpError as exc:
        say(str(exc))
        _undo(op, cfg, created, say)
        raise DrawError("The draw stopped partway and was undone. Fix the problem above and draw again.") from None
    finally:
        matches.clear()  # drop the full list as soon as it is sealed
    say(f"All {len(created)} matches are in the '{cfg.vault}' vault, one item each. Nobody has seen the list.")
    return created


def _undo(op: OpCli, cfg: Config, created: Dict[str, str], say=print) -> None:
    if not created:
        return
    undone = 0
    for item_id in created.values():
        try:
            op.archive(item_id, cfg.vault)
            undone += 1
        except OpError:
            pass
    say(f"Moved {undone} of {len(created)} half-finished item(s) to the Archive.")


def make_links(cfg: Config, op: OpCli, items: Dict[str, str], expires_in: str, view_once: bool,
               allow_open: bool) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Make each giver's share link. Returns ({giver: link}, {giver: problem})."""
    links: Dict[str, str] = {}
    problems: Dict[str, str] = {}
    for giver in cfg.names:
        person = cfg.person(giver)
        if not person.email and not allow_open:
            problems[giver] = "no email (add one, or use --allow-open-links)"
            continue
        emails = [person.email] if person.email else []
        try:
            links[giver] = op.share(items.get(giver, item_title(cfg.year, giver)), cfg.vault, emails, expires_in, view_once)
        except OpError as exc:
            problems[giver] = str(exc)
    return links, problems


def link_note(cfg: Config, giver: str, view_once: bool, expires_in: str) -> str:
    email = cfg.person(giver).email
    who = f"only {email} can open it" if email else "anyone with the link can open it"
    return f"{who}{', one view' if view_once else ''}, expires in {expires_in}"


def cmd_draw(cfg: Config, op: OpCli, share: bool, expires_in: str, view_once: bool, allow_open: bool) -> int:
    try:
        created = seal_matches(cfg, op)
    except (DrawError, OpError) as exc:
        print(exc)
        return 1
    if share:
        return _share(cfg, op, created, expires_in, view_once, allow_open)
    print("Next: secret-santa share <config> to make each person's private link.")
    return 0


def _share(cfg: Config, op: OpCli, items: Dict[str, str], expires_in: str, view_once: bool, allow_open: bool) -> int:
    print("\nPrivate links (send each person only their own):")
    links, problems = make_links(cfg, op, items, expires_in, view_once, allow_open)
    for giver in cfg.names:
        if giver in links:
            print(f"  {giver}: {links[giver]}  ({link_note(cfg, giver, view_once, expires_in)})")
        else:
            print(f"  {giver}: skipped, {problems[giver]}")
    return 1 if problems else 0


def cmd_share(cfg: Config, op: OpCli, expires_in: str, view_once: bool, allow_open: bool) -> int:
    return _share(cfg, op, {}, expires_in, view_once, allow_open)


def wish_message(cfg: Config, recipient: str) -> str:
    person = cfg.person(recipient)
    wishes = "\n".join(f"- {w}" for w in person.wishlist) or "- No wish list. Pick something cozy and universally loved."
    return f"Find one Secret Santa gift. Budget: ${cfg.budget_for(recipient):.2f}.\nTheir wish list:\n{wishes}"


def cmd_gift(cfg: Config, op: OpCli, giver: Optional[str], recipient: Optional[str],
             model: str, max_turns: int, confirm: bool) -> int:
    missing = [n for n in agent.SECRET_NAMES if not os.environ.get(n)]
    if missing:
        print("Missing " + ", ".join(missing) + ". Run the gift elf through 1Password:\n"
              "  op run --environment <environmentID> -- secret-santa gift <config> --giver <name>")
        return 1
    if giver:
        giver = cfg.person(giver).name
        try:
            recipient = op.read_recipient(cfg.vault, cfg.year, giver)
        except OpError as exc:
            print(exc)
            return 1
        print(f"Shopping for {giver}'s match. The name stays in this process; Grok sees only the wish list and budget.")
    else:
        print("Shopping for your match. Grok sees only the wish list and budget.")
    try:
        recipient = cfg.person(recipient or "").name
    except ConfigError:
        print("The match isn't anyone in this config. Check the year and the config file.")
        return 1

    budget = cfg.budget_for(recipient)
    return agent.run(
        wish_message(cfg, recipient),
        model,
        max_turns,
        approve_over=0.0 if confirm else budget,
        system_prompt=GIFT_PROMPT,
        private_names=[recipient],
        ship_label=SHIP_LABEL,
    )


# ---------------------------------------------------------------- entry point

def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="secret-santa", description="Secret Santa with private matches in 1Password.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser("check", help="Check the rules; prove a valid draw exists (no 1Password needed).")
    p_check.add_argument("config")

    def share_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--expires-in", default="7d", help="Link lifetime, as op accepts it (default 7d).")
        p.add_argument("--no-view-once", action="store_true", help="Let a link be opened more than once.")
        p.add_argument("--allow-open-links", action="store_true",
                       help="For people with no email, make links anyone holding them can open.")

    p_draw = sub.add_parser("draw", help="Draw and seal each match in its own 1Password item.")
    p_draw.add_argument("config")
    p_draw.add_argument("--share", action="store_true", help="Also make each person's private share link.")
    share_flags(p_draw)

    p_share = sub.add_parser("share", help="Make each giver's private share link for this year's items.")
    p_share.add_argument("config")
    share_flags(p_share)

    p_gift = sub.add_parser("gift", help="Have Grok suggest and buy a gift for one giver's match (run under op run).")
    p_gift.add_argument("config")
    who = p_gift.add_mutually_exclusive_group(required=True)
    who.add_argument("--giver", help="Read this giver's match from 1Password, without showing it.")
    who.add_argument("--for", dest="recipient", help="Your match's name, if you already know it.")
    p_gift.add_argument("--model", default=os.environ.get("XAI_MODEL", agent.DEFAULT_MODEL))
    p_gift.add_argument("--max-turns", type=int, default=agent.DEFAULT_MAX_TURNS)
    p_gift.add_argument("--confirm", action="store_true", help="Ask before buying anything, even under budget.")

    p_serve = sub.add_parser("serve", help="Run the sign-up website (share it with: tailscale funnel PORT).")
    p_serve.add_argument("config", help="The site's data file, e.g. family.json. Created if missing.")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--host", default="127.0.0.1", help="Default 127.0.0.1 (Tailscale Funnel reaches it there).")
    p_serve.add_argument("--year", type=int, default=None, help="Year for a new data file (default: this year).")

    for name, text in (("cloud-draw", "Draw for the Cloudflare site and send back only the links."),
                       ("cloud-relink", "Make fresh links for an existing draw and send them to the site."),
                       ("cloud-unlock", "Reopen sign-ups on the site if a draw stopped partway.")):
        p_cloud = sub.add_parser(name, help=text)
        p_cloud.add_argument("url", help="The site's address, e.g. https://secret-santa.you.workers.dev")
        if name != "cloud-unlock":
            p_cloud.add_argument("--expires-in", default="7d", help="Link lifetime, as op accepts it (default 7d).")
    p_pull = sub.add_parser("cloud-pull", help="Save the site's sign-ups as a local config file.")
    p_pull.add_argument("url")
    p_pull.add_argument("file")

    args = parser.parse_args(argv)
    if args.command.startswith("cloud-"):
        return _cloud(args)
    if args.command == "serve":
        from santa_elf.secret_santa.web import serve
        serve(args.config, host=args.host, port=args.port, year=args.year)
        return 0
    cfg = _load(args.config)

    try:
        if args.command == "check":
            return cmd_check(cfg)
        if args.command == "draw":
            return cmd_draw(cfg, _op(cfg), args.share, args.expires_in, not args.no_view_once, args.allow_open_links)
        if args.command == "share":
            return cmd_share(cfg, _op(cfg), args.expires_in, not args.no_view_once, args.allow_open_links)
        return cmd_gift(cfg, _op(cfg), args.giver, args.recipient, args.model, args.max_turns, args.confirm)
    except ConfigError as exc:
        print(f"Config problem: {exc}")
        return 1


def _cloud(args: argparse.Namespace) -> int:
    from santa_elf.secret_santa import cloud

    try:
        site = cloud.Site(args.url, cloud.get_token())
        factory = lambda names: OpCli(scrub_names=names)
        if args.command == "cloud-draw":
            return cloud.cloud_draw(site, factory, args.expires_in)
        if args.command == "cloud-relink":
            return cloud.cloud_relink(site, factory, args.expires_in)
        if args.command == "cloud-unlock":
            site.unlock()
            print("Sign-ups are open again.")
            return 0
        return cloud.cloud_pull(site, args.file)
    except (cloud.CloudError, ConfigError, OpError) as exc:
        print(exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
