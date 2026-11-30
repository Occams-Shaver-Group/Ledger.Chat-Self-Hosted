# CONTRACT F4 — website link, tracking and share landing

Feature workspace: `docs/loop/sandbox/` in the product repo; implementation in
`/Users/johnpellew/Projects/ledger-chat-web`.

## Goal

The marketing site's "Try the live sandbox" form mints a short-lived, signed
link carrying a signup id and expiry, using a secret dedicated to sandbox
links; the link opens the sandbox's confirmation page, and a share from inside
the sandbox lands a new visitor back on the "Try the live sandbox" CTA.

## Boundaries — must NOT touch

- The product repo's sandbox code (F1-F3) or the live signup data
  (`data/signups.jsonl`, `data/unsub.secret`).
- The unsubscribe HMAC or its secret semantics.
- Real customer data, PII, or the live VM's `/etc` files in this slice.
- The website's visual design or pricing copy beyond the sandbox-copy lines.

## Server (`server.py`)

### New secrets and config

| var | default | meaning |
|---|---|---|
| `SANDBOX_URL` | empty | base, e.g. `https://sandbox.ledger-chat.com` |
| `SANDBOX_LINK_SECRET` | empty | **separate** HMAC key for sandbox links |
| `SANDBOX_LINK_TTL_DAYS` | `14` | link lifetime |

- `SANDBOX_LINK_SECRET` is required to mint a link. If it is unset, or
  `SANDBOX_URL` is unset, `sandbox_link` returns `""` and the email says the
  link is coming — never a dead or guessed link. **Do not fall back to
  `UNSUB_SECRET`**: rotating unsubscribe must not invalidate sandbox links and
  a sandbox leak must not forge unsubscribes.
- `SANDBOX_LINK_TTL_DAYS` is clamped to 1–90.

### Token and link

```
signup_id = uuid.uuid4().hex                  # stored on the signup row
exp       = int(time.time()) + ttl_days*86400
t         = HMAC-SHA256(SANDBOX_LINK_SECRET,
                        "sandbox:" + lower(email) + ":" + signup_id + ":" + exp
                       ).hexdigest()[:32]
link      = SANDBOX_URL.rstrip("/") + "/#" +
            urlencode({"e": email, "id": signup_id, "exp": exp, "t": t})
```

- The token is in the fragment; it never reaches a server access log or a
  referrer.
- `welcome_email(row)` calls `sandbox_link(row["email"], row["signup_id"])`.
- A signup row stores `signup_id` and the campaign fields from the form:
  `utm_source`, `utm_medium`, `utm_campaign`, `referrer` (clipped/sanitised,
  same style as `source`).

### Email copy (`kind == "sandbox"`)

Replace "the shared demo company" with the three-company truth and the reset:

```
It opens three demo companies — US, UK and EU — and you switch between them
in the top bar. Post entries, reject drafts, fetch a P&L, and see how the
approval gate feels. The companies are shared with other visitors and reset
nightly at 03:00 UTC, so please do not put real client data in it.

This link is valid for <N> days. If it has expired, ask for a new one at
https://ledger-chat.com/#sandbox.
```

The no-link fallback stays.

### Tests

- Link contains `#e=...&id=...&exp=...&t=...`, not a query string.
- Recomputed HMAC matches; wrong email/id/exp/secret fails.
- Expiry is `now + days*86400` (tolerance ±2 s); `SANDBOX_LINK_TTL_DAYS=1`
  and the 90-day clamp.
- Unset `SANDBOX_LINK_SECRET` or `SANDBOX_URL` -> no link, fallback email.
- `UNSUB_SECRET` change does not affect the sandbox token.
- Signup row has `signup_id` (32 hex) and UTM fields; duplicate still no
  second email.
- Email body contains "US, UK and EU", "03:00 UTC", and the link.
- Existing 17 site tests remain green; update the two sandbox-link tests.

## Client (`assets/js/site.js`, `index.html`)

- On load, open the sandbox capture dialog when `location.hash === "#sandbox"`
  **or** `utm_source=sandbox` is present. Use the existing
  `wireCapture`/`showModal` path; do not invent a second form.
- Do not prefill or persist the email; the existing privacy fix stays.
- The share URL from the sandbox is
  `https://ledger-chat.com/?utm_source=sandbox&utm_medium=app&utm_campaign=share#sandbox`;
  the page must open the dialog on that URL.
- Add a test that reads `site.js` and asserts the hash/UTM trigger exists, or
  a Playwright test if the harness supports it.

## Privacy (`privacy.html`)

Add a plain-English paragraph: the sandbox link carries the signup id and a
short expiry; opening/redeeming it is logged (email hash, IP hash, user agent,
time) to operate and protect the demo; the sandbox uses an LLM provider and a
session cookie; the demo data resets nightly; no real client data. Keep it
consistent with the code.

## Success criteria

1. A sandbox signup email carries a fragment link with `e/id/exp/t`; the HMAC
   verifies with `SANDBOX_LINK_SECRET`.
2. Links expire after the configured days; `UNSUB_SECRET` is not involved.
3. No `SANDBOX_LINK_SECRET` -> no link and the honest fallback copy.
4. The signup row records `signup_id` and the campaign fields.
5. The email names the three companies and the nightly reset.
6. `https://ledger-chat.com/?utm_source=sandbox&utm_medium=app&utm_campaign=share#sandbox`
   opens the sandbox dialog.
7. All site tests pass; no live `data/` file is read or written by tests.
8. The unsubscribe flow and its HMAC are unchanged.

## Test commands

```sh
cd /Users/johnpellew/Projects/ledger-chat-web
python3 -m pytest tests -q
python3 -m py_compile server.py
```
