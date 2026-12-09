#!/usr/bin/env python3
"""
SessionStart hook — forced-handoff injection point.

Fires on every new session (startup, resume, post-compaction). Three jobs:

  1. INJECT layered context (the directive ledger first, then topics,
     critical memories, recent timeline, the PROGRESS digest, footer).
     The START REASON picks the shape (v2.16.0,
     B4; `_injection_mode`): a fresh window gets every layer and the ack
     demand; a post-compaction window gets every layer and the reminder
     but no ack demand; a resumed or forked session — whose startup
     injection is still in the conversation — gets the standing directives
     and nothing else, and rewrites nothing.

  2. EMIT A FORCED <system-reminder> directing Claude to Read PROGRESS.md
     BEFORE responding — the ONE file the handshake demands since v2.16.0
     (MEMORY.md's facts already ride the layers above). This is the
     hook-level enforcement of the handoff contract
     (see docs/CONTRACTS.md#handoff-contract).

  3. Best-effort RETROACTIVE SAVE — if previous JSONL transcripts were
     never compacted, extract memories from them now via Haiku. Since
     v2.16.0 the extraction runs in a DETACHED worker (`session_start.py
     --retro <cwd> <session_id>`, spawned by _maybe_spawn_retro only when a
     stat()-only scan finds a candidate), so the 15 s hook never waits on
     the model.

Stdout: injected context (Claude reads it as additional system input) —
plain text, or, when `core.announce` has a line for the user (v2.17.0), one
JSON object carrying the same text as `additionalContext` beside a
`systemMessage`. Stderr: suppressed (file log only).
"""
import json
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

# Captured as early as possible: this is the reference instant for the hook's
# wall-clock budget (see _RETRO_DEADLINE_S). Taken before the package imports
# below so their cost is charged against the budget, not hidden from it.
_HOOK_T0 = time.monotonic()

_HERE = Path(__file__).resolve().parent
_PKG_ROOT = _HERE.parent
sys.path.insert(0, str(_PKG_ROOT))

# Force UTF-8 on stdio BEFORE injecting context; the injected text can hold
# arbitrary unicode (emoji in MEMORY.md, ↻ in status, math symbols), and
# Windows gbk default would crash the hook on first print().
from core.encoding_setup import enable_utf8_io
enable_utf8_io()

from core.db import MemoryDB
from core.layout import DB_FILENAME, MEMORY_DIRNAME, memory_dir as resolve_memory_dir
from core.atomic import write_atomic
# The user-visible line per act (v2.17.0): what this start injected, what
# the compaction before it saved, what a background run did since.
from core.announce import (RETRO_STATUS, STATUS_LINE, HookOutput, inject_line,
                           oversize_line, record_status, resume_line,
                           take_unannounced, trim_line)
from core.extractor import (_DEFAULT_TAIL_BYTES, find_transcript_dir,
                            load_transcript_window)
from core.logger import get_logger
# Shared entry ladder (v2.10.0): stdin parsing + the opt-out→anchor gate,
# once, in hooks/_entry.py — six hand-rolled copies is how guard drift
# between hooks kept becoming shipped defects.
from hooks._entry import parse_payload, resolve_project, spawn_detached
from core.privacy import (neutralize_document, neutralize_inline,
                          neutralize_markers)
from core.progress import (ACK_TEMPLATE, MIN_USEFUL_BODY, clip_text,
                           render_progress_digest, truncate_block,
                           water_level, write_progress_md)
from core.prompts import (FALLBACK_SUMMARY_PREFIX, HANDSHAKE_ACK_LEAD,
                          HANDSHAKE_LEAD, HANDSHAKE_READ_STEP, HANDSHAKE_TITLE,
                          HANDSHAKE_WHY, RESUME_NOTE, RESUME_PROTOCOL_HEAD,
                          RESUME_PROTOCOL_STEPS, RESUME_TRIGGER_LINES,
                          DIRECTIVES_OMITTED_NOTE, TOPICS_OMITTED_NOTE,
                          TRIM_NOTE)
from llm.memory_writer import upsert_batch

_log = get_logger("session_start")


# ── Layered context injection ──────────────────────────────────────────────
_DEFAULT_BUDGET = 16000  # ~4000 tokens at 4 chars/token

_LAYER_BUDGETS = {
    # v2.12.2: the user-intent ledger gets a share and goes FIRST. Through
    # v2.12.1 NOTHING injected it — the docs said a `constraint` directive "is
    # enforced by being injected", and the README's before/after demo seeded
    # one and measured it reaching the model zero times. Its share is taken
    # from topics (0.30 → 0.25) and timeline (0.20 → 0.15); the six shares
    # still sum to 1.0.
    # v2.16.0 (B1): the PROGRESS layer is a §1–§4 DIGEST of the row rather
    # than the whole file, so its share drops (0.25 → 0.15) and the two
    # memory layers grow (critical 0.15 → 0.20, timeline 0.15 → 0.20). The
    # six shares still sum to 1.0.
    "directives": 0.10,
    "topics":   0.25,
    "critical": 0.20,
    "timeline": 0.20,
    "progress": 0.15,
    "footer":   0.10,
}

# The ceiling on what `build_context` returns (v2.17.0), measured on the
# FINAL string: frame, every layer and the forced reminder. Claude Code caps a
# hook's `additionalContext` and its plain stdout at 10 000 characters, with
# no setting to raise it (code.claude.com/docs/en/hooks, "capped at 10,000
# characters"; `core.announce.CONTEXT_CAP_CHARS`). Over it the model gets a
# file path and a 2 000-character preview — and the forced reminder, appended
# LAST, is exactly what the preview loses. Measured on a real project before
# this existed: 13 252 characters, so the model saw the first 2 000 and no
# handshake. 500 below the cap is room for the two lines main() puts around
# the injection (the start line, ~50 characters plus a directory name, and
# the `[cc-memory OK]` line, ~130).
#
# `_DEFAULT_BUDGET` is NOT this number. It is the allocation the shares above
# divide, and the shares keep one layer from starving another; lowering it to
# the ceiling would cut the layers that are never trimmed (the ledger's 0.10
# share would fall to 950 characters, where the same project's ledger is
# 1 577). The shares bound each layer; `_fit_to_ceiling` bounds the total.
_INJECTION_CEILING = 9_500

# What `_fit_to_ceiling` may drop, least informative first. A topic whose
# summary is the no-model fallback states no fact (`FALLBACK_SUMMARY_PREFIX`;
# it is not even counted as covering its rows), so it goes before any memory;
# then the timeline, oldest row first; then real topic summaries, least
# useful first (`_rank_topics`); then the critical layer, least important first. The directive
# ledger, the PROGRESS digest (request, status, todos, plan), the footer, the
# frame and the forced reminder are never dropped.
_TRIM_FALLBACK_TOPIC, _TRIM_TIMELINE, _TRIM_TOPIC, _TRIM_CRITICAL = range(4)

# Longest topic NAME rendered into a layer. Names are LLM-derived and also
# model-supplied through the `memory_add` MCP tool, so nothing else bounds
# them; one 10,000-character name used to empty the whole topics layer.
_MAX_TOPIC_NAME = 80

# Per-item caps under each layer's share (Unreleased, N1/N2/N5; the routine is
# `core.progress.water_level` + `clip_text`). A topic's body is at most
# `_TOPIC_BODY_CAP` characters, and a topic is printed only with at least
# `MIN_USEFUL_BODY` of it, so `_MIN_TOPIC_ENTRY` is the smallest room worth
# scanning on for. A directive, a critical row and a full timeline row are cut
# to a fair share of their layer, never below their floor.
_TOPIC_BODY_CAP = 250
_MIN_TOPIC_ENTRY = len("**[x]** ") + MIN_USEFUL_BODY + 1
_DIRECTIVE_MIN_CAP = 200
_ENTRY_MIN_CAP = 160

# The plugin's own injection frame. Named because `build_context` has to emit
# both OUTSIDE the assembled-content sweep — `core.privacy._BANNER_RE` matches
# them by construction, and escaping them destroys the block the injection is.
_BANNER_HEAD = "=== CC-MEMORY: Context Restored ==="
_BANNER_TAIL = "=== END CC-MEMORY ==="

# _LAYER_SKIP_NOTE — why every budget check below says `continue`, not `break`.
# A `break` makes ONE over-budget row suppress every row behind it, and the
# rows are ordered `importance DESC, updated_at DESC`, which is exactly where
# a freshly written row lands. Measured with one oversized row at the head:
# the critical layer went from 8 of 8 facts to 0 of 8 and the timeline layer
# from 12 of 12 to 0 of 12, while both layer HEADERS still rendered — so the
# injection looked structurally normal and was empty. `memory_add` is
# model-invokable, so the oversized row does not have to be an accident.
# Skipping the entry costs that one row; stopping costs the layer.


# ── Why every content field below is neutralised ───────────────────────────
# This hook's stdout IS the injection: Claude reads it as authoritative
# context, and the plugin's own `<system-reminder>` block is emitted into the
# same stream. Stored memory content used to be concatenated in RAW, so a
# single row could close the plugin's block and open its own. Measured driving
# the real MCP server + this hook: 8 complete `<system-reminder>` blocks in one
# injection (this hook emits 1) and 6 copies of the "=== CC-MEMORY: Context
# Restored ===" banner (1), plus U+202E, ZWJ, NUL and ANSI ESC verbatim.
# `memory_add` is a MODEL-INVOKABLE MCP tool, so the payload persists in
# memory.db and is re-injected at EVERY future SessionStart.
#
# core.privacy.clean_for_storage now neutralises on the WRITE path, but rows
# written by v2.5.1 and earlier are already in users' databases armed — so the
# render path neutralises again. The three memory/topic layers use
# `neutralize_inline`, because each renders exactly ONE line per row and a
# newline there lets content forge a new markdown section; the PROGRESS.md
# preview below uses `neutralize_markers`, which keeps newlines.
def _build_topics_layer(db, project_id, budget, drop=frozenset(),
                        trim_out=None):
    """`drop` / `trim_out`: see `_fit_to_ceiling`."""
    topics = _rank_topics(db, project_id, db.get_topics(project_id))
    if not topics:
        return "", set()
    lines = ["### Knowledge Base (by topic)", ""]
    # The closing line is budgeted before any topic: it is always printed
    # when a topic is left out, and with 2 000 topics one always is.
    note_room = len(TOPICS_OMITTED_NOTE.format(shown=len(topics),
                                               total=len(topics))) + 1
    used = sum(len(ln) + 1 for ln in lines) + note_room
    topic_names = set()
    shown = 0
    for idx, t in enumerate(topics):
        if budget - used < _MIN_TOPIC_ENTRY:
            break   # no topic can fit with a body any more; see N1 above
        # The NAME is capped too. It was interpolated whole, so one 10,000-char
        # topic name blew the per-entry budget and the `break` below then
        # emptied the entire knowledge-base layer — measured, 21 topics in the
        # database and 0 rendered. Topic names come from the LLM extractor and
        # from the model-invokable `memory_add`, so their length is not ours.
        name = neutralize_inline(str(t["name"]))[:_MAX_TOPIC_NAME]
        summary = neutralize_inline(str(t["content"]))
        head = f"**[{name}]** "
        # Each topic gets up to `_TOPIC_BODY_CAP` characters of body, never a
        # share of the budget divided by the number of topics (Unreleased,
        # N1): with 2 285 topics that share was 8 characters, and every line
        # the model got was a heading and `(no-L...`. A body that would have
        # to be cut below `MIN_USEFUL_BODY` leaves the topic out whole.
        room = min(_TOPIC_BODY_CAP, budget - used - len(head) - 1)
        body = clip_text(summary, room)
        if body != summary and len(body) < MIN_USEFUL_BODY:
            continue   # no useful body fits; see _LAYER_SKIP_NOTE
        entry = f"{head}{body}\n"
        if used + len(entry) > budget:
            continue   # skip THIS entry; see _LAYER_SKIP_NOTE
        used += len(entry)
        fallback = str(t["content"]).startswith(FALLBACK_SUMMARY_PREFIX)
        if t["name"] in drop:
            # Cut to the ceiling. Its share stays spent, so the row behind it
            # cannot take the room the cut was made to free.
            continue
        lines.append(entry)
        shown += 1
        if trim_out is not None:
            # topics come most useful first: -idx drops the least useful first
            trim_out.append((_TRIM_FALLBACK_TOPIC if fallback else _TRIM_TOPIC,
                             -idx, "topics", t["name"], len(entry) + 1))
        # RAW name, deliberately: _build_critical_layer matches this set against
        # `memories.topic` straight out of the DB, so a neutralised copy here
        # would silently stop de-duplicating the critical layer.
        # A FALLBACK summary (no model ran) names the topic and counts its
        # rows; it states no fact, so the topic is NOT covered and its
        # critical rows must still be injected (v2.16.0, B6). The old fallback
        # was the eight top facts verbatim, which is why "covered" used to be
        # true for it — and why the Knowledge Base layer repeated the Critical
        # layer's rows on every no-credential project.
        if not fallback:
            topic_names.add(t["name"])
    note = (TOPICS_OMITTED_NOTE.format(shown=shown, total=len(topics)) + "\n"
            if shown < len(topics) else "")
    if not shown:
        # No heading over nothing: the one line says the topics exist and
        # where they are (`/cc-mem topics`, `/cc-mem inject-show`).
        return note, topic_names
    return "\n".join(lines) + note, topic_names


