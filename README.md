# santa-elf

Two commands for Santa's Agenthon:

- `secret-santa`: a family Secret Santa where nobody sees the full list. A fair draw that
  follows your family's rules, each match sealed in its own 1Password item, a private
  share link per person, and a Grok gift elf that shops for a match it never learns.
- `santa-elf`: the starter elf. One Christmas wish in, one test order on the Fake Store
  API out.

## Secret Santa

### The website on Cloudflare (always on)

The `worker/` folder is the same sign-up site as a Cloudflare Worker with D1, so it stays
up without your Mac. The draw still runs on your Mac with `secret-santa cloud-draw`, and
only the email-locked links go back to Cloudflare. Deploy steps are in
[worker/README.md](worker/README.md).

### The website on your Mac (share it with Tailscale)

```fish
uv tool install --force .
secret-santa serve ~/secret-santa-2026.json      # creates the file: kids $30, adults $100
```

In a second terminal tab, put it on the internet with Tailscale Funnel:

```fish
tailscale funnel 8000                            # prints your public https://…ts.net link
```

1. Share the `ts.net` link with the family. Each person adds their name, email, kid or
   adult, a wish list and who they shouldn't draw (a partner, someone in their house).
   A parent can sign a kid up with their own email.
2. Keep the organizer link that `serve` prints to yourself. On that page you can add or
   remove people, and you'll see when a valid draw exists.
3. Press **Draw names now** and approve the 1Password prompts on your Mac. Sign-ups close.
4. Everyone goes to the site's **reveal** page, enters their email and gets their own
   1Password link. The link only opens for that email, once, and shows who they're
   shopping for, the budget ($30 for a kid, $100 for an adult) and the wish list.

The site keeps sign-ups and links in the JSON file, never the matches. The file is a normal
config, so every command below works on it too, including the gift elf:

```fish
op run --environment $ENV_ID -- secret-santa gift ~/secret-santa-2026.json --giver Ana
```

The site only runs while your Mac is awake and `serve` is running. Stop sharing with
Ctrl-C in the Funnel tab. The first time, Tailscale may ask you to turn Funnel on for
your tailnet. Anyone with the site link can sign up or update an entry by typing the same
name and email, which is fine for family but worth knowing.

### How it keeps the secret

- **The draw:** every valid assignment is equally likely (uniform shuffle from the OS
  random source, keep the first one that follows the rules). Rules: nobody draws
  themselves, `exclusions` (couples or whole households never draw each other) and
  `last_year` (nobody repeats last year's match).
- **The vault:** each giver's match becomes its own Secure Note, `Secret Santa 2026 - Ana`,
  with the match in a concealed field. The item is created from a JSON template piped on
  stdin, so the match never appears in a command line. The code never prints or logs a
  pairing, and drops the full list from memory once every item is saved.
- **The reveal:** `op item share` makes one link per giver, locked to that person's email
  and good for one view. You can forward the links, but you can't open them yourself.
- **The gift elf:** reads one giver's match inside the process, sends Grok only the wish
  list and the budget, and a leak guard stops the run if the match's name (or any secret)
  is about to go to Grok. Shipping shows to Grok as "kept private".
- **Last year, without a list:** set `"last_year": "1password"` and the draw reads last
  year's items from the vault itself, so no one has to remember who had whom.

Honest limit: the items live in the organizer's 1Password vault, so the organizer *could*
open them. The tool never shows them; the vault is where the trust sits.

### Config

The website writes this file for you. To write one by hand, copy
`examples/family.example.json`. Budgets: `"kid_budget": 30` and `"adult_budget": 100`
apply by each person's `"kid": true/false`; a person's own `budget` wins, and `budget`
is the fallback. Keep names out of wish lists (the elf refuses to send a name to Grok).
`exclusions` takes groups: `["Ana", "Ben", "Kid"]` blocks every pair in it, and each
person's `"avoid": [...]` from the site works the same way.

### Demo (fish)

```fish
cd santa-elf
uv tool install --force .                        # puts santa-elf and secret-santa on PATH

# 1. Check the rules (no 1Password needed)
secret-santa check examples/family.example.json

# 2. One-time: a vault for the matches (matches the "vault" in the config)
op vault create 'Secret Santa'

# 3. Draw, seal each match in 1Password, and make each person's private link
secret-santa draw examples/family.example.json --share

# 4. Shop for one giver's match. Grok sees the wish list and budget only.
set -gx ENV_ID <paste-environment-id>
op run --environment $ENV_ID -- secret-santa gift examples/family.example.json --giver Ana
```

Step 3 prints one line per person with their link, never a match. Open one link with that
person's email to show the reveal. Run `secret-santa share <config>` later to remake links
(add `--expires-in 14d`, or `--no-view-once`). If a draw already exists for the year,
`draw` refuses; archive that year's items in 1Password to redraw. If a draw fails halfway,
the items it made are moved to the Archive.

If the giver already knows their match (they opened their link), they can shop without the
vault lookup: `secret-santa gift <config> --for Farah`. Add `--confirm` to approve every
purchase; anything over the budget always asks first.

### Tests

```fish
uv run python -m unittest discover -s tests -v
```

They fake both `op` and xAI, so they run anywhere. The Worker has its own tests:
`cd worker; npm test` (Node 22+).

## The starter elf

Santa's Shopping Elf: one Christmas wish in, one test order on the
Fake Store API out. Grok (`grok-4.7` at `https://api.x.ai/v1`) picks the gift; local code
handles every secret. The model only sees the wish, search results, its own elf name and
reason, and a masked receipt (last 4 card digits and SHIP_NAME).

## Install (needs uv and Python 3.9+)

```sh
cd santa-elf
uv tool install .          # puts `santa-elf` on your PATH (~/.local/bin)
```

Or run it in place without installing: `uv run santa-elf ...` from this folder.

## Run (secrets come from the 1Password Environment `santa-elf`)

fish:

```fish
set -gx ENV_ID <paste-environment-id>
op run --environment $ENV_ID -- santa-elf 'A cozy jacket for my brother, under $60'
```

bash/zsh:

```sh
export ENV_ID=<paste-environment-id>
op run --environment "$ENV_ID" -- santa-elf 'A cozy jacket for my brother, under $60'
```

Use single quotes around the wish so the shell leaves `$60` alone.

Options:

- `--approve-over 50` asks you before buying anything over $50 (a starter level-up idea).
- `--model NAME` or `XAI_MODEL=...` picks another xAI model.
- `--max-turns N` changes the 8-turn limit.

## Environment variables

`XAI_API_KEY`, `FAKESTORE_USERNAME`, `FAKESTORE_PASSWORD`, `CARD_NUMBER`, `CARD_EXPIRY`,
`CARD_CVV`, `SHIP_NAME`, `SHIP_ADDRESS`. Missing any of them, the elf stops and tells you
to use `op run`.

## Leak checks

- Before every call to Grok, the elf counts secret values in the outgoing messages and
  refuses to send if it finds any.
- `santa-elf test` without `op run` should stop and ask for `op run`.
- `grep -rn "4242\|m38rmF\|xai-" src` should print nothing.
- `secret-santa gift` adds the match's name to the guard.

## Updating after edits

```sh
uv tool install --force .
```
