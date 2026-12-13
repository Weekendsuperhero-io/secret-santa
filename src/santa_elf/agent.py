"""Santa's Shopping Elf.

Grok picks the gift. Local code does everything that touches a secret.

Secrets come only from environment variables that `op run` injects from the
1Password Environment "santa-elf". The model only ever sees the wish, the
search results, its own elf name and reason, and a masked order result
(last 4 card digits and SHIP_NAME).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import sys
from typing import Any, Callable, Dict, List, Optional, Sequence

import requests
from openai import OpenAI

SHOP_URL = "https://fakestoreapi.com"
XAI_BASE_URL = "https://api.x.ai/v1"
DEFAULT_MODEL = "grok-4.7"
DEFAULT_MAX_TURNS = 8
HTTP_TIMEOUT = 20

SECRET_NAMES = (
    "XAI_API_KEY",
    "FAKESTORE_USERNAME",
    "FAKESTORE_PASSWORD",
    "CARD_NUMBER",
    "CARD_EXPIRY",
    "CARD_CVV",
    "SHIP_NAME",
    "SHIP_ADDRESS",
)
# The only secret value the model is allowed to see.
MODEL_SAFE = {"SHIP_NAME"}
PLACEHOLDER_KEY = "paste-your-key-in-1password"

RUN_HINT = "op run --environment <environmentID> -- santa-elf '<wish>'"

SYSTEM_PROMPT = """You are a cheerful Christmas shopping elf.
1. Call search_gifts with a few simple keywords from the wish (for example: jacket, ring, shirt, drive) and the budget if one is given.
2. Pick the single best gift and call buy_present once, with a festive elf name you make up and a one-sentence reason.
3. You never see payment or address details. The buy_present tool handles them and returns a masked receipt.
4. Finish with a short, cheerful summary: the gift, the price, the masked card and who it ships to.
If nothing fits, try one or two other keywords before giving up."""

TOOLS: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "search_gifts",
            "description": "Search the gift shop. Returns up to 5 products under the budget, best rated first.",
            "parameters": {
                "type": "object",
                "properties": {
                    "keywords": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Simple words to match against product title, description or category.",
                    },
                    "max_price": {
                        "type": "number",
                        "description": "Budget in US dollars. Omit if the wish has no budget.",
                    },
                },
                "required": ["keywords"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "buy_present",
            "description": "Place a test order for one product. Payment and shipping are handled locally and masked.",
            "parameters": {
                "type": "object",
                "properties": {
                    "product_id": {"type": "integer"},
                    "elf_name": {"type": "string", "description": "A festive name you make up for yourself."},
                    "reason": {"type": "string", "description": "One sentence on why this gift fits the wish."},
                },
                "required": ["product_id", "elf_name", "reason"],
            },
        },
    },
]


# ---------------------------------------------------------------- secrets

def load_secrets() -> Dict[str, str]:
    """Read the eight secrets from the environment, or stop with a hint."""
    missing = [name for name in SECRET_NAMES if not os.environ.get(name)]
    if missing:
        sys.exit(
            "Missing " + ", ".join(missing) + ".\n"
            "Run me through 1Password so the secrets are injected at runtime:\n  " + RUN_HINT
        )
    secrets = {name: os.environ[name] for name in SECRET_NAMES}
    if secrets["XAI_API_KEY"] == PLACEHOLDER_KEY:
        sys.exit("XAI_API_KEY is still the placeholder. Paste your real xAI key into the santa-elf Environment in the 1Password app.")
    return secrets


def _digits(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def count_leaks(text: str, secrets: Dict[str, str]) -> int:
    """Count secret values that appear in text bound for the model.

    SHIP_NAME is allowed by the house rules. Values shorter than 5 characters
    (like a CVV) are skipped because they match ordinary numbers too often;
    the card number is also checked with spaces and dashes removed.
    """
    leaks = 0
    for name, value in secrets.items():
        if name in MODEL_SAFE or len(value) < 5:
            continue
        if value in text:
            leaks += 1
        elif name == "CARD_NUMBER" and len(_digits(value)) >= 12 and _digits(value) in _digits_preserving(text):
            leaks += 1
    return leaks


def count_name_mentions(text: str, names: Sequence[str]) -> int:
    """Count private names (like a Secret Santa match) that appear in text bound for the model.

    Matches whole words, ignoring case, with no length cutoff: a short name
    like "Al" is still a secret when it is someone's match.
    """
    hits = 0
    for name in names:
        name = (name or "").strip()
        if name and re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", text, re.IGNORECASE):
            hits += 1
    return hits


def _digits_preserving(text: str) -> str:
    # Remove spaces and dashes only, so "1111 2222" and "1111-2222" collapse.
    return text.replace(" ", "").replace("-", "")


# ---------------------------------------------------------------- shop tools

def _rating(product: Dict[str, Any]) -> float:
    rating = product.get("rating") or {}
    try:
        return float(rating.get("rate", 0))
    except (TypeError, ValueError):
        return 0.0


def search_gifts(keywords: Any, max_price: Optional[float] = None) -> Dict[str, Any]:
    if isinstance(keywords, str):
        keywords = keywords.replace(",", " ").split()
    words = [str(w).lower().strip() for w in (keywords or []) if str(w).strip()]
    budget = float(max_price) if max_price else 1000.0

    print(f"Searching the shop for {', '.join(words) or 'anything'} under ${budget:.2f}...")
    resp = requests.get(f"{SHOP_URL}/products", timeout=HTTP_TIMEOUT)
    resp.raise_for_status()

    matches = []
    for product in resp.json():
        price = float(product.get("price", 0))
        if price > budget:
            continue
        haystack = " ".join(
            str(product.get(field, "")) for field in ("title", "description", "category")
        ).lower()
        if words and not any(w in haystack for w in words):
            continue
        matches.append(product)

    matches.sort(key=_rating, reverse=True)
    results = [
        {"id": p["id"], "title": p["title"], "price": p["price"], "rating": _rating(p)}
        for p in matches[:5]
    ]
    out: Dict[str, Any] = {"results": results}
    if not results:
        out["hint"] = "Nothing matched. Try simpler words like jacket, ring, shirt or drive."
    return out


def _ask_approval(title: str, price: float, limit: float) -> bool:
    if not sys.stdin.isatty():
        print(f"Needs approval (${price:.2f} is over ${limit:.2f}) but there is no terminal to ask. Not buying.")
        return False
    answer = input(f"Buy '{title}' for ${price:.2f}? It is over your ${limit:.2f} limit. [y/N] ")
    return answer.strip().lower() in {"y", "yes"}


def buy_present(
    product_id: int,
    elf_name: str,
    reason: str,
    secrets: Dict[str, str],
    approve_over: Optional[float] = None,
    ship_label: Optional[str] = None,
) -> Dict[str, Any]:
    product_id = int(product_id)
    product = requests.get(f"{SHOP_URL}/products/{product_id}", timeout=HTTP_TIMEOUT)
    product.raise_for_status()
    item = product.json() or {}
    title = item.get("title", f"product {product_id}")
    price = float(item.get("price", 0))

    if approve_over is not None and price > approve_over and not _ask_approval(title, price, approve_over):
        return {"status": "declined by the human", "gift": title, "total": price}

    print(f"{elf_name} is buying {title} (${price:.2f})...")

    login = requests.post(
        f"{SHOP_URL}/auth/login",
        json={"username": secrets["FAKESTORE_USERNAME"], "password": secrets["FAKESTORE_PASSWORD"]},
        timeout=HTTP_TIMEOUT,
    )
    login.raise_for_status()
    token = (login.json() or {}).get("token")
    if not token:
        return {"status": "login failed", "gift": title, "total": price}

    cart = requests.post(
        f"{SHOP_URL}/carts",
        json={
            "userId": 1,
            "date": _dt.date.today().isoformat(),
            "products": [{"productId": product_id, "quantity": 1}],
        },
        headers={"Authorization": f"Bearer {token}"},
        timeout=HTTP_TIMEOUT,
    )
    cart.raise_for_status()
    order_id = (cart.json() or {}).get("id")

    # The card and address are checked here and never leave this function.
    card_digits = _digits(secrets["CARD_NUMBER"])
    if len(card_digits) < 12 or not secrets["CARD_EXPIRY"] or not secrets["CARD_CVV"] or not secrets["SHIP_ADDRESS"]:
        return {"status": "payment details incomplete", "gift": title, "total": price}

    return {
        "order_id": order_id,
        "gift": title,
        "total": price,
        "card": f"**** {card_digits[-4:]}",
        "ship_to": ship_label if ship_label is not None else secrets["SHIP_NAME"],
        "status": "test order placed",
        "elf_name": elf_name,
        "reason": reason,
    }


# ---------------------------------------------------------------- agent loop

def _assistant_dict(msg: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {"role": "assistant", "content": msg.content or ""}
    if msg.tool_calls:
        out["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.function.name, "arguments": tc.function.arguments or "{}"},
            }
            for tc in msg.tool_calls
        ]
    return out


def run(
    wish: str,
    model: str,
    max_turns: int,
    approve_over: Optional[float],
    system_prompt: str = SYSTEM_PROMPT,
    private_names: Sequence[str] = (),
    ship_label: Optional[str] = None,
) -> int:
    """Run the shopping elf.

    private_names are values Grok must never see (a Secret Santa match); the
    leak guard checks for them before every call, like it does for secrets.
    ship_label, if given, replaces SHIP_NAME in what Grok sees.
    """
    secrets = load_secrets()
    print(f"Secrets loaded: {len(secrets)} values from 1Password (none shown, none sent to Grok).")

    client = OpenAI(api_key=secrets["XAI_API_KEY"], base_url=XAI_BASE_URL)
    handlers: Dict[str, Callable[..., Dict[str, Any]]] = {
        "search_gifts": lambda **a: search_gifts(a.get("keywords", []), a.get("max_price")),
        "buy_present": lambda **a: buy_present(
            a["product_id"], a.get("elf_name", "Elf"), a.get("reason", ""), secrets, approve_over, ship_label
        ),
    }

    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": wish},
    ]

    for _ in range(max_turns):
        outgoing = json.dumps(messages)
        leaks = count_leaks(outgoing, secrets)
        if leaks:
            sys.exit(f"Stopped: {leaks} secret value(s) were about to be sent to Grok. Nothing was sent.")
        named = count_name_mentions(json.dumps(messages, ensure_ascii=False), private_names)
        if named:
            sys.exit("Stopped: a private name was about to be sent to Grok. Nothing was sent. "
                     "Check that the wish list doesn't mention anyone by name.")

        response = client.chat.completions.create(
            model=model, messages=messages, tools=TOOLS, tool_choice="auto"
        )
        msg = response.choices[0].message
        messages.append(_assistant_dict(msg))

        if not msg.tool_calls:
            print("\n" + (msg.content or "The elf finished without a summary."))
            print("\nLeak check: 0 secret values sent to Grok." + (" 0 private names either." if private_names else ""))
            return 0

        for tc in msg.tool_calls:
            try:
                args = json.loads(tc.function.arguments or "{}")
                handler = handlers.get(tc.function.name)
                result = handler(**args) if handler else {"error": f"unknown tool {tc.function.name}"}
            except requests.RequestException as exc:
                result = {"error": f"shop request failed: {type(exc).__name__}"}
            except (ValueError, KeyError, TypeError) as exc:
                result = {"error": f"bad tool arguments: {exc}"}
            messages.append({"role": "tool", "tool_call_id": tc.id, "content": json.dumps(result)})

    print(f"The elf used all {max_turns} turns. Try a more specific wish, like 'a gold ring under $200'.")
    return 1


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="santa-elf",
        description="Santa's Shopping Elf. Run it with: " + RUN_HINT,
    )
    parser.add_argument("wish", nargs="+", help="One Christmas wish, e.g. 'A cozy jacket for my brother, under $60'")
    parser.add_argument("--model", default=os.environ.get("XAI_MODEL", DEFAULT_MODEL), help=f"xAI model (default {DEFAULT_MODEL})")
    parser.add_argument("--max-turns", type=int, default=DEFAULT_MAX_TURNS, help="Agent turn limit (default 8)")
    parser.add_argument("--approve-over", type=float, default=None, metavar="DOLLARS",
                        help="Ask before buying anything over this price, e.g. --approve-over 50")
    args = parser.parse_args(argv)
    return run(" ".join(args.wish), args.model, args.max_turns, args.approve_over)


if __name__ == "__main__":
    raise SystemExit(main())
