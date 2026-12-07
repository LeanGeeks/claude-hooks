# Review Report 2 - 57-03 (fix pass)

## Verdict: PASS

Issue 1 is closed exactly per the locked give-up order, the fix is confined to
the claimed files, all 481 tests pass, and the new tests pin the real
boundaries. One LOW finding recorded (a contrived false positive of the
`rendered == body` detector) plus two observations; none blocks.

## Issue 1 Resolution

**Closed.** Probes re-run against the current tree (`python -I`, importing
`relay_server.render`):

- All-`&` typed answers, body `"Q"`, no provenance:
  - 817 → 4091 chars, whole, no ellipsis. 818 → **byte-exact**
    `"Q\n\n✍️ " + "&amp;"*818`, 4096 chars — identical to the pre-fix fit
    (tier 1 untouched, confirmed empirically).
  - 819 / 4096 / 8181 → 4092 chars each: body + `✍️ ` + entity-safe clipped
    escaped tail, single ellipsis, within cap, marker present, never
    body-only (pre-fix: bare `"Q"` — the reviewer's probe class).
- Provenance on a button answer: 4000 ships whole (exact string
  `Q\n\n✅ Yes\n\n<i>ppp…p</i>`, 4017 chars); 4085, 4086 and 5000 are
  dropped **whole** → exactly `"Q\n\n✅ Yes"` (pre-fix: bare `"Q"` — marker
  and provenance both vanished). No partial `<i>` fragments ever ship.
- Both over the cap at once (`&`×5000 + provenance): provenance gone whole,
  answer hard-clipped with ellipsis, marker kept, within cap — the full
  give-up order in one probe.
- Give-up order matches the orchestrator's lock on every path probed,
  including a no-safe-cut near-cap body (marker line kept, render over-cap →
  loud failure) and an empty answer (bare marker line, stable).

## New Issues Found

### Issue 1: [severity: LOW] `rendered == body` also fires on a coincidental tier-1 *trim* render, mangling a body whose own tail equals the suffix
- **File:** `relay-server/relay_server/render.py:241` (the detector) with `render.py:316-318` (the trim path whose output can equal `body`).
- **Problem / Fix:** The detector is exact against the *append* fallback (the suffix is never empty — it always carries `"\n\n"` + the marker, so a fitting append cannot equal the body), but it is not exact against the *trim* path: `body[:cut].rstrip() + suffix == body` whenever the body's own tail equals the suffix and the safe cut lands just before it. Probed: body = `"x"*4085 + "\n\n✅ Yes"`, button answer `Yes` → tier 1's trim render equals the body, the detector misfires, tier 3 ships `"x"*4085 + "\n\n✅ Y…"` — the body's own `✅ Yes` tail is truncated where pre-fix shipped the coincidental body intact (which merely *looked* answered by luck). Reachable only with a persisted payload text ending in the exact marker+label at near-cap length with a clean cut boundary — an adversarial/weird corner (old-listener-stub shaped). No marker loss, within cap, idempotent, `answer_json` intact. Fix if desired: detect the fallback as `rendered == body and _safe_cut(body, TELEGRAM_TEXT_LIMIT - len(suffix)) is None`, or accept as recorded drift. Does not affect any tested requirement.

### Observation A (no action): tier-3 over-cap diverges from pre-fix on bodies that pre-fix *shipped*
The fix report says tier 3 "only differs from today for renders that already failed" — slightly imprecise. For a body ≤ cap with **no safe cut** in the trim window (≥1024-char whitespace-free tail), pre-fix shipped a bare-body edit successfully (the silent Issue-1 drop); post-fix attempts `body + line` over-cap → Telegram rejects → `reaper.py:763-786` logs a warning, `render_dirty` is cleared regardless (`reaper.py:788-799`), no retry storm, answer safe in `answer_json`. The chat keeps the stale open-state render (tag included) instead of silently losing the marker — the designed trade per the locked order. `is_not_modified` does not swallow a too-long error (different description → real warning). Sweep consumer verified tolerant.

### Observation B (no action): tier 3 sizes the answer against the untrimmed body
A large trimmable body + huge escaped answer clips the answer to the floored 1 char (`…`) even though several hundred chars would fit after `_with_suffix`'s body trim (probed: 10k body + `&`×5000 → 4095 chars ending `✍️ …`). Matches the locked order's letter; a body-trim-then-reclip would keep more answer, but nothing tested or required pins that.

Empty-answer sanity (asked explicitly): `{"text": ""}` is reachable (no empty guard in `_apply_text_answer`, `app.py:2846`) and renders a bare marker line `"Q\n\n✍️ "` — sane, byte-stable across re-renders, identical to the pre-fix fitting render; tiers are a linear if-chain, no loop, no double-clip (a chained tier-1 raw clip + tier-3 escaped clip yields a single ellipsis).

## No Collateral Change

- The fix's render.py footprint is exactly `_clip_escaped` (`render.py:181-194`) and the tier structure in `_compose_answered` (`render.py:241-266`) plus its docstring paragraph; tier 1 (`render.py:221-240`) is the old computation verbatim, and the offsets reconcile with the first review's pre-fix line references (181/210 → 197/237 via the `_clip_escaped` insertion + docstring growth).
- `_with_suffix`, `_safe_cut`, `_with_tag`, `_esc`, `_html_safe_prefix` appear in the diff only as the 57-03 implementation (confirmed against the first review's pre-fix description), untouched by the fix.
- `models.py` / `app.py` / `reaper.py` / `test_reaper.py` diffs match the first review's implementation description line for line; grep of the app.py diff for clip/tier/room/`_clip_escaped` terms: zero hits. Sweep flag handling untouched.

## Test Run

- `cd relay-server && ./.venv/bin/python -m pytest tests -q` → **481 passed** in 7.71s (473 pre-fix + 8 new; matches the fix report).
- `./.venv/bin/python -m pytest tests/test_render_answered.py -q` → 24 passed (16 pre-existing + 8 new items: 4 parametrized + 4 singles, confirmed by `--collect-only`).
- Boundary probes via `python -I` (scripts passed as `-c`, explicit `sys.path`): all values reported above; 818 byte-identity, ≥819 never body-only, provenance 4000/4085/4086/5000, both-over-cap, empty answers, coincidence band, tier-3 over-cap, idempotence.

Test quality: the pins are real. 818 locks the exact fitting boundary (4096 chars); 819/4096/8181 would fail on regression (pre-fix renders bare `"Q"`, tripping `startswith("Q\n\n✍️ ")` and `!= "Q"`); the provenance test asserts exact strings, so partial provenance clipping or a dropped marker would fail it; the both-over test pins the order itself; the fitting-provenance and byte-identical tests guard the tiers against over-triggering the common path.

## Questions for User

1. Issue 1 (LOW) above: harden the fallback detector with the `_safe_cut is None` form, or record the coincidence corner as accepted drift? (Recommend: accept, or fold the one-line hardening into 57-04, which touches this render's hot path anyway.)
