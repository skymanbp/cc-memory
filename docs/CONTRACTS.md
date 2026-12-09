> **English** · [简体中文](CONTRACTS.zh.md)

# cc-memory — Contracts

Three invariants the plugin enforces **in code**, not by convention. Each one
has a single choke-point function, a single generated artifact, and automated
assertions. Violating one is a bug, not a style choice: the mechanisms exist
because the corresponding failure mode was observed in production (stacked
duplicate memories in v2.0, unread handoffs in v2.0, silently sunk plan steps
before v2.4.0).

Where the assertions live: `tests/smoke_test.py` covers the anti-patch decisions,
the PROGRESS.md full-rewrite + fill-only-empty refresh, and the plan lifecycle
(v4 migration → capture → refine → TodoWrite sync → PLAN.md). The **R610
carryover gate** is covered by its own suite, `tests/test_plan_carryover.py`
(28 checks at v2.16.0), so run both. `tests/test_surfaces.py` (v2.5) covers the
shipped surfaces these contracts are reached through.

This document supersedes the pre-2.4.3 trio `docs/MEMORY_RULES.md`,
`docs/HANDOFF_PROTOCOL.md` and `docs/PLAN_PROTOCOL.md`; the canonical version
string is `cc_memory/core/version.py`.

**On `file:line` citations.** They are now enforced, by
`tools/citation_check.py` (v2.5.2), a release gate of its own in
`tests/run_gates.py` and also run inside `tests/smoke_test.py`: for
each citation it resolves the symbols named in the surrounding prose with `ast`
and asserts the cited range covers that symbol's definition, or at least
mentions it. Its first run found **163 of 594 citations stale** and repaired
them mechanically. A citation whose sentence names no uniquely resolvable
function, class or ALL_CAPS constant is bounds-checked only — inside the file and
non-blank, reported as "NOT verified against a symbol" (v2.14.0) — so treat a
line number here as a hint and the **symbol name** as the fact:
`grep -n "def <symbol>" <file>` is authoritative, and
`python tools/citation_check.py --fix` is how you repair a number.

## Contents

