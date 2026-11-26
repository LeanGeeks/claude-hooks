# Task 50 — A hand edit made while a tool write is in flight

**Status:** done · **Type:** fix · **Created:** 2026-11-26 · **Rev:** 1
**Scope:** `.claude/hooks/questions_store.py`, `.claude/hooks/questions_git.py`,
`.claude/hooks/questions_listen_lib.py`, `shell/claude-questions`,
`docs/async-questions.md`, tests.

## Problem

Reported from hyppie-flow (its Q-626, ruled 2026-11-26 by the tech lead, relay
#9468: "both — the rule now, the tool fix dispatched"). In
`docs/questions/for-designer.md` (`[questions] sync = "push"`), a session folded
Q-624 by hand — `**Answer:**` + `**Status:**` under the listener's block — and
ran `claude-questions --sync`. The listener had written the answer to Q-625 into
the same file meanwhile (`b08f2844` pushed, `da9116c3` the local twin). The
`--sync` said "queue files are in sync — nothing to commit or push", and the
fold was gone from the working file and from `HEAD`. Nothing errored.

## Cause

Verified, not inferred. The times (UTC) come from the listener's journal, the
folding session's transcript, the reflog and the commit dates:

| When | What |
|---|---|
| 07:54:05.63 | the listener receives the Q-625 answer; fetch, **read the file**, apply, build the commit |
| 07:54:06 | commit `b08f2844` created; push starts |
| 07:54:06.99 | the session's Edit writes the Q-624 fold (it takes no lock) |
| 07:54:07.84 | the session runs `claude-questions --sync`; it waits on the store lock |
| 07:54:08 | the push is accepted; the listener **writes the file** from what it read at 07:54:05 — the fold is overwritten — and commits `da9116c3` |
| 07:54:10.34 | the `--sync` gets the lock: the file equals the upstream, "nothing to commit" |

The store lock orders the tools' writes and nothing else. `questions_git`'s push
transaction reads the queue file, pushes for seconds, then writes the file it
computed before the push. `QuestionsStore.materialize` only skipped a write
whose text was already on disk; it never compared the disk with what had been
read. The same shape, with a window of microseconds instead of seconds, was in
every store write (sync off: read → write under one lock) and in the listener's
`answered/` sidecar.

The reporter's inference ("written from a copy read before the hand edit") was
right. No merge, twin or commit step lost it: `git commit --only` and the twin
recorded the file as the listener had just written it.

## Fix

**One rule for every write: never put text over a change that was not read.**
All in `questions_store` (`QuestionsStore._put`), so every caller has it:

1. **The store remembers what it read.** A read from the disk under the lock is
   recorded — inside a capture in `Capture.bases`, otherwise for the lock's scope.
   The latest read wins: whatever a write puts in a file was computed from the
   last time the file was read.
2. **Before writing it compares.** A file that differs from that read was changed
   by someone without the lock. The change is merged with this write's entry by
   entry — the same `merge_queue_text` / `merge_ledger_text` the git sync uses
   for an upstream's copy, with the other writer's text as the side kept byte for
   byte. If the two touch the same entry (or one removes it, or the file is
   removed or created meanwhile), `ConcurrentEditError` (a
   `QuestionsStoreError`) is raised and nothing is written.
3. **It installs with a compare-and-swap.** `renameat2(RENAME_EXCHANGE)` (Linux,
   via ctypes) swaps the new file in, and the old one is read *after* the swap.
   If it is not what step 2 looked at, somebody wrote in the microseconds between:
   the two trade back, so **the other writer's own file** — not a copy — is in
   place again (an editor still writing into it is writing into the queue file),
   and the round starts over from a fresh look. Up to 8 rounds, then
   `ConcurrentEditError` with nothing written. A missing file is created with a
   hard link, which never replaces one that appears meanwhile; a file removed
   meanwhile is not recreated. Where there is no exchange (not Linux, a
   filesystem without it), the last step is compare-then-`os.replace`, and that
   microsecond gap remains.
4. **A half-saved file is not merged.** An editor that saves in place, caught
   mid-save, leaves only the start of its text; if that file (once ending with a
   newline) does not end with one now, the write refuses rather than merge half
   an edit.

The entry-wise merge functions moved from `questions_git` to `questions_store`
(a pure move, verified line by line; `questions_git` re-exports the names).

**`questions_git`:**

- `_finish_local` — the write after the push — gets the capture's reads, so it
  compares with what the transaction read before the push.
- A file merged there holds an edit the pushed commit does not have. The
  repository is marked owing (`_owe_concurrent_edits`), so the listener's retry
  or the next `--sync` publishes it. The report says
  `concurrent_edits: [<file>]`; the CLI prints `concurrent-edit-kept` and
  `OWED`.
- Refused there (the same entry): the push stands, the edit stays in the file,
  the reason names the entry and points at "When the files cannot be merged",
  the repository owes. The next `--sync` refuses to merge too: "cannot be merged
  automatically". Nothing reads "in sync" until a human has reconciled them.
- Refused on the local path (commit mode, push failed, sync off): the error
  propagates as a store error. The listener keeps the answer pending and applies
  it on top of the edit at the next attempt; `ask` returns the error.

**`questions_listen_lib`:** the sidecar reads and writes through the store
(`read_text` / new `write_text`) under its lock. Its private
`_atomic_write_text` is gone. A sidecar has no entries, so a concurrent change
there is refused, not merged, and the answer stays pending.

## Outcomes

| Edit lands… | Sync | Result |
|---|---|---|
| before the write read the file | any | in the write's text, as before (the commit carries it) |
| during the push, another entry (the incident) | push | merged; answer pushed; edit owed, published by the next sync |
| during the push, the same entry | push | edit kept in the file; answer upstream; owed; `--sync` refuses until reconciled |
| between read and write, another entry | off / commit / push-failed | merged; committed with the write in commit mode |
| between read and write, the same entry | off / commit / push-failed | `ConcurrentEditError`, nothing written; the listener retries on top |
| in the last microseconds before the swap | any, Linux | the other writer's file is swapped back; looked at again: merged, or refused |
| an editor mid-save (truncated, not yet written) | any, Linux | its own file stays in place, its save lands in it; the write is refused and retried |
| in the last microseconds before the swap | any, no exchange | not seen (the remaining gap) |

## Tests

- `tests/test_unit_questions_git.py`, `TestHandEditDuringAWrite`: the incident
  (fold during the listener's push; then `--sync` publishes it, `HEAD` and the
  upstream have both, checkout clean); the fold saved by rename; the twin path;
  the same entry (kept, pending, the sync refuses); commit mode merging and
  refusing (then a retry lands); the resident listener end to end. **5 of the 7
  failed before the fix** (the fold missing), 2 errored on the new API.
- `tests/test_unit_questions_store.py`, `TestEditDuringAWrite`: sync-off merge
  and byte-for-byte keeping; the last instant (injected at the `renameat2` call
  itself), once and twice; without an exchange; capture + materialize; claims
  added by hand; the same entry refused and retried; the same entry in the last
  instant swapped back, no leftovers; an editor caught between its truncate and
  its write (its save lands in the queue file), and one finishing during the
  write (merged); a half-saved file; an edit that never stops (8 rounds, then
  refused, every edit in the file); a third writer during the swap back (kept
  beside the file as a dotfile); two rescues in one second; a file removed,
  created, or appearing or disappearing in the last instant.
  `TestWriteDiscipline`'s two install-failure tests now fail the install
  whichever way it is done.
- `tests/test_unit_questions_listen.py`: the sidecar refuses, keeps the edit, and
  the next attempt lands.
- Mutation-checked, each applied alone: no merge on the look (23 fail); no
  exchange (8 fail — the probe asks libc, not the code under test, so they
  cannot skip); dropping the other writer's file instead of trading back (7);
  no half-save guard (1); colliding rescue names (1); bases not handed to
  `_finish_local` (5); no debt for a merged edit (1).
- Whole suite (`tests/run_all_tests.py`): 2459 tests OK, 4 skips, all
  pre-existing (old interpreters, live tmux). Store + git suites also OK under Python 3.11; both
  modules parse as 3.9.

## Review

`agents_output/50_review_report.md` (sonnet, independent): PASS, 2 MEDIUM,
4 LOW. No interleaving was found that loses an edit silently in push, commit,
twin or `--sync` mode, nor a spurious concurrent edit on an ordinary write.

- MEDIUM, fixed: an editor that saves in place, caught between its truncate and
  its write, left the queue file **empty** — the first design merged forward,
  and on a refusal put back a *copy* of the displaced (empty) text, while the
  editor went on writing into the file it had opened, now unlinked. Redesigned:
  the install is a compare-and-swap that trades the other writer's very file
  back and looks again (Fix, step 3); no copy is ever put back. Plus the
  half-save guard (step 4).
- MEDIUM, fixed: rescue names (`<file>.unmerged-<second>-<pid>`) could collide
  and lose the rescued text. They are now unique, and a rescue is a rename of
  the very file, not a copy; it is needed only for the third-writer case.
- LOW, fixed: the docs said "nothing is lost"; they now say what is kept, and
  name what is not covered (below).
- LOW, fixed: a rescued file was not a dotfile, so `glob = "*"` could publish
  it. It is now `.<file>.unmerged-…`.
- LOW, accepted: the sidecar reads strict UTF-8 where it used
  `errors="replace"`. A sidecar with a stray byte now stays pending (visible)
  instead of being rewritten lossily. A non-UTF-8 file is a
  `ConcurrentEditError` only when it changed during the write.
- LOW, fixed: the test gaps it listed, except a symlinked queue file — its
  behaviour (replaced by a regular file, as with `os.replace`) is unchanged and
  untested; git sync refuses symlinks anyway.

## Not changed

- **A hand edit the tool sees before it reads** is carried into the tool's commit
  and push, as since epic 46 ("A write to a queue file carries that file's
  earlier uncommitted edits with it"). Only the silent loss was the bug.
- **The rule in hyppie-flow** (verify the fold is in `HEAD` after `--sync`) is
  the tech lead's to write. It stays useful against sessions still running the
  old MCP server: `questions-mcp` runs from this checkout, and a running server
  keeps the old write path until its session restarts. The listener and the CLI
  get the fix on install.
- No line-level merge of two changes to one entry. Refusing is the safe answer
  for a block-structured file (epic 46 §4.3).
- **The other direction**: an editor saving a buffer it loaded before the tool
  wrote, which writes the tool's change away (and, pushed by the next sync,
  would revert it upstream). Nothing a tool can see; Claude Code's Edit refuses
  to save over a file changed since it read it. Documented in the guide.
- **An in-place save that is still being written after the swap** goes to the
  file that was displaced. Only a writer that holds the file open across the
  store's look *and* its swap (microseconds), with a file that looks complete at
  both, can hit it; the same was true of `os.replace`.