def _rank_topics(db, project_id, topics):
    """Topics most useful first — the order the layer fills and the ceiling
    cuts from the bottom of (Unreleased, N1).

    `get_topics` orders by `updated_at` alone, and a consolidation run
    stamps hundreds of topics in the same second, so the order inside that
    tie was the database's — the alphabetical tail (`workflows`, `workspace`,
    `ws-journal`…) is what reached the model on a 2 285-topic project. The
    signals are the ones the rest of the plugin already ranks by: a topic
    with a real summary before a no-model one (which states no fact,
    `FALLBACK_SUMMARY_PREFIX`); then how many of its rows sit at
    `CRITICAL_IMPORTANCE` (`get_critical_memories`, the critical layer's own
    read, so the summary that stands in for them is the one shown); then
    the topic's recency (`updated_at`); then how many active rows it holds
    (`get_topic_memory_counts`, MEMORY.md's distribution); then how often
    its summary was rewritten (`version`). The name is never a key: where
    every signal ties, the store's own order stands."""
    if not topics:
        return []
    try:
        critical = {}
        for m in db.get_critical_memories(project_id):
            if m.get("topic"):
                critical[m["topic"]] = critical.get(m["topic"], 0) + 1
        counts = db.get_topic_memory_counts(project_id)
    except Exception as e:
        # why: a ranking read that fails costs the ranking, never the layer
        # (hook contract: never raise); the topics keep `updated_at` order
        _log.error(f"topic ranking skipped: {e}")
        critical, counts = {}, {}
    return sorted(topics, key=lambda t: (
        str(t.get("content") or "").startswith(FALLBACK_SUMMARY_PREFIX),
        -critical.get(t.get("name"), 0),
        _neg_text(str(t.get("updated_at") or "")),
        -int(counts.get(t.get("name"), 0) or 0),
        -int(t.get("version") or 0)))


def _neg_text(s):
    """A sort key that orders strings DESCENDING inside an ascending sort."""
    return tuple(-ord(c) for c in s)


def _build_critical_layer(db, project_id, budget, topic_names, covered_out=None,
                          drop=frozenset(), trim_out=None):
    """`drop` / `trim_out`: see `_fit_to_ceiling`."""
    critical = db.get_critical_memories(project_id)
    unmerged = [
        m for m in critical
        if not m.get("topic") or m.get("topic") not in topic_names
    ]
    if covered_out is not None:
        # v2.16.0 (B2): the rows this layer DROPS because a topic summary
        # already stands in for them. They are not rendered, so they are not
        # "shown" — but the timeline must not re-list a fact the topic line
        # just summarised, so `build_context` folds them into its `seen` set
        # (measured before: dropped here, then listed under "### Recent").
        covered_out.update(int(m["id"]) for m in critical
                           if m.get("topic") and m.get("topic") in topic_names)
    if not unmerged:
        return "", set()
    lines = ["### Critical (unmerged)", ""]
    used = 0
    shown = set()
    taken = 0   # emitted + cut to the ceiling: a cut row keeps its slot
    scanned = 0
    # One row may not eat the layer (Unreleased, N5): the eight slots share
    # the budget by `water_level`, so a short row prints whole and a long one
    # is cut to its fair part, with `…`.
    cap = water_level([len(str(m.get("content") or "")) + 16
                       for m in unmerged[:8]], budget, floor=_ENTRY_MIN_CAP)
    for m in unmerged:
        if taken >= 8 or scanned >= 64:
            # scanned cap (register r6-B7): with only the emitted-count cap,
            # a sea of oversized rows made this loop neutralise EVERY
            # critical memory while emitting none — unbounded work on a hook
            # whose stdout is not flushed until the whole injection is built.
            # 64 candidates is eight full misses per slot before giving up.
            break
        scanned += 1
        # The 8-cap counts entries EMITTED, not candidates scanned: the old
        # `unmerged[:8]` slice ran BEFORE the oversized-skip below, so an
        # over-budget row that skipped itself had already consumed one of the
        # eight slots and the layer rendered 7 — a cap on the candidate side
        # is the same shape as every silent-slice defect this release closed.
        head = f"- [{neutralize_inline(str(m['category']))}] "
        entry = head + clip_text(neutralize_inline(str(m['content'])),
                                 cap - len(head))
        if used + len(entry) > budget:
            continue   # skip THIS entry; see _LAYER_SKIP_NOTE
        used += len(entry)
        taken += 1
        if m["id"] in drop:
            continue   # cut to the ceiling; slot and share stay spent
        lines.append(entry)
        shown.add(m["id"])
        if trim_out is not None:
            # rendered most important first: -taken drops the least first
            trim_out.append((_TRIM_CRITICAL, -taken, "critical", m["id"],
                             len(entry) + 1))
    if drop and not shown:
        return "", shown   # every rendered row was cut
    lines.append("")
    return "\n".join(lines), shown


def _build_timeline_layer(db, project_id, budget, shown_ids, mode_name="code",
                          drop=frozenset(), trim_out=None):
    """Returns (text, injected_ids). injected_ids are the memory ids actually
    rendered into the timeline (used for the inject manifest + reference bump).
    `drop` / `trim_out`: see `_fit_to_ceiling`."""
    from core.modes import get_injection_priority
    priority = get_injection_priority(mode_name)
    recent = db.get_recent_memories(project_id, sessions_back=3, min_importance=3, limit=20)
    fresh = [m for m in recent if m["id"] not in shown_ids]
    if not fresh:
        return "", []
    cat_rank = {cat: i for i, cat in enumerate(priority)}
    fresh.sort(key=lambda m: (cat_rank.get(m["category"], 99), -m["importance"]))
    lines = ["### Recent", ""]
    used = 0
    injected = []
    # The five full rows share what the short ones leave (Unreleased, N5):
    # one long row no longer takes the layer from the four beside it.
    short = sum(min(len(str(m.get("content") or "")), 63) + 16 for m in fresh[5:])
    cap = water_level([len(str(m.get("content") or "")) + 16 for m in fresh[:5]],
                      budget - short, floor=_ENTRY_MIN_CAP)
    for i, m in enumerate(fresh):
        cat = neutralize_inline(str(m["category"]))
        content = neutralize_inline(str(m["content"]))
        if i < 5:
            prefix = "! " if m["importance"] >= 4 else "- "
            head = f"{prefix}[{cat}] "
            entry = head + clip_text(content, cap - len(head))
        else:
            short = content[:60] + "..." if len(content) > 60 else content
            entry = f"#{m['id']} {cat}: {short}"
        if used + len(entry) > budget:
            continue   # skip THIS entry; see _LAYER_SKIP_NOTE
        used += len(entry)
        if m["id"] in drop:
            continue   # cut to the ceiling; its share stays spent
        lines.append(entry)
        injected.append(m["id"])
        if trim_out is not None:
            # ids are insertion order: the smallest is the oldest, cut first
            trim_out.append((_TRIM_TIMELINE, m["id"], "timeline", m["id"],
                             len(entry) + 1))
    if drop and not injected:
        return "", []   # every rendered row was cut
    lines.append("")
    return "\n".join(lines), injected


def _build_progress_preview(memory_dir, budget):
    """Render a compact preview of PROGRESS.md.

    The FORCED reminder block below asks Claude to read the full file, but we
    also embed a preview here so the model has the highlights even if it
    skips the Read (defense in depth).
    """
    progress = memory_dir / "PROGRESS.md"
    if not progress.exists():
        return ""
    try:
        # errors="replace" and a ValueError arm, both for the SAME reason
        # core/progress.py:ensure_memory_gitignore has them: strict UTF-8
        # raises UnicodeDecodeError — a ValueError, NOT an OSError — on one
        # byte from a GBK editor or a PowerShell redirect, and this handler
        # never caught it. It escaped `build_context` into main()'s outer
        # handler, so the hook exited 0, wrote nothing to stderr and emitted
        # NO CONTEXT AT ALL: measured 2777 bytes with the mandatory
        # <system-reminder> and every memory, down to 58 bytes with neither,
        # from appending one GBK line to a generated file. PROGRESS.md is
        # also a file the user is invited to read and may well edit.
        text = progress.read_text(encoding="utf-8", errors="replace")
    except (OSError, ValueError):
        # why: read failure shouldn't break SessionStart; fall through to empty
        return ""
    # A PROGRESS.md written by v2.5.1 or earlier can still hold armed markers
    # (core/progress.py only started neutralising on its render path in v2.5.2),
    # and this preview is concatenated straight into the injection. Markers get
    # escaped; NEWLINES ARE KEPT — the preview's markdown structure is the whole
    # point of showing a preview, so `neutralize_markers`, not the inline form.
    text = neutralize_markers(text)
    # Trim to budget
    # `truncate_block` (Unreleased, N5): a cut landing right after a `## `
    # line no longer leaves that heading with nothing under it.
    text = truncate_block(text, budget,
                          f"…[truncated, read {MEMORY_DIRNAME}/PROGRESS.md]")
    text = _balance_fences(text)
    return "### Last Session PROGRESS (preview)\n\n" + text + "\n"


def _balance_fences(text):
    """Close a code fence a budget cut left open. Shared by the file preview
    and the digest (v2.16.0, B1).

    Register E4: PROGRESS.md legitimately contains a fenced block (§7's
    transcript pointer), and a budget cut landing inside it left an ODD
    number of fence lines — everything concatenated after the preview,
    including the FORCED reminder, then rendered as code and was never read
    as an instruction (measured: fence count 1 before the reminder). §7
    widens its fence past any backtick run in the content, so counting lines
    that OPEN with a fence is exact for this document. A fence STATE
    MACHINE, not a raw line count (register r6-B6): inside an open fence,
    only a run AT LEAST as long as the opener closes it — a literal
    three-backtick line inside a widened four-backtick block is content, and
    counting it flipped parity so the balancer APPENDED a fence after an
    already-balanced preview, re-opening a block around the forced reminder.
    Track the open run's length; append a closer of that exact length only
    when the document ends still open.
    """
    open_len = 0
    for ln in text.split("\n"):
        s = ln.lstrip()
        if not s.startswith("```"):
            continue
        run = len(s) - len(s.lstrip("`"))
        if open_len == 0:
            open_len = run
        elif run >= open_len:
            open_len = 0
    if open_len:
        text += "\n" + "`" * open_len
    return text


