// Run: npm test   (Node 22+, uses node:sqlite as a stand-in for D1)
import { test, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import worker, { esc, parseSignup, sameSecret } from "../src/index.js";

const TOKEN = "test-organizer-token";
const ORIGIN = "https://secret-santa.example.workers.dev";

// A tiny D1 look-alike: prepare().bind().first()/all()/run(), and batch().
function fakeD1({ empty = false } = {}) {
  const db = new DatabaseSync(":memory:");
  if (!empty) db.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
  const stmt = (sql, args = []) => ({
    bind: (...a) => stmt(sql, a),
    first: async () => db.prepare(sql).get(...args) ?? null,
    all: async () => ({ results: db.prepare(sql).all(...args) }),
    run: async () => {
      const r = db.prepare(sql).run(...args);
      return { meta: { changes: Number(r.changes) } };
    },
  });
  return {
    prepare: (sql) => stmt(sql),
    batch: async (stmts) => Promise.all(stmts.map((s) => s.run())),
    raw: db,
  };
}

let env;
beforeEach(() => {
  env = { DB: fakeD1(), ADMIN_TOKEN: TOKEN, YEAR: "2026", KID_BUDGET: "30", ADULT_BUDGET: "100", VAULT: "Secret Santa" };
});

async function call(path, { method = "GET", form, body, token } = {}) {
  const headers = {};
  let payload;
  if (form) {
    payload = new URLSearchParams(form).toString();
    headers["Content-Type"] = "application/x-www-form-urlencoded";
    headers["Content-Length"] = String(payload.length);
  }
  if (body) {
    payload = JSON.stringify(body);
    headers["Content-Type"] = "application/json";
  }
  if (token) headers.Authorization = `Bearer ${token}`;
  const res = await worker.fetch(new Request(ORIGIN + path, { method, headers, body: payload, redirect: "manual" }), env);
  const text = await res.text();
  return { status: res.status, text, headers: res.headers };
}

const FAMILY = [
  { name: "Ana", email: "ana@example.com", group: "adult", wishlist: "a warm rain jacket\nhiking socks", avoid: "Ben" },
  { name: "Ben", email: "ben@example.com", group: "adult", wishlist: "a USB drive", avoid: "Ana" },
  { name: "Mia", email: "ana@example.com", group: "kid", wishlist: "a silver ring" },
  { name: "Leo", email: "leo@example.com", group: "kid", wishlist: "a cotton t-shirt" },
];

async function signUpFamily() {
  for (const p of FAMILY) {
    const r = await call("/join", { method: "POST", form: p });
    assert.equal(r.status, 303);
  }
}

test("home page shows the family limits and security headers", async () => {
  const r = await call("/");
  assert.equal(r.status, 200);
  assert.match(r.text, /Kids \$30<\/span><span[^>]*>Adults \$100/);
  assert.match(r.headers.get("Content-Security-Policy"), /default-src 'none'/);
});

test("sign up, update, and name clash", async () => {
  await signUpFamily();
  const home = await call("/");
  for (const p of FAMILY) assert.ok(home.text.includes(p.name));
  assert.equal((await call("/join", { method: "POST", form: { ...FAMILY[0], wishlist: "a scarf" } })).status, 303);
  const clash = await call("/join", { method: "POST", form: { ...FAMILY[0], email: "x@example.com" } });
  assert.equal(clash.status, 400);
  assert.match(clash.text, /already signed up/);
});

test("bad input is refused and escaped", async () => {
  const r = await call("/join", { method: "POST", form: { name: "<script>x</script>", email: "a@example.com", group: "kid" } });
  assert.equal(r.status, 400);
  assert.ok(!r.text.includes("<script>x"));
  assert.ok(r.text.includes("&lt;script&gt;"));
  assert.throws(() => parseSignup({ name: "Zoe", email: "zoe@example.com", group: "kid", wishlist: "what Zoe wants" }), /own name/);
  assert.doesNotThrow(() => parseSignup({ name: "Ana", email: "ana@example.com", group: "kid", wishlist: "banana bread" }));
  assert.equal(esc(`"'<>&`), "&quot;&#39;&lt;&gt;&amp;");
});

test("organizer page and API need the token", async () => {
  assert.equal((await call("/admin")).status, 403);
  assert.equal((await call("/admin?token=nope")).status, 403);
  assert.equal((await call("/api/config")).status, 401);
  assert.equal((await call("/api/config", { token: "nope" })).status, 401);
  assert.equal((await call("/admin/add", { method: "POST", form: { token: "nope", ...FAMILY[0] } })).status, 403);
  const ok = await call("/admin?token=" + TOKEN);
  assert.equal(ok.status, 200);
  assert.match(ok.text, /secret-santa cloud-draw https:\/\/secret-santa\.example\.workers\.dev/);
  assert.ok(sameSecret("abc", "abc") && !sameSecret("abc", "abd") && !sameSecret("", ""));
});

test("the Mac's draw flow: lock, config, links, reveal", async () => {
  await signUpFamily();
  await call("/admin/add", { method: "POST", form: { token: TOKEN, name: "Omar", email: "omar@example.com", group: "adult" } });

  const cfg = await call("/api/config?lock=1", { token: TOKEN });
  assert.equal(cfg.status, 200);
  const data = JSON.parse(cfg.text);
  assert.equal(data.kid_budget, 30);
  assert.equal(data.adult_budget, 100);
  assert.equal(data.year, 2026);
  assert.equal(data.participants.length, 5);
  const mia = data.participants.find((p) => p.name === "Mia");
  assert.equal(mia.kid, true);
  assert.deepEqual(data.participants.find((p) => p.name === "Ana").avoid, ["Ben"]);

  // Sign-ups close while the Mac draws.
  const late = await call("/join", { method: "POST", form: { name: "Late", email: "l@example.com", group: "kid" } });
  assert.equal(late.status, 400);

  const links = Object.fromEntries(data.participants.map((p) => [p.name, `https://share.1password.com/s#fake-${p.name}`]));
  links.Stranger = "https://share.1password.com/s#nope";
  links.Leo = "javascript:alert(1)";
  const saved = await call("/api/links", { method: "POST", token: TOKEN, body: { links } });
  assert.equal(saved.status, 200);
  assert.deepEqual(JSON.parse(saved.text), { saved: 4, skipped: 2, state: "drawn" });

  // A parent's email gets their own link and their kid's.
  const reveal = await call("/reveal", { method: "POST", form: { email: "ANA@example.com" } });
  assert.match(reveal.text, /<b>Ana<\/b>/);
  assert.match(reveal.text, /<b>Mia<\/b>/);
  assert.ok(!reveal.text.includes("fake-Ben"));
  const nobody = await call("/reveal", { method: "POST", form: { email: "who@example.com" } });
  assert.match(nobody.text, /No link for that email/);

  // A second lock is refused; the database holds no matches, only links.
  assert.equal((await call("/api/config?lock=1", { token: TOKEN })).status, 409);
  const tables = env.DB.raw.prepare("SELECT name FROM sqlite_master WHERE type='table'").all().map((t) => t.name).sort();
  assert.deepEqual(tables, ["links", "meta", "participants"]);
});

test("unlock reopens sign-ups after a failed draw", async () => {
  await signUpFamily();
  await call("/api/config?lock=1", { token: TOKEN });
  assert.equal((await call("/reveal")).text.includes("Not yet"), true);
  const r = await call("/api/unlock", { method: "POST", token: TOKEN });
  assert.deepEqual(JSON.parse(r.text), { state: "open" });
  assert.equal((await call("/join", { method: "POST", form: { name: "Late", email: "l@example.com", group: "kid" } })).status, 303);
});

test("links can't be posted before sign-ups are locked", async () => {
  await signUpFamily();
  const r = await call("/api/links", { method: "POST", token: TOKEN, body: { links: { Ana: "https://x.example/1" } } });
  assert.equal(r.status, 409);
});

test("remove works only before the draw", async () => {
  await signUpFamily();
  const r = await call("/admin/remove", { method: "POST", form: { token: TOKEN, name: "leo" } });
  assert.match(r.text, /Removed leo/);
  assert.ok(!(await call("/")).text.includes(">Leo<"));
});

test("a brand-new empty database gets its tables on first visit", async () => {
  env.DB = fakeD1({ empty: true });
  assert.equal((await call("/")).status, 200);
  assert.equal((await call("/join", { method: "POST", form: { name: "Ana", email: "ana@example.com", group: "adult" } })).status, 303);
  const tables = env.DB.raw.prepare("SELECT name FROM sqlite_master WHERE type='table'").all().map((t) => t.name).sort();
  assert.deepEqual(tables, ["links", "meta", "participants"]);
});

test("pages use the Sistine crystal goldstone theme with light and dark", async () => {
  const home = await call("/");
  assert.match(home.text, /data-glass="crystal" data-glass-tint="goldstone" data-gloss-shape="frame"/);
  assert.match(home.text, /<link rel="stylesheet" href="\/sistine\.css\?v=\w+">/);
  assert.match(home.text, /<script src="\/theme\.js"><\/script>/);
  assert.doesNotMatch(home.text, /<style|style="/);
  const csp = home.headers.get("Content-Security-Policy");
  assert.match(csp, /style-src 'self'/);
  assert.doesNotMatch(csp, /unsafe-inline/);

  const css = await call("/sistine.css");
  assert.equal(css.status, 200);
  assert.match(css.headers.get("Content-Type"), /text\/css/);
  assert.match(css.headers.get("Cache-Control"), /max-age/);
  assert.ok(css.text.includes("goldstone") && css.text.includes(".dark") && css.text.includes("glass-border-frame"));

  const js = await call("/theme.js");
  assert.match(js.headers.get("Content-Type"), /javascript/);
  assert.match(js.text, /prefers-color-scheme: dark/);
});
