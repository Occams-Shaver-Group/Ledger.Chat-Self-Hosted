# Backlog

Ideas that have been thought through but **not scheduled** — each one is a
written proposal, not a promise, and nothing here is implemented yet.

| File | What it proposes | Found |
|---|---|---|
| [001-bespoke-journal-in-chat.md](001-bespoke-journal-in-chat.md) | Let a user describe an arbitrary double entry in the chat box — "reclassify £240 from Motor to Office expenses" — instead of only the eleven fixed transaction shapes | 2026-11-28, while answering "can the chat make a bespoke journal entry?" |
| [002-invoice-generation-hosted.md](002-invoice-generation-hosted.md) | The hosted half of invoicing: email delivery, a customer-facing link, chat→invoice, entity scoping, payment links. **Partly shipped (2026-11-29):** PDF, archived copy, minimal screen, chat→invoice and entity scoping; email, the customer link and payment links are still open — see `docs/loop/` | 2026-11-28, assessing invoice generation |

## Convention

- One file per item, numbered `NNN-slug.md`, never edited in place after
  acceptance — an accepted item moves into `docs/loop/` as a contract and this
  file becomes the history of what was proposed and why.
- Every item states **what exists today with file:line evidence**, so the
  proposal can be checked against the code rather than trusted.
- Every item ends with the open product questions. A backlog item that decides
  those silently is not ready.
- An item does not become work until a human says so. Matching the house rule
  from F50: ask, do not answer.