def _build_progress_digest(db, project_id, memory_dir, budget):
    """The PROGRESS layer: §1–§4 from the `progress` ROW, or the file preview
    when there is no row. Returns `(text, layer)`, `layer` one of "digest",
    "file", "".

    v2.16.0 (B1). `_build_progress_preview` embedded the WHOLE file — below
    4 000 characters byte-identical to the one the forced reminder then
    demands a Read of, so the same text sat in the context twice plus a
    tool call. The row is the store the file is rendered from, and
    `core.progress.render_progress_digest` draws §1–§4 with the file's own
    slot renderers (already neutralised there; nothing here escapes again,
    which is the source rule the smoke gate holds for every helper above
    `build_context`). The preview stays for a project whose file exists but
    whose row does not — the `previewdecode` shape, a GBK byte in a file
    the user edited by hand.
    """
    try:
        prog = db.get_progress(project_id)
    except Exception as e:
        # why: an unreadable progress row must cost this layer's digest
        # only, never the injection it sits in (hook contract: never raise)
        _log.error(f"progress digest skipped: {e}")
        prog = None
    if not prog:
        text = _build_progress_preview(memory_dir, budget)
        return text, ("file" if text else "")
    # `budget` reaches the digest itself (Unreleased, N5): each section's body
    # is cut to a fair share there, so a long §1 no longer pushes §2-§4 out;
    # the cut below is the last resort and drops a bodiless heading.
    text = render_progress_digest(db, project_id, prog, max_todos=10,
                                  budget=budget)
    text = truncate_block(text, budget,
                          f"…[truncated, read {MEMORY_DIRNAME}/PROGRESS.md]")
    text = _balance_fences(text)
    return (f"### Last Session PROGRESS (digest — read {MEMORY_DIRNAME}/PROGRESS.md "
            f"for §0/§5-§7)\n\n" + text + "\n"), "digest"


def _build_directives_layer(db, project_id, budget, stats_out=None):
    """The user-intent ledger, one line per ACTIVE directive. `stats_out`, when
    a dict, receives `total` (active rows) and `clipped` (the slugs whose line
    was cut with `…`) for the inject manifest.

    A directive outlives every plan, and a `constraint` — a standing
    prohibition — has no positive action anyone could record against it: its
    ONLY enforcement is being in front of the model (`core.plan.
    blocking_reasons` skips the kind for exactly that reason). Through v2.12.1
    no code path put the ledger in front of the model — the CLI listed it and
    the Stop hook counted its idleness, and that was all. The README's
    before/after demo seeded a constraint and it reached the model zero times.

    Constraints first, then the rest most-repeated first (the order
    `db.list_directives` already returns). One line per row
    (`neutralize_inline`: the text is user-authored via the CLI, and escaped
    on the write path too, but rows written before both halves existed are
    already in users' databases). An over-budget row is SKIPPED, not a stop —
    see _LAYER_SKIP_NOTE — and never silently: `DIRECTIVES_OMITTED_NOTE`
    closes a layer that shows fewer rows than are active.
    """
    try:
        rows = db.list_directives(project_id, status="active")
    except Exception as e:
        # why: the ledger is a v8 table; a failure here must cost this layer
        # only, never the injection it sits in (hook contract: never raise)
        _log.error(f"directives layer skipped: {e}")
        return "", []
    if not rows:
        return "", []
    # The ledger is rendered by `core.plan.render_directive_lines` alone
    # (v2.16.0, B5): it draws PLAN.md's section too, so the two surfaces
    # cannot drift.
    # Imported here, not at module level: core.plan is the largest module in
    # the package and this hook has a 15 s budget it spends on the injection.
    from core.plan import render_directive_lines
    lines = ["### Standing directives (user intent — outlives every plan)", ""]
    used = sum(len(ln) + 1 for ln in lines)
    slugs = []
    # Each row gets a FAIR cap (Unreleased, N2): one directive whose demand is
    # an append ledger printed whole and took the layer. Short rows keep
    # their length, the long ones share the rest (`water_level`), and no row
    # is cut below `_DIRECTIVE_MIN_CAP` — past that the rows behind are
    # skipped rather than every row shrunk to its head.
    whole_lines = render_directive_lines(rows, style="inject")
    whole = [len(entry) + 1 for _s, entry in whole_lines]
    if used + sum(whole) > budget:
        # Something will be cut or left out: the closing line that says so is
        # budgeted before any row, as the topics layer does.
        used += len(DIRECTIVES_OMITTED_NOTE.format(shown=len(rows),
                                                   total=len(rows))) + 1
    cap = water_level(whole, budget - used, floor=_DIRECTIVE_MIN_CAP) - 1
    clipped = []
    for (slug, entry), (_s, full) in zip(
            render_directive_lines(rows, style="inject", cap=cap), whole_lines):
        if used + len(entry) + 1 > budget:
            continue   # skip THIS row; the closing line counts it
        lines.append(entry)
        used += len(entry) + 1
        slugs.append(slug)
        if entry != full:
            clipped.append(slug)
    if stats_out is not None:
        stats_out.update(total=len(rows), clipped=clipped)
    # A directive never leaves the injection unmarked: when fewer rows are
    # shown than are active, the layer's last line says how many and where
    # the rest are; with none shown it is the whole layer.
    note = (DIRECTIVES_OMITTED_NOTE.format(shown=len(slugs), total=len(rows))
            + "\n" if len(slugs) < len(rows) else "")
    if not slugs:
        return note, []
    return "\n".join(lines) + "\n" + note, slugs


def _build_footer(db, project_id, memory_dir, budget=None):
    """The footer layer. `budget` is its share of the injection, in chars.

    It took no budget at all, while `_LAYER_BUDGETS` has declared a 0.10 share
    for it since the table was written — so the one layer the table said was
    bounded was the only unbounded one. Every field below is interpolated from
    `.ccm/.last_save.json`, a plain file in the project that anything with
    the Write tool can create: measured, a single 5 MB field produced a
    5,010,676-character injection against a 16,000-char budget, 313x over.
    The other four layers hold because their own checks do.
    """
    lines = []
    last_save = memory_dir / ".last_save.json"
    if last_save.exists():
        try:
            info = json.loads(last_save.read_text(encoding="utf-8"))
            if not isinstance(info, dict):
                # A JSON list/int/string/null parses fine but has no .get(), and
                # the AttributeError escaped the (JSONDecodeError, OSError)
                # tuple below — taking the ENTIRE injection with it. Measured:
                # 5793 B -> 58 B, no memories, no PROGRESS preview, and NO
                # forced system-reminder. The sibling .pre_compact_attempt.json
                # block 30 lines down has carried this guard since v2.4.2.
                raise ValueError("status file is not a JSON object")
            ts = neutralize_inline(str(info.get("timestamp", "?")))
            # trigger makes AUTO compactions visible. Claude Code only surfaces
            # hook execution in its UI for MANUAL /compact, so an automatic
            # compaction was previously indistinguishable from "never ran".
            trig = neutralize_inline(str(info.get("trigger", "")))
            trig_s = f" ({trig})" if trig else ""
            if info.get("success"):
                method = neutralize_inline(str(info.get("method", "?")))
                ni = neutralize_inline(str(info.get("n_inserted", 0)))
                nm = neutralize_inline(str(info.get("n_merged", 0)))
                ns = neutralize_inline(str(info.get("n_superseded", 0)))
                # `^` = reinforced: an exact-hash restatement whose importance
                # or tags were folded into the row it matched (register C3).
                # A write landed, so it belongs in a line that accounts for
                # the writes; absent from an older status file it reads 0.
                nr = neutralize_inline(str(info.get("n_reinforced", 0)))
                # `-` = archived by the extractor (v2.18.0, E1): a row it
                # judged false or finished, nothing replacing it. Absent
                # from an older status file it reads 0, like `^`.
                na = neutralize_inline(str(info.get("n_archived", 0)))
                lines.append(
                    f"[Last save: {ts}{trig_s} | +{ni}/~{nm}/↻{ns}/^{nr}/-{na} "
                    f"via {method}]"
                )
            else:
                lines.append(f"[Last save FAILED at {ts}{trig_s}]")
        except (json.JSONDecodeError, OSError, ValueError, TypeError,
                AttributeError):
            # why: a malformed status file is purely advisory and must never
            # block injection; the next PreCompact overwrites it. The tuple is
            # deliberately wide for the same reason as the marker block below —
            # trading one missing diagnostic line for total memory loss is not
            # a trade worth making.
            pass

    # A PreCompact killed by the host timeout dies on TerminateProcess: no
    # except block, no finally, so .last_save.json above still describes the
    # PREVIOUS successful run and the failure is invisible. pre_compact.py
    # writes a start marker it removes only on completion — a surviving marker
    # is therefore proof the last attempt died. Report it, but only once it is
    # old enough that it cannot be a run still in flight.
    attempt = memory_dir / ".pre_compact_attempt.json"
    if attempt.exists():
        try:
            a = json.loads(attempt.read_text(encoding="utf-8"))
            if not isinstance(a, dict):
                # A JSON list/int/string parses fine but has no .get(); the
                # AttributeError would escape _build_footer and take the ENTIRE
                # context injection with it (no memories, no PROGRESS preview,
                # no forced reminder). Normalise to the handled path instead.
                raise ValueError("marker is not a JSON object")
            started = datetime.strptime(a.get("started_at", ""), "%Y-%m-%d %H:%M:%S")
            age_min = (datetime.now() - started).total_seconds() / 60.0
            if age_min >= 10:
                mib = float(a.get("transcript_bytes") or 0) / 1024 ** 2
                lines.append(
                    f"[WARNING: PreCompact at "
                    f"{neutralize_inline(str(a.get('started_at')))} "
                    f"({neutralize_inline(str(a.get('trigger', '?')))}) "
                    f"DID NOT FINISH — killed before "
                    f"save (transcript {mib:.0f} MiB). Memories from that "
                    f"compaction were lost.]"
                )
        except (json.JSONDecodeError, OSError, ValueError, TypeError, AttributeError):
            # why: an unreadable/garbled marker is purely advisory. This tuple is
            # deliberately wide — a corrupt marker escaping here would abort
            # build_context() and silently drop the whole injection payload,
            # trading a missing diagnostic line for total memory loss.
            pass
    try:
        from core.auth import get_api_key
        _key, source = get_api_key()
        # Every stage the credential gates is NAMED (v2.16.0, C1): the
        # consolidation worker's semantic de-dup, obsolescence check and
        # topic summaries skip silently without a key, and "extraction
        # disabled" alone read as if memory were merely not being written.
        _off = ("LLM extraction, semantic de-dup, obsolescence check and "
                "topic summaries disabled")
        if source == "oauth_expired":
            lines.append(f"[WARNING: OAuth expired — {_off}]")
        elif not _key:
            lines.append(f"[WARNING: No API key — {_off}]")
    except Exception:
        # why: auth check is purely informational here; never block startup
        pass

    stats = db.get_stats(project_id)
    n_obs = db.get_observation_count(project_id)
    lines.append(
        f"[{stats['n_sessions']} sessions, {stats['n_memories']} memories, "
        f"{stats.get('n_topics', 0)} topics, {n_obs} observations]"
    )
    # The terminator is NOT emitted here. It used to be, and that put it inside
    # the assembled text `build_context` sweeps — where `_BANNER_RE` matches it
    # by construction, because that pattern exists to stop a stored row forging
    # exactly this banner. Every session shipped `&#61;&#61;&#61; END
    # CC-MEMORY &#61;&#61;&#61;` and therefore no terminator at all, while the
    # gate stayed green because it asserted on THIS function's return value,
    # i.e. before the sweep. `build_context` now appends the closer after the
    # sweep, which is the same treatment the forced reminder already gets: the
    # plugin's own frame is not stored content and must not be escaped, while
    # everything between the frames still is.
    text = "\n".join(lines)
    if budget is not None and len(text) > budget:
        # Truncate the STATUS lines only. The closer is added by the caller and
        # costs nothing from this budget, so the head of the diagnostics is all
        # that has to fit.
        tail = "\n[footer truncated]\n"
        text = text[:max(0, budget - len(tail))] + tail
    return text


