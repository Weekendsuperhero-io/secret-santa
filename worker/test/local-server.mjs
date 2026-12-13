// Serve the Worker on http://127.0.0.1:PORT with node:sqlite standing in for D1.
// For quick local checks without wrangler: node test/local-server.mjs 8787
// (With wrangler installed, `npx wrangler dev` is the real thing.)
import { createServer } from "node:http";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import worker from "../src/index.js";

const port = Number(process.argv[2] || 8787);
const db = new DatabaseSync(":memory:");
db.exec(readFileSync(new URL("../schema.sql", import.meta.url), "utf8"));
const stmt = (sql, args = []) => ({
  bind: (...a) => stmt(sql, a),
  first: async () => db.prepare(sql).get(...args) ?? null,
  all: async () => ({ results: db.prepare(sql).all(...args) }),
  run: async () => ({ meta: { changes: Number(db.prepare(sql).run(...args).changes) } }),
});
const env = {
  DB: { prepare: (sql) => stmt(sql), batch: async (s) => Promise.all(s.map((x) => x.run())) },
  ADMIN_TOKEN: process.env.ADMIN_TOKEN || "local-token",
  YEAR: "2026", KID_BUDGET: "30", ADULT_BUDGET: "100", VAULT: "Secret Santa",
};

createServer(async (req, res) => {
  const chunks = [];
  for await (const c of req) chunks.push(c);
  const body = chunks.length ? Buffer.concat(chunks) : undefined;
  const request = new Request(`http://127.0.0.1:${port}${req.url}`, {
    method: req.method, headers: req.headers, body: req.method === "GET" ? undefined : body,
  });
  const response = await worker.fetch(request, env);
  res.writeHead(response.status, Object.fromEntries(response.headers));
  res.end(Buffer.from(await response.arrayBuffer()));
}).listen(port, "127.0.0.1", () => console.log(`Secret Santa (local) on http://127.0.0.1:${port}/`));
