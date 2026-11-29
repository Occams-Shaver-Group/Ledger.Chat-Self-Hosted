# CONTRACT F63-4c — the state parameter

The known limit carried out of F63-4: a US entity registered in more than one
state cannot create an invoice from chat or MCP, because the tool sends no state
and the resolver refuses to guess. The UI can already name one.

The fix belongs in the **line schema**, not in each caller. `invoice.create` in
`gateway/src/tool_registry.py` is a passthrough to `POST /api/v1/invoices/`, the
chat tool builds `InvoiceLineCreate` in `tool_executor.py`, the skill path builds
it in `orchestrator.py`, and the UI sends `tax_jurisdiction_id`. One field on the
schema serves all of them, and a second caller cannot drift from the first.

## A. `tax_state` on the line — `api/src/validators/invoice.py`

`InvoiceLineCreate` gains:

```python
tax_state: Optional[str] = Field(
    default=None, pattern=r"^[A-Za-z]{2}$",
    description="US state code (e.g. OH) — resolved to the entity's registration",
)
```

Normalised to upper case by a field validator. Rules:

- **Exactly one of `tax_jurisdiction_id` and `tax_state`**; both is a 422
  (`invoice_line_tax_jurisdiction_conflict`) — naming a row and a state invites
  a silent disagreement. Neither keeps today's behaviour (derived rule: one
  registration answers, zero refuses, several refuse).
- `tax_state` is only meaningful for a `sales_tax` entity. On a `vat` or `none`
  entity it is a 422 naming the tax system — a US state is not a VAT scope.
- `tax_state` appears on `InvoiceLineResponse` as `tax_state` (nullable), derived
  from the stored `tax_jurisdiction_id`'s row when the relationship is loaded —
  the same pattern as `contact_name` in `_invoice_to_response`; absent rather
  than lazy-loaded.

## B. Resolution — `InvoiceService._resolve_line_tax`

Before the derived/registration logic, when `tax_state` is set:

```python
row = active registration for (country="US", state=tax_state) of this entity
```
- found → use it exactly as an explicitly named jurisdiction (rate, label
  `"7.25%"`, id, all the sales_tax rules that follow);
- not found → **422** `invoice_line_tax_jurisdiction_not_registered` naming the
  state and the states the entity IS registered in (`"OH" is not an active
  registration of this entity; registered: CA, OH`);
- a `vat`/`none` entity is refused before the lookup, as in A.

One helper (`_active_sales_tax_jurisdiction_by_state`) next to the existing
by-id one, reusing the same query shape (`is_active`, country filter) — a second
copy of that predicate is the defect this repository keeps finding.

## C. The callers

- `api/src/services/tool_executor.py`: pass `tax_state=l.get("tax_state")` for
  each line. That is the MCP path; no gateway change is needed because
  `invoice.create` forwards the body untouched.
- `api/src/constructors/facts.py`: `SalesInvoiceLineFacts.tax_state: str | None`
  and `SalesInvoiceFacts.tax_state: str | None` (the F57 single-line shape); the
  multi-line `SalesInvoiceLinesFacts` line model gains it too if it is a distinct
  model.
- `api/src/services/orchestrator.py`: forward the fact's `tax_state` into
  `InvoiceLineCreate`.
- `skills/catalog/transactions/sales-invoice/SKILL.md`: document the optional
  `tax_state` and the rule the assistant must follow — when a company collects
  sales tax in several states and the user has not said which, **ask**, then
  re-issue with the state; never pick one. When the company has one registration,
  omit it.

## D. Tests

1. `test_invoice_line_tax_state.py` —
   - `tax_state="oh"` normalises to `"OH"`;
   - both id and state → 422 conflict;
   - a state the entity is not registered in → 422 naming the state and listing
     the registered ones;
   - a `vat` entity with `tax_state` → 422;
   - a state that resolves books the registration's rate (`8.25%` on a 825 bp
     row) and stores its id.
2. `test_sales_invoice_facts_tax_state.py` — `parse_facts` accepts the field on
   the single-line shape, absent when not sent, and rejects a 3-letter code.
3. `test_orchestrator_tax_state.py` — a multi-state US entity: a chat sale with
   `tax_state="CA"` creates the invoice against the CA registration; without it,
   the refusal reaches the caller as an `OrchestrateResult.failure` whose message
   names the states (so the assistant can ask).
4. Existing tests must stay green; the ones that pin the `InvoiceLineCreate`
   fields are updated only where the new optional field changes the dumped
   payload.

## E. Out of scope

The UI (it already sends `tax_jurisdiction_id`); the returns; evidence or
certificate capture for exempt sales; choosing a default state from the customer's
address (a customer is not a nexus fact).

## Definition of done

- `pytest api`, `pytest chat-ui` green (baseline api 2328/12, chat-ui 143).
- No migration.
- `git diff --stat` contains nothing outside A–C.
- A real-Postgres check is **not** required this iteration (no schema change, no
  arithmetic); the unit and route tests carry it.


## Corrections after verification (2026-11-29)

1. **C was wrong about the gateway: "no gateway change is needed" was false.**
   `skills/registry.yaml` and `api/src/skills/registry.yaml` declare the
   `invoice.create` line properties, and neither advertised `tax_state` — the
   resolver accepted a field no schema-driven client could discover. Both
   catalogues now list `tax_state` and `tax_jurisdiction_id`, with the ask-don't-
   guess wording. Passthrough was necessary, not sufficient.
2. **Both id and state are allowed when they AGREE.** The first rule refused the
   pair outright, which broke a GET→PUT round trip: the response now carries both
   (`tax_jurisdiction_id` and the derived `tax_state`), so echoing a line back
   was a 422. The refusal is for disagreement — two different registrations —
   which is the thing that invites a silent error. Tested both ways.
3. **A named state treats a non-zero label as a placeholder; a named id does
   not.** Chat and MCP can spell only 20/5/0/exempt, so a US rate (7.25%) is
   unrepresentable there; requiring agreement would refuse every taxed multi-state
   chat sale. A stated zero with a state is still refused (G4), and the
   explicit-id path keeps the strict agreement rule.
4. **The response's `tax_state` had no loader.** The derivation was correct but
   nothing loaded the relationship, so the field was always absent — the exact
   "exists and nothing calls it" shape. `get_invoice` and `list_invoices` now
   nest `selectinload(InvoiceLine.tax_jurisdiction)`; a just-created invoice's
   response may still omit it (no lazy load in a sync mapper), and the guard test
   now uses an object that RAISES if touched, so removing the guard fails it.