def _build_forced_reminder(memory_dir, demand_ack=True):
    """Emit a <system-reminder> that FORCES the next response to Read PROGRESS.md.

    This is the core of the v2.1 forced-handoff mechanism. Soft reminders
    were unreliable (cf. v2.0 SESSION_HANDOFF.md drift). The system-reminder
    block is honored as authoritative context by Claude.

    PROGRESS.md is the ONE file demanded (v2.16.0, B3). MEMORY.md was a
    second mandatory Read of an index whose facts the injection's own layers
    already carry (topics, critical, timeline), so every session paid a tool
    call and a context window's worth of index for nothing the handoff
    needed; `/cc-mem inject-usage` still counts a Read of it. No PROGRESS.md
    -> no block: a reminder that demanded only the index was the whole
    handshake on a project that had never compacted. `demand_ack=False`
    omits the first-reply ack sentence — the compact path (B4), where there
    is no first reply for the ack to appear in.
    """
    progress = memory_dir / "PROGRESS.md"
    if not progress.exists():
        return ""

    # Every sentence below is a `core.prompts` constant (v2.16.0): this block
    # is the plugin's most-read text, and it was spelled inline here.
    lines = [
        "",
        "<system-reminder>",
        HANDSHAKE_TITLE,
        "",
        HANDSHAKE_LEAD,
    ]
    lines.append(HANDSHAKE_READ_STEP.format(
        n=1, rel=f"{MEMORY_DIRNAME}/PROGRESS.md", abs=progress.as_posix()))
    if demand_ack:
        lines += [
            "",
            HANDSHAKE_ACK_LEAD,
            # The sentence is `core.progress.ACK_TEMPLATE`, not a literal: this
            # is the DEMAND, and `/cc-mem inject-usage` is the DETECTOR that
            # measures whether it was stated. Two spellings drift, and the
            # drift is silent in the direction that matters — the detector
            # reports "never acknowledged" and the reader believes it.
            f"  {ACK_TEMPLATE}",
        ]
    lines += [
        "",
        RESUME_PROTOCOL_HEAD,
        # i18n Tier 3: bilingual resume tokens INTENTIONAL. The vocabulary is
        # `core.prompts.RESUME_TRIGGERS`, the ONE spelling user_prompt.py and
        # core/recall.py read too (v2.16.0); do NOT reduce it to English-only
        # (docs/ARCHITECTURE.md#9-documentation-language-convention-i18n §1).
        *RESUME_TRIGGER_LINES,
        *RESUME_PROTOCOL_STEPS,
        "",
        *HANDSHAKE_WHY,
        "</system-reminder>",
        "",
    ]
    return "\n".join(lines)


def _write_inject_manifest(memory_dir, manifest):
    """Atomically persist the inject manifest to .ccm/.last_inject.json.

    Through `core.atomic.write_atomic` (v2.16.0, D5 — this was a hand-rolled
    mkstemp+replace beside the package's ONE atomic implementation), so a
    concurrent /cc-mem inject-show never reads a half-written file.
    Best-effort: failure must not break SessionStart.
    """
    try:
        write_atomic(memory_dir / ".last_inject.json",
                     json.dumps(manifest, ensure_ascii=False, indent=2))
    except OSError as e:
        _log.error(f".last_inject.json write failed: {e}")


# Upper bound on render passes. Each pass cuts enough, by the sizes the
# previous pass measured, to cover the whole overshoot, so one extra pass is
# the normal case; more happen only when a cut topic uncovers critical rows.
_FIT_PASSES = 8


class _LayerReads:
    """The three layer reads, once per injection. A fitting pass re-renders
    the SAME rows with more of them cut; querying them again doubled
    `build_context` on a project that needs the cut (measured 72 -> 142 ms on
    the §10 fixture). Everything else passes through to the database."""

    _ONCE = ("get_topics", "get_critical_memories", "get_recent_memories",
             "get_topic_memory_counts")

    def __init__(self, db):
        self._db = db
        self._memo = {}

    def __getattr__(self, name):
        attr = getattr(self._db, name)
        if name not in self._ONCE:
            return attr

        def once(*args, **kwargs):
            key = (name, args, tuple(sorted(kwargs.items())))
            if key not in self._memo:
                self._memo[key] = attr(*args, **kwargs)
            return self._memo[key]
        return once


def _fit_to_ceiling(drops, trim, over):
    """Add to `drops` the cheapest-to-lose rendered entries covering `over`
    characters. Returns True when something was added (render again), False
    when the text already fits or nothing is left to cut — the ledger, the
    PROGRESS digest, the footer, the frame and the reminder are never in
    `trim`, and the user's `警告` line (core.announce.oversize_line) still
    reports a context the cut could not bring under the cap.

    `trim` holds `(order, rank, layer, key, size)` per entry the builders
    RENDERED this pass (see `_TRIM_FALLBACK_TOPIC`): sorting it is the cut
    order. The estimate is the entry's own length; the next pass re-measures
    the real string, so a header that disappears with its last row, or an
    escape the sweep adds, only changes how many passes it takes."""
    if over <= 0:
        return False
    freed = 0
    added = False
    for _order, _rank, layer, key, size in sorted(trim):
        if freed >= over:
            break
        drops[layer].add(key)
        freed += size
        added = True
    return added


def _trim_note(drops):
    """The one line inside the injection that says what was cut, or ""."""
    n_mem = len(drops["timeline"] | drops["critical"])
    n_top = len(drops["topics"])
    what = " and ".join(p for p in (
        f"{n_mem} memor{'y' if n_mem == 1 else 'ies'}" if n_mem else "",
        f"{n_top} topic{'' if n_top == 1 else 's'}" if n_top else "") if p)
    return TRIM_NOTE.format(what=what) + "\n" if what else ""


def _injection_mode(source):
    """Which injection a start reason gets (v2.16.0, B4).

    "full"     startup / clear / unknown: every layer, the forced reminder,
               the ack demanded — a fresh context window.
    "compact"  every layer and the reminder (the window was just rebuilt and
               the earlier injection is gone), but NO ack demand: the ack is
               a first-reply signal, and a post-compaction start has no first
               reply for it to appear in.
    "resume"   resume / fork: the startup injection is STILL in this
               conversation, so re-sending it put every memory in the
               context twice. Only the standing directives are restated.
    """
    if source in ("resume", "fork"):
        return "resume"
    if source == "compact":
        return "compact"
    return "full"


def build_context(memory_dir, db, project_id, project_name, current_session_id="",
                  source="", info=None, mode_name=None):
    """The injection text. `info`, when a dict, receives `directives` — the
    number of ledger rows restated on a resumed start, whose manifest is
    deliberately not rewritten (the announcement needs the count).
    `mode_name`: the project mode when the caller already read it
    (`MemoryDB.get_project_switches`); read here otherwise."""
    total_budget = _DEFAULT_BUDGET
    mode = _injection_mode(source)
    if mode_name is None:
        mode_name = db.get_project_mode(project_id)

    # parts[0] is the plugin's own frame and is deliberately kept OUT of the
    # sweep below; `project_name` is the one caller-supplied value in it, so it
    # is neutralised here instead (a directory can be named anything).
    header = (
        f"{_BANNER_HEAD}\n"
        f"Project: {neutralize_inline(str(project_name))}  |  "
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
    )
    parts = [header]

    # The ledger goes first: intent before facts. See _build_directives_layer.
    budget = int(total_budget * _LAYER_BUDGETS["directives"])
    directive_stats = {}
    directives_text, directive_slugs = _build_directives_layer(
        db, project_id, budget, stats_out=directive_stats)
    if mode == "resume":
        # RESUME / FORK (v2.16.0, B4): the startup injection is still in this
        # conversation, and re-sending every layer put each memory in the
        # context twice. The one layer worth restating is the ledger — its
        # whole enforcement is being in front of the model. No reminder (the
        # handshake already happened in this conversation), no manifest
        # rewrite and no reference bump: `.last_inject.json` IS the startup
        # injection's record, and the recall channel's exclusion set reads
        # it. The frame and the content sweep are the same as below.
        parts.append(RESUME_NOTE + "\n")
        if directives_text:
            parts.append(directives_text)
        restated = neutralize_document("\n".join(parts[1:]))
        result = parts[0] + "\n" + restated + "\n\n" + _BANNER_TAIL + "\n"
        _log.info(f"resumed: {len(directive_slugs)} directive(s) restated, "
                  f"{len(result)} chars; manifest untouched")
        if isinstance(info, dict):
            info["directives"] = len(directive_slugs)
        return result
    if directives_text:
        parts.append(directives_text)

    # Built once: the PROGRESS digest (request, status, todos, plan), the
    # footer and the forced reminder are never cut to the ceiling, so the
    # fitting passes below do not rebuild them.
    progress_text, progress_layer = _build_progress_digest(
        db, project_id, memory_dir,
        int(total_budget * _LAYER_BUDGETS["progress"]))
    # `total_budget`, not a share: the footer takes its own 0.10.
    footer = _build_footer(db, project_id, memory_dir,
                           budget=int(total_budget * _LAYER_BUDGETS["footer"]))
    # The compact path keeps the reminder — the window was just rebuilt — and
    # drops the ack demand: there is no first reply for the ack to appear in.
    reminder = (_build_forced_reminder(memory_dir) if mode == "full"
                else _build_forced_reminder(memory_dir, demand_ack=False))

    # Fit the FINAL string under `_INJECTION_CEILING` (v2.17.0): render, measure,
    # cut the least informative rendered entries, render again. A first pass
    # that fits is the whole cost on every project under the ceiling.
    drops = {"topics": set(), "critical": set(), "timeline": set()}
    rows = _LayerReads(db)
    for _pass in range(_FIT_PASSES):
        trim = []
        topics_text, topic_names = _build_topics_layer(
            rows, project_id, int(total_budget * _LAYER_BUDGETS["topics"]),
            drop=drops["topics"], trim_out=trim)

        covered = set()
        critical_text, shown_ids = _build_critical_layer(
            rows, project_id, int(total_budget * _LAYER_BUDGETS["critical"]),
            topic_names, covered_out=covered, drop=drops["critical"],
            trim_out=trim)

        # ONE `seen` set (v2.16.0, B2): what the critical layer rendered AND
        # what a topic summary already covered. With the rendered set alone, a
        # ≥5 row whose topic had rendered was dropped by the critical layer and
        # then listed again under "### Recent" — the same fact twice, in two
        # layers. A critical row cut to the ceiling is seen too: cut from one
        # layer, it must not come back in the other.
        timeline_text, timeline_ids = _build_timeline_layer(
            rows, project_id, int(total_budget * _LAYER_BUDGETS["timeline"]),
            shown_ids | covered | drops["critical"], mode_name,
            drop=drops["timeline"], trim_out=trim)

        # ONE MORE PASS OVER THE ASSEMBLED CONTENT — and over the CONTENT ONLY.
        #
        # Per-value neutralisation is not sufficient, because the renderer
        # CONCATENATES values: a row ending `<system-reminder` and the next row
        # starting `>` produce a token this module's OWN `_MARKER_TAG_RE` matches,
        # from two rows that each pass the check alone. Measured on three memories
        # written through the real writer: 4 tag matches inside the final
        # injection where the plugin emits 2, forging a block that reads as
        # authoritative policy. `memory_add` is a model-invokable MCP tool, so
        # both halves are writable by the same actor.
        #
        # The forced reminder is appended AFTER this pass, never before: it is the
        # one block that is SUPPOSED to contain a live `<system-reminder>`, and
        # running it through the escaper turns the mandatory handoff into visible
        # `&lt;system-reminder` noise. Verified by driving the real hook — the
        # first version of this fix did exactly that, and the check below is what
        # caught it.
        # The plugin's OWN banners are exempt for the same reason, and they were
        # not until this was measured: `parts[0]` is the header
        # `=== CC-MEMORY: Context Restored ===` and the last part ends with
        # `=== END CC-MEMORY ===`, both of which `_BANNER_RE` matches BY
        # CONSTRUCTION — it was written to catch a memory row forging them. Sweeping
        # the whole join therefore escaped the plugin's own emission on every
        # session for every user: `&#61;&#61;&#61; CC-MEMORY: Context Restored
        # &#61;&#61;&#61;`, and no terminator at all. The terminator is load-bearing
        # by this file's own account (`_build_footer` truncates its STATUS lines
        # specifically so `=== END CC-MEMORY ===` survives). Only the CONTENT is
        # swept; the header and the footer are the plugin speaking, not stored text.
        layers = parts + [x for x in (topics_text, critical_text, timeline_text,
                                      progress_text, _trim_note(drops)) if x]
        layers.append(footer)
        body = neutralize_document("\n".join(layers[1:])) if len(layers) > 1 else ""
        result = layers[0] + ("\n" + body if body else "")
        result = result + "\n\n" + _BANNER_TAIL + "\n"
        if reminder:
            result = result + "\n" + reminder
        assert "<system-reminder>" in result or not reminder, \
            "the forced reminder was escaped by the assembled-content pass"
        assert _BANNER_HEAD in result and _BANNER_TAIL in result, \
            "the assembled-content pass escaped the plugin's own frame banners"
        # The last pass cuts nothing more: `drops` must name exactly what
        # the shipped `result` left out, because the manifest records it.
        if (_pass == _FIT_PASSES - 1
                or not _fit_to_ceiling(drops, trim,
                                       len(result) - _INJECTION_CEILING)):
            break
    if any(drops.values()):
        _log.info(f"trimmed to the {_INJECTION_CEILING}-char ceiling in "
                  f"{_pass + 1} pass(es): {len(drops['timeline'] | drops['critical'])} "
                  f"memories, {len(drops['topics'])} topics; {len(result)} chars")

    # ── v2.3 observability: persist exactly WHAT was injected, and mark those
    # memories as referenced (keeps them "young" for the staleness net). The
    # manifest backs `/cc-mem inject-show` so the user has ground truth of what
    # cc-memory loaded, independent of whether Claude echoes it.
    critical_ids = sorted(shown_ids)
    timeline_ids = sorted(set(timeline_ids))
    all_ids = sorted(set(critical_ids) | set(timeline_ids))
    manifest = {
        "session_id": current_session_id,
        "ts": datetime.now().isoformat(timespec="seconds"),
        "project": project_name,
        "topic_names": sorted(topic_names),
        "critical_ids": critical_ids,
        "timeline_ids": timeline_ids,
        # v2.16.0 (B2): `shown_ids` is THE set the recall channel excludes
        # (`user_prompt._already_shown`); the two lists above stay for older
        # readers. `topic_covered_ids` is recorded and deliberately NOT fed to
        # the recall channel: a topic line is not the fact it summarises.
        "shown_ids": all_ids,
        "topic_covered_ids": sorted(covered),
        "n_injected_memories": len(all_ids),
        "directive_slugs": directive_slugs,
        # Unreleased: how many rows are active and which shown ones were cut
        # with `…`, beside the slugs shown (the layer's closing line says so).
        "directives_total": directive_stats.get("total", len(directive_slugs)),
        "directives_clipped": directive_stats.get("clipped", []),
        "n_injected_directives": len(directive_slugs),
        "progress_preview_included": bool(progress_text),
        "progress_layer": progress_layer,   # "digest" | "file" | "" (v2.16.0)
        # v2.16.0 (B4): `/cc-mem inject-usage` reads `ack_demanded` — a compact
        # start demanded no ack, so "not stated" would be a finding about a
        # demand never made. A manifest without the key is an older one and is
        # still measured.
        "source": source or "startup",
        "ack_demanded": mode == "full",
        "total_chars": len(result),
        "est_tokens": len(result) // 4,
        # v2.17.0: what `_fit_to_ceiling` cut, so inject-show can list it.
        # Cut memories are NOT in `shown_ids`, so the recall channel may still
        # bring one back when a prompt matches it.
        "ceiling": _INJECTION_CEILING,
        "trimmed": {
            "memory_ids": sorted(drops["timeline"] | drops["critical"]),
            "topic_names": sorted(drops["topics"]),
        },
    }
    _write_inject_manifest(memory_dir, manifest)
    try:
        db.bump_last_referenced(all_ids)
    except Exception as e:
        _log.error(f"bump_last_referenced failed: {e}")

    _log.info(f"injected ~{len(result)//4} tokens ({len(result)} chars), "
              f"{len(all_ids)} memories tagged referenced")
    return result


