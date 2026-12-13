// Secret Santa on Cloudflare Workers + D1.
//
// Pages:  /         sign up (name, email, kid or adult, wish list, who not to draw)
//         /reveal   after the draw: email in, that person's private 1Password link out
//         /admin    organizer only (?token=ADMIN_TOKEN): add or remove people, see status
// API:    /api/*    for `secret-santa cloud-draw` on the organizer's Mac (Bearer ADMIN_TOKEN)
//
// The draw never happens here. The Mac pulls the sign-ups, draws, seals each match in
// 1Password, and sends back only the share links. This Worker never knows who drew whom.

const MAX_BODY = 32 * 1024;
const MAX_NAME = 40;
const MAX_WISHES = 10;
const MAX_WISH = 200;
import { SISTINE_CSS, CSS_VERSION } from "./sistine-css.js";

const EMAIL_RE = /^[^@\s<>"']{1,64}@[^@\s<>"']{1,190}\.[A-Za-z]{2,}$/;
const NAME_RE = /^[\p{L}\p{N}_][\p{L}\p{N}_ .'\-]*$/u;

const SECURITY_HEADERS = {
  "Content-Security-Policy":
    "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self' data:; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
  "Cache-Control": "no-store",
};

class FormError extends Error {}

// ------------------------------------------------------------------ helpers

export function esc(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function settings(env) {
  return {
    year: parseInt(env.YEAR || String(new Date().getUTCFullYear()), 10),
    kidBudget: Number(env.KID_BUDGET || 30),
    adultBudget: Number(env.ADULT_BUDGET || 100),
    vault: env.VAULT || "Secret Santa",
  };
}

export function sameSecret(given, expected) {
  if (!given || !expected) return false;
  const a = new TextEncoder().encode(given);
  const b = new TextEncoder().encode(expected);
  let diff = a.length ^ b.length;
  for (let i = 0; i < Math.max(a.length, b.length); i++) diff |= (a[i] || 0) ^ (b[i] || 0);
  return diff === 0;
}

function html(body, status = 200) {
  return new Response(body, { status, headers: { "Content-Type": "text/html; charset=utf-8", ...SECURITY_HEADERS } });
}

function json(data, status = 200) {
  return new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json", ...SECURITY_HEADERS } });
}

// Static files: same safety headers, but cacheable (the CSS link carries a version, so a new build refreshes).
function asset(body, type) {
  return new Response(body, { headers: { ...SECURITY_HEADERS, "Content-Type": type, "Cache-Control": "public, max-age=86400" } });
}

// Light or dark: the device's setting, unless the header toggle picked one (kept on this device only).
// Loaded in <head> so the page never flashes the wrong mode. Without JavaScript the page is light.
const THEME_JS = `(()=>{const r=document.documentElement,k="santa-theme",m=matchMedia("(prefers-color-scheme: dark)");
const get=()=>{try{return localStorage.getItem(k)}catch(e){return null}};
const apply=()=>{const v=get();r.classList.toggle("dark",v?v==="dark":m.matches)};
apply();m.addEventListener("change",apply);
document.addEventListener("DOMContentLoaded",()=>{const b=document.getElementById("theme-toggle");if(!b)return;
b.addEventListener("click",()=>{const d=!r.classList.contains("dark");try{localStorage.setItem(k,d?"dark":"light")}catch(e){}r.classList.toggle("dark",d)})})})();`;

function redirect(location) {
  return new Response(null, { status: 303, headers: { Location: location, ...SECURITY_HEADERS } });
}

async function readForm(request) {
  const length = Number(request.headers.get("Content-Length") || "0");
  if (length > MAX_BODY) throw new FormError("That form was too big.");
  const text = await request.text();
  if (text.length > MAX_BODY) throw new FormError("That form was too big.");
  const out = {};
  for (const [k, v] of new URLSearchParams(text)) if (!(k in out)) out[k] = v;
  return out;
}

// ------------------------------------------------------------------ data

async function getMeta(db, key, fallback = "") {
  const row = await db.prepare("SELECT value FROM meta WHERE key = ?").bind(key).first();
  return row ? row.value : fallback;
}

function setMeta(db, key, value) {
  return db.prepare("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value")
    .bind(key, String(value));
}

// state: "open" (taking sign-ups), "locked" (the Mac is drawing), "drawn"
async function getState(db) {
  return getMeta(db, "state", "open");
}

async function listPeople(db) {
  const { results } = await db.prepare(
    "SELECT name_key, name, email, kid, wishlist, avoid FROM participants ORDER BY created_at, name_key",
  ).all();
  return (results || []).map((r) => ({
    key: r.name_key,
    name: r.name,
    email: r.email,
    kid: !!r.kid,
    wishlist: JSON.parse(r.wishlist || "[]"),
    avoid: JSON.parse(r.avoid || "[]"),
  }));
}

export function parseSignup(form) {
  const name = (form.name || "").split(/\s+/).filter(Boolean).join(" ");
  if (!name || name.length > MAX_NAME || !NAME_RE.test(name)) {
    throw new FormError(`Add a name (letters, spaces, apostrophes or dashes, up to ${MAX_NAME} characters).`);
  }
  const email = (form.email || "").trim();
  if (!EMAIL_RE.test(email)) throw new FormError("Add an email address. Your private link will only open for that email.");
  if (form.group !== "kid" && form.group !== "adult") throw new FormError("Pick kid or adult.");
  const wishlist = (form.wishlist || "")
    .replace(/\r/g, "")
    .split("\n")
    .map((l) => l.replace(/^[\s\-•]+|[\s\-•]+$/g, ""))
    .filter(Boolean);
  if (wishlist.length > MAX_WISHES) throw new FormError(`Keep the wish list to ${MAX_WISHES} lines.`);
  if (wishlist.some((w) => w.length > MAX_WISH)) throw new FormError(`Keep each wish under ${MAX_WISH} characters.`);
  const own = new RegExp(`(?<![\\p{L}\\p{N}_])${name.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}(?![\\p{L}\\p{N}_])`, "iu");
  if (wishlist.some((w) => own.test(w))) {
    throw new FormError("Leave your own name out of the wish list, so the gift elf can't give you away.");
  }
  const avoid = (form.avoid || "")
    .split(",")
    .map((a) => a.split(/\s+/).filter(Boolean).join(" "))
    .filter((a) => a && a.length <= MAX_NAME)
    .slice(0, 5);
  return { name, email, kid: form.group === "kid", wishlist, avoid };
}

async function addPerson(db, person) {
  const state = await getState(db);
  if (state !== "open") throw new FormError("Names have already been drawn. Ask the organizer to add you by hand next time.");
  const key = person.name.toLowerCase();
  const existing = await db.prepare("SELECT email FROM participants WHERE name_key = ?").bind(key).first();
  if (existing && existing.email.toLowerCase() !== person.email.toLowerCase()) {
    throw new FormError(`Someone already signed up as ${person.name} with another email. Add a last initial, or use the same email to update.`);
  }
  await db.prepare(
    `INSERT INTO participants (name_key, name, email, kid, wishlist, avoid, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)
     ON CONFLICT(name_key) DO UPDATE SET name = excluded.name, email = excluded.email, kid = excluded.kid,
       wishlist = excluded.wishlist, avoid = excluded.avoid`,
  ).bind(key, person.name, person.email, person.kid ? 1 : 0, JSON.stringify(person.wishlist), JSON.stringify(person.avoid),
    new Date().toISOString()).run();
  return existing ? "updated" : "added";
}

async function linksForEmail(db, email) {
  const { results } = await db.prepare(
    `SELECT p.name AS name, l.link AS link FROM participants p JOIN links l ON l.name_key = p.name_key
     WHERE lower(p.email) = lower(?) ORDER BY p.name_key`,
  ).bind(email.trim()).all();
  return results || [];
}

// ------------------------------------------------------------------ HTML

// The look: Sistine (sistine.weekendsuperhero.io), crystal material with the frame shape, goldstone
// tint, light and dark. /sistine.css is Sistine's own theme compiled with Tailwind (see theme/), and
// /theme.js follows the device's light or dark setting, with a toggle in the header.
// Tailwind builds only the classes it finds in this file, so keep class names as whole strings.
const UI = {
  card: 'data-material="crystal" class="glass glass-border glass-border-frame flex flex-col gap-4 rounded-xl p-6 mb-5 text-foreground"',
  header: 'data-material="crystal" class="glass glass-border glass-border-frame rounded-xl px-6 py-7 mb-5 text-center text-foreground relative"',
  h1: "text-3xl font-semibold tracking-tight text-balance",
  h2: "text-lg font-semibold leading-tight text-balance",
  hint: "text-muted-foreground text-sm text-pretty",
  label: "block text-sm font-medium mt-2",
  input: 'data-material="crystal" class="glass glass-border glass-sm dark:glass-border-ink placeholder:text-muted-foreground flex h-10 w-full min-w-0 rounded-md px-3 py-1 text-base outline-hidden focus-visible:border-ring focus-visible:ring-ring/50 dark:focus-visible:ring-ring focus-visible:ring-[3px]"',
  textarea: 'data-material="crystal" class="glass glass-border glass-sm dark:glass-border-ink placeholder:text-muted-foreground flex min-h-28 w-full rounded-md px-3 py-2 text-base outline-hidden focus-visible:border-ring focus-visible:ring-ring/50 dark:focus-visible:ring-ring focus-visible:ring-[3px]"',
  choice: 'data-material="crystal" class="glass glass-border glass-sm flex flex-1 items-center gap-2 rounded-md px-3 py-2.5 text-sm font-medium cursor-pointer has-[:checked]:border-ring has-[:checked]:ring-ring/50 has-[:checked]:ring-[3px]"',
  primary: "inline-flex items-center justify-center gap-2 self-start whitespace-nowrap rounded-md h-10 px-6 mt-2 text-sm font-medium cursor-pointer border border-[color:var(--twin-rim)] bg-[var(--twin-bg)] text-[color:var(--twin-fg)] [background-image:linear-gradient(to_bottom,oklch(100%_0_0/var(--twin-gloss-a)),transparent_55%)] shadow-[var(--twin-shadow)] hover:brightness-105 dark:hover:brightness-95 focus-visible:outline-solid focus-visible:outline-2 focus-visible:outline-offset-[3px] focus-visible:outline-(color:--primary) transition active:scale-[0.96] active:opacity-90",
  danger: "inline-flex items-center justify-center whitespace-nowrap rounded-md h-7 px-2.5 text-xs font-medium cursor-pointer text-destructive border border-destructive/60 hover:opacity-90 transition active:scale-[0.96]",
  ghost: "absolute right-3 top-3 inline-flex size-9 items-center justify-center rounded-md text-lg cursor-pointer text-foreground hover:bg-accent hover:text-accent-foreground dark:hover:bg-accent/50 transition",
  badge: 'data-material="crystal" class="glass glass-border glass-flat glass-unblurred inline-flex w-fit items-center rounded-full px-3 py-1 text-sm font-medium text-foreground"',
  tag: 'data-material="crystal" class="glass glass-border glass-flat glass-unblurred inline-flex w-fit items-center rounded-full px-2 py-0.5 ml-2 text-xs font-semibold text-foreground"',
  ok: 'data-material="crystal" class="glass glass-border rounded-lg px-4 py-3 mb-5 text-sm text-success-ink border-green-500/60"',
  err: 'data-material="crystal" class="glass glass-border rounded-lg px-4 py-3 mb-5 text-sm text-destructive-ink border-destructive/60"',
  link: "text-primary underline underline-offset-4",
  code: "rounded-md bg-muted px-1.5 py-0.5 font-mono text-sm",
  pre: "rounded-md bg-muted p-3 font-mono text-sm whitespace-pre-wrap",
  table: "w-full border-collapse text-sm [&_td]:border-b [&_td]:border-border [&_td]:px-1.5 [&_td]:py-2 [&_td]:align-top [&_th]:border-b [&_th]:border-border [&_th]:px-1.5 [&_th]:py-2 [&_th]:text-left [&_th]:font-medium [&_th]:text-muted-foreground",
};

function page(title, body, s) {
  return `<!doctype html><html lang="en" data-glass="crystal" data-glass-tint="goldstone" data-gloss-shape="frame"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light dark"><title>${esc(title)}</title>
<script src="/theme.js"></script><link rel="stylesheet" href="/sistine.css?v=${CSS_VERSION}"></head>
<body class="santa-scene min-h-dvh text-foreground antialiased">
<main class="mx-auto max-w-2xl px-4 py-6">
<header ${UI.header}><button id="theme-toggle" type="button" class="${UI.ghost}" aria-label="Switch between light and dark">◐</button>
<h1 class="${UI.h1}">🎅 Secret Santa ${esc(s.year)}</h1>
<p class="mt-3 flex flex-wrap justify-center gap-2"><span ${UI.badge}>Kids $${esc(s.kidBudget)}</span><span ${UI.badge}>Adults $${esc(s.adultBudget)}</span></p></header>
${body}
<footer class="${UI.hint} px-4 pb-8 pt-2 text-center">Matches are sealed in 1Password. Nobody sees the full list, not even the organizer.</footer>
</main></body></html>`;
}

function message(text, ok = true) {
  return text ? `<div ${ok ? UI.ok : UI.err} role="status">${esc(text)}</div>` : "";
}

function personFields(f = {}) {
  return `
<label for="name" class="${UI.label}">Name</label><input ${UI.input} id="name" name="name" type="text" maxlength="${MAX_NAME}" required value="${esc(f.name)}">
<label for="email" class="${UI.label}">Email</label><input ${UI.input} id="email" name="email" type="email" required value="${esc(f.email)}">
<p class="${UI.hint}">Your private link will only open for this email. A parent's email is fine for a kid.</p>
<p class="${UI.label}">Kid or adult?</p>
<div class="flex gap-3"><label ${UI.choice}><input type="radio" name="group" value="kid" ${f.group === "kid" ? "checked" : ""} required> Kid</label>
<label ${UI.choice}><input type="radio" name="group" value="adult" ${f.group === "adult" ? "checked" : ""}> Adult</label></div>
<label for="wishlist" class="${UI.label}">Wish list</label>
<textarea ${UI.textarea} id="wishlist" name="wishlist" placeholder="One idea per line, like: a cozy winter coat">${esc(f.wishlist)}</textarea>
<p class="${UI.hint}">Leave names out, so the gift elf never learns who it's for.</p>
<label for="avoid" class="${UI.label}">Don't match me with (optional)</label>
<input ${UI.input} id="avoid" name="avoid" type="text" placeholder="Your partner, or someone in your house" value="${esc(f.avoid)}">
<p class="${UI.hint}">Separate names with commas.</p>`;
}

function homePage(s, people, state, note = "", ok = true, prefill = {}) {
  const names = people.map((p) => `<li ${UI.badge}>${esc(p.name)}</li>`).join("");
  const who = names ? `<ul class="flex flex-wrap gap-2">${names}</ul>` : `<p class="${UI.hint}">Nobody yet. Be the first!</p>`;
  let form;
  if (state === "drawn") {
    form = `<div ${UI.card}><h2 class="${UI.h2}">Names are drawn! 🎁</h2>
<p>Pick up your private link on the <a class="${UI.link}" href="/reveal">reveal page</a>. It opens for your email only.</p></div>`;
  } else if (state === "locked") {
    form = `<div ${UI.card}><h2 class="${UI.h2}">The elves are drawing names ✨</h2><p>Sign-ups are closed. Check the <a class="${UI.link}" href="/reveal">reveal page</a> soon.</p></div>`;
  } else {
    form = `<div ${UI.card}><h2 class="${UI.h2}">Put your name in the hat</h2>
<form method="post" action="/join" class="flex flex-col gap-2">${personFields(prefill)}<button type="submit" class="${UI.primary}">Join Secret Santa</button></form>
<p class="${UI.hint}">Signed up already? Send the form again with the same name and email to update your wish list.</p></div>`;
  }
  return page("Secret Santa", `${message(note, ok)}${form}<div ${UI.card}><h2 class="${UI.h2}">Who's in (${people.length})</h2>${who}</div>`, s);
}

function revealPage(s, state, results = null, asked = "") {
  if (state !== "drawn") {
    return page("Reveal", `<div ${UI.card}><h2 class="${UI.h2}">Not yet!</h2><p>Names haven't been drawn. Check back soon.</p></div>`, s);
  }
  let out = "";
  if (results) {
    if (results.length) {
      const rows = results.map((r) =>
        `<p><b>${esc(r.name)}</b>: <a class="${UI.link}" href="${esc(r.link)}" rel="noreferrer noopener" target="_blank">open your private 1Password link</a></p>`).join("");
      out = `<div ${UI.card}><h2 class="${UI.h2}">Here you go 🎄</h2>${rows}
<p class="${UI.hint}">1Password will check your email before it shows anything. The link works once, so read it in a private moment.</p></div>`;
    } else {
      out = message("No link for that email. Check the spelling, or ask the organizer.", false);
    }
  }
  return page("Reveal", `${out}<div ${UI.card}><h2 class="${UI.h2}">Find out who you're shopping for</h2>
<form method="post" action="/reveal" class="flex flex-col gap-2"><label for="email" class="${UI.label}">Your email</label>
<input ${UI.input} id="email" name="email" type="email" required value="${esc(asked)}"><button type="submit" class="${UI.primary}">Get my link</button></form></div>`, s);
}

function adminPage(s, people, state, token, origin, extra = {}, log = []) {
  const t = esc(token);
  const rows = people.map((p) => {
    const remove = state === "open"
      ? `<form method="post" action="/admin/remove"><input type="hidden" name="token" value="${t}"><input type="hidden" name="name" value="${esc(p.name)}"><button type="submit" class="${UI.danger}">Remove</button></form>`
      : "";
    return `<tr><td><b>${esc(p.name)}</b>${p.kid ? '<span ${UI.tag}>kid</span>' : ""}<br><span class="${UI.hint}">${esc(p.email)}</span></td>
<td>${esc(p.wishlist.join("; ")) || "—"}</td><td>${esc(p.avoid.join(", ")) || "—"}</td><td>${remove}</td></tr>`;
  }).join("");
  const table = rows
    ? `<table class="${UI.table}"><tr><th>Who</th><th>Wish list</th><th>Not with</th><th></th></tr>${rows}</table>`
    : `<p class="${UI.hint}">Nobody yet. Share the site link, or add people below.</p>`;
  const logHtml = log.length ? `<div ${UI.card}><h2 class="${UI.h2}">What happened</h2><pre class="${UI.pre}">${esc(log.join("\n"))}</pre></div>` : "";
  const cmd = `op run --environment $ENV_ID -- secret-santa cloud-draw ${origin}`;
  let status;
  if (state === "drawn") {
    status = `<div ${UI.card}><h2 class="${UI.h2}">Drawn ${esc(extra.drawnAt || "")} ✅</h2>
<p>${extra.linkCount} private link(s) are ready on the <a class="${UI.link}" href="/reveal">reveal page</a>.</p>
<p class="${UI.hint}">Links expired or used up? On your Mac: <code class="${UI.code}">${esc(cmd.replace("cloud-draw", "cloud-relink"))}</code></p></div>`;
  } else if (state === "locked") {
    status = `<div ${UI.card}><h2 class="${UI.h2}">Drawing…</h2><p>Your Mac has closed sign-ups and is drawing. If it stopped, it reopens sign-ups by itself; if not, run <code class="${UI.code}">${esc(cmd.replace("cloud-draw", "cloud-unlock"))}</code>.</p></div>`;
  } else {
    status = `<div ${UI.card}><h2 class="${UI.h2}">The draw</h2><p>${people.length} people signed up. When everyone's in, draw on your Mac, where 1Password is:</p>
<pre class="${UI.pre}">${esc(cmd)}</pre><p class="${UI.hint}">Sign-ups close while it draws. Each match goes straight into 1Password; only the links come back here.</p></div>`;
  }
  const add = state === "open"
    ? `<div ${UI.card}><h2 class="${UI.h2}">Add someone</h2><form method="post" action="/admin/add" class="flex flex-col gap-2"><input type="hidden" name="token" value="${t}">${personFields()}<button type="submit" class="${UI.primary}">Add</button></form></div>`
    : "";
  return page("Organizer", `${logHtml}${status}<div ${UI.card}><h2 class="${UI.h2}">Everyone (${people.length})</h2>${table}</div>${add}`, s);
}

// ------------------------------------------------------------------ routes

async function handleApi(request, env, url, s) {
  const auth = request.headers.get("Authorization") || "";
  if (!sameSecret(auth.replace(/^Bearer\s+/i, ""), env.ADMIN_TOKEN)) return json({ error: "unauthorized" }, 401);
  const db = env.DB;
  const state = await getState(db);

  if (url.pathname === "/api/config" && request.method === "GET") {
    if (url.searchParams.get("lock") === "1") {
      if (state === "drawn") return json({ error: "Names were already drawn." }, 409);
      await setMeta(db, "state", "locked").run();
    }
    const people = await listPeople(db);
    return json({
      year: s.year,
      budget: s.adultBudget,
      kid_budget: s.kidBudget,
      adult_budget: s.adultBudget,
      vault: s.vault,
      last_year: "1password",
      participants: people.map(({ key, ...p }) => p),
      exclusions: [],
      state: url.searchParams.get("lock") === "1" ? "locked" : state,
    });
  }
  if (url.pathname === "/api/unlock" && request.method === "POST") {
    if (state === "locked") await setMeta(db, "state", "open").run();
    return json({ state: state === "locked" ? "open" : state });
  }
  if (url.pathname === "/api/links" && request.method === "POST") {
    if (state === "open") return json({ error: "Lock sign-ups first (GET /api/config?lock=1)." }, 409);
    let body;
    try {
      body = await request.json();
    } catch {
      return json({ error: "Send JSON." }, 400);
    }
    const links = body && typeof body.links === "object" ? body.links : null;
    if (!links) return json({ error: "Send {\"links\": {\"Name\": \"https://...\"}}." }, 400);
    const known = new Set((await listPeople(db)).map((p) => p.key));
    const stmts = [];
    let saved = 0;
    for (const [name, link] of Object.entries(links)) {
      const key = String(name).toLowerCase();
      if (!known.has(key) || typeof link !== "string" || !/^https:\/\/[^\s"'<>]+$/.test(link) || link.length > 2000) continue;
      stmts.push(db.prepare("INSERT INTO links (name_key, link) VALUES (?, ?) ON CONFLICT(name_key) DO UPDATE SET link = excluded.link").bind(key, link));
      saved++;
    }
    stmts.push(setMeta(db, "state", "drawn"));
    if (state !== "drawn") stmts.push(setMeta(db, "drawn_at", new Date().toISOString().slice(0, 16).replace("T", " ") + " UTC"));
    await db.batch(stmts);
    return json({ saved, skipped: Object.keys(links).length - saved, state: "drawn" });
  }
  return json({ error: "not found" }, 404);
}

// The tables, made on first use so a new D1 database needs no setup step (wrangler or cf).
// Same as schema.sql; every statement is IF NOT EXISTS, so running it again is harmless.
const SCHEMA = [
  "CREATE TABLE IF NOT EXISTS participants (name_key TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL, kid INTEGER NOT NULL DEFAULT 0, wishlist TEXT NOT NULL DEFAULT '[]', avoid TEXT NOT NULL DEFAULT '[]', created_at TEXT NOT NULL)",
  "CREATE TABLE IF NOT EXISTS links (name_key TEXT PRIMARY KEY, link TEXT NOT NULL)",
  "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
];
const ready = new WeakSet();

async function ensureSchema(db) {
  if (ready.has(db)) return;
  await db.batch(SCHEMA.map((sql) => db.prepare(sql)));
  ready.add(db);
}

async function route(request, env) {
  const url = new URL(request.url);
  const s = settings(env);
  const db = env.DB;
  await ensureSchema(db);

  if (url.pathname.startsWith("/api/")) return handleApi(request, env, url, s);

  if (request.method === "GET") {
    const state = await getState(db);
    if (url.pathname === "/") {
      const note = { added: "You're in! 🎉", updated: "Updated your sign-up." }[url.searchParams.get("ok")] || "";
      return html(homePage(s, await listPeople(db), state, note));
    }
    if (url.pathname === "/reveal") return html(revealPage(s, state));
    if (url.pathname === "/admin") {
      const token = url.searchParams.get("token") || "";
      if (!sameSecret(token, env.ADMIN_TOKEN)) return html(page("Organizer", message("This page needs the organizer link.", false), s), 403);
      return html(adminPage(s, await listPeople(db), state, token, url.origin, await adminExtra(db)));
    }
    if (url.pathname === "/sistine.css") return asset(SISTINE_CSS, "text/css; charset=utf-8");
    if (url.pathname === "/theme.js") return asset(THEME_JS, "text/javascript; charset=utf-8");
    if (url.pathname === "/favicon.ico") return new Response(null, { status: 204 });
    return html(page("Not found", message("Nothing here.", false), s), 404);
  }

  if (request.method !== "POST") return html(page("Not allowed", message("Not allowed.", false), s), 405);

  let form;
  try {
    form = await readForm(request);
  } catch (e) {
    if (e instanceof FormError) return html(page("Too big", message(e.message, false), s), 413);
    throw e;
  }

  if (url.pathname === "/join") {
    try {
      const result = await addPerson(db, parseSignup(form));
      return redirect("/?ok=" + result);
    } catch (e) {
      if (!(e instanceof FormError)) throw e;
      return html(homePage(s, await listPeople(db), await getState(db), e.message, false, form), 400);
    }
  }
  if (url.pathname === "/reveal") {
    const email = (form.email || "").trim();
    return html(revealPage(s, await getState(db), await linksForEmail(db, email), email));
  }
  if (url.pathname.startsWith("/admin/")) {
    const token = form.token || "";
    if (!sameSecret(token, env.ADMIN_TOKEN)) return html(page("Organizer", message("This needs the organizer link.", false), s), 403);
    let log = [];
    try {
      if (url.pathname === "/admin/add") {
        const person = parseSignup(form);
        log = [`${person.name} ${await addPerson(db, person)}.`];
      } else if (url.pathname === "/admin/remove") {
        if ((await getState(db)) !== "open") throw new FormError("Names have already been drawn.");
        const name = form.name || "";
        const r = await db.prepare("DELETE FROM participants WHERE name_key = ?").bind(name.trim().toLowerCase()).run();
        log = [r.meta && r.meta.changes ? `Removed ${name}.` : `No one called ${name}.`];
      } else {
        return html(page("Not found", message("Nothing here.", false), s), 404);
      }
    } catch (e) {
      if (!(e instanceof FormError)) throw e;
      log = [e.message];
    }
    return html(adminPage(s, await listPeople(db), await getState(db), token, url.origin, await adminExtra(db), log));
  }
  return html(page("Not found", message("Nothing here.", false), s), 404);
}

async function adminExtra(db) {
  const row = await db.prepare("SELECT COUNT(*) AS n FROM links").first();
  return { linkCount: row ? row.n : 0, drawnAt: await getMeta(db, "drawn_at", "") };
}

export default {
  async fetch(request, env) {
    if (!env.ADMIN_TOKEN) {
      return new Response("Set the organizer token first: the ADMIN_TOKEN secret (see the README).", { status: 500 });
    }
    try {
      return await route(request, env);
    } catch (e) {
      // Never echo the error: it could hold request data.
      console.log("secret-santa error:", e && e.name);
      return html(page("Oops", message("Something went wrong. Try again in a moment.", false), settings(env)), 500);
    }
  },
};
