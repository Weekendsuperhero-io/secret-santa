-- Secret Santa on Cloudflare D1. Sign-ups and share links only: never who drew whom.
CREATE TABLE IF NOT EXISTS participants (
  name_key   TEXT PRIMARY KEY,          -- lower-cased name, so "Ana" and "ana" are one person
  name       TEXT NOT NULL,
  email      TEXT NOT NULL,
  kid        INTEGER NOT NULL DEFAULT 0,
  wishlist   TEXT NOT NULL DEFAULT '[]', -- JSON array of strings
  avoid      TEXT NOT NULL DEFAULT '[]', -- JSON array of names not to draw
  created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS links (
  name_key TEXT PRIMARY KEY,            -- the giver
  link     TEXT NOT NULL                -- their 1Password share link, locked to their email
);

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