# ── Retroactive save from prior session JSONL ──────────────────────────────
# ── LLM wall-clock envelope (v2.5.0) ───────────────────────────────────────
# hooks/hooks.json gives SessionStart 15s. The injection is this hook's entire
# product; it is printed and FLUSHED before any of this runs (see main()), so a
# kill here can no longer lose it — but a killed process still surfaces as a
# failed-hook notice and throws away the extraction it was in the middle of.
#
# Two bounds, because one alone is not enough:
#
#   _RETRO_DEADLINE_S  an absolute instant (from _HOOK_T0) by which ALL
#                      retroactive work must be FINISHED. Passed down to
#                      call_llm, which clamps every leg's socket timeout to the
#                      time actually remaining and skips a leg with <1s left.
#                      This is the bound that actually holds: it is independent
#                      of how many credential candidates exist.
#   _API_TIMEOUT       the per-leg ceiling for the COMMON case, when there is
#                      plenty of budget left.
#
# The pre-v2.5 code had only a "don't start another FILE" check, which cannot
# interrupt a leg already in flight: worst case was 2 candidates × 20s = 40s
# against a 15s host timeout — over budget with the SHIPPED default config, no
# opt-in required (and 100s with ccl.enabled=true).
#
# 13s of 15s leaves ~2s for the DB commit and interpreter teardown.
_API_TIMEOUT = 10
_FALLBACK_TIMEOUT = 5
_RETRO_DEADLINE_S = 13.0

# The retroactive prompt is `llm.parse.build_extraction_prompt("transcript",
# ...)` since v2.16.0 (D2): ONE prompt builder and ONE row normaliser for every
# extractor in the package, carrying the project mode's focus line.


def _find_transcript_dir(project_path):
    """Resolve `~/.claude/projects/<slug>/` for this project, or None.

    EXACT slug match, then ONE case-insensitive pass, then None. There is
    deliberately NO fuzzy/substring fallback and there must never be one again:
    the transcripts found here are LLM-extracted, persisted, and re-injected at
    every future SessionStart, so a wrong directory permanently contaminates
    this project's memory with another project's content.

    The removed fallback accepted any slug directory whose name merely
    *contained* the project's basename. Measured on the reference machine
    (179 slug dirs): basename 'core' matched 131 of them, 'app' 141, 'proj' 33;
    a fixture seeded with 5 memories finished with 32 after a 278,700-record
    transcript from an unrelated project was ingested. Guessing which project a
    transcript belongs to is never safe here — returning None is.

    Slug construction lives in core.extractor.mangle_project_path (which also
    normalises '_' and '.', the omission that used to push most projects into
    the fuzzy branch in the first place), and since v2.15.0 so does the LADDER
    — `core.extractor.find_transcript_dir`. This function is the name this
    module's two call sites and its docstring above are written against; the
    body was a verbatim copy, one of four, and a rule enforced in four places
    is a rule three of them can stop enforcing without anything going red.
    """
    return find_transcript_dir(project_path)


def _transcript_cwd(messages):
    """First `cwd` value recorded in a transcript window, or "" if absent.

    Claude Code stamps `cwd` on transcript records (verified: record index 2 of
    a live transcript carries {'cwd': 'd:\\\\Projects\\\\cc-memory', ...}), well
    inside the 40-record head of a bounded window.
    """
    for rec in messages:
        if not isinstance(rec, dict):
            continue
        c = rec.get("cwd")
        if isinstance(c, str) and c.strip():
            return c
    return ""


def _transcript_belongs_to(messages, project_path):
    """POSITIVE ownership check: does this transcript name THIS project?

    Defence in depth behind _find_transcript_dir's exact match. Fail-closed —
    a transcript that records no `cwd` at all is treated as not ours, because
    the cost of a false positive (foreign memories persisted and re-injected
    forever) hugely outweighs the cost of a false negative (one prior session
    not retroactively saved).
    """
    tcwd = _transcript_cwd(messages)
    if not tcwd:
        return False
    try:
        return Path(tcwd).resolve() == Path(project_path).resolve()
    except (OSError, ValueError):
        # why: an unresolvable path recorded inside a foreign transcript must
        # count as "not mine"; never let a resolution failure read as a match
        return False


def _transcript_is_foreign(messages, project_path):
    """Does this transcript positively name a DIFFERENT project?

    The tier-3 counterpart to _transcript_belongs_to — and deliberately NOT the
    same polarity, which is why it is a separate function rather than a `not`.

    retroactive_save persists LLM-extracted memories that are re-injected at
    every future SessionStart, so it demands positive proof of ownership and
    treats an unstamped transcript as foreign. Tier-3 mining only fills
    still-empty PROGRESS.md fields for one session, and its input set includes
    transcripts carrying no `cwd` at all (the fixture shape used by
    tests/smoke_test.py), so requiring positive proof there would disable the
    whole tier rather than harden it.

    So gate on DISAGREEMENT: absent cwd -> allow, present-and-equal -> allow,
    present-and-different -> refuse. Every transcript Claude Code actually
    writes stamps `cwd` (verified on a live transcript, record index 2), so the
    contamination path is fully closed while cwd-less inputs keep working.
    """
    tcwd = _transcript_cwd(messages)
    if not tcwd:
        return False
    try:
        return Path(tcwd).resolve() != Path(project_path).resolve()
    except (OSError, ValueError):
        # why: a cwd the transcript DID record but that will not resolve cannot
        # be shown to name this project — refuse rather than trust it
        return True


def _get_saved_session_ids(db, project_id):
    """claude_session_ids whose transcripts were FULLY saved (complete=1).

    A bare sessions row is a CLAIM, not a receipt (register X6): pre_compact
    publishes the row before minutes of LLM work, and reading it as "saved"
    made a kill in that window skip the transcript forever — the row said
    saved, the memories said 0. `complete` is flipped by
    mark_session_complete only after every dependent write has landed;
    legacy rows carry the migration default 1.
    """
    with db._connect() as conn:
        rows = conn.execute(
            "SELECT claude_session_id FROM sessions "
            "WHERE project_id = ? AND complete = 1",
            (project_id,)
        ).fetchall()
    return {r["claude_session_id"] for r in rows if r["claude_session_id"]}


# THE transcript summariser lives in core.extractor (register M2).
from core.extractor import summarize_transcript as _summarize_transcript


