# Fix Report - 57-03

## Fix Applied

`relay-server/relay_server/render.py` only — `_compose_answered` gained the
resolved give-up order; a new helper `_clip_escaped` sits beside it.
`_with_suffix`, `_safe_cut`, `_with_tag`, `_esc`, the models and every caller
are untouched.

- **Tier 1 (unchanged byte-for-byte).** The raw-space clip (`0 <= room <
  len(raw)` → `raw[:room].rstrip() + …`) and the following
  `_with_suffix(body, _ANSWER_SEP + _esc(marker + raw) + prov_line)` call are
  exactly the old computation, still first. Any render that fit before now
  takes this tier and cannot differ by a byte — the tiers below engage only
  when `_with_suffix` falls back to the bare body (`rendered != body` is the
  precise detection, since the suffix always carries the marker).
- **Provenance drops first.** If tier 1 fell back, the call is retried with
  `prov_line` removed whole (no partial provenance); if that fits — with or
  without a body trim via `_safe_cut` — body + marker + answer ship without
  decoration.
- **The answer clips last, hard.** If even marker + whole answer cannot fit,
  the escaped answer is hard-clipped to `room = LIMIT − "\n\n" − marker − "…"
  − len(body)`, floored at `max(room, 1)` so the arithmetic can never hand
  `_with_suffix` a non-positive limit again. `_clip_escaped` applies the
  existing conventions (rstrip before the ellipsis) and backs a cut off to
  before a dangling `&…` entity — the same `_MAX_ENTITY_LEN`/`;`-check rule
  `_html_safe_prefix` uses for body cuts — so the tail can never end mid
  `&amp`. The marker is never dropped: even a body with no safe cut of its
  own renders `body + line` (over-cap → loud failure at the Telegram call)
  rather than a bare body that silently erases the answer.

## Tests Added

In `relay-server/tests/test_render_answered.py`, same style, new "Clip
give-up order (review 57-03, Issue 1)" section:

- `test_entity_heavy_typed_answer_never_drops_the_answer_line[818|819|4096|8181]`
  — the reviewer's probe boundary as regression pins: an all-`&` typed
  answer always renders `Q\n\n✍️ ` + an escaped answer tail within the cap;
  818 (the exact fit) stays whole with no ellipsis, ≥ 819 (formerly
  body-only) is ellipsis-clipped, never marker-less, never body-only.
- `test_oversized_provenance_is_dropped_whole_answer_line_survives` — a
  5000-char `provenance` (escaped ≥ cap; the model bounds it not at all) is
  dropped whole leaving exactly `Q\n\n✅ Yes`, while a 4000-char one still
  ships in full (the adjacent fit boundary, unchanged).
- `test_oversized_answer_and_provenance_keep_marker_and_clip_answer` — both
  over the cap at once: provenance gone whole (`<i>` absent), answer clipped
  hard with ellipsis, marker present, within cap (pins the order itself).
- `test_fitting_provenance_survives_a_body_trim` — a fit-able provenance is
  not dropped when the answer is short: a ~10k body yields room through the
  ordinary tier-1 trim and `…✍️ done\n\n<i>Q-677 · ws</i>` still ships.
- `test_short_answer_and_provenance_render_byte_identically` — the common
  path pinned to the exact string
  `Deploy h02 to prod?\n\n✅ Yes\n\n<i>Q-677 · hyppie-flow</i>`.

## Verification

- Compile: PASS (`py_compile relay_server/render.py
  tests/test_render_answered.py`).
- Relay suite: **481 passed** (was 473; +8 collected items = 4 parametrized
  + 4 singles), 0 failures — `cd relay-server && ./.venv/bin/python -m pytest
  tests -q`. All 16 pre-existing `test_render_answered.py` tests and both
  `test_reaper.py` pins pass unchanged.
- Boundary probe (with `-I`): `&`×817/818 render whole (818 = exactly 4096,
  byte-identical to the pre-fix fit); `&`×819/4096/8181 render body + `✍️ ` +
  clipped tail, 4092 chars, ellipsis, within cap (pre-fix: body-only);
  `provenance` 4000 ships whole (4017 chars), 4085 and 5000 drop whole to
  `Q\n\n✅ Yes` (pre-fix: bare body); the short answer + provenance render
  is byte-identical.

## Decisions / Notes

- Tier detection is `rendered == body` (the `_with_suffix` bare-body
  fallback) rather than recomputing limits: the suffix always contains the
  marker, so equality is exact and tier 1 stays literally the old call —
  that is what guarantees the byte-identity constraint.
- The raw-space clip is deliberately kept on raw lengths (not switched to
  escaped): it is the mechanism producing today's fitting renders, and
  switching it to escaped space would change body-trim points for inputs
  that fit today. The tiers cover the escaped overflow it cannot see.
- Tier 3 keeps the body whole and clips the answer to the remaining room
  (the body only ever trims in tiers 1-2 via `_safe_cut`); if the body alone
  already exceeds the cap and has no safe cut, the render is `body + line`
  — over-cap and rejected loudly at the Telegram call, marker present, never
  a silent bare body. This only differs from today for renders that already
  failed (bare over-cap body), so the byte-identity constraint is not
  affected.
- `_esc` is character-wise and the markers carry no escapable characters, so
  clipping `_esc(raw)` (tier 3) is equivalent to clipping `raw` and escaping
  — plus the entity repair, which raw-space clipping cannot do.
- Issue 2 (LOW, unreachable empty-string `answer_json` divergence in the
  grouped finalize) left as recorded — no action, per the task.
- No commit made; changes remain uncommitted in the working tree as
  instructed. Files touched: `relay-server/relay_server/render.py`,
  `relay-server/tests/test_render_answered.py` only.

## Blockers

None.
