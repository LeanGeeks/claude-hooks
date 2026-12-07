# Fix Report 2 - 57-03

## Fix Applied

`relay-server/relay_server/render.py` only — the tier-1 fallback detector in
`_compose_answered`. The suffix passed to `_with_suffix` is now a named local
(`render.py:240`), and the detector (`render.py:250-254`, was `render.py:241`)
went from:

```python
rendered = _with_suffix(body, _ANSWER_SEP + answer_line + prov_line)
if rendered != body:
    return rendered
```

to:

```python
suffix = _ANSWER_SEP + answer_line + prov_line
rendered = _with_suffix(body, suffix)
if (
    rendered != body
    or _safe_cut(body, TELEGRAM_TEXT_LIMIT - len(suffix)) is not None
):
    return rendered
```

Semantics: tier 1 now returns its render whenever it succeeded — the render
differs from the body, **or** a safe cut exists, which is the trim-path
coincidence (`body[:cut].rstrip() + suffix == body`, the reviewer's probe
shape: a successful, in-cap render that ships as-is). Only the genuine append
fallback — `rendered == body and _safe_cut(body, LIMIT - len(suffix)) is None`
— falls through to tiers 2/3. `rendered != body` short-circuits, so the
fitting common path never re-runs `_safe_cut`. A comment at `render.py:242-249`
records why plain equality is not a complete detector; the following comment
(`render.py:255-257`) now says "genuine append fallback". Tiers 2/3 and every
other helper are untouched.

## Test Added

`relay-server/tests/test_render_answered.py`, in the "Clip give-up order
(review 57-03, Issue 1)" section, after the byte-identity pin:

`test_near_cap_body_already_ending_in_the_answer_line_ships_intact` — the
reviewer's probe: payload text `"x"*4085 + "\n\n✅ Yes"` with a button answer
`Yes`. Asserts the render equals the body exactly (intact tail), is within
`TELEGRAM_TEXT_LIMIT`, and contains no ellipsis.

## Verification

- Compile: PASS (`py_compile relay_server/render.py tests/test_render_answered.py`).
- Relay suite: **482 passed** (was 481), 0 failures — `cd relay-server &&
  ./.venv/bin/python -m pytest tests -q`. All 8 boundary tests from the first
  fix pass pass unchanged; `test_render_answered.py` alone: 25 passed (24 + 1).
- Boundary probe (`python -I`): the probe body (4092 chars) ships byte-intact,
  no ellipsis, in cap — pre-fix this fix pass's tier 3 shipped `"x"*4085 +
  "\n\n✅ Y…"`; the true silent-drop class is unchanged (`&`×818 still whole
  at exactly 4096; 819/4096/8181 still recover at 4092 chars, marker present,
  single ellipsis, in cap); oversized provenance still drops whole to
  `"Q\n\n✅ Yes"`; both-over-cap still keeps the marker and clips the answer;
  the common path still renders byte-identically.
- One mid-pass correction, caught by the suite: the first attempt wrote the
  tier-1 guard with `is None` (inverting the semantics — the silent-drop case
  returned the bare body from tier 1, the coincidence fell through), 6 tests
  failed immediately, and the condition was corrected to `is not None` before
  anything else was touched.

## Blockers

None.