def _retroactive_extract(messages, total_records=None, deadline=None,
                         state_dir=None, mode_suffix="", db=None,
                         project_id=None):
    """Returns a (possibly EMPTY) list when extraction RAN, None when it
    did not — no key, nothing to summarise, or a failed call. With `db` and
    `project_id` (v2.18.0, E1) the model is shown the stored rows the
    transcript is about and may supersede or archive them.

    The same distinction register C1 drew for
    `pre_compact._extract_via_llm`, missing here: `valid if valid else
    None` collapsed "the model read this transcript and found nothing
    worth keeping" into "extraction never happened", so `retroactive_save`
    wrote no `sessions` row and the SAME transcript was decoded and
    re-sent to Haiku at EVERY SessionStart — up to three legs of a 13 s
    budget for a verdict already known. An empty list is a RESULT, and
    the caller records the session as seen.
    """
    from core.auth import get_api_key
    api_key, _ = get_api_key()
    if not api_key:
        return None
    transcript_text = _summarize_transcript(messages, total_records=total_records)
    if len(transcript_text) < 100:
        return None
    try:
        from llm.ccl_backend import call_llm
        from llm.memory_writer import existing_for
        from llm.parse import (build_extraction_prompt, extract_json,
                               normalize_memories)
        existing = (existing_for(db, project_id, transcript_text)
                    if db is not None and project_id is not None else [])
        # ONE prompt and ONE normaliser for every extractor (v2.16.0, D2).
        system, user = build_extraction_prompt("transcript", transcript_text,
                                               mode_suffix=mode_suffix,
                                               existing=existing)
        text = call_llm(system, user, api_key, max_tokens=2000,
                        timeout=_API_TIMEOUT, fallback_timeout=_FALLBACK_TIMEOUT,
                        deadline=deadline)
        memories = extract_json(text, kind="array")
        if memories is None:
            return None
        # An empty list is a RESULT: the model ran and found nothing worth
        # saving. Only None means "no answer" (see the docstring).
        return normalize_memories(memories,
                                  allowed_ids=[r["id"] for r in existing])
    except Exception as e:
        # why: retroactive save is best-effort; any LLM/JSON failure
        # should be silent — the rest of the hook still works. A
        # RuntimeError is `call_llm`'s "every leg failed" signal, and since
        # v2.16.0 it is recorded as a backoff (`state_dir` given) so the
        # next start does not re-send the same transcript into the outage.
        if isinstance(e, RuntimeError) and state_dir is not None:
            from core.auth import note_llm_failure
            note_llm_failure(state_dir, str(e))
        return None


# `progress.trigger_type` values written by a PATCH — a writer that names
# the columns it touches and says nothing about the rest. Every OTHER value
# on that column was written by `db.upsert_progress`, the full rewrite that
# settles EVERY column in one write (docs/CONTRACTS.md#handoff-contract
# enumerates the values this column takes), so a row carrying any other
# value has had its work lists DECIDED — the empty list included.
#
# Enumerated in the PATCH direction on purpose. PreCompact passes the
# host's own trigger string straight through ("auto" / "manual" today, and
# whatever Claude Code adds tomorrow), so a whitelist of full-rewrite
# values would silently lose a new one and go back to re-filling a
# deliberately empty field; the patch-only writers all live in this
# package and are countable — hooks/stop.py, hooks/user_prompt.py and this
# refresh — with "" the schema default a bootstrap row carries.
_PATCH_ONLY_TRIGGERS = frozenset({
    "", "stop", "user_prompt", "resume_request", "session_start_refresh",
})

# SessionStart start reasons that CONTINUE the session that wrote the
# transcript, rather than opening a new one.
_CONTINUING_SOURCES = frozenset({"compact", "resume"})


def progress_was_fully_written(cur):
    """True when a full rewrite (`db.upsert_progress`) settled this row.

    The fill-only-empty contract is stated on TRUTHINESS and `[]` is
    falsy, so an `open_todos` PreCompact wrote empty because nothing was
    pending read as "never filled": every compact/resume SessionStart
    re-mined todos from elsewhere and PROGRESS.md §3 came back holding
    another session's work — which the forced reminder's RESUME PROTOCOL
    then orders the next Claude to execute. EMPTY and NEVER WRITTEN are
    different facts, and the row records which one it is.

    Named, not inlined: a test can only re-implement an inline condition,
    and a re-implementation is a tautology.

    LIMIT, recorded rather than left to be discovered: `trigger_type` is
    the row's LAST writer, and `hooks/stop.py` stamps it "stop" on every
    turn's files_touched patch. The fact therefore survives a PreCompact
    rewrite only until the first Stop of the continued session — which is
    exactly the window it must cover, because the compact/resume
    SessionStart runs BEFORE any Stop of that session. A LATER start (a
    new session, or a resume after Stop has run) reads "stop", judges the
    row unsettled, and may mine open_todos again. Making the fact durable
    needs either a patch writer that leaves a settled row's trigger_type
    alone or a column of its own; neither is free, and the second widens
    the schema.
    """
    return str((cur or {}).get("trigger_type") or "") not in _PATCH_ONLY_TRIGGERS


def tier3_exclusion(current_session_id, source):
    """The session id tier 3 must SKIP when picking a transcript to mine.

    `find_latest_transcript(exclude_session_id=...)` exists to step over
    the freshly-opened, still-empty transcript of a session that has just
    started. On `source="compact"` / `"resume"` the session id is the SAME
    one and its transcript is the FULL history — excluding it handed the
    mine to the newest OTHER session on disk, whose pending TodoWrite
    items were then written into this project's PROGRESS.md §3 as if they
    were this session's own (measured: a 30-day-old "DROP the legacy users
    table"). The exclusion is therefore keyed on the START REASON, not on
    the session id alone.
    """
    if str(source or "") in _CONTINUING_SOURCES:
        return None
    return current_session_id


def _refresh_progress_row(db, project_id, memory_dir, current_session_id=None,
                          source=""):
    """Fill EMPTY progress fields from authoritative sources before injection.

    Three-tier fallback (run in order; each only fills currently-empty fields):

      Tier 1 (PreCompact upstream):
        If a PreCompact already wrote the row, all fields are non-empty and
        this function is effectively a no-op.

      Tier 2 (DB):
        - (critical_context is RETIRED, v2.16.0: §5 reads the store at render
           time and nothing fills the column)
        - status_done       ← latest session_summary.completed
        - status_in_flight  ← latest session_summary.learned
        - plan              ← latest session_summary.next_steps
        - files_touched     ← recent observations table

      Tier 3 (the transcript JSONL holding this project's history —
      the PREVIOUS session's, or on compact/resume this session's own;
      see tier3_exclusion):
        - open_todos     ← extract_latest_todo_state on that .jsonl
        - files_touched  ← extract_file_changes on that .jsonl
        - transcript_ptr ← absolute path to that .jsonl
        (Last resort — only fires when DB sources are also empty, e.g. very
         short prior session, or PreCompact never ran for that session.)

    Fill-only-empty contract: a non-empty value written by upsert_progress()
    or patch_progress() upstream is NEVER overwritten. This guarantees the
    PreCompact full-rewrite remains authoritative. The emptiness test is
    made by `db.fill_empty_progress` INSIDE the write transaction, never by
    the `get_progress` read below: the read decides what to OFFER, and a
    PreCompact rewrite committing between the two used to be overwritten by
    whatever that stale verdict had authorised.

    EMPTY is not NEVER WRITTEN. Where the row itself says a full rewrite
    settled it (`progress_was_fully_written`), the mined work lists —
    open_todos and files_touched — are left exactly as that rewrite left
    them, empty included. `source` selects tier 3's transcript the same
    way (`tier3_exclusion`).
    """
    # v5: tag the session BEFORE reading `cur` so the fill-only-empty checks
    # below see the same row a downstream patch_progress would. If this
    # session is brand new, both current_session_id and session_started_at
    # get set here, which makes PROGRESS.md §0 attribute the next writes to
    # the correct owner.
    if current_session_id:
        db.tag_progress_session(project_id, current_session_id)

    cur = db.get_progress(project_id) or {}
    patch = {}
    # A full rewrite settles EVERY column, so an empty work list on such a
    # row is a decision and not a gap (see progress_was_fully_written).
    settled = progress_was_fully_written(cur)

    # ── Tier 2A: RETIRED (v2.16.0, B9) — `critical_context` has no reader ──────────────────────────────────
    # PROGRESS.md §5 reads `get_critical_memories` when it renders (INV-057;
    # §4 already followed the v2.15.1 rule), so a snapshot here was one more
    # writer of a column nothing reads — and one more query per start.

    # ── Tier 2B: status + plan from latest session_summary ────────────────
    # NOTE: open_todos is NOT filled here — tier 3 (the last TodoWrite
    # snapshot in the transcript) is its only source since v2.16.0 (D6);
    # next_steps is the PLAN (§4), never a todo list.
    summary = db.get_latest_summary(project_id) or {}
    next_steps_text = (summary.get("next_steps") or "").strip()
    if summary:
        if not cur.get("status_done") and summary.get("completed"):
            patch["status_done"] = summary["completed"]
        if not cur.get("status_in_flight") and summary.get("learned"):
            patch["status_in_flight"] = summary["learned"]
        if not cur.get("plan") and next_steps_text:
            patch["plan"] = next_steps_text

    # ── Tier 2C: files_touched from recent observations ────────────────────
    if not settled and not cur.get("files_touched"):
        obs = db.get_recent_observations(project_id, limit=40)
        from core.extractor import files_from_observations
        files_read, files_modified = files_from_observations(obs, cap=15)
        ft = (
            [{"path": p, "action": "edit"} for p in files_modified] +
            [{"path": p, "action": "read"} for p in files_read if p not in files_modified]
        )
        if ft:
            patch["files_touched"] = ft

    # ── Tier 3: mine the previous session's transcript JSONL ───────────────
    # Higher quality than tier-2 heuristics — TodoWrite tool_use blocks are
    # structured data, far more reliable than splitting next_steps text by
    # semicolons. Reads IO only when there are still empty fields to fill.
    cwd = str(memory_dir.parent.resolve())
    needs_todos = not settled and not cur.get("open_todos")
    needs_files = (not settled and "files_touched" not in patch
                   and not cur.get("files_touched"))
    needs_ptr   = not cur.get("transcript_ptr")

    if needs_todos or needs_files or needs_ptr:
        try:
            from core.extractor import (
                find_latest_transcript, load_transcript_window,
                extract_latest_todo_state, extract_file_changes,
            )
            prior_jsonl = find_latest_transcript(
                cwd,
                exclude_session_id=tier3_exclusion(current_session_id, source))
            if prior_jsonl and prior_jsonl.stat().st_size > 200:
                # Bounded: SessionStart has a 15s budget — an EIGHTH of what
                # PreCompact gets — and a long-lived project's transcript can
                # reach GiB. Both consumers below want the RECENT end anyway
                # (last TodoWrite snapshot, files touched most recently).
                #
                # The window is now loaded even when transcript_ptr is the only
                # empty field, because the ownership check below needs the
                # records to decide — and a pointer to ANOTHER project's
                # transcript, written into PROGRESS.md and read by the next
                # session, is contamination in its own right. The read is the
                # bounded head+tail one, so the cost is capped, not unbounded.
                prior_msgs = load_transcript_window(str(prior_jsonl)).messages
                if _transcript_is_foreign(prior_msgs, cwd):
                    # find_latest_transcript is exact-slug-match only, so this
                    # should be unreachable; it is the defence-in-depth layer
                    # retroactive_save already has (_transcript_belongs_to).
                    _log.error(
                        f"tier-3 mine REFUSED {prior_jsonl.name}: transcript cwd "
                        f"{_transcript_cwd(prior_msgs)!r} != project {cwd!r}"
                    )
                elif prior_msgs:
                    if needs_ptr:
                        patch["transcript_ptr"] = str(prior_jsonl.resolve())
                    if needs_todos:
                        mined = extract_latest_todo_state(prior_msgs)
                        pending = [t for t in mined
                                   if t.get("status") != "completed"]
                        if pending:
                            patch["open_todos"] = [
                                {"content": t["content"][:300],
                                 "priority": t.get("priority", "medium"),
                                 "status": t.get("status", "pending")}
                                for t in pending[:10]
                            ]
                    if needs_files:
                        mined_files = extract_file_changes(prior_msgs)[:15]
                        if mined_files:
                            patch["files_touched"] = [
                                {"path": p, "action": "edit"}
                                for p in mined_files
                            ]
        except Exception as e:
            _log.error(f"tier-3 transcript mine failed: {e}")

    # (The "split next_steps on ';' into open_todos" fallback that stood here
    # is gone — v2.16.0, D6. §4 renders the same text as the plan already;
    # copying it into §3 made prose masquerade as a todo list, and the RESUME
    # PROTOCOL executes `todos[0]` of §3 without asking.)

    if patch:
        # trigger_type goes through the SAME conditional fill as every other
        # column. Stamping it unconditionally replaced "a full rewrite
        # settled this row" with "SessionStart touched it" — erasing, at the
        # first refresh that filled anything at all, the one fact
        # progress_was_fully_written reads.
        patch["trigger_type"] = "session_start_refresh"
        db.fill_empty_progress(project_id, **patch)
        try:
            write_progress_md(db, project_id, memory_dir)
        except Exception as e:
            _log.error(f"PROGRESS.md write after refresh failed: {e}")
        _log.info(f"refreshed empty progress fields: {sorted(k for k in patch if k != 'trigger_type')}")