1. [Anti-patch contract](#anti-patch-contract) — every memory write reconciles
   against what already exists (`llm/memory_writer.py:upsert_smart`).
2. [Handoff contract](#handoff-contract) — `.ccm/PROGRESS.md` is a
   full-rewrite projection of one SQL row, and the next session is *forced* to
   read it (`core/progress.py`, `hooks/session_start.py`).
3. [Plan contract](#plan-contract) — `.ccm/PLAN.md` is the live task anchor,
   and replacing or clearing it cannot silently drop unfinished steps
   (`core/plan.py`, `cli/mem.py`).

Architecture overview, module layout and the i18n convention live in
[ARCHITECTURE.md](ARCHITECTURE.md).

---

## Anti-patch contract

### The rule

> **Memory updates must be source-style, not patch-style.**
>
> When a new memory M would describe the same fact as an existing memory E,
> the writer **replaces E** — archives it and writes M linked to it through
> `supersedes_id` — instead of appending a separate row beside it. There is
> no situation in which two active rows describe the same fact.

This is the spec that the `llm.memory_writer.upsert_smart` implementation
enforces. Every save path is required to route through that one function.
Skills, CLI, MCP, hooks, GUI, web viewer — no exceptions. The complete caller
list is in [the save-path table](#how-to-honor-this-from-each-save-path); if
you add a save path it goes in that table.

### Why

v2.0 had four independent save paths (`pre_compact`, `stop` observer,
`/save-memories` skill, `mcp_server.handle_memory_add`), each with its own
dedup logic. They produced **stacked memories** — semantically identical
facts saved 3-5 times with slightly different wording — and a polluted
`SESSION_HANDOFF.md` whose contents proved the patch-style anti-pattern
(mixed user prompts, tool outputs, and decisions in one section).

The fix is structural, not cosmetic: write paths converge on one function
that **looks before writing** and chooses the right action.

### Decision tree (the contract)

Inputs: `content`, `topic`, `category`, `importance`, `tags`, `session_id`
(`llm/memory_writer.py:247-332`, `upsert_smart`).

```
0. content = clean_for_storage(content.strip())   (upsert_smart, memory_writer.py:265)
   SKIP (reason: too_short) if len < MIN_CONTENT_LEN (10).      (:266-267)
   Coerce category outside {decision,result,config,bug,task,arch,note}
     → "note".                                                  (:269-270)
   Clamp importance to 1-5; tags default to [].                 (:271-272)

0b. Every DECISION from here through step 5 is made and written inside ONE
   `BEGIN IMMEDIATE` transaction — `db.reconcile_upsert`
   (core/db.py:1807-2000); only step 1's reinforce fold runs after it
   commits. `upsert_smart`
   supplies the POLICY as parameters: the thresholds, the best-candidate
   function (`_make_pick`) and the tag-union rule (`_merge_fields`); the
   database owns the ATOMICITY. Before the transaction existed, two
   concurrent savers of the same sentence both observed an empty table and
   both inserted (measured: actions=['inserted','inserted'], 2 active rows
   with one hash).

1. Compute content_hash = sha256(content.strip().lower())[:16].
                                                     (db.compute_content_hash)
   An exact-hash match, checked by SQL INSIDE the transaction:
       → no new row and no content rewrite: the text is a duplicate.
       importance and tags are NOT part of the hash, so they are still
       folded into the matched row exactly as step 3 folds them — by
       `_fold_into_hash_match`, AFTER `reconcile_upsert` has committed, on
       its own connections (two simultaneous restatements can miss a bump,
       never lose or duplicate the row; the docstring states the window):
       importance=max(new_imp, existing_imp),
       tags=_merged_tags(existing_tags, new_tags)  — no action marker,
       nothing was merged or superseded, and topic/content are untouched.
       Action: "reinforced" when that changed the row, "skipped" when the
       restatement added nothing (then NOTHING is written, not even
       updated_at). Reason: hash_match either way.
       Rationale: exact text duplicate — but a restatement carrying a
       HIGHER importance is the strongest ranking signal a fact can get,
       and the branch used to discard it while a slightly-reworded
       restatement (step 3/4) kept it.
   (`db.find_by_hash` survives only as the IntegrityError recovery path —
   the race loser re-reads the winner instead of raising.)

2. Search for the most similar ACTIVE memory in scope (`_make_pick`):
       primary scope:   topic == new_topic
       fallback scope:  category == new_category, is_active = 1,
                        ORDER BY updated_at DESC LIMIT max_candidates
                        — fires when topic is empty OR the topic query
                          returned no rows
       cross-category:  when neither scope reached HIGH_SIM, the active
                        rows of every OTHER category are scored too, and
                        one is taken only at sim >= HIGH_SIM (v2.16.0, C2:
                        the same sentence filed under two categories is one
                        fact); the MID band never crosses a category
   Similarity = Jaccard over `core.textsim.shingle_set` — character
   trigrams for non-CJK text, character BIGRAMS for CJK runs (a
   one-character CJK correction scored 0.4545 under trigrams and could
   never merge or supersede). At most MAX_CANDIDATES_TO_SCAN (500)
   candidates are scored. Let sim = max similarity.

3. If sim >= HIGH_SIM (0.80):
       → MERGE, by SQL in the same transaction: archive E, then insert the
       new row with supersedes_id=E.id and E's created_at carried forward
       (the decay clock is not reset by a restatement).
       content=new_content, importance=max(new_imp, existing_imp),
       topic=new_topic or existing_topic,
       tags=_merged_tags(existing_tags, new_tags, ["merged"])
       # UNION with the ARCHIVED row's tags, never replace — provenance
       # (["observer","realtime"], ["mcp"], …) is inherited — capped at
       # MAX_TAGS (32) because memory_add is model-invokable.
       Action: "merged"; `id` is the new row, `old_id` the archived one.
       Rationale: "essentially the same sentence" — keep the latest wording.
       Through v2.14.1 this branch rewrote E's content IN PLACE and left
       nothing pointing at the replaced text; shingle similarity cannot tell
       三十秒 from 六十秒, so a near-identical WRONG correction was the
       likeliest to take it. Since v2.15.0 it is recoverable through the
       chain (the writer's module docstring, llm/memory_writer.py:13-23).

4. Else if sim >= MID_SIM (0.50):
       → SUPERSEDE: insert the new row with supersedes_id=existing.id AND
       archive the old row, both inside the SAME transaction (a kill
       between the two used to leave both rows active).
       tags=_merged_tags(existing_tags, new_tags, ["supersedes"]), capped.
       Action: "superseded".
       Rationale: refined / consolidated version of the same fact;
       preserve history via the chain so we can audit what changed.

5. Otherwise:
       → INSERT NEW (still inside the transaction).
       Action: "inserted".
       Rationale: independent fact.

6. After the loop, `upsert_batch` calls
   regenerate_memory_index(db, project_id, memory_dir) to keep .ccm/MEMORY.md
   in sync — ONLY when a `memory_dir` was passed AND something landed (an
   item inserted, merged, superseded or reinforced; v2.16.0, A7 — a batch of
   pure skips leaves a byte-identical file) (memory_writer.py:247-332).
   `upsert_smart` called on its own never regenerates. NEVER let MEMORY.md
   drift.
```

`upsert_smart` returns
`{"action": "skipped"|"reinforced"|"merged"|"superseded"|"inserted", "id": ..., "similarity": ..., "old_id": ...}`
(`memory_writer.py:247-332`); a `"reason"` of `too_short` or `hash_match` comes
with the skip paths, and `hash_match` also comes with a `"reinforced"` result,
which is the same branch reporting that it DID write. `upsert_batch` aggregates
those into per-action counts plus a `results` list
(`memory_writer.py:335-383`); every action name is a pre-seeded key, so a
caller reading one of them by name never sees a missing key.

### Thresholds and constants

`HIGH_SIM` / `MID_SIM` (0.80 / 0.50) are spelled once, in
`cc_memory/core/textsim.py`, and re-exported by `cc_memory/llm/memory_writer.py`
under the same names; since v2.16.0 `HIGH_SIM` is also the CROSS-CATEGORY floor —
the same sentence filed under two categories is one fact — for the writer's
scan, for `core/consolidate.py`'s lexical merge and for its semantic
nomination, while the MID band never crosses a category. Beside them the writer
keeps `MIN_CONTENT_LEN` (10), `MAX_CANDIDATES_TO_SCAN` (500) and `MAX_TAGS`
(32). There are no `writer.*` keys in `cc_memory/config.json` —
they were deleted in v2.5.0 with the other 34 inert keys (`config.json`'s
`removed_keys` note records it), precisely because they were never read.
**Change the constants, not the config.** The defaults (0.80 / 0.50)
were chosen empirically: 0.80 demands the new content is essentially the same
sentence (different wording, same fact); 0.50 catches "refined" versions while
still letting genuinely-related-but-distinct facts through.

### What this rules out

The following anti-patterns are mechanically blocked because they require
bypassing `upsert_smart`:

1. **Stacked duplicates.** v2.0 had a `cc-memory` topic with 10 entries that
   collectively re-stated the same plugin description in slightly different
   wording. With `upsert_smart`, attempt #2 would have merged into #1.

2. **Patch updates without history.** If a fact genuinely changes ("we
   switched from lr=3e-4 to lr=1e-4 because…"), the supersede path
   preserves the old fact as `is_active=0` linked via `supersedes_id`.
   `db.get_supersede_chain(id)` (`core/db.py:2080-2095`) walks the history. No
   "git blame for memories" hack needed.

3. **MEMORY.md staleness.** Auto-regeneration after every batch write
   prevents the 50-day-stale failure mode observed in v2.0 (where
   PreCompact wrote MEMORY.md but Stop/skill/MCP/CLI didn't). Further
   refreshers keep it honest outside the save paths: the PreCompact tail
   (`hooks/pre_compact.py:834`), the Stop-hook idle reorg (`core/idle.py:112`),
   the async consolidation leg (`hooks/consolidate_async.py:286-287`),
   `/cc-mem cleanup` (`cli/mem.py:1394`) and the `ccm-load` skill
   (`skills/ccm-load/SKILL.md:332`).

4. **Hash-only dedup hiding semantic dupes.** Hash dedup is step 1, but steps
   2-5 catch "fix bug" vs "fix bug." (same fact, different punctuation) which
   v2.0 missed.

### How to honor this from each save path

Every caller of `llm/memory_writer` in the tree, and the exact entry it uses.
There are no direct `db.insert_memory` callers outside `core/db.py` and the
writer — and since v2.8.0 that is a COMPUTED contract, not prose:
`tools/contracts.py` derives `insert_memory_callers` from the tree,
`smoke_test.py` asserts it is empty, and `tools/falsify_fixes.py --case
r8antipatch` proves the assertion goes red when a bypass caller appears.

| Save path | Entry function |
|-----------|---------------|
| `PreCompact` hook | `upsert_batch(db, pid, sid, extracted_list)` (`hooks/pre_compact.py:715`) — no `memory_dir`: the compaction renders MEMORY.md once, at its end, after the keywords and the session summary (`regenerate_memory_index`, `hooks/pre_compact.py:848`) |
| `Stop` observer | `upsert_batch(db, pid, session_row, observer_list, memory_dir)` (`hooks/stop.py:556`) — the session's `sessions` row, claimed by the observer when PreCompact has not yet (v2.16.0) |
| `SessionStart` retroactive save | `upsert_batch(db, pid, sid, memories, memory_dir=memory_dir)` (`hooks/session_start.py:1797`) — un-saved prior sessions |
| `/save-memories` skill | `upsert_batch(db, pid, None, memories, memory_dir=mem_dir)` (`skills/save-memories/SKILL.md:180`) — `mem_dir` is `core.layout.memory_dir(project)`, never a hand-spelled join |
| `mem.py add` CLI | `upsert_smart(...)` (`cli/mem.py:1254`); then `regenerate_memory_index(...)` (`cli/mem.py:1293`) |
| `mcp/server.py handle_memory_add` | `upsert_smart(...)` (`mcp/server.py:627`); then `regenerate_memory_index(...)` (`mcp/server.py:642`) |
| Dashboard UI "Add Memory" | `upsert_smart(...)` (`ui/dashboard.py:1722`); then `regenerate_memory_index(...)` (`ui/dashboard.py:1729`) — routed since v2.2. `ui/dashboard.py` contains no `db.insert_memory` call. |
| Dashboard UI "Save Session" | `upsert_batch(...)` (`ui/dashboard.py:1951`) |
| Dashboard UI "Init Project" scan | `upsert_batch(db, pid, None, batch, memory_dir=memory_dir)` (`ui/dashboard.py:2127`) |
| web_viewer POST `/api/memory` | `upsert_smart(...)` (`ui/web_viewer.py:1015`); then `regenerate_memory_index(...)` (`ui/web_viewer.py:1030`) |

### Consolidation backstop exception (v2.3)

The **consolidation** pipeline (`core/consolidate.py`) is the documented
exception to "route every write through `memory_writer`". It is the cleanup
backstop, not a save path, and it operates on memories that ALREADY exist:

- `semantic_dedup` (LLM-judged same-fact merge, `consolidate.py:454-593`)
  writes through `db.apply_dedup_verdict` (one `BEGIN IMMEDIATE` per group)
  and `detect_obsolete_llm` (newer-fact-contradicts-older, `:1007-1100`)
  calls `db.archive_obsolete` directly. They never create
  user-facing content from scratch — a survivor row already exists; losers are
  archived (`is_active=0`) with a forward `supersedes_id` link
  (`db.archive_obsolete`, `core/db.py:2463-2592`) so the lineage stays traceable
  and recoverable. Since v2.9.0 that link is written with `COALESCE`, never
  over an existing one: a loser produced by an earlier SUPERSEDE already points
  at the row IT replaced, and overwriting made that older version unreachable
  from every chain walk (measured: chain `[2,1]` became `[2,3]`). The slot
  records the FIRST lineage fact it learns; when it is already occupied the
  replacement is written to the log instead. `semantic_dedup` unions the
  survivor's existing tags before writing (`consolidate.py:567-582`); as of
  v2.8.0 `upsert_smart` does too (`llm/memory_writer.py:_merged_tags`), so this
  is no longer a difference between them — the MERGE branch used to write
  `set(incoming + ["merged"])` and destroyed the surviving row's provenance
  tags outright.
- `decay_and_archive` (reference-aware staleness net, `consolidate.py:937-981`)
  archives ONLY very old + low-importance + never-injected rows — a
  zero-false-archive safety net. Effective age is
  `now - COALESCE(last_referenced_at, created_at)` (`core/db.py:248-259`;
  `consolidate.effective_age_days`, `:62-77`).
- **EVERY consolidation stage is reversible** (`is_active=0`, never `DELETE`),
  `cleanup_garbage` included as of v2.8.0. It used to be the one exception,
  and it was the wrong one: it ran unattended from the Stop hook every five
  turns and hard-DELETEd anything shorter than its own private 20-character
  floor — against the writer's 10, so it destroyed what four surfaces had just
  accepted. Measured: `/cc-mem add note "lr=3e-4 wins"` reported `[inserted]`
  and five turns later the table held zero rows. It now imports the single
  floor from `llm.memory_writer` and archives through
  `db.archive_if_unchanged` (`core/db.py:2262-2297`), like the other two
  snapshot-verdict stages. That variant, not a plain bulk archive: this stage's
  verdict is computed from a snapshot read in a SEPARATE transaction while the
  PreCompact writer runs concurrently, so a row whose garbage content was
  repaired in that window used to be archived anyway — measured, the freshly
  merged good content went `is_active=0`. Guarding on the `content_hash` the
  verdict was computed from turns a stale verdict into a no-op.
  `db.delete_memories`, `db.bulk_archive` and `db.archive_memory` are gone
  (v2.16.0): none had a caller in the tree, and a DELETE that exists only in
  the schema is a purge path with no gate in front of it.
  `/cc-mem archive <id>...` is the USER-facing retirement path added in
  v2.8.0, and it archives too: `sql` is read-only and `add` reconciles only on
  similarity, so a memory discovered to be WRONG previously had no supported
  exit at all.
- `merge_near_duplicates` archives via `archive_if_unchanged` too, i.e. reversibly but
  WITHOUT a `supersedes_id` link; `semantic_dedup` sets the link, and re-reads
  its chosen survivor after the LLM judge call before writing, because that
  call is a network round-trip the Stop hook's idle reorg can mutate under.

Nothing in the consolidation path removes a row; the SAVE-path rule is
therefore not loosened anywhere.

#### When consolidation actually RUNS (v2.12.0 — backpressure)

The write path reconciles per row; the backstop above is BATCH work, and
until v2.11.4 its only automatic trigger was the async PreCompact leg gated
on "≥ N sessions since the last run". Both halves of that predicate assume
compactions happen: a project worked in short sessions never compacts, so it
starved — measured on this repository, **349 memories written in one month
against a 17-day-old consolidation marker**, with SessionStart injecting
topic summaries three minor versions stale. Three triggers now exist, one
predicate and one marker behind all of them:

- **Compaction cadence** (v2.3.2, unchanged): the async PreCompact leg runs
  when `sessions - last ≥ auto_interval_sessions` — OR when the backlog
  predicate below says so.
- **Backpressure** (`core.consolidate.consolidation_backlog`): due when
  `BACKLOG_ROWS` (50) memories landed since the marker's `last_memory_id`
  row-id watermark, or `BACKLOG_DAYS` (7) elapsed with at least 10 new rows —
  an idle project never pays for a run on schedule alone. The Stop hook
  probes this every turn (`hooks/stop.py:_maybe_kick_consolidation` — one
  COUNT query) and spawns `consolidate_async.py --cwd <root>` DETACHED; the
  worker re-checks the predicate under the consolidation lock, so a racing
  spawn is a no-op, and a `.consolidation.kick` cooldown (10 min) bounds
  respawn of a failing worker. The probe applies the worker's own
  stale-lock horizon (v2.14.0): it imports `_STALE_LOCK_S` from
  `consolidate_async` and compares the lock's age, so a young lock defers
  the spawn and an abandoned one — a worker killed mid-run — no longer
  vetoes it forever (measured: a 2-hour-old lock held the kick at False
  over three Stops). `_acquire_lock` stays the one policy point; the probe
  holds no lock constant of its own.
- **Manual** (`/cc-mem consolidate`), which since v2.12.0 also stamps the
  marker through the ONE shared writer
  (`core.consolidate.write_consolidation_marker`) — it never did, so a hand
  run left the probe still reading "due" and a redundant background pass
  followed. `--deep` first loops `semantic_dedup` until a round confirms
  nothing new (`core.consolidate.deep_dedup`; refused groups are remembered
  within the run and never re-judged), which is how a months-old backlog is
  paid down in one sitting — the per-run 12-group cap is sized for the
  budget-gated background pass, not for a backlog.

### Adoption exception (v2.17.0)

`/cc-mem adopt-stray` (`core/adopt.py`) INSERTs memory rows without the
writer, and that is not a save path. It creates no fact: it relocates rows that
another database's writer already reconciled, from a stray database below the
project (a sub-directory a session ran in before root anchoring existed) into
the project's. Running each through `upsert_smart` would re-judge years-old
decisions against today's rows and MERGE / SUPERSEDE them on similarity alone,
which is consolidation's job and needs a model; and it would lose what the row
already carries (its own archive state, timestamps, recall and reference
counters, its supersede lineage). So adoption keeps every row and decides only
what is EXACT:

- an ACTIVE stray row whose `content_hash` equals an ACTIVE project row is
  imported archived (`is_active=0`) with `supersedes_id` = the project row —
  the shape consolidation gives a merged loser — and the project row is
  REINFORCED as an exact-hash restatement is: importance max, tags unioned
  (`_merged_tags`), content untouched. This is the "adopted duplicate" shape:
  an archived row whose link points at a row older than itself;
- everything else is imported as it was, active or archived, with its
  supersede links re-mapped through the id map. Near-duplicates are left to
  the consolidation pass the import's backlog triggers.

The write-path half of the privacy defence still applies: every imported
content passes `core.privacy.clean_for_storage` (idempotent on rows a writer
already cleaned), and a row empty afterwards is skipped. Every source row is
recorded in `adopted_rows` in the same transaction, so the exception is
auditable row by row. It uses raw INSERTs, not `db.insert_memory`, so the
computed `insert_memory_callers` contract above stays empty.

### Extractor operations (v2.18.0)

The decision tree above judges a sentence against the store by similarity,
inside one topic. A model restating a changed fact writes a different
sentence under a topic of its own choosing, so measured on a live 1,334-row
database the last 211 rows written reached `MID_SIM` in their topic 0 times
(`CHANGELOG.md` § [2.18.0]): every changed fact was INSERTED beside the fact
it changed. Since v2.18.0 the extractor is therefore SHOWN the store and may
return two operations, which the writer applies — still through this
module, still with the chain link:

| Operation | The model returns | `upsert_batch` does |
|-----------|-------------------|---------------------|
| supersede | a memory carrying `"supersedes": <id>` | `db.supersede_memory`: archive `<id>`, insert the new row with `supersedes_id = <id>`, importance max and tags union with `supersedes` appended — the MID-band rule by the model's judgement instead of a threshold |
| archive | `{"archive": <id>, "reason": "<why>"}` | `db.archive_obsolete([<id>])`: the row is archived, no new row, no link (nothing replaces it) |

What bounds them:

- **Only what was shown.** `llm.memory_writer.existing_for(db, pid, text)`
  picks the rows (FTS over the text in ~400-character windows through
  `core.recall.build_query`, scored by `core.recall.relevance` above
  `RECALL_MIN_RELEVANCE`, plus `db.latest_active` — at most
  `EXISTING_MAX_ROWS` (24) and `EXISTING_BUDGET_CHARS` (3,000)); the prompt
  renders them as `#<id> [<category>] <content>`;
  `normalize_memories(items, allowed_ids=)` keeps an operation only for
  one of those ids and, with no list, none.
- **Only against the live row.** A target archived or rewritten since the
  prompt was built: the supersede becomes a plain `upsert_smart` write of
  the fact, the archive a no-op (`archive_obsolete`'s own `is_active = 1`
  guard). A replacement whose text already is an active row: that row wins
  (importance and tags folded in) and the old row is archived linked to it.
- **Counted.** The batch's `archived` count, the save line's fifth number
  (`-N`), `n_archived` in `.last_save.json`, `archived` in the observer's
  status.

The four extractors pass the rows and the ids: the Stop observer, PreCompact
(`_extract_via_llm(db=, project_id=)`), the retroactive save
(`_retroactive_extract(db=, project_id=)`) and the dashboard's Save Session.
The consolidation stages are unchanged: they remain the backstop for what
the extractor did not see.

### What you should NOT do

- Don't call `db.insert_memory` directly from any save path. Its docstring
  reserves it for the tests (`core/db.py:1743-1760`); `supersede_memory` and
  `reconcile_upsert` write their own `INSERT` inside their transactions, and
  `tools/contracts.py` computes the caller set as empty.
- Don't roll your own `"SELECT content FROM memories ..."` dedup. The
  decision is `db.reconcile_upsert` (`core/db.py:1807-2000`) fed the writer's
  pure best-candidate function `_make_pick` (`llm/memory_writer.py:160-182`),
  which replaced `_find_similar`; `db.find_by_hash` (`core/db.py:2693-2701`)
  survives only as the IntegrityError recovery path. (There is no
  `db.find_similar`; the matcher lives in the writer, private by design.)
- Don't "patch" MEMORY.md by hand or expect another path to refresh it. Call
  `regenerate_memory_index` after any non-trivial state change. The generated
  file carries its own DO-NOT-EDIT banner (`MEMORY_MD_NOTICE`,
  `core/prompts.py:124-130`).

### Verification

In a project with cc-memory installed:

```bash
# Show supersede-chain count (proves anti-patch is active)
/cc-mem stats

# Walk a specific chain
/cc-mem supersedes <memory_id>
```

`/cc-mem` resolves the CLI itself (`commands/cc-mem.md:100-111`): it probes
`${CLAUDE_PLUGIN_ROOT}` first, then `$HOME/.claude/hooks/cc-memory`, and inside
each root tries the NESTED layout `<root>/cc_memory/cli/mem.py` (marketplace /
dev checkout) before the FLAT one `<root>/cli/mem.py`. The standalone installer
copies each subpackage straight into `TARGET_DIR/<subdir>/`
(`TARGET_DIR`, `cc_memory/ui/installer.py:72`; `SUBPACKAGE_FILES`,
`:77-91`; `_copy_subpackages`, `:389`), so a standalone install has **no** `cc_memory/`
path segment — its CLI is `~/.claude/hooks/cc-memory/cli/mem.py`. Under a
marketplace install that tree holds only `logs/` (verified on this machine),
so any hardcoded `python ~/.claude/hooks/cc-memory/.../mem.py` invocation fails
there — this repo is a marketplace/directory install.

If `Supersede chains: N update events recorded` shows up
(`cmd_stats`, `cli/mem.py:981`), the contract is working. Zero is fine (no facts have
been refined yet), but a steadily growing number means real-world consolidation
is happening.

---

## Handoff contract

### The problem v2.1 solved

v2.0 wrote `memory/SESSION_HANDOFF.md` as an *append-style* document — each
PreCompact added sections, and over time the file accumulated stray Bash
output, conversation fragments, and contradictory state from earlier sessions.
The next Claude was *softly reminded* to "remember to call /save-memories"
but nothing actually made it read SESSION_HANDOFF.md. Result: handoff
unreliable; new sessions repeated already-done work.

v2.1 fixed this with **PROGRESS.md** (always-full-rewrite from a SQL row) +
a **forced `<system-reminder>` injection at SessionStart**. The legacy
`SESSION_HANDOFF.md` is renamed to `SESSION_HANDOFF.md.v2.bak` on the first
PreCompact under v2.1+ (one-shot migration `migrate_legacy_handoff`,
`core/progress.py:956-974`, called from `hooks/pre_compact.py:578`).

### PROGRESS.md is the SOT

`.ccm/PROGRESS.md` is generated by `cc_memory/core/progress.py:write_progress_md`
from the `progress` SQL row. Schema (`cc_memory/core/db.py:_MIGRATIONS:v3_progress`
at `db.py:198-212`, plus the two v5 session-annotation columns at `db.py:241-244`).
§0 additionally reads the `sessions` / `session_summaries` tables via
`db.get_recent_sessions` (`core/progress.py:698`; `core/db.py:3144-3198`), and
§4 / §5 read the live stores (`plan_active`, `memories`) at render time:

| Column | Type | Primary source · Fallbacks |
|--------|------|---------------------------|
| `project_id` | INTEGER PK | `upsert_project` |
| `current_request` | TEXT | UserPromptSubmit, first non-scaffolding prompt, once per session (`strip_scaffolding`, `user_prompt.py:94-118`) → PreCompact `_first_user_request(window.head)` (`pre_compact.py:315-372`, called at `:724`); it skips the leading `queue-operation` / `attachment` meta rows and empty-content user rows (v2.4.2), and its own `max_scan` is 200, but `window.head` holds at most `_DEFAULT_HEAD_RECORDS` (40, `core/extractor.py:134`) records, so 40 is the effective cap → `session_summaries.request` (`collect_progress_state`, `progress.py:360-416`) |
| `status_done` | TEXT | `session_summaries.completed` (`collect_progress_state`, `progress.py:360-416`); PreCompact fills it from the extraction's `result` / `decision` memories (the `insert_session_summary` call in PreCompact's `main`, `pre_compact.py:749-758`), falling back to the observed Edit/Write paths only when the extractor returned no outcome. Before v2.8.0 it was ALWAYS that path list, so §2 "Done" rendered a file dump instead of what was accomplished. SessionStart fills it if empty (`_refresh_progress_row`, `session_start.py:1237-1404`) |
| `status_in_flight` | TEXT | `session_summaries.learned`, filled from the extraction's `arch` / `config` / `bug` memories (the `insert_session_summary` call in PreCompact's `main`, `pre_compact.py:751-756`). Before v2.8.0 PreCompact hard-coded it to `""`, so §2 "In-flight" rendered `*(none active)*` unconditionally — structurally, not because nothing was in flight |
| `status_blocked` | TEXT | Explicit `patch_progress(status_blocked=...)` — no in-tree caller does this today; it is an API for external tooling. A repo-wide grep finds only the schema default (`_MIGRATIONS`, `core/db.py:204`; `upsert_progress` defaults, `:2887`); the empty seed (`collect_progress_state`, `core/progress.py:360-416`); and the read (`_render_status_lines`, `core/progress.py:575-588`) |
| `open_todos` | JSON | PreCompact `extract_latest_todo_state(window)` (`core/extractor.py:532`) via `ext["latest_todos"]` (`build_extraction`, `core/extractor.py:813`; read into `collect_progress_state` at `pre_compact.py:787`) → SessionStart tier-3 prior-transcript mine (`_refresh_progress_row`, `session_start.py:1237-1404`) — its only fallback since v2.16.0 (D6): the `session_summary.next_steps`-split-by-`;` last resort is gone. Only non-`completed` todos are kept (`collect_progress_state`, `progress.py:360-416`) |
| `plan` | TEXT | LEGACY fallback for §4, which renders the live `plan_active` row first (`_render_plan_section`, `progress.py:499-566`). The column holds `session_summaries.next_steps` — sourced from the latest TodoWrite pending items if any, else from LLM-extracted `task` memories (the `insert_session_summary` call, `pre_compact.py:767`); propagated by `collect_progress_state` (`progress.py:360-416,285`); filled-if-empty by `_refresh_progress_row` (`session_start.py:1237-1404`) |
| `critical_context` | JSON | RETIRED (v2.16.0): written as `[]`, no reader — §5 reads `db.get_critical_memories` at render time (`progress.py:_render_critical_lines`), so an archived or superseded row leaves the file on the next render instead of surviving in a snapshot; the dashboard's Progress/Plan tab no longer shows it either |
| `files_touched` | JSON | `observations` table (`files_from_observations`, `pre_compact.py:735`; `collect_progress_state`, `progress.py:360-416`); Stop per-turn patch (`_patch_progress_from_recent_obs`, `stop.py:688-704`); SessionStart tier-2C (`_refresh_progress_row`, `session_start.py:1237-1404`) → tier-3 prior-transcript `extract_file_changes` (`_refresh_progress_row`, `session_start.py:1237-1404`) |
| `transcript_ptr` | TEXT | PreCompact `transcript_path` resolved absolute (`collect_progress_state(transcript_ptr=…)`, `pre_compact.py:787`) → tier-3 `find_latest_transcript(cwd, exclude_session_id=...)` (`_refresh_progress_row`, `session_start.py:1237-1404`) |
| `updated_at` | TEXT | ISO timestamp, stamped by `upsert_progress` (`db.py:2872-2948`) and `patch_progress` (`:2968-3007`) |
| `trigger_type` | TEXT | "auto" \| "manual" (PreCompact passes the host's own trigger string through — `collect_progress_state(trigger_type=trigger)`, `pre_compact.py:787`; `"precompact"` is only `collect_progress_state`'s default kwarg at `progress.py:360-416` and is always overridden); "stop" (`patch_progress`, `stop.py:699`); "user_prompt" \| "resume_request" (`patch_progress`, `user_prompt.py:464`); "session_start_refresh" (`_refresh_progress_row`, `session_start.py:1237-1404`) |
| `current_session_id` | TEXT | `db.tag_progress_session` only (`db.py:3118-3142`) — `tag_progress_session` is called by PreCompact (`pre_compact.py:804`), Stop (`stop.py:817`), SessionStart (`session_start.py:1237-1404`), UserPromptSubmit (`user_prompt.py:487`) |
| `session_started_at` | TEXT | `db.tag_progress_session` — reset only when the stored sid changes; `upsert_progress` preserves both across a full rewrite (`db.py:2872-2948`) |

The rendered Markdown (sections 0-7 in
[`cc_memory/core/progress.py`](../cc_memory/core/progress.py)) is generated
from this row. Hand-editing PROGRESS.md is pointless: any of the four automatic
update paths (PreCompact / Stop / UserPromptSubmit / SessionStart refresh) —
plus the two manual regenerators, `/cc-mem progress` (`cli/mem.py:1484-1507`) and the
MCP `progress_regenerate` tool (`mcp/server.py:719-728`) — will overwrite it.
All six `write_progress_md` call sites: `pre_compact.py:806`, `stop.py:713`,
`user_prompt.py:479`, `session_start.py:1535`, `cli/mem.py:1528`,
`mcp/server.py:727`.

### Rendered layout (§0-§7)

`write_progress_md` (`core/progress.py:759-898`) emits, in order:

| Block | Source | Empty-state text |
|-------|--------|------------------|
| `# PROGRESS — <project name>` + `*Generated: <updated_at>* · via <trigger> · <project path>` | `write_progress_md` head, `progress.py:759-898` | — |
| Blockquote: "SINGLE SOURCE OF TRUTH for session handoff … **Never append. Never patch by hand.**" | `PROGRESS_MD_NOTICE` (`core/prompts.py:111-114`) | — |
| `## 0. Session` | `_render_session_section`, `:540-608` (heading emitted at `:558`) | `⚪ **Current session**: *(no session tagged …)*` (`:576`) and `*(no prior compacted sessions yet)*` (`:585`) |
| `## 1. Current Request` | `_render_request_lines`, `:443-446` | `*(no request recorded yet)*` |
| `## 2. Status` — **Done** / **In-flight** / **Blocked** | `_render_status_lines` | `*(none yet)*` / `*(none active)*` / the **Blocked** line only when a patch set `status_blocked` (v2.16.0 — no writer fills it) |
| `## 3. Open Todos` — `- [ ] \`priority\` content`, `[~]` for non-pending, capped at `_MAX_TODOS_RENDERED` (50) with a notice | `_render_todo_lines`, `:465-483` | `*(no open todos)*` |
| `## 4. Plan (sequenced next steps)` — the LIVE `plan_active` row: `**Goal**`, `**Progress** — N/M steps done · active step #k`, then up to `_MAX_PLAN_STEPS_RENDERED` (8) unfinished steps (the cap announces itself), headed by a `**PENDING REFINEMENT**` banner while a raw plan awaits `plan-refiner`; a legacy `progress.plan` text is kept below, or shown alone when there is no structured plan | `_render_plan_section`, `:373-440` | `*(no plan recorded)*` |
| `## 5. Critical Context (must-know memories)` — up to 10 `- #id \`category\` [topic] content` | `_render_critical_lines`, `:486-511` | `*(no critical memories)*` |
| `## 6. Files Touched This Session` — grouped by action, ≤30 paths per action | `:687-704` | `*(no files touched)*` |
| `## 7. Pre-compact Transcript Pointer` | `:707-725` | `*(transcript pointer not yet recorded)*` |
| Footer: `---` + "This file is the handoff contract for the next session. Read it FIRST." + a spec pointer line | `PROGRESS_MD_FOOTER` (`core/prompts.py:115-120`) | — |

§0 is the v5 session annotation and sits **first** on purpose: a reader must be
able to tell immediately whether the row is its own session's write or a stale
write from another session. The current session line is
`🟢 **Current session**: \`#<sid8>\` · started \`<ts>\` · last write \`<ts>\` · trigger \`<t>\``
followed by an explicit warning to treat §3/§6 as another session's work if the
short sid doesn't match (`:561-574`). The prior-session timeline lists up to 5
rows from `db.get_recent_sessions`, excluding the current sid, each as
`` - `#sid` · ended `<ts>` · <n> msgs · <summary> `` where the summary prefers
`session_summaries.completed` and falls back to `sessions.brief_summary`,
whitespace-flattened and truncated at 100 chars (`:578-607`).

### When PROGRESS.md is rewritten

1. **PreCompact** (full rewrite, all fields fresh):
   - Triggered: Claude Code's automatic compaction OR manual `/compact`.
   - `collect_progress_state(...)` builds the full state from
     `extracted_memories + observations + session_summaries`
     (`progress.py:360-416`; `collect_progress_state` called at `pre_compact.py:787`).
   - Only the observations above `MemoryDB.observer_cursor` reach the LLM
     extraction (v2.16.0, A4): the rows at or below it were fed by the Stop
     observer already, and PreCompact deletes them whether extraction ran or not.
   - `db.tag_progress_session(...)` runs FIRST so the tag survives
     (`pre_compact.py:804`; see the preservation logic at `db.py:3118-3142`).
   - `db.upsert_progress(**all_fields)` overwrites the row (`pre_compact.py:799`).
   - `write_progress_md(db, pid, memory_dir)` rewrites the file (`:792`).

2. **Stop** (partial update, every turn):
   - `db.tag_progress_session(...)` then
     `db.patch_progress(files_touched=<from observations>, trigger_type="stop")`
     (`tag_progress_session` at `stop.py:817`, `patch_progress` at `:672`).
   - `write_progress_md(...)` rewrites the file with the patched state (`:674`).
   - This keeps "Files Touched This Session" current without waiting for the
     next compaction.

3. **UserPromptSubmit** (the session's first NON-scaffolding prompt, once):
   - `strip_scaffolding` (`user_prompt.py`) is THE predicate for both
     ingresses to this field — this hook and
     `pre_compact._first_user_request` — covering the wrapped `<command-name>`
     form a transcript records and the bare `/command` form the harness
     hands UserPromptSubmit; a request that merely opens with a path keeps
     its slash. Through v2.13.2 the hook stripped the leading `/` and seeded
     whatever followed on turn 1, so `/ccm-load` became §1 ("ccm-load") until
     the first compaction (v2.14.0).
   - A turn the HARNESS wrote is scaffolding too (Unreleased): one that opens
     with `core.privacy.HARNESS_TURN_PREFIXES` (a background task's
     `[SYSTEM NOTIFICATION - NOT USER INPUT]`, matched at the start only) is
     "" whole, and the blocks other code injects into a user turn
     (`<system-reminder>`, `<browser_instruction>`, `<task-notification>`,
     in `_HARNESS_FAMILIES`) are stripped like the slash-command wrappers,
     keeping any words the person typed beside them. Measured before: a
     project's §1 was a `<browser_instruction># Claude in Chrome …` block.
     The query-time recall runs on the same result, so a harness turn
     triggers no recall either.
   - The seed happens ONCE per session, recorded by a `cc_mem_seeded_` temp
     marker (registered in `ui/installer.py`'s sweep) — not by the prompt
     marker being empty, which a scaffolding or an entirely-private turn also
     leaves empty and which would re-seed a later prompt as the session's
     request.
   - `db.tag_progress_session(...)` (`user_prompt.py:487`) then
     `db.patch_progress(current_request=<prompt>, trigger_type="user_prompt" | "resume_request")`
     (`:459`).
   - `write_progress_md(...)` rewrites (`:460`).
   - Captures the goal of the session immediately, not 8 turns later.
   - If the prompt is exactly one of the **resume signals** (`""`, `"继续"`,
     `"接着"`, `"接着做"`, `"接着干"`, `"继续干"`, `"resume"`, `"continue"`,
     `"go on"`, `"keep going"` — `core.prompts.RESUME_TRIGGERS`, the one
     spelling, read at `user_prompt.py:496`), the trigger_type is
     set to `"resume_request"` so downstream tooling (and the forced reminder's
     RESUME PROTOCOL) can act on it.

4. **SessionStart refresh** (every session start, tier-2/3 fallback):
   - `_refresh_progress_row(db, pid, memory_dir, current_session_id)`
     (`session_start.py:1237-1404`).
   - The emptiness test is made INSIDE the write. `db.fill_empty_progress`
     applies every field as
     `SET col = CASE WHEN COALESCE(col, '') IN ('', '[]') THEN ? ELSE col END`
     under `BEGIN IMMEDIATE` (`db.py:3009-3059`); the read above it only decides
     what to OFFER. The verdict used to be a `get_progress()` read on one
     connection and an unconditional `patch_progress()` on another, with the
     tier-3 transcript load between them, so a PreCompact rewrite committing in
     that window was replaced by the heuristics the stale read had authorised —
     measured on `status_done`, `status_in_flight`, `plan` and `open_todos`.
   - EMPTY is not NEVER WRITTEN. `[]` is falsy, so an `open_todos` PreCompact
     wrote empty because nothing was pending read as an unfilled field. Where
     `progress.trigger_type` says a full rewrite settled the row
     (`progress_was_fully_written`, `session_start.py:1324-1350`), the mined
     work lists — `open_todos` and `files_touched` — are left exactly as that
     rewrite left them. LIMIT: the column records the LAST writer and the Stop
     hook stamps `"stop"` every turn, so the fact protects the compact/resume
     start that FOLLOWS a rewrite and no longer.
   - On `source="compact"` / `"resume"` tier 3 mines the CURRENT transcript
     (`tier3_exclusion`, `session_start.py:1353-1368`): the session id is unchanged
     and that file IS the history. Excluding it handed the mine to the newest
     OTHER session on disk, whose pending TodoWrite items then reached
     PROGRESS.md §3 as this session's own.
   - Fill-only-empty: never overwrites a non-empty field upstream wrote
     (contract stated at `session_start.py:1304`).
   - Sources, in order: DB session_summary (`status_done`,
     `status_in_flight`, `plan`) / observations (`files_touched`), then (if
     still empty) mining the transcript `tier3_exclusion` selects — the
     previous session's `.jsonl`, or this session's own on compact/resume —
     for `open_todos`, `files_touched`, and `transcript_ptr`. (The retired
     `critical_context` column is no longer filled.)
   - `open_todos` comes from the transcript ONLY (`session_start.py:1195-1205`):
     the `next_steps`-split fallback was removed in v2.16.0 (D6). TodoWrite
     `tool_use` blocks are structured data; splitting a prose `next_steps`
     string on `;` made the plan masquerade as a todo list, and the RESUME
     PROTOCOL executes §3's first todo without asking.
   - This is what guarantees PROGRESS.md doesn't render as a wall of
     `*(none)*` placeholders when PreCompact didn't run (manual `/compact`
     after the transcript was already pruned, very short prior session,
     PreCompact crash, or first-ever session in a project).

### How the next session is FORCED to read it

`cc_memory/hooks/session_start.py:_build_forced_reminder` (`:543-600`) emits
this at the end of the injected context (every sentence a `core/prompts.py`
constant):

```
<system-reminder>
CC-MEMORY HANDOFF — MANDATORY READ-FIRST PROTOCOL

Before responding to any user request in this session, you MUST:
  1. Use the Read tool on `.ccm/PROGRESS.md` (absolute: `<path>`).

After reading, explicitly state in your first reply:
  "Read PROGRESS.md — prior progress: <one-sentence summary>."

RESUME PROTOCOL — if the user's first message is exactly one of:
    "" (empty)  ·  "继续"  ·  "接着"  ·  "接着做"  ·  "接着干"  ·
    "继续干"  ·  "resume"  ·  "continue"  ·  "go on"  ·  "keep going"
  then DO NOT ask for clarification. Instead:
    1. Read PROGRESS.md §3 (Open Todos) and §4 (Plan).
    2. If §3 has at least one open todo, announce
       "Resuming prior task: <todos[0].content>" and start executing it.
    3. If §3 is empty but §4 (Plan) is non-empty, follow the plan's first step.
    4. If both are empty, fall back to a one-sentence prior-progress
       summary plus "what would you like to do next?".

Why: this is the project's handoff contract (single source of truth).
Skipping it risks duplicating work or contradicting prior decisions.
Spec: `docs/CONTRACTS.md#handoff-contract`.
</system-reminder>
```

The block is emitted only when PROGRESS.md exists, and since v2.16.0 it demands
that ONE file: MEMORY.md was a second mandatory Read of an index whose facts the
injection's own layers already carry, so every session paid a tool call and a
context window's worth of index for nothing the handoff needed
(`session_start.py:_build_forced_reminder`; `/cc-mem inject-usage` still counts
a Read of MEMORY.md). No PROGRESS.md means no block — a reminder that demanded
only the index was the whole handshake on a project that had never compacted.

The block also has to ARRIVE (v2.17.0). Claude Code caps a hook's context at
10 000 characters; past it the model is handed a file path and the first
2 000 characters, and the reminder — appended last — is exactly what the
preview loses. Measured on a real project before the fix: a 13 252-character
injection, so no handshake at all. `build_context` therefore measures its FINAL
string against `session_start._INJECTION_CEILING` (9 500, leaving room for the
two lines `main()` adds) and cuts rendered entries until it fits — topic lines
with no-model summaries, then the timeline oldest first, then topic summaries,
then critical rows least important first. The reminder, the directive ledger,
the PROGRESS digest and the footer are never cut. A cut is stated inside the
injection (`core.prompts.TRIM_NOTE`), to the user, and in the manifest's
`trimmed`, which `/cc-mem inject-show` prints.

What arrives also has to SAY something (Unreleased). Each section cuts its
items with the helpers in `core.progress`: `clip_text` cuts at a boundary and
marks the cut `…`, `clip_ledger` keeps a ledger-shaped directive's statement
and its NEWEST entries. Directives and the critical and timeline rows share
their layer by `water_level` (an item under the fair cap keeps its size)
with a floor no item is cut below; a row past the share is skipped, and the
directives layer then ends with `core.prompts.DIRECTIVES_OMITTED_NOTE`
("N of M directives shown"). Measured before, on a
project with 2 285 topics: each topic was given `4 000 // 2 285` = 8
characters, and the model received headings followed by `(no-L...`; one
directive used as an append ledger printed whole; a long §1 pushed §2-§4 of
the digest past its cut. Now topics are ranked (`session_start._rank_topics`:
real summaries first, then critical-row count, recency, row count), each gets
at most `_TOPIC_BODY_CAP` characters, and `core.prompts.TOPICS_OMITTED_NOTE`
says how many were shown — with none shown that line stands alone, without
the heading; a topic that cannot keep `MIN_USEFUL_BODY` characters of body
is left out whole. The digest's four section bodies share its budget
(`render_progress_digest(budget=)`), and the last-resort cut
(`truncate_block`) drops a markdown heading it would leave bodiless, never a
body line that merely opens with `#`.

When the hook also has a line for the USER (`core.announce`, v2.17.0) the same
text travels as `hookSpecificOutput.additionalContext` beside a
`systemMessage`; the model receives it exactly as it receives plain stdout,
and the user's line is never sent to the model.

### Which start reasons get which injection (v2.16.0)

`session_start.build_context` takes the host's `source` and
`session_start._injection_mode` turns it into one of three shapes; the inject
manifest records `source` and `ack_demanded`:

| `source` | injection | reminder | ack demanded | manifest |
|---|---|---|---|---|
| `startup`, `clear`, unknown | every layer | yes | yes | rewritten |
| `compact` | every layer — the window was just rebuilt and the earlier injection is gone | yes, without the ack sentence | no: there is no first reply for it to appear in, and `/cc-mem inject-usage` reports the ack as `unmeasured` rather than `no` | rewritten, `ack_demanded: false` |
| `resume`, `fork` | the header, one `[cc-memory] session resumed …` line and the standing directives — the startup injection is still in this conversation, and re-sending it put every memory in the context twice | none | — | NOT rewritten: it is the startup injection's record and the recall channel's exclusion set reads it; no reference bump, no retroactive worker |

The bilingual resume-token list is deliberate and has ONE spelling,
`core.prompts.RESUME_TRIGGERS`, which `user_prompt.py`, this reminder and
`core/recall.py` all read (v2.16.0) — it carries a `# i18n Tier 3` guard comment
(`session_start.py:589-592`; see [ARCHITECTURE.md](ARCHITECTURE.md#9-documentation-language-convention-i18n)).

Claude treats `<system-reminder>` blocks as authoritative, much like
cc-enforcer's discipline rules. The wording is deliberate:

- "You MUST" — not "please consider".
- "Use the Read tool on `<absolute path>`" — no ambiguity about which file.
- "Explicitly state in your first reply" — forces a visible acknowledgement
  the user can see (and the next PreCompact will catch).
- Cites the spec so future-Claude can reason about why.

### Pre-compact transcript pointer (deeper context, if needed)

When `current_request` plus the layered injection aren't enough, the next
Claude can fall back to reading the raw transcript directly. PROGRESS.md
Section 7 contains:

````
## 7. Pre-compact Transcript Pointer

If you need raw conversation history before compaction, read:

```
C:\Users\<user>\.claude\projects\<project-hash>\<session-uuid>.jsonl
```

This is a JSONL file: one message per line. Read with the Read tool.
````

This makes it possible to recover information that didn't fit into the
extraction budget without re-running compaction. **It's a deliberate
last-resort path**, not the primary handoff signal.

### What if the next session doesn't follow the reminder?

The reminder is a contract, not a hard gate. Claude *should* honor it, but
if it doesn't, the next `PreCompact` will rewrite PROGRESS.md from whatever
state the new session produced — so the system is self-healing. There's no
catastrophic failure mode; just a missed handoff for one session.

If you observe that Claude is systematically ignoring the reminder, the
likely fix is to (a) tighten the wording in `_build_forced_reminder`, or
(b) add a `PreToolUse(Read)` hook that blocks the FIRST Read if it isn't of
PROGRESS.md (analogous to cc-enforcer's rule 08 enforcement). As of v2.4.2 no
such hook exists — `hooks/hooks.json` declares 5 events / 6 command hooks
<!--ce:hooks--> (PreCompact carries two legs: the 120s sync one and the 300s
`async` consolidation one; run `python tools/contracts.py` for the computed
membership) — and the reminder remains advisory-only.

### Verification

To audit handoff health in a project:

```bash
# 1. Show what PROGRESS.md currently says (this ALSO force-regenerates the
#    file from SQL — cli/mem.py:1494 rewrites it on every invocation)
/cc-mem progress

# 2. Show whether the SQL row has current data
/cc-mem sql "SELECT current_request, trigger_type, updated_at FROM progress"
```

`/cc-mem` resolves the CLI for both install layouts — see
[the anti-patch verification note](#verification) for the full resolution order
(`commands/cc-mem.md:100-111`; nested `<root>/cc_memory/cli/mem.py` for a
marketplace/dev checkout, flat `<root>/cli/mem.py` for the standalone installer
output, `cc_memory/ui/installer.py:72,77-91,389`). A hardcoded
`python ~/.claude/hooks/cc-memory/...` invocation is wrong under a marketplace
install, where that tree holds only `logs/`.

A healthy PROGRESS.md has:

- A non-empty `current_request` (set within turns 1-2 of the session).
- Non-empty `files_touched` after any edit-heavy turn.
- A recent `updated_at` (less than ~5 minutes old during active work).
- No surviving `.ccm/.pre_compact_attempt.json` (v2.4.2). PreCompact writes
  that marker at entry and removes it only on completion
  (`pre_compact.py:378-414`; written at `:583`, cleared at `:593,876,931`);
  a marker older than 10 minutes means the last compaction was KILLED before its
  save and its memories were lost — SessionStart surfaces it as
  `[WARNING: PreCompact … DID NOT FINISH …]` (`session_start.py:472-499`, age
  gate at `:484`). `.last_save.json` cannot show this: a timeout kill runs no
  `except` block and no `finally`, so that file still describes the PREVIOUS
  successful run.

---

## Plan contract

cc-memory's **live plan anchor**: a single `.ccm/PLAN.md` per project that
stays in sync with what's actually being worked on, so the AI doesn't
forget the plan as context grows or drift onto unrelated work. Introduced in
v2.2; the mandatory carryover gate landed in v2.4.0 and was tightened in v2.4.1.

### Why a separate file from PROGRESS.md

`PROGRESS.md` is the **cross-session handoff** document — what the next
Claude needs to know to pick up where the previous one left off. It's
overwritten at every PreCompact, patched at every Stop.

`PLAN.md` is the **task anchor** — what we're trying to accomplish *right
now*, with explicit step status. It outlives single turns and single
sessions. Mixing them would make PROGRESS.md too long and PLAN.md
unstable.

Both share the same SQLite database (`plan_active` and `progress` tables
respectively) so they cannot drift out of sync with their source of truth.
`write_plan_md` (`core/plan.py:817-867`) is a full rewrite from the row, and
the generated file carries a DO-NOT-EDIT banner naming the SQL table and the
three legitimate edit entries (`PLAN_MD_HEADER`, `core/prompts.py:136-144`).

### Lifecycle

```
                      ┌───────────────────────┐
                      │   ExitPlanMode call   │
                      │   (or `plan-set`)     │
                      └───────────┬───────────┘
                                  │
                                  ▼
              PostToolUse hook captures `plan` field
              → plan_active.raw = <markdown>
              → plan_active.needs_refine = 1
              → writes .ccm/.plan_raw.md
                                  │
                                  ▼  (next Stop hook turn)
              Stop REFUSES the turn ({"decision": "block"}, v2.11.0)
              → invoke @plan-refiner
                                  │
                                  ▼
              Main Claude spawns plan-refiner subagent (Haiku)
              → subagent reads .plan_raw.md
              → reads the CURRENT plan (plan-show / PLAN.md)
              → outputs JSON {goal, success_criteria, steps[], dispositions?}
                                  │
                                  ▼
              `/cc-mem plan-set --from-refiner` (stdin = JSON)
              → R610 carryover gate: REFUSES (exit 1) unless every unfinished
                step of the outgoing plan is carried or dispositioned
              → plan_active.structured = JSON, needs_refine = 0
                (one revision-checked write)
              → outgoing plan archived to .ccm/.plan_history/
                (only after that write succeeded)
              → write .ccm/PLAN.md
                                  │
                                  ▼
              ┌─── live work continues ─────────────┐
              │                                     │
              ▼                                     ▼
   PostToolUse: TodoWrite          PostToolUse: Edit/Write/...
   → sync_todos_to_steps()         → bump edits_since_last_guardian
   → rewrite PLAN.md               (sensitive tools bump by 20)
   (both no-op without a live plan row: post_tool_use.py:128,134;
    the todo sync also needs a schema-valid structured plan: core/plan.py:1346)
              │                                     │
              └─────────────────┬───────────────────┘
                                ▼
              Stop hook asks blocking_reasons() (guardian_verdict() inside)
              If turns≥8 OR edits≥12 (and no plan-check ran this turn):
                the turn is REFUSED (v2.11.0); once
                the escape budget is spent, a [cc-memory.plan] advisory is
                parked for the next UserPromptSubmit to print (v2.16.0)
                                ▼
              Main Claude spawns plan-guardian subagent (Haiku)
              → reads PLAN.md + PROGRESS.md + recent git activity
              → reports ALIGNMENT + DRIFT + NEXT ACTION (≤150 words)
                                ▼
              `/cc-mem plan-check` (resets counters, stamps the
                                    one-turn immunity)
                                ▼
              [continue, or `/cc-mem plan-replan` if drift severe]
```

Hooks never spawn subagents themselves — the Stop hook REFUSES the turn and
names the remedy (v2.11.0), and a spent escape budget parks the advisory for
the next UserPromptSubmit to print (v2.16.0). The turn counter is bumped on
every turn an active plan row exists, except a continuation Stop
(`stop_hook_active`, v2.16.0), and `core.plan.blocking_reasons` returns every
condition that must stop the turn, an unrefined plan first.

### Data model: `plan_active`

Single row per project. Schema (v4 migration, `core/db.py:220-233`, plus
the v7 / v9 / v10 columns below):

| Column                          | Type    | Purpose |
|---------------------------------|---------|---------|
| `project_id`                    | INTEGER | PK, FK → projects.id |
| `raw`                           | TEXT    | Verbatim plan-mode output (or user-pasted) |
| `structured`                    | TEXT    | JSON {goal, success_criteria, steps[], context, dispositions?, ...} |
| `active_step`                   | INTEGER | id of the step currently in progress |
| `edits_since_last_guardian`     | INTEGER | Drift counter (incremented by Edit/Write/MultiEdit/NotebookEdit — `hooks/post_tool_use.py:133-135`; +20 for a sensitive Bash call, `:142-144`) |
| `turns_since_last_guardian`     | INTEGER | Drift counter (incremented by Stop) |
| `last_guardian_at`              | TEXT    | ISO timestamp of last guardian check |
| `last_refined_at`               | TEXT    | ISO timestamp of last refine |
| `needs_refine`                  | INTEGER | 1 = raw is fresh but structured is stale |
| `created_at`, `updated_at`      | TEXT    | Standard timestamps |
| `revision`                      | INTEGER | v7 (`v7_plan_revision`): optimistic-concurrency counter, bumped by every UPDATE. `update_plan_if_revision` (`core/db.py:3320-3345`) writes only while it still holds the value read |
| `turns_total`                   | INTEGER | v9 (`v9_plan_turns_total`): monotonic turn clock, reset by nothing. `bump_plan_turn_counter` (`core/db.py:3380-3397`) bumps it with `turns_since_last_guardian`; directive idleness is measured against it |
| `guardian_checked_at_turn`      | INTEGER | v10 (`v10_plan_guardian_checked_at_turn`, DEFAULT -1): `turns_total` when `/cc-mem plan-check` last recorded a check. `reset_plan_guardian_counters` stamps it; it grants the one-turn immunity |

### Structured plan JSON schema

```json
{
  "version": 1,
  "goal": "Implement JWT-based auth for the dashboard",
  "success_criteria": [
    "All routes return 401 without a token",
    "Token refresh works without re-login",
    "Tests in tests/test_auth.py pass"
  ],
  "steps": [
    {"id": 1, "title": "Wire up token refresh",   "status": "done",        "notes": ""},
    {"id": 2, "title": "Add CSRF protection",     "status": "in_progress", "notes": "blocked on framework choice"},
    {"id": 3, "title": "Write integration tests", "status": "pending",     "notes": ""}
  ],
  "context": "Chose JWT over sessions for horizontal scaling.",
  "dispositions": [
    {"old_title": "Wire up token refresh",
     "action": "carried",
     "reason": "no evidence it shipped; re-listed as step 2"}
  ],
  "refined_at": "2026-05-25T14:30:00",
  "refined_by": "plan-refiner"
}
```

Valid `status` values: `pending`, `in_progress`, `done`, `blocked`, `skipped`
(`_VALID_STATUSES`, `core/plan.py:114`). `normalize_structured` (`core/plan.py:156-240`) is
defensive: it tolerates common LLM status aliases (`todo`→`pending`,
`wip`/`doing`→`in_progress`, `complete`/`completed`→`done`), drops step entries
with no title, and renumbers missing `id`s from their position.
`is_valid_structured` (`:137-153`) requires a non-empty `goal` and ≥1 well-formed
step — anything less is rejected by `apply_refined_plan` with
`"refined plan does not satisfy schema (needs goal + ≥1 step)"` (`:1241`).
`goal` and `context` are TEXT by one rule (v2.14.0): a string as-is, a list
of strings joined, anything else refused (`goal`) or dropped (`context`) — a
list-valued `goal` used to be stored as its Python repr (`"['list goal']"`)
and pass the check above. The `success_criteria` advisory that follows a
replacement judges the plan that was WRITTEN (the normalised `result`), not
the raw payload: a non-list value is dropped on the way in, and reading it
back used to raise `TypeError` after `[OK] Plan stored` had printed, with
the identical retry then refused by the carryover gate.

`dispositions` is optional and only meaningful when this plan REPLACES another
one. Valid `action` values: `done`, `dropped`, `merged`, `carried`; `reason`
must be non-empty (`core/plan.py:906,1039-1059`). It is preserved in the stored
plan for audit (`core/plan.py:205-211`).

### Sync algorithm (TodoWrite ↔ steps)

When `TodoWrite` is observed, `core.plan.sync_todos_to_steps`
(`core/plan.py:290-363`, matcher at `:245-276`):

1. For each todo, compute Jaccard similarity over `core.textsim.shingle_set`
   shingles (trigrams for non-CJK, bigrams for CJK runs) to every step's
   title.
2. Pick the best-matching step IF similarity ≥ `MATCH_THRESHOLD` (0.35,
   `core/plan.py:101`).
3. Update the step's status from the todo's status, using
   (`_TODO_TO_STEP_STATUS`, `core/plan.py:280-287`):
   - `completed` → `done`
   - `in_progress` → `in_progress`
   - `pending` → `pending`
   - `cancelled`/`canceled` → `skipped`
   - `blocked` → `blocked`
4. Steps already `done` never regress (a stray `pending` todo doesn't undo it)
   (`:318-319`).
5. Unmatched todos are counted as drift signal (todo content has no
   corresponding plan step) and returned as `n_unmatched`.
6. Matches are applied highest-similarity-first, one per step, so duplicate
   todos can't fight over the same step (`:308-313`). The first step a todo
   moves to `in_progress` becomes `active_step`; failing that, a step already
   `in_progress` keeps it; if none is, the first `pending` step is
   (`:339-356`).

The whole path is mechanical — no LLM. `apply_todowrite_sync`
(`core/plan.py:1338-1379`) persists the updated plan and rewrites PLAN.md, but
returns `{"skipped": "no_active_plan"}` without touching anything if there is no
row or the stored `structured` is not schema-valid (`:1346-1347`).

### Carryover gate (R610, mandatory since v2.4.0)

`plan_active` is a SINGLE slot, so replacing a plan is the one moment staged
work can silently vanish. This was a real, documented loss (the SELF-ITER S1-S3
sink: ratified follow-up phases that never re-entered any plan and were gone the
moment the next round's plan overwrote the slot — `core/plan.py:870-885`). Both
doors into that slot are gated, and there is deliberately **no force flag**
(`core/plan.py:882-883`, restated inside the error text at `:1295`): a drop
without a recorded reason is exactly the failure mode this gate exists to kill.
`plan-set` accordingly accepts only `--raw / --raw-file / --from-refiner`
(`cli/mem.py`, `cmd_plan_set`) — there is nothing to pass to bypass it.

#### Door 1 — REPLACE (`/cc-mem plan-set --from-refiner` → `core.plan.apply_refined_plan`)

`check_carryover(old_structured, new_plan)` (`core/plan.py:943-1060`) collects
the outgoing plan's unfinished steps — status in `pending | in_progress |
blocked` (`_UNFINISHED_STATUSES`, `:905`; selector `unfinished_steps` at
`:921-927`) — and requires each one to be either

  (a) **auto-carried**: shingle-Jaccard at or above `_carryover_bar` — 0.5
      (`CARRYOVER_MATCH_THRESHOLD`) for non-CJK titles, 2/3
      (`CARRYOVER_MATCH_THRESHOLD_CJK`) when either title contains a CJK run,
      because the CJK bigram substrate that HELPS the merge-side writer
      LOOSENS a gate whose false match silently drops a step (measured: 98 of
      325 one-character CJK substitutions flipped from FLAGGED to
      auto-carried, including 三十秒 vs 六十秒 — opposite facts) —
      against a new step's bare `title` OR its `title + notes` (both are
      candidates since v2.4.1, `:954-984` — comparing against `title+notes`
      alone let a long notes field dilute an identical title below the
      threshold, found on the gate's second real replacement, R610; the
      `title+notes` candidate stays so a step folded into another step's notes
      still carries). Since v2.8.0 only UNFINISHED new steps are carry
      targets (a step born `done`/`skipped` is a retirement, not a carry),
      and each new step is CONSUMED by the one old step it carries
      (`_consume_carry`, `:986-999`) — several old steps folded into one new
      step need `merged` dispositions, or
  (b) **dispositioned**: a top-level `"dispositions"` entry whose `old_title`
      matches at the same `_carryover_bar` (0.5, or 2/3 for CJK), with
      `action` in `done | dropped | merged | carried` and a NON-EMPTY `reason`
      — `detail` is accepted as a synonym for `reason` (`:1001-1059`, synonym
      at `:1039`). Each entry is consumed by the one step it accounts for, and
      a `carried` entry must name a step some string of the new plan covers.

The dispositions are read from the **RAW refiner dict**, before normalisation
(`apply_refined_plan` passes `structured`, not `normalised`, at `:1283-1285`;
rationale in the `check_carryover` docstring at `:946-948`): the schema stays
additive, so an older refiner's output still works on plans with no unfinished
steps.

Any violation raises `ValueError` (`core/plan.py:1286-1295`). `plan-set
--from-refiner` catches it, prints `[FAIL] refined plan rejected: …` and exits 1
(`cli/mem.py`, `cmd_plan_set`). Nothing is written — the old plan stays exactly
as it was.

##### What the gate does NOT cover — the `success_criteria` advisory (v2.5.6)

The gate's charter is "换计划不许丢步骤": it reads `steps` and nothing else.
`success_criteria` sits outside it, and on 2026-08-05 that showed: a real
replacement passed the steps gate cleanly while **two of ten criteria
evaporated**, one an achieved-but-never-recorded release gate. `context`
likewise.

`unmatched_criteria(old_structured, new_plan)` (appended at the **end** of
`core/plan.py` on purpose — inserting it beside `check_carryover` would have
rotted ~60 line citations in these docs) returns every outgoing criterion whose
best shingle-Jaccard against the replacement's `success_criteria` **plus its
`goal` and `context`** is below the same `_carryover_bar` (0.5, or 2/3 for
CJK). A
criterion folded into the new context counts as carried: lossy survival is
still survival, and flagging it would train the reader to ignore the advisory.

This is deliberately **not** a second refusal. Criteria get reworded, merged,
translated and retired-because-achieved; an EN plan replaced by a ZH one
auto-carries nothing at all, so a hard gate here would make ordinary plan
evolution impossible. `cmd_plan_set` snapshots the outgoing plan *before*
`apply_refined_plan` (afterwards it exists only in `.ccm/.plan_history/`) and
prints:

```
[!] carryover advisory — 2 of 10 previous success_criteria have no close match
    in the replacement.
    The R610 gate covers `steps`, so these did not block the write. Retiring a
    criterion is fine; losing one silently is not. Confirm each was deliberate:
      - no XXXXXX placeholder survives into a shipped string
      - all seven machine-breaking defects are fixed and re-verified
    `context` is free text and is NOT compared at all — re-read it yourself.
    The outgoing plan is archived under .ccm/.plan_history/.
```

The advisory names its own blind spot in its last line: `context` is prose and
is never compared. Pinned by `tests/test_plan_carryover.py` §7 (core result,
context-fold suppression, and that the CLI actually prints it — a core function
nobody surfaces is the same silence with extra steps).

A refusal looks like this to the user:

```
[FAIL] refined plan rejected: carryover gate REFUSED — the outgoing plan still has
unfinished steps not accounted for in the replacement:
  - step #4 'Add CSRF protection' — not in the new plan and no disposition
  - step #6 'Write integration tests' — disposition has no reason (a drop without
    a recorded reason is the exact failure mode this gate kills)
Every unfinished step must either appear in the new plan's steps (auto-carry by
title similarity) or be listed in the new JSON's top-level "dispositions":
[{"old_title": ..., "action": "done|dropped|merged|carried", "reason": ...}].
There is no force flag by design.
```

The four violation shapes, verbatim from `core/plan.py:1028-1059`:

| Condition | Message |
|-----------|---------|
| No similar new step and no matching disposition | `step #N '<title>' — not in the new plan and no disposition` |
| Disposition present, `action` not in the enum | `step #N '<title>' — disposition action '<x>' not in ('done', 'dropped', 'merged', 'carried')` |
| Disposition `carried`, but no step string of the new plan covers the title | `step #N '<title>' — disposition claims 'carried' but no step in the new plan covers it` |
| Disposition present, `reason` empty | `step #N '<title>' — disposition has no reason (a drop without a recorded reason is the exact failure mode this gate kills)` |

**How to resolve one.** Do not try to route around it; there is no route. Pick,
per named step:

- The step is still real → add it to the new plan's `steps` as an UNFINISHED
  step (a title over the carryover bar auto-carries, but each new step
  carries only one old step, and a step listed as `done`/`skipped` carries
  nothing).
- The step actually shipped → add
  `{"old_title": "<exact outgoing title>", "action": "done", "reason": "<evidence — commit, file:line, test>"}`.
  The refiner is instructed never to claim `done` without evidence in the raw
  document or the current PLAN.md (`agents/plan-refiner.md:79-82`).
- The step is being abandoned → `"action": "dropped"` with the reason it is no
  longer wanted.
- The step was folded into another one → `"action": "merged"` with the absorbing
  step named in the reason.
- Unknown → `"action": "carried"` **and** re-list it in `steps`. This is the
  refiner's mandated default (`agents/plan-refiner.md:79-82`).

Then re-pipe the JSON through `/cc-mem plan-set --from-refiner`.

#### Door 2 — CLEAR (`/cc-mem plan-clear`)

`cmd_plan_clear` (`cli/mem.py:1983-2013`) refuses with exit 1 when
`unfinished_steps(row["structured"])` is non-empty and no `--reason` was given
(`:1918-1928`):

```
[FAIL] carryover gate: the active plan still has 2 unfinished step(s):
    - #4 Add CSRF protection
    - #6 Write integration tests
  Clearing would silently sink them. Re-run with --reason "<why these steps are
  being dropped>" -- the reason is recorded in .ccm/.plan_history/.
```

Resolve by re-running with `--reason "<why>"`. The reason is not decoration —
it is written into the archive payload. Only after the gate passes does the
command archive, `db.clear_plan_active(pid)`, and delete `.ccm/PLAN.md` +
`.ccm/.plan_raw.md` (`cli/mem.py:2006`).

#### Backstop — append-only plan history

Every outgoing plan — even a cleanly-dispositioned one — is archived by
`archive_plan` (`core/plan.py:1068-1134`) to

```
.ccm/.plan_history/plan_<YYYYmmddTHHMMSS>_<ms>[-n]_<replace|clear|recapture>.json
```

— millisecond stem, claimed with `O_CREAT | O_EXCL` and a `-n` suffix on a
collision, so sequential or concurrent replacements never overwrite one
another (`:1094-1119`) — with `archived_at`, `event`, `reason`, the
`structured` form, the `raw` text and `active_step` (`:1084-1091`). Called by
`apply_refined_plan` at `core/plan.py:1319,1325` (replace, no reason string,
after the revision-checked write succeeded); by `capture_exit_plan_mode` at
`core/plan.py:1179` (recapture: a new ExitPlanMode replaced a raw plan before
it was refined); and by `cmd_plan_clear` in `cli/mem.py` (clear, with the
user's `--reason`). Rows
with neither `structured` nor a non-blank `raw` are skipped (`:1075-1076`).

An archive-write failure is **non-blocking**: it logs
`plan history archive failed (<err>) — proceeding; the carryover gate already
enforced accounting` through `_log.warn` — never stderr, since PostToolUse
reaches this function on a recapture — and returns `None`
(`core/plan.py:1120-1134`). The reasoning is explicit in the code: the gate's
dispositions are the primary anti-loss guarantee, so blocking every plan
operation on an archive-disk hiccup would turn a backstop into a
denial-of-service on planning.

### Nudge thresholds

The defaults are the module constants `GUARDIAN_TURN_THRESHOLD = 8`,
`GUARDIAN_EDIT_THRESHOLD = 12` and `DIRECTIVE_IDLE_TURNS = 25` in
`core/plan.py` — ONE spelling each since v2.16.0; `guardian_verdict` reads the
first two and the Stop hook reads `blocking_reasons`, which reads
`guardian_verdict` with no overrides (`hooks/stop.py`). There is NO
`config.json` key for these — change the constants, or pass explicit kwargs.
The `+20` sensitive-call bump is likewise hardcoded (`hooks/post_tool_use.py`):

| Trigger                                  | Threshold      | What gets emitted |
|------------------------------------------|----------------|-------------------|
| `turns_since_last_guardian` reaches      | 8 (default)    | Stop **refusal** (`plan-drift`) |
| `edits_since_last_guardian` reaches      | 12 (default)   | Stop **refusal** (`plan-drift`) |
| Sensitive bash tool detected             | n/a (immediate via +20 bump) | Stop **refusal** (`plan-drift`) at the end of the SAME turn — PostToolUse bumps before that turn's Stop evaluates |
| `needs_refine = 1`                       | n/a (immediate) | Stop **refusal** (`plan-unrefined`) |
| An active directive idle past its threshold | 25 turns    | Stop **refusal** (`directive-idle:<slug>`) |

`guardian_verdict` answers `reason="no_active_plan"` without a schema-valid
plan and `"needs_refine_first"` while a raw plan is awaiting refinement, so the
two conditions never collide. It also grants the **v10 one-turn immunity**
(`checked_this_turn`, `reason="checked_this_turn"`): when
`turns_total == guardian_checked_at_turn + 1` — `/cc-mem plan-check` ran
during this very turn — neither drift threshold refuses, because PostToolUse
has already counted the turn's edits and a single sensitive call clears 12 on
its own, so the remedy the refusal names could otherwise never converge. Drift
on the next turn is refused normally. (`should_nudge_guardian`, its tuple view, had no
caller but the tests and was deleted in v2.16.0.)

#### The Stop hook can refuse the turn (v2.11.0)

**This section said the opposite until v2.11.0, and the sentence outlived the
behaviour by a release.** What used to be true: the hook emitted only a soft
advisory status line, rate-limited to once per five turns — which is precisely
how a raw plan sat unrefined indefinitely while `PLAN.md`, `plan-status` and
the drift guardian all answered from the *previous* plan.

What is true now: `core.plan.blocking_reasons` returns the conditions that must
stop a turn, and `hooks/stop.py:_emit_block` writes
`{"decision": "block", "reason": …}` to stdout and exits 0. Six properties
are load-bearing and a change must not break any of them (this line said
"three" while the list below held four — the count is now maintained with the
list):

1. **The escape budget always releases — and it is per EPISODE.** After
   `_BLOCK_MAX_CONSECUTIVE` refusals of the *same condition set* the hook
   degrades to a loud advisory, and `_block_attempt` keys the counter by a
   digest of the condition keys, so fixing one problem never spends the next
   one's budget. If the attempt count cannot be persisted at all, the hook
   **advises instead of blocking** — an unbreakable block is worse than no
   block. A Stop that is allowed to close ends the streak (`_block_reset`,
   v2.14.0): the next refusal of any condition set starts at attempt 1. Until
   then the count survived the resolving Stop, so a condition that returned —
   `plan-drift` does, every 8 turns — resumed where it had stopped, and after
   three resolved refusals a session had no enforcement left at all.
   The advisory printed on the turn the budget is spent is a render path too
   (v2.14.0): the refusal keys carry a directive slug, which
   `upsert_directive` never cleans, and a stored `</system-reminder>` reached
   the model live — the advisory and every one-line slot of the refusal
   document (`[key]` / `what` / `fix`) go through `neutralize_inline`, so a
   CR/LF in a slug cannot forge a second entry either.
2. **A refusal writes a JSON document to stdout and nothing else.**
   `{"decision": …}` preceded by prose is not JSON, and a harness that cannot
   parse it sees no decision — which silently restores the advisory this
   release exists to end. Since v2.16.0 a Stop that may close prints nothing
   for the model (its stdout never reached the model; the status line is
   logged), and the advisory a spent budget degrades to is parked on the
   session's block marker for the next `UserPromptSubmit` to print. Since
   v2.17.0 the one object may also carry a `systemMessage` — the user's line
   for what this turn did (`core.announce.HookOutput`), never sent to the
   model — and a Stop that may close prints an object with that field alone,
   or nothing. It is still one JSON object and nothing else.
3. **Only a LIVE plan is enforced.** `clear_plan_active` keeps a tombstone row
   (that is what keeps `revision` monotonic across clears), so the hook tests
   for non-empty `raw`/`structured` rather than for the row's existence. A
   project with no plan is never enforced, which is what makes opting in the
   thing that turns enforcement on.
4. **Directive idleness is measured on a MONOTONIC clock.** `turns_idle` is
   `plan_active.turns_total - directives.turns_at_touch` (both v9, both only
   ever incremented). It must NEVER be measured against
   `turns_since_last_guardian`: `/cc-mem plan-check` and every plan replacement
   zero that counter, so a directive genuinely untouched for thirty turns looked
   freshly attended to the moment anybody ran a guardian check — the ledger
   forgiving exactly the neglect it exists to surface, and doing it silently,
   because "no directive is idle" is indistinguishable from "the ledger is
   working". Two earlier shapes failed here and both looked right: v2.11.0
   stamped every active directive with the project counter (so a directive
   recorded seconds ago blocked the turn), and v2.11.1's "touched since the
   guardian window opened?" guard fixed that while inheriting the reset problem
   from the counter it still read. A resettable counter cannot measure elapsed
   neglect; the fix is a clock that never resets, not a cleverer comparison
   against one that does.

   The stamp is written by `db.upsert_directive`, `db.edit_directive` and
   `db.set_directive_status` **inside their own `BEGIN IMMEDIATE`**, read from
   the database rather than supplied by the caller. Do not push it out to
   callers: each would have to know that idleness is counted in plan turns, and
   the one that forgot would write a row that can never be seen as idle. A
   status change stamps too — a reopened directive would otherwise be instantly
   "idle" by however many turns passed while it was closed.

5. **Idle enforcement skips what cannot be worked (v2.12.0).** Two shapes,
   both from the Autoshop field report, where the only way to silence the
   block was re-stating the directive — which inflated `times_stated`, the
   ledger's one importance signal:

   - **`status = 'blocked'`** parks a directive that is waiting on the *user*
     (material to deliver, a decision to make). The idle scan reads
     `status='active'` rows only, so a parked directive accrues nothing;
     `/cc-mem directive-edit <slug> --status active` un-parks it. Blocked is
     not closed: `directive-close` and its evidence gate are untouched, and
     `directive-edit --status` accepts only `active`/`blocked` so the edit
     door cannot bypass that gate.
   - **`kind = 'constraint'`** marks a standing PROHIBITION — "never commit
     the token" — with no recordable positive action by construction. Its
     success is that nothing happens; it is enforced by being injected, never
     by being "worked", so `core.plan.blocking_reasons` skips the kind
     entirely. The skip lives in `blocking_reasons` (the policy point), not
     in the idle scan — one place, or the two drift.

     **"Enforced by being injected" was a claim without a mechanism until
     v2.12.2.** The CLI listed the ledger and the Stop hook counted its
     idleness, and no code path put a directive in front of the model:
     README § *Before and after* seeded a constraint and measured it reaching
     the session zero times. Now it reaches the model on both routes — as the
     FIRST layer of the SessionStart injection (`session_start._build_directives_layer`,
     constraints first, then most-repeated first, one neutralised line per
     row, an over-budget row skipped rather than the layer) and a
     `## Standing directives` section of PLAN.md (`plan._render_directives_
     section`, rendered even when there is no plan, because the ledger
     outlives the plan and the guardian reads PLAN.md). The inject manifest
     records `directive_slugs`, so `/cc-mem inject-show` can say which ones
     reached the model. Gates: `tests/test_directive_enforcement.py` §7 and
     `falsify --case r12directiveinject` / `r12directiveplan`.

6. **An edit is not a statement.** `times_stated` is the importance signal
   and `directive-list` sorts by it, so the ONLY path that may bump it is
   `directive-add` (a genuine re-statement). `db.edit_directive` corrects
   `demand`/`quote`/`kind`/`status` without touching the count or
   `last_seen_at`, and **refuses to create** (an edit door that creates is a
   second upsert with divergent defaults). Measured need: nine reference
   repairs through `directive-add` inflated nine counts, and the most-EDITED
   directives outranked the most-DEMANDED ones.

Kill switch: `CC_MEMORY_PLAN_ENFORCE=0` (`core.plan.enforcement_enabled`).
`/cc-mem plan-check` RECORDS a guardian check the caller has just run (the
`plan-guardian` subagent first, then this command): it refuses with no side
effect while a raw plan awaits refinement, otherwise refreshes PLAN.md, resets
the counters and stamps the one-turn immunity (`cmd_plan_check`,
`cli/mem.py:2034-2085`).

Stored directive text is escaped on the way in (`db.upsert_directive` →
`clean_for_storage`) **and** on the way out (`render_block_reason` →
`neutralize_document`). The block `reason` is fed back to Claude as a decision,
which makes it a higher-authority channel than PROGRESS.md — a directive whose
`demand` could forge a `<system-reminder>` reached the model verbatim before
both halves were in place.

#### Directives reference plan steps by TITLE, never by number (v2.12.0)

A directive outlives every plan; a step id is assigned by position and dies
with the plan that assigned it. Text like "先做步骤 12" pins a long-lived row
to a short-lived coordinate, and the R610 gate cannot help: it guarantees no
*step* is lost across a replacement, and says nothing about text in another
table that points at one. Measured in the Autoshop project (2026-08-25), two
replans (23 → 12 → 14 steps) left **11 dead references** (step numbers that
no longer exist) and **4 silently retargeted ones** — references that still
resolve, read correctly, and point at the wrong work, which is strictly more
dangerous than a dead one.

The rule is lexical, so the machinery is advisory, not a gate:

- **Write time** — `directive-add` and `directive-edit` warn when the text
  matches an ordinal step reference (`core/plan.py:_STEP_REF_RE` — `步骤 N`,
  `step #N`, bare `#N`), while the author can still switch to the title.
- **Replacement time** — `/cc-mem plan-set --from-refiner` runs
  `core.plan.stale_directive_step_refs` over every ACTIVE directive against
  the outgoing and incoming step tables, and names each finding as `dead` or
  `retargeted` (title carry judged at the carryover gate's own bar,
  `_carried`). Advisory by design: the rot lives in the ledger, and refusing
  the *plan* over it would hold the fix hostage. The repair path it prints is
  `directive-edit` — the no-count-bump door, so nine repairs no longer
  reorder the ledger.

### Subagent contracts

- **`plan-refiner`** (`agents/plan-refiner.md`): One-shot raw→structured
  conversion. Tools: Read, Grep, Bash; model `haiku` (`:4-5`). Output: JSON on
  stdout, nothing else — it must parse with `json.loads()` directly, no fences,
  no commentary (`:25-26`, `:84`). Its normalisation rules: statuses default to
  `pending` unless the raw text marks otherwise; steps are imperative phrases
  with leading numbering stripped; near-duplicate steps collapse; plan-mode
  meta-chatter is dropped; success criteria must be testable; `context` carries
  only durable why-this-matters information; between 1 and 12 steps (`:45-60`).
  Since v2.4.0 it must ALSO read the current plan (`plan-show` / `PLAN.md`) and
  emit `dispositions` for any unfinished step it does not carry — the storage
  layer refuses the JSON otherwise (`agents/plan-refiner.md:61-82`).
- **`plan-guardian`** (`agents/plan-guardian.md`): Drift check.
  Tools: Read, Grep, Bash (read-only operations only); model `haiku` (`:4-5`).
  Output: a fixed report block of ≤150 words — `ACTIVE STEP / ALIGNMENT /
  EVIDENCE / DRIFT / NEXT ACTION` (`:24-35`). It reads PLAN.md then PROGRESS.md,
  may verify claims with Grep/Bash against the working tree, and calibrates:
  small goal-serving detours are `on-track`, genuinely off-plan work is
  `drifting`, a plan that no longer matches reality is `replan-needed`. It never
  edits, never pushes, and reports `replan-needed` and stops if PLAN.md is
  missing or invalid (`:37-53`).

Both default to the `haiku` model — they're focused, low-context tasks. Both are
shipped inside the plugin's `agents/` directory so they resolve under both
marketplace and standalone installs.

### CLI surface

```bash
/cc-mem plan-status              # counters + freshness summary (no LLM)
/cc-mem plan-show                # regen + print PLAN.md
/cc-mem plan-set --raw '<text>'  # store raw, mark needs_refine
/cc-mem plan-set --raw-file FILE # same, from a file
/cc-mem plan-set --from-refiner  # store structured JSON from stdin
                                 # → R610 carryover gate; exits 1 on refusal
/cc-mem plan-check               # RECORD a guardian check just run (resets counters,
                                 # stamps the one-turn immunity; refuses while a
                                 # raw plan awaits refinement)
/cc-mem plan-replan              # re-arm needs_refine on stored raw
/cc-mem plan-clear               # drop the plan + delete PLAN.md.
                                 # Archives to .ccm/.plan_history/ first, and
                                 # REFUSES (exit 1) when unfinished steps exist
                                 # unless --reason "<why>" is given (v2.4.0).
/cc-mem directive-list [--status S] [--json|--full]   # the ledger, most-repeated first
/cc-mem directive-add <slug> [--quote Q] [--demand D] [--kind K] [--times N]
                                 # record; re-adding bumps times_stated
/cc-mem directive-edit <slug> [--demand D] [--quote Q] [--kind K] [--status active|blocked]
                                 # correct without bumping; never creates
/cc-mem directive-close <slug> --evidence "<checkable>" [--status done|superseded|dropped]
```

Handlers: `cli/mem.py:1678-1683` (show), `:1694-1761` (status), `:1764-1904` (set),
`:1907-1937` (clear), `:1940-1955` (replan), `:1958-2009` (check),
`:2012-2041` / `:2062-2087` / `:2090-2126` / `:2129-2145` (directive-list / -add
/ -edit / -close); parser wiring at `:2808-2887`, dispatch at `:3074-3080`. `plan-status` distinguishes three
states: no row at all, a raw-but-unrefined plan (prints the raw length and tells
you to invoke `@plan-refiner`), and a refined plan (goal, N/M done, active step,
last refine, last guardian check, both counters). `plan-replan` fails with exit 1
if no raw text is stored (`:1945-1947`).

### Sensitive-tool list

`core.plan.is_sensitive_tool_call` (`core/plan.py:1465-1488`) flags these Bash
patterns — a case-insensitive regex (`_SENSITIVE_CMD_RE`, `:1460-1462`) on the
`command` input, `Bash` tool only, ANCHORED at a command position: the start
of the command or just after `;`, `&&`, `||`, `|`, `(` or a newline,
optionally behind `sudo` / `env VAR=val` prefixes, so `cd x && git push`
counts and `grep "git push" docs/` does not — for an immediate guardian-nudge
bump (+20 edits):

- `git push`, `git push -f`, `git push --force`
- `rm -rf`, `drop table`, `drop database`
- `npm publish`, `cargo publish`, `pypi-upload`, `twine upload`
- `kubectl apply`, `terraform apply`, `ansible-playbook`

The semantics of the +20 are stated in `hooks/post_tool_use.py`: "this single act
carries the same drift risk as ~20 ordinary edits" — 20 clears the edit
threshold of 12 on its own, so the Stop that ends the same turn REFUSES it
(`plan-drift`) unless a guardian check was recorded during that turn.
cc-memory does NOT block the Bash call itself — PostToolUse runs after it —
it refuses the turn's close (`hooks/post_tool_use.py:137-144`). The bump, like
the ordinary edit bump, is a no-op when there is no live plan row.

Extend the list in `cc_memory/core/plan.py:is_sensitive_tool_call` as needed.
