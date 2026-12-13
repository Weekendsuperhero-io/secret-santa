# Secret Santa on Cloudflare

The sign-up and reveal pages run on Cloudflare Workers with D1, so the site stays up until
Christmas without your Mac. The draw still runs on your Mac, where 1Password is: it pulls
the sign-ups, seals each match in its own 1Password item and sends back only the
email-locked share links. Cloudflare never learns who drew whom.

Kids $30 and adults $100 are set in `wrangler.jsonc` (`KID_BUDGET`, `ADULT_BUDGET`), with
`YEAR` and the 1Password `VAULT`. If you deploy with the `cf` CLI instead, the same settings
are in `cloudflare.config.ts`. Change both if you change one.

## The look

The pages use Sistine (sistine.weekendsuperhero.io): crystal material with the frame shape,
goldstone tint, in light or dark to match the device, with a toggle in the header. The theme is
compiled into `src/sistine-css.js` and served from the site itself as `/sistine.css`, so the
pages load nothing from other hosts. If you change classes in `src/index.js`, rebuild it:

```fish
npm i --no-save tailwindcss@4 @tailwindcss/cli@4 tw-animate-css
node theme/build.mjs
```

The Worker makes its own tables on the first visit, so there's no schema step with either
tool (`schema.sql` is there for reference and for `wrangler d1 execute` if you want it).

## Deploy with the cf CLI (fish, from this folder)

```fish
npm i -D cf
npx cf auth login
npx cf d1 create secret-santa
```

Paste the database id it prints into `cloudflare.config.ts` in place of
`PASTE-DATABASE-ID-HERE` (keep the binding named `DB`). If `cf d1 create` isn't there in
your version, make the database in the dashboard under Storage & Databases > D1 and copy
its id. Then:

```fish
npx cf deploy --dry-run
npx cf deploy
```

`deploy` prints your site. Make the organizer token, give it to the Worker, and keep it
in 1Password:

```fish
set token (openssl rand -hex 24)
printf %s $token | npx cf workers secrets update ADMIN_TOKEN --worker secret-santa --type secret_text
printf %s $token | pbcopy
set -e token
```

Then carry on from "Paste it from the clipboard" below. For local runs, `npx cf dev` reads
`.dev.vars` the same way `wrangler dev` does.

## Deploy with wrangler (fish, from this folder)

```fish
npx wrangler login
npx wrangler d1 create secret-santa
```

Copy the `database_id` it prints into `wrangler.jsonc` (keep `"binding": "DB"`). If
wrangler offers to add the binding for you, say no, so the name stays `DB`. Then:

```fish
npx wrangler deploy
```

`deploy` prints your site, like `https://secret-santa.<you>.workers.dev`. Now make the
organizer token, give it to the Worker, and keep it in 1Password:

```fish
set token (openssl rand -hex 24)
printf %s $token | npx wrangler secret put ADMIN_TOKEN
printf %s $token | pbcopy
set -e token
```

Paste it from the clipboard into your `santa-elf` 1Password Environment as
`SANTA_ADMIN_TOKEN`, and into a 1Password item for yourself. Your organizer page is
`https://secret-santa.<you>.workers.dev/admin?token=<the token>`.

## Run it

1. Share `https://secret-santa.<you>.workers.dev` with the family. Everyone adds their
   name, email, kid or adult, wish list and who they shouldn't draw.
2. Watch sign-ups on your organizer page. You can add or remove people there.
3. When everyone's in, draw on your Mac (approve the 1Password prompts):

   ```fish
   op run --environment $ENV_ID -- secret-santa cloud-draw https://secret-santa.<you>.workers.dev
   ```

   Sign-ups close while it draws. If it stops partway, sign-ups reopen by themselves
   (or run `cloud-unlock`).
4. Everyone enters their email on the site's reveal page and gets only their own link.

Links expired or used up: `secret-santa cloud-relink <site>`. For the gift elf, save the
sign-ups locally first: `secret-santa cloud-pull <site> ~/secret-santa-2026.json`, then
`op run --environment $ENV_ID -- secret-santa gift ~/secret-santa-2026.json --giver Ana`.

## Try it locally

```fish
printf 'ADMIN_TOKEN=local-token\n' > .dev.vars
npx wrangler dev    # or: npx cf dev
```

Without wrangler, `node test/local-server.mjs 8787` serves the same code with an
in-memory database (Node 22+).

## Tests

```fish
npm test
```
