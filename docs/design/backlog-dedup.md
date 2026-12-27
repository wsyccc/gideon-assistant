# One entry point for creating backlog items, with a duplicate check first

Design decision: only Gideon creates backlog items, and every creation is deduplicated first, whether the request came from a person or from automatic detection.
Why: the same thing was filed several times in one day; the reply at creation gave no item id; `backlog.list` shows only
12 per group with truncated titles, so items couldn't be found again.
## Entry point
`gideon.coord.filing.file(bl, title, …)` is the only place in the repo that calls `Backlog.add` (`tests/test_backlog_single_entry.py`
scans the whole repo; a direct call elsewhere turns it red). It takes a local file lock → checks duplicates → on a hit appends this content as a note, ⛔ no new item; otherwise creates one.
Sources that go through it: capability `backlog.add`, the system bot's 「修」 (fix) / action plans / decision cards / coordinator plans, gap-proposal cards, Elsa notification-thread investigations,
correction reviews, gate gaps, review debt, `backlog intake`, CLI `backlog add`.

"Only the Gideon coordinator creates items" is implemented as **one code entry point + one duplicate check**, not by making automatic sources call the `backlog.add` capability:
the capability accepts only Alex (`_owner`), and automatic sources (correction reviews, gate gaps) have nobody present, so their own confirm / read-back chains stay.

## Duplicate criteria (`dev/backlogdedup.py`, pure code; thresholds are in the code)
Only open items (open / doing / blocked) are compared. Evidence, strongest first:

1. Same source marker (gap id, correction id, gate id);
2. Titles identical after removing source prefixes / review parentheticals;
3. Titles highly similar, weighted by word rarity;
4. The same quoted passage marked 「原话」 (original words) and related content (different things split from one sentence are told apart by content);
5. Same thread (thread root message id in notes) and similar title or acceptance.

Vetoes (2–5): versions / numbers / machine names (including those in prefix tags) that don't match or appear in reverse order, the same words only moved around, different signed numbers, one side ops and the other not,
or two different owning experts (ops items with different experts don't merge; external-repo developers' items merge with nobody). Items of one coordinator plan never merge with each other.

Prefer a new item, ⛔ no merge (even with the same source marker), when:
- the new content is risk-class, so the caller didn't ask for auto dispatch, and the target isn't already one waiting for authorisation (or has been worked on and may be retried);
- the new content has a prerequisite dependency (finished or not) that the target lacks;
- while writing the note the target turns out to have just been closed elsewhere.

Trade-off: **better to miss a merge than ⛔ merge wrongly** (a wrong merge = something to do survives only as a note). Calibrated on the real DB: items differing in version / machine name have very
similar titles, hence the vetoes; true duplicates can have very dissimilar titles and are recognised by quote / thread. Halves worded too differently
are only listed in the reply as "similar open items".

## After a hit
- Append one note (source, title, acceptance, notes), untruncated; replaying the same content appends once (fingerprint over content + source + thread).
- When a replay recognises the old item but the source marker or auto dispatch exists only in the local outbox and not in the DB, ⛔ don't say it's scheduled (`filing.unlanded`).
- Parameters (expert, feature cards, dependency shape) are still validated on reuse.
- A version a person just confirmed (coordinator, plan card, decision card, gap proposal, notification 「修」) merged into an old item states "this one wins on conflict".
- If auto dispatch is requested now, the old item lacks it and isn't risk-class (public internet / car control / spending / login) → mark it auto-dispatchable.
- Reply with the **existing id** and status. Wrong match: `backlog.add distinct_from=bl-x` / `backlog add --distinct bl-x`.
- A correction item from a group thread that hits an open item: leave only a note pointing back to the correction, ⛔ don't merge other people's words into a possibly auto-dispatched item.
- Correction content merged into an ordinary item: a finding must also be registered when it is done (`unblock.done_gates` recognises merged notes).
- The same source appearing after its item is done counts as recurrence: create anew (callers' replay checks unchanged).

Merged content lives only in the appended note, so readers must recognise it (marker = note starting with `查重命中`, duplicate hit):
- the authorisation risk criterion (`ops.risky`) includes it; ⛔ the public repo's "Alex approves push" is never taken from it (`extrepo.approval_problem`);
- the dispatch prompt carries all merged requirements besides the last few log entries (`prompt_log`);
- for items already worked on: each entry merged in this round needs 「追加:<fingerprint>(how handled)」 (appended) in the `done` evidence, else rejected with the original text.
  Judged in the state transition `backlog.apply_op`, in the same step as the write, so entries merged after a lookup are caught; an offline queued `done` is judged again on submit,
  and if rejected goes to outbox-failed for a human.

## Search by word
Capability `backlog.search` (read-only, Alex only) and `bin/gideon-dev backlog search <word…> [--with-done]`: search id, full title,
notes, acceptance, appended notes; titles in full; `--with-done` includes recently finished. `backlog.list` remains an overview; use search to find items.
The capability runs on `server` (enabled after verification against the real DB).

## Graph
No graph: one duplicate check plus one write / read-back, single step, no state across turns; retries of the write are still handled by the executor's graph.

## Existing-solution review
- Candidates: (1) similarity in the DB with PostgreSQL `pg_trgm`; (2) vector search (local embeddings + similarity); (3) let a model judge whether two items are the same;
  (4) own pure-code criteria (tokenising + rarity weighting + thread / quote / source signals).
- Maintenance / license: (1) needs an extension in the Synology package plus a DB migration, unusable offline / in file mode; (2) needs a resident model service and index, one more thing to keep fresh;
  (3) unstable results and a call of tens of seconds on the creation path, unaffordable in hooks such as gate gaps; (4) no new dependency or license.
- Security: (4) no network, no new secrets; item text never leaves the existing DB.
- Conclusion: build it — the main signals (thread id, quoted words, source id, version veto) are this repo's own structure, which off-the-shelf similarity tools don't recognise.

## Source of truth and periodic review
Backlog source of truth = the gideon DB on the Synology (`backlog-db.md`); the check reads it fresh each time, no index or cache. A missed merge shows up as two similar items again:
find them with `backlog search`, drop one, add the missed wording as a case in `tests/test_backlog_dedup.py`, then tune.

## How changing facts are derived
Word rarity is computed from the current open items, so no constants change as the backlog grows; the machine-name list `HOSTS` is in code, add new machines there.

## Agent fallback
The creation path calls no model. When unsure, don't merge; list the similar ids in the reply for a person or the next session to decide.

## Future changes / failure handling
Failing to read the backlog = creation fails (same path as a failed add; callers report as is), ⛔ never skip the check and create anyway. With the DB unreachable the read is the local cache + outbox,
which may miss items just created on other machines; the file lock is per machine, so two machines creating the same thing at once may still make two.