# ── Cost model for load_transcript_window (v2.5.1) ─────────────────────────
# _RETRO_DEADLINE_S used to be enforced in exactly two places: the top of the
# per-file loop below, and inside call_llm. load_transcript_window ran BETWEEN
# them with no time bound of its own, so a file could be STARTED just under the
# deadline and then load for seconds. Measured on the reference repro (three
# unsaved prior transcripts, the oldest 4 GiB, a healthy-but-slow backend):
# `wall=17.12s` against a 15s host timeout. Real transcripts are big enough to
# do it on their own — 2.11 GiB loads in 3.37s and such a file exists on this
# machine, while the loop reaches its last check at ~12.6s.
#
# The kill is TerminateProcess: no `except`, no `finally`, nothing committed.
# A file that yields no memories also writes no `sessions` row, so the SAME
# files are re-scanned and re-killed at every SessionStart, forever.
#
# The load is two linear passes (see core.extractor.load_transcript_window):
#   * a JSON decode of at most a 32 MiB tail window (~25 MiB/s), and
#   * a raw record scan of the WHOLE file to keep total_records exact (~1 GiB/s).
# Predicted vs measured: 2.11 GiB -> 3.39s / 3.37s; 1.49 GiB -> 2.77s / 2.36s;
# 4 GiB synthetic -> 5.28s / 3.67s. The model never under-predicted; _LOAD_SAFETY
# on top covers a cold page cache and a contended disk.
_WINDOW_TAIL_BYTES = _DEFAULT_TAIL_BYTES   # THE window (v2.16.0, D3): no copy to keep in sync
_DECODE_BYTES_S = 25 << 20
_SCAN_BYTES_S = 1 << 30
_LOAD_SAFETY = 1.5


def _estimate_load_s(size_bytes):
    """Seconds load_transcript_window is expected to need for `size_bytes`."""
    decode = min(size_bytes, _WINDOW_TAIL_BYTES) / _DECODE_BYTES_S
    scan = size_bytes / _SCAN_BYTES_S
    return (decode + scan) * _LOAD_SAFETY


# The detached retroactive-save worker's lock (v2.16.0, A2), taken through
# `consolidate_async._acquire_lock` — the lock's ONE policy point — with its
# own horizon: a worker holds it for at most _RETRO_DEADLINE_S plus the
# upserts, so a lock older than a minute belongs to a worker that died.
RETRO_LOCK = ".retro.lock"
_RETRO_STALE_LOCK_S = 60.0


def _retro_candidates(cwd, db, project_id, current_session_id=""):
    """Prior transcripts worth a retroactive pass, newest first — stat() only.

    The cheap prefix of `retroactive_save`'s loop as one function (v2.16.0):
    the exact slug directory, the sessions already recorded, the newest
    three `*.jsonl`, minus the running session, minus the saved ones, minus
    anything under 1 KiB. No transcript is decoded here — `_maybe_spawn_retro`
    asks this to decide whether a worker is worth starting, and the hook's
    15 s budget must not pay for a window load to find out.
    """
    transcript_dir = _find_transcript_dir(cwd)
    if not transcript_dir:
        return []
    saved_ids = _get_saved_session_ids(db, project_id)
    try:
        jsonls = sorted(transcript_dir.glob("*.jsonl"),
                        key=lambda f: f.stat().st_mtime, reverse=True)
    except OSError:
        return []
    out = []
    for jsonl in jsonls[:3]:
        if jsonl.stem == current_session_id or jsonl.stem in saved_ids:
            continue
        try:
            if jsonl.stat().st_size < 1024:
                continue
        except OSError:
            continue
        out.append(jsonl)
    return out


def _maybe_spawn_retro(cwd, db, project_id, session_id, memory_dir, source):
    """Spawn the DETACHED retroactive-save worker when there is work for it.

    v2.16.0 (A2). `retroactive_save` used to run INSIDE this hook: up to
    _RETRO_DEADLINE_S of the 15 s envelope, at every start, with Claude Code
    waiting on it. No LLM and no transcript load here, in THIS order, so a
    test without a credential can never spawn: a start that CONTINUES a
    session (`source` resume / fork) -> False, its transcripts were handled
    at the original start; no key -> False; backed off after a failed call
    -> False; no candidate by stat() alone -> False; a `.retro.lock` younger
    than _RETRO_STALE_LOCK_S (a worker still running) -> False. Returns
    True when a worker was started.
    """
    from core.auth import get_api_key, llm_backoff
    if str(source or "") in ("resume", "fork"):
        return False
    api_key, _ = get_api_key()
    if not api_key:
        return False
    if llm_backoff(memory_dir)[0]:
        return False
    if not _retro_candidates(cwd, db, project_id, session_id):
        return False
    try:
        lock_age = time.time() - (memory_dir / RETRO_LOCK).stat().st_mtime
    except OSError:
        # why: no lock (the common case) or an unstatable one; the worker's
        # own O_CREAT|O_EXCL acquire is the real guard and exits if it loses
        lock_age = None
    if lock_age is not None and lock_age < _RETRO_STALE_LOCK_S:
        return False
    return spawn_detached([sys.executable, str(_HERE / "session_start.py"),
                           "--retro", str(cwd), str(session_id)])


def _retro_worker(cwd, session_id):
    """`session_start.py --retro <cwd> <session_id>`: the detached save.

    Everything the inline call did, in a process the harness does not wait
    for: the hook's own ladder (opt-out -> anchor -> state directory),
    `.retro.lock` through `consolidate_async._acquire_lock` with the 60 s
    horizon, then `retroactive_save` under the same absolute deadline it
    always had — now the worker's own wall-clock, not the hook's. Never
    raises; the caller exits 0 either way.
    """
    try:
        if not isinstance(cwd, str) or not cwd or not isinstance(session_id, str):
            return
        resolved = resolve_project(cwd)
        if resolved is None:
            return
        cwd = resolved
        memory_dir = resolve_memory_dir(cwd)
        db_path = memory_dir / DB_FILENAME
        if not db_path.exists():
            return
        from hooks.consolidate_async import _acquire_lock, _release_lock
        lock = memory_dir / RETRO_LOCK
        if not _acquire_lock(lock, stale_s=_RETRO_STALE_LOCK_S):
            return
        try:
            db = MemoryDB(db_path)
            project_id = db.upsert_project(cwd)
            retroactive_save(cwd, db, project_id, session_id,
                             deadline=_HOOK_T0 + _RETRO_DEADLINE_S)
        finally:
            _release_lock(lock)
    except Exception:
        _log.error_tb("retroactive worker")


def retroactive_save(cwd, db, project_id, current_session_id="", deadline=None):
    """Best-effort: LLM-extract memories from prior, never-compacted transcripts.

    TWO independent ownership gates, because a wrong transcript here is not a
    cosmetic bug — its memories are stored and re-injected at every future
    SessionStart of the WRONG project:

      1. `_find_transcript_dir` is exact-match only (no fuzzy fallback).
      2. Every candidate .jsonl must additionally NAME this project in its own
         `cwd` field (`_transcript_belongs_to`, fail-closed).

    `deadline` is a `time.monotonic()` instant by which this function must be
    DONE — not merely the instant after which no new file is started. Three
    checks enforce it: before the file (loop top), before the file's window load
    (whose cost is charged UP FRONT from its size, see _estimate_load_s), and
    again immediately after that load. Each file is committed as it completes,
    so stopping keeps everything already saved; only the rest are skipped.
    """
    from core.auth import get_api_key
    api_key, key_source = get_api_key()
    if not api_key:
        # HOISTED above the loop. This check used to sit inside
        # _retroactive_extract, i.e. AFTER load_transcript_window had
        # decoded a 32 MiB window and raw-scanned the whole file — for up
        # to three files, on every SessionStart, forever, since a file that
        # yields nothing wrote no `sessions` row. core.auth is the ONE
        # resolver; never read a credential here directly.
        reason = ("OAuth token expired" if key_source == "oauth_expired"
                  else "no API key found")
        _log.info(f"retroactive save: {reason} — skipped before any "
                  f"transcript was read")
        return

    from core.auth import clear_llm_backoff, llm_backoff
    from core.modes import get_extraction_suffix
    mode_suffix = get_extraction_suffix(db.get_project_mode(project_id))
    candidates = _retro_candidates(cwd, db, project_id, current_session_id)
    if not candidates:
        _log.info(f"retroactive save: no unsaved transcript for {cwd} — skipped")
        return

    memory_dir = resolve_memory_dir(cwd)
    n_retroactive = 0
    # For the next Stop's line (v2.17.0): this worker has no output.
    totals = {}
    last_error = ""
    for jsonl in candidates:
        if deadline is not None and time.monotonic() >= deadline:
            _log.info(f"retroactive save: wall-clock budget spent, stopping "
                      f"after {n_retroactive} session(s)")
            break
        # Backed off after a failed call (v2.16.0): one outage must not cost
        # three decoded windows and three dead legs per start.
        if llm_backoff(memory_dir)[0]:
            _log.info("retroactive save: backed off after a failed LLM call, "
                      "stopping")
            break
        session_uuid = jsonl.stem
        size = jsonl.stat().st_size
        # Charge the window load to the budget BEFORE starting it. `continue`
        # rather than `break`: the list is newest-first, so a later file may
        # still be small enough to afford.
        if deadline is not None:
            est = _estimate_load_s(size)
            left = deadline - time.monotonic()
            if est >= left:
                _log.info(
                    f"retroactive save: skipping {jsonl.name} — {size/1024**2:.0f} "
                    f"MiB needs ~{est:.1f}s, only {left:.1f}s of budget left"
                )
                continue
        try:
            window = load_transcript_window(str(jsonl))
            messages = window.messages
            # The estimate is a model; the clock is the truth. If the load
            # actually ran past the deadline, stop: call_llm would skip every
            # leg anyway, _retroactive_extract would return None, and no
            # `sessions` row would be written — pure budget burn.
            if deadline is not None and time.monotonic() >= deadline:
                _log.info(f"retroactive save: budget spent loading "
                          f"{jsonl.name}, stopping")
                break
            if not messages or len(messages) < 5:
                continue
            if not _transcript_belongs_to(messages, cwd):
                _log.error(
                    f"retroactive save REFUSED {jsonl.name}: transcript cwd "
                    f"{_transcript_cwd(messages)!r} != project {cwd!r}"
                )
                continue
            memories = _retroactive_extract(messages,
                                            total_records=window.total_records,
                                            deadline=deadline,
                                            state_dir=memory_dir,
                                            mode_suffix=mode_suffix,
                                            db=db, project_id=project_id)
            # `is None`, because an EMPTY list is a RESULT (register C1 and
            # _retroactive_extract's docstring). `not memories` read "the
            # model found nothing worth keeping" as "extraction never ran",
            # so no `sessions` row was written and this transcript was
            # re-decoded and re-sent to Haiku at every future SessionStart.
            if memories is None:
                continue

            sid = db.insert_session(
                project_id=project_id,
                claude_session_id=session_uuid,
                trigger_type="retroactive_llm",
                msg_count=window.total_records,
                archive_path="",
                brief_summary=f"Retroactive save at {datetime.now().strftime('%Y-%m-%d %H:%M')}",
            )
            counts = (upsert_batch(db, project_id, sid, memories,
                                   memory_dir=memory_dir)
                      if memories else {})
            # A call that came back ends the outage, whatever it held.
            clear_llm_backoff(memory_dir)
            # Receipt after the memories landed (register X6) — a kill between
            # insert_session and here leaves the row incomplete and the NEXT
            # retroactive pass retries this transcript instead of skipping it.
            db.mark_session_complete(sid)
            n_retroactive += 1
            for k, v in counts.items():
                if isinstance(v, int):
                    totals[k] = totals.get(k, 0) + v
            # `-` is archived by the extractor (v2.18.0, E1), the fifth
            # number of every save line.
            _log.info(
                f"retroactive {session_uuid[:8]}: +{counts.get('inserted',0)} "
                f"~{counts.get('merged',0)} ↻{counts.get('superseded',0)} "
                f"^{counts.get('reinforced',0)} -{counts.get('archived',0)}"
            )
        except Exception as e:
            _log.error(f"retroactive save error: {e}")
            last_error = str(e)[:200]
    if n_retroactive or last_error:
        record_status(memory_dir, RETRO_STATUS,
                      {"sessions": n_retroactive, "counts": totals,
                       "error": last_error})


