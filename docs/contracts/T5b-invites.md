# T5b — Invitations

**Status:** loop contract, iteration 7.
**Programme:** `docs/contracts/TENANCY-ISOLATION.md` §8 slice T5b.
**Depends on:** T4 (permission enforcement), T2 (declarations + golden manifest), T5a.
**Date:** 2026-12-02

## Goal

An owner can add a bookkeeper, accountant or viewer without sharing a password, and without
the invitee being able to choose their own role.

## Why not an entity-membership table

`T-D1` is database-per-customer, so a user already belongs to exactly one tenant by
construction — membership is the database they are in, not a row. The remaining question is
whether a role is **tenant-wide** or **per company** within a tenant.

This slice makes it tenant-wide, which covers the spec's actual blocker (a 5-person team with
a bookkeeper and an external accountant). Per-company roles — a bookkeeper restricted to one
of the five companies — are a real but separate refinement, deferred deliberately, and named
in the contract so the omission is a decision rather than an oversight.

## Design

One table, four endpoints, no email integration.

| | |
|---|---|
| `user_invites` | `id`, `email`, `role`, `token_sha256`, `created_by`, `created_at`, `expires_at`, `accepted_at`, `accepted_user_id`, `revoked_at` |
| `POST /api/v1/auth/invites` | authenticated, `admin` write (admin/owner). Creates an invite, returns the raw link **exactly once** |
| `GET /api/v1/auth/invites` | authenticated, `admin` read (admin/owner). Lists pending invites; never returns a token |
| `DELETE /api/v1/auth/invites/{id}` | authenticated, admin. Revokes |
| `POST /api/v1/auth/invites/accept` | **public**. Token + password + display name → creates the user with the invited role |

### Token rules

- 32 bytes from `secrets.token_urlsafe`, returned once in the create response, **never** stored
  and **never** logged.
- Stored as SHA-256 hex. A database dump does not yield a working invite.
- Single use: `accepted_at` is set in the same transaction that creates the user; a second
  accept with the same token fails.
- Expiry: 7 days from creation (`INVITE_TTL_DAYS`, default 7).
- No rate limit on accept: 256 bits of entropy makes guessing infeasible, unlike a password.
  Say so in the docstring rather than leaving the absence of a throttle unexplained.

### Escalation guard

An inviter may not grant a role at or above their own **except** the owner, who may grant
admin. Concretely: `admin` cannot create an `owner` or `admin` invite; `owner` can create
anything below owner. This is the rule that stops an admin minting a peer and then two of them
minting each other — a role escalation loop the hierarchy check alone would not stop. The
ordering itself has exactly one definition, `ROLE_HIERARCHY` in `src/middleware/auth.py`, shared
with the permission gate; the service declares no second ranking of its own.

### Declarations (T2's gate will fire, as designed)

The new routes must declare themselves and the golden manifest must be regenerated. `accept`
is `auth="public"`, which takes the blessed public set from 9 to 10 — the test must be updated
deliberately, which is exactly what that gate exists for.

## Boundaries

MUST NOT:

- change existing auth behaviour (`register`, `login`, `me`, user management)
- send email; the creator receives the link and sends it themselves
- change `users` columns, or add a membership table
- touch `chat-ui/`, `gateway/`, `skills/`

Permitted writes:

- NEW `src/models/invite.py`
- `src/models/__init__.py` **only** if models are listed there
- `src/routes/auth.py` (four routes + imports)
- NEW `src/services/invite_service.py`
- NEW `src/validators/invite.py` (or add to the existing auth validators)
- NEW `alembic/versions/056_user_invites.py`
- `tests/fixtures/route_manifest.json` (regenerated)
- `tests/test_tenancy_manifest.py` (blessed public set 9 → 10)
- NEW `tests/test_invites.py`
- this contract, `docs/contracts/README.md`, `TENANCY-ISOLATION.md` §8

## Success criteria

1. Migration `056` (`down_revision = "055"`) creates `user_invites` with a unique index on
   `token_sha256` and an index on `email`; `055:056` compiles offline.
2. Creating an invite returns a token, and the database contains **no** plaintext token —
   asserted by querying the row and checking the raw token does not appear in any column.
3. Accepting with a valid token creates an active user with the invited role and marks the
   invite accepted; a **second** accept of the same token fails.
4. An expired invite is rejected; a revoked invite is rejected.
5. An unknown or malformed token is rejected with a generic error that does not distinguish
   "unknown" from "expired" from "revoked" — the response must not be an oracle.
6. Role escalation guard: an `admin` cannot create an `owner` or `admin` invite (403);
   an `owner` can create an `admin` invite; a `bookkeeper` cannot create any invite (403 from
   the module gate, before the service sees it).
7. An invite for an email that already has an active user is rejected (409), so an invite
   cannot be used to discover whether an address exists... **except** that rule 6 already
   reveals your own privilege level, and signup itself reveals existence. Keep the 409 but
   state the disclosure plainly in the docstring rather than claiming it is opaque.
8. Listing invites never returns a token or a hash.
9. The four routes carry declarations; the manifest is regenerated and `--check` passes; the
   blessed public set is 10 and the new one is named.
10. `tests/` — no new failures.

## Non-goals

- Per-company roles (deferred, named above).
- Email delivery, resend, or invite expiry notification.
- SSO, 2FA, password reset.

## Risk

An invite link is a bearer credential that creates an account. It is therefore hashed at rest,
single-use, expiring and revocable — and the create response is the only place it exists.
If a future change logs the response body of `POST /auth/invites`, the token leaks; there is no
compensating control for that, so the endpoint's response must not be logged.
