# Pitfall findings design

Motivation: like a dev-harness findings store — before working on a feature, look at that feature's past
pitfalls, not a dump of everything. Experience from that harness: hard blocking is too noisy (988 blocks in
14 days on one machine, 0 confirmed hits on review), so here findings are **injected, never blocking**.

## Structure
`gideon.finding`: id (gf-8hex), feature (feature-card id, missing = `_unclassified`), title, phenomenon,
root_cause, category (problem class, e.g. "watch pushes only new content"), invariant (the invariant that was
violated), guardrail (the guard added: a test / check name), evidence (evidence path), status (verified /
hypothesis), backlog_id, source_card (migration source, unique). Rows are never deleted.

## Index and query
Feature ownership is computed by code (`features.cards_for`: the file matches a feature card's paths); the
agent never chooses. A query returns only the top 5 of the hit features (verified first), one line each
(title + one-line root cause + guardrail name); beyond that only a count. A hit feature with no findings and no
related knowledge cards injects nothing.

## Read/write paths
- The hook reads the local cache `findings/all.json` (refreshed by `findings sync` / any findings command that
  reads the DB), so a DB outage never affects file writes.
- Write: `findings add` (read back by id after writing; not readable = outcome unknown, do not retry). A second
  occurrence of the same category in the same feature requires a whole invariant (`--invariant`) and a guardrail
  that contains a test path.
- `backlog done`: kind=bug evidence must contain `坑:gf-xxxxxxxx` (actually registered) or `坑: 无新坑 — <reason>` (坑 = pitfall; 无新坑 = no new pitfall)
  (the Chinese receipt markers are a parsed protocol: "finding: <id>" / "finding: none new — <reason>").
  Items filed by gideon-doctor (notes carry `doctor-case:`, any kind) never accept "none new"; the finding's
  backlog_id must be this item and it must have a feature card (not `_unclassified`, otherwise the pre-write
  hook cannot inject it; see `docs/design/doctor.md`).

## Migration / export
`findings migrate`: files mentioned in a knowledge card body (full path or basename, including feature-card
tests) vote for a feature. pitfall -> finding (status from whether the card's verified field is set); other
kinds go to `knowledge_index.json` and appear as "related knowledge cards" in the injection. Nightly
`findings export` writes one markdown page per feature to the NAS and compares on read-back.

## Off-the-shelf evaluation
Candidates: a dev-harness findings store (same idea, but Gideon stays fully independent and does not import it);
general vector memory stores (Mem0 / Letta etc., Apache-2.0, actively maintained, but they need another service
and treat pitfalls as semantic memory, with no deterministic per-feature-card index).
License: the dev-harness internal code does not apply; Mem0 / Letta are Apache-2.0, usable but not chosen.
Security: no new service or network surface.
Verdict: build it ourselves — reuse the existing NAS PG + backlogdb.Pg + feature-card paths; the new code is one
table and one module, and retrieval is a deterministic file -> feature mapping.

## Source of truth and periodic review
Source of truth = `gideon.finding` in the NAS gideon DB; the local `findings/all.json` is only a read cache.
Nightly `findings export` (scheduled job findings-export, on server) exports one page per feature to the NAS at
`~/memory/personal/gideon/findings/`. The `_unclassified` count is a to-do metric; periodically run
`findings list | grep _unclassified` and attach features.

## How changing facts are derived
Feature ownership is not stored as a file list; it is recomputed from feature-card paths every time
(`features.cards_for`), so ownership follows card changes automatically. A finding's feature field stores only
the feature id; when a card is renamed, move it with `findings edit --feature`.

## Agent fallback
This feature calls no model: mapping, injection and checks are all code. Unmappable findings go to
`_unclassified` and a human / dev session attaches them with `findings edit`; the agent never picks a feature.

## What will change / what to do on failure
- Injection too noisy -> tune `TOP_K` or inject verified only; too quiet -> refresh the cache with
  `findings sync`. The hook swallows any exception and lets the write through; it never locks anyone out.
- DB unreachable: reads fall back to the local cache with a warning; a failed write / mismatched read-back =
  outcome unknown, do not retry.
- Wrong mapping: correct it with `findings edit <id> --feature ...`; `migrate --remap` overwrites manual feature
  edits, use with care.