def _injected_line(db, project_id, memory_dir):
    """The v2.3 observability one-liner: WHAT was injected, read from the
    manifest `build_context` just wrote (ground truth, not a guess).

    Returns `(line, manifest)` — the line goes into the context as it always
    did, the manifest (None when unreadable) feeds the user's announcement
    (v2.17.0; this function printed the line itself before)."""
    try:
        man = json.loads((memory_dir / ".last_inject.json").read_text(encoding="utf-8"))
        if not isinstance(man, dict):
            # Same escape _build_footer closed for .last_save.json: json.loads
            # succeeds on null/42/"s"/[1,2], .get() then raises AttributeError
            # PAST the tuple below — skipping this OK line, the flush after it
            # and, worse, the retroactive spawn that follows. Same threat model
            # too: a plain file in the project that anything with the Write
            # tool can plant.
            raise ValueError("inject manifest is not a JSON object")
        topics = man.get("topic_names", [])
        n_topics = len(topics) if isinstance(topics, list) else 0
        # neutralize_inline on every value: this line is printed into the
        # stdout Claude reads, and the manifest is re-read from disk — a
        # planted string value must not carry a live authority marker.
        ni = neutralize_inline(str(man.get("n_injected_memories", 0)))
        nd = neutralize_inline(str(man.get("n_injected_directives", 0)))
        et = neutralize_inline(str(man.get("est_tokens", 0)))
        return (
            f"[cc-memory OK] Injected {ni} memories"
            f" ({n_topics} topics, {nd} directives, ~{et} tokens"
            f"{', +PROGRESS.md' if man.get('progress_preview_included') else ''})"
            f" · see `/cc-mem inject-show`"
        ), man
    except (OSError, json.JSONDecodeError, ValueError, TypeError,
            AttributeError):
        # Read only on THIS path (v2.16.0, A7): the manifest line above needs
        # none of these counts, and `get_stats` is four queries that every
        # start paid for a fallback it did not take.
        stats = db.get_stats(project_id)
        return (
            f"[cc-memory OK] Context loaded: "
            f"{stats['n_memories']} memories, {stats.get('n_topics', 0)} topics"
        ), None


def _flush_stdout():
    """Force the injection out of the stdout buffer, now.

    A SessionStart killed by the host timeout dies on TerminateProcess: no
    atexit, no interpreter shutdown, no implicit flush. stdout on a pipe is
    block-buffered, so every completed print() is still sitting in userspace
    when the process is torn down. Measured: 5069 B of already-printed
    injection arrived as 0 B; with this flush, 5071 B.

    This does NOT depend on how core.encoding_setup configures the stream. If
    that module also enables line buffering the two are redundant, which is
    the intent — stdout IS this hook's entire product and there is no second
    chance at it, so the guarantee is made here explicitly rather than
    inherited from a stream-configuration detail elsewhere.
    """
    try:
        sys.stdout.flush()
    except (ValueError, OSError):
        # why: detached or closed pipe — the bytes are already written or
        # already unrecoverable; never abort the hook over a flush
        pass


def main():
    # Detached worker mode (v2.16.0, A2): `session_start.py --retro <cwd>
    # <session_id>`, launched by _maybe_spawn_retro with no stdin — the same
    # shape as consolidate_async.py's `--cwd` and stop.py's `--observe`.
    if sys.argv[1:2] == ["--retro"]:
        args = sys.argv[2:4] + ["", ""]
        _retro_worker(args[0], args[1])
        sys.exit(0)
    # Logged: SessionStart fires once per session, so a line per failure is
    # affordable and a silently empty injection is otherwise unexplainable.
    data = parse_payload(log=_log)
    if data is None:
        sys.exit(0)

    # FIELD types, not just the container type. The guard above only makes
    # `.get()` legal; a non-string cwd/session_id still flows into Path() and
    # into the DB from inside the try below. This hook already survives them
    # (its body sits in a broad try), but the guard belongs with the parse, not
    # with the recovery.
    cwd = data.get("cwd", "")
    session_id = data.get("session_id", "")
    # The START REASON — "startup" | "resume" | "clear" | "compact". Tier 3
    # of the progress refresh turns on it (see tier3_exclusion).
    source = data.get("source", "")
    if not isinstance(cwd, str) or not cwd:
        sys.exit(0)
    if not isinstance(session_id, str):
        session_id = ""
    if not isinstance(source, str):
        source = ""

    # Opt-out gate + root anchor via the ONE shared gate (hooks/_entry.py) —
    # BEFORE the DB is opened. Gating on .ccm/memory.db existing is not an
    # opt-out: for a project initialised before the user listed it, this hook
    # would otherwise still print that project's memories and PROGRESS.md
    # preview into the next session's context, still write
    # .ccm/.last_inject.json, and still run retroactive LLM extraction over
    # its transcripts. Rare hook: it passes the logger, so a redirection is
    # announced and any stray database stepped over is named.
    # Everything this hook writes to stdout goes through ONE emitter
    # (v2.17.0): the context exactly as before, plus the user's lines.
    out = HookOutput("SessionStart")
    resolved = resolve_project(cwd, log=_log)
    if resolved is None:
        # A project the user LISTED stays completely silent — that silence is
        # the feature. But an unusable config.json also excludes everything
        # (fail-closed, v2.5.2), and through v2.5.2 that was indistinguishable
        # from the plugin quietly breaking: the only trace was a log file
        # nobody reads until they already suspect something. A merge-conflicted
        # config.json is the documented way to land here by accident, so say so
        # ONCE, on the one surface the user actually reads.
        fault = None
        try:
            from core.modes import config_fault
            fault = config_fault()
        except Exception:
            # why: a diagnostic must never be what breaks the hook it explains
            fault = None
        if fault:
            # The logged error is also the user's `失败` line (core.announce):
            # the fault suspends every project, so it is said where they look.
            _log.error(f"skipped: {fault}")
            out.context(f"[cc-memory] {fault}")
            out.write()
        else:
            _log.info(f"skipped: {cwd} is in config.json excluded_projects")
        sys.exit(0)
    cwd = resolved

    try:
        # Rare hook, so it carries the reporting duty: a pre-v2.13.0
        # `.ccm/` migrated (or refused) here is worth one log line.
        memory_dir = resolve_memory_dir(cwd, log=_log)
        db_path = memory_dir / DB_FILENAME
        if not db_path.exists():
            _log.info(f"no DB for {cwd}")
            sys.exit(0)

        db = MemoryDB(db_path)
        project_id = db.upsert_project(cwd)
        # Both per-project switches in one read: the announce level would
        # otherwise cost a SQLite open of its own on every start.
        try:
            mode_name, announce = db.get_project_switches(project_id)
        except Exception as e:
            # why: the switches are preferences; build_context reads the mode
            # itself (and degrades to the reminder alone) when this is None
            _log.error(f"project switches unreadable: {e}")
            mode_name, announce = None, None
        out.level = announce

        # Tier 2 + 3 fallback: fill PROGRESS.md empty fields before injection.
        # PreCompact remains the authoritative full-rewrite path; this only
        # populates fields PreCompact didn't get to. See _refresh_progress_row
        # docstring for the source priority and fill-only-empty contract.
        try:
            _refresh_progress_row(db, project_id, memory_dir,
                                  current_session_id=session_id,
                                  source=source)
        except Exception as e:
            _log.error(f"progress refresh failed: {e}")

        out.context(f"\n[cc-memory] Session start — loading memory for '{Path(cwd).name}'...")
        # The FORCED reminder must not share a failure domain with the layers.
        # `build_context` assembles five layers from unbounded database and
        # file content and appends the reminder LAST, so anything raising
        # inside any layer discarded the whole injection — reminder included —
        # into main()'s outer handler, silently and with rc=0. Measured: one
        # GBK byte appended to PROGRESS.md took the injection from 2777 bytes
        # (reminder + every memory) to 58 bytes (neither). docs/CONTRACTS.md
        # calls that reminder mandatory; a mandatory thing that a stray byte
        # anywhere upstream can delete is not mandatory. The layers are
        # best-effort; the reminder is the contract, so it is emitted either
        # way and the layer failure degrades to "no context this session".
        info = {}
        built = False
        try:
            out.context(build_context(memory_dir, db, project_id, Path(cwd).name,
                                      current_session_id=session_id,
                                      source=source, info=info,
                                      mode_name=mode_name))
            built = True
        except Exception:
            _log.error_tb("build_context failed; emitting the forced reminder alone")
            out.context(_build_forced_reminder(memory_dir))
        if _injection_mode(source) == "resume":
            # The manifest is the STARTUP injection's record and was not
            # rewritten (B4); its counts would describe an injection this
            # start did not make.
            out.context("[cc-memory OK] Session resumed — the startup injection is "
                        "still in this conversation; standing directives restated")
            if built:
                out.announce(resume_line(info.get("directives", 0)))
        else:
            ok_line, manifest = _injected_line(db, project_id, memory_dir)
            out.context(ok_line)
            if built:
                out.announce(inject_line(manifest))
                out.announce(trim_line(manifest))
        # What happened since the last announcement: the compaction this
        # start follows (PreCompact's own line is discarded by the host), a
        # background consolidation, a worker's save.
        if out.level != "off":
            for key, record in take_unannounced(
                    memory_dir, ("save", "consolidation", "observe", "retro")):
                out.announce(STATUS_LINE[key](record))
            out.announce(oversize_line(out.context_chars()))
        # The injection is complete and irreplaceable — get it out of the
        # buffer before any further work can run us into the 15s timeout.
        out.write()
        _flush_stdout()
        _log.info(f"injected context for {Path(cwd).name}")

        try:
            # The retroactive save runs LLM legs; since v2.16.0 (A2) they run
            # in a DETACHED worker this hook only starts, so the 15 s budget
            # pays for a stat() scan and a Popen. Everything above is
            # already flushed.
            _maybe_spawn_retro(cwd, db, project_id, session_id, memory_dir,
                               source)
        except Exception as e:
            _log.error(f"retroactive spawn failed: {e}")

    except Exception:
        _log.error_tb("session_start ERROR")
    # A context already queued is never lost to a later failure (the
    # prints this replaced had already reached stdout); a no-op after the
    # normal write above.
    out.write()
    sys.exit(0)


if __name__ == "__main__":
    main()
