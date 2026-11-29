# Test-suite skip audit — 2026-11-28

> **Current counts (2026-11-29, head `032`):** api `1812 passed / 12
> skipped`; chat-ui `113 passed`. The audit below was taken at `1546 passed
> / 13 skipped`; the rewrite of the two formatting tests into one opt-in REST
> test is why the skip count is now 12.

Scope: the 13 tests the api suite skipped on the Mac (`1546 passed / 13
skipped`). Question for each: is it redundant (delete), is the code broken
(fix), or is it an environment gate that hides real coverage?

Method: every skipped test was run on **thebrick** — the host that has
Postgres, a real Formance ledger, `tesseract`, `pdftotext`, docker and a
working RS256 crypto stack — using
[`scripts/test-on-thebrick.sh`](../scripts/test-on-thebrick.sh).

## Verdict table

| Tests | Skip reason (local) | Verdict | Evidence |
|---|---|---|---|
| 5 × `tests/live/test_live_formance_e2e.py` | no real Formance ledger | **Keep.** Real end-to-end coverage; passes on the host that has a ledger. | `7 passed` for `tests/live` on thebrick |
| 2 × `tests/live/test_live_schema_drift.py` | no `TEST_SCHEMA_DATABASE_URL` | **Keep.** This is the guard that would have caught the missing `vat_returns` columns. Passes against the migrated live schema. | same run, `7 passed` |
| 2 × `tests/unit/test_auth_service.py` | `JWT_PRIVATE_KEY` unset — and locally `cryptography` cannot load (its `_rust.abi3.so` links to a deleted `/tmp/openssl-install`) | **Fixed.** A fixture now generates a throwaway RSA keypair, so the tests run wherever RS256 works and skip with the *actual* reason where it does not. | both pass on thebrick (`19 passed`) |
| 2 × `tests/unit/test_document_extract.py` | no `pdftotext` / `tesseract` | **Keep.** The deployment host has both binaries, so the real extraction path is exercised there. | both run and pass on thebrick |
| 2 × `tests/test_formatting_regression.py` | WS bridge on `:3002`; `docker exec accounting-gateway` | **Rewritten.** The WS bridge no longer exists (chat-ui has no websocket endpoint), and the live stack has no `accounting-gateway` container — those two tests targeted a dead topology. Now one opt-in REST test driven by `CHAT_API_URL` + `CHAT_API_TOKEN`. | passes against the live API (`1 passed`, real LLM reply, markdown, no HTML) |

Net: nothing was retained purely because it was skipped, and no coverage was
deleted except the websocket test for a removed feature.

## Reproducing

On the Mac (fast, environment-gated tests skip):

```bash
cd api && .venv/bin/python -m pytest tests -q -rs
```

Everything, on the host with the real services:

```bash
./scripts/test-on-thebrick.sh              # whole suite
./scripts/test-on-thebrick.sh tests/live   # one path
CHAT_API_URL=http://127.0.0.1:8000 CHAT_API_TOKEN=<jwt> \
  ./scripts/test-on-thebrick.sh tests/test_formatting_regression.py
```

The script builds a throwaway `/tmp/aa-test-venv` that borrows the app venv's
site-packages (the production venv has no pytest) and injects the live
Formance and Postgres URLs. It creates only throwaway ledgers, never
production book entries.

## Local environment note

The Mac venv's `cryptography` is unusable (built against a deleted
`/tmp/openssl-install`), and `uv pip install --force-reinstall cryptography`
fails to build on this host. Any local code path that actually signs a JWT
therefore cannot run here — which is why the auth tests report
`RS256 unavailable: ...` instead of silently skipping. Fixing that venv is a
separate, local-only task; it does not affect the deployment.
