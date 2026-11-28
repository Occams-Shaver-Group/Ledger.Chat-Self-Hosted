"""Contract F50 — a near-duplicate supplier is asked about, not created.

The live gap this covers: an uploaded invoice whose letterhead says
"RYMAN STATIONERY" was filed against a supplier already on the books as
"Ryman".  The capture created a second card for the same firm — which then
never paid anything, because the real Ryman card is the one the next
document resolves to.

Nothing here merges anything: the capture is refused a new card and the
preview ASKS, reusing F46's ``counterparty_required`` +
``suggested_counterparty`` box.  A genuinely different supplier ("Ryder")
and an exact capture ("ryman" for "Ryman") behave exactly as before.

Two seams, both mocked (no Postgres, no LLM):

* :func:`contact_similarity` / :meth:`ContactService.find_similar` — the
  scoring itself, against a fake session that really filters active cards;
* :func:`orchestrate_message` — the pipeline, against a fake session whose
  contact book is the objects the run itself writes, so "no second card"
  is a fact about the book rather than about a mock call.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.models.account import Account
from src.models.contact import Contact
from src.models.transaction import Transaction
from src.routes.orchestrator import _preview_content
from src.services.contact_service import (
    SIMILAR_CONTACT_THRESHOLD,
    ContactService,
    contact_similarity,
    normalise_contact_name,
)
from src.services.orchestrator import (
    DuplicateDocumentError,
    OrchestrateResult,
    PreviewLeg,
    _enforce_approval,
    orchestrate_message,
)

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _account(code: str, name: str, category: str, type_: str) -> Account:
    return Account(
        id=uuid.uuid4(),
        code=code,
        name=name,
        category=category,
        type=type_,
        is_active=True,
        created_at=NOW,
        updated_at=NOW,
    )


@pytest.fixture
def coa() -> dict[str, Account]:
    return {
        "2000": _account("2000", "Trade Creditors", "Liability", "CurrentLiability"),
        "2220": _account("2220", "Input VAT", "Liability", "CurrentLiability"),
        "5000": _account("5000", "Office Expenses", "Expense", "Expense"),
    }


def _contact(name: str, *, type_: str = "supplier", status: str = "active") -> Contact:
    """A fully-populated Contact row (ContactResponse needs every field)."""
    return Contact(
        id=uuid.uuid4(),
        type=type_,
        name=name,
        company=None,
        email=None,
        phone=None,
        address_line1=None,
        address_line2=None,
        city=None,
        postcode=None,
        country="GB",
        vat_number=None,
        payment_terms="Net 30",
        default_gl_account_id=None,
        currency="GBP",
        status=status,
        total_invoiced=0,
        total_paid=0,
        total_owing=0,
        created_at=NOW,
        updated_at=NOW,
    )


def _result(*, scalar: Any = None, scalars: Any = None) -> MagicMock:
    """MagicMock mimicking an AsyncResult for one execute call."""
    m = MagicMock()
    m.scalar_one_or_none.return_value = scalar
    m.scalars.return_value.all.return_value = scalars if scalars is not None else []
    return m


def _populate(contact: Contact) -> None:
    """Fill the columns a real INSERT would have defaulted (F47-style fake)."""
    if contact.id is None:
        contact.id = uuid.uuid4()
    contact.country = contact.country or "GB"
    contact.payment_terms = contact.payment_terms or "Net 30"
    contact.currency = contact.currency or "GBP"
    contact.status = contact.status or "active"
    for field_name in ("total_invoiced", "total_paid", "total_owing"):
        if getattr(contact, field_name) is None:
            setattr(contact, field_name, 0)
    contact.created_at = contact.created_at or NOW
    contact.updated_at = contact.updated_at or NOW


class _BookDB:
    """A session with a real contact book, plus a queue for the rest.

    * ``scalars()`` answers the F50 similarity scan from the book, honouring
      the ``status = 'active'`` predicate the service builds;
    * ``execute()`` answers the F29 exact lookups (email / VAT / name) and
      the F48 duplicate probe from the same objects — so a run that creates
      a card changes what the next lookup sees, exactly like Postgres;
    * every other statement pops the queue (accounts, idempotency, ...).
    """

    def __init__(self, coa: dict[str, Account], contacts: list[Contact]) -> None:
        self.coa = coa
        self.contacts = list(contacts)
        self.added: list[Any] = []
        self._queue: list[MagicMock] = []
        self.similarity_targets: list[str] = []
        self.exact_name_lookups: list[str] = []
        self.duplicate_queries: list[tuple[uuid.UUID, str]] = []

    # -- the non-contact statements (unchanged from the F48 fake) --------
    def queue_preview(self, scope_calls: int = 1) -> None:
        self._queue.extend(
            [_result(scalars=[])] * scope_calls
            + [
                _result(scalars=list(self.coa.values())),  # list_accounts
                _result(scalar=self.coa["5000"]),  # get_account_by_code
                _result(scalar=self.coa["2220"]),
                _result(scalar=self.coa["2000"]),
                _result(scalar=None),  # idempotency check
                _result(
                    scalars=[self.coa["5000"], self.coa["2220"], self.coa["2000"]]
                ),  # validate accounts
            ]
        )

    # -- the contact book ------------------------------------------------
    async def scalars(self, stmt: Any) -> MagicMock:
        self.similarity_targets.append(str(stmt))
        params = stmt.compile().params
        rows = list(self.contacts)
        if "status_1" in params:
            rows = [c for c in rows if (c.status or "active") == params["status_1"]]
        result = MagicMock()
        result.all.return_value = rows
        return result

    def _exact_contact(self, params: dict[str, Any], sql: str) -> MagicMock:
        where = sql.split("WHERE", 1)[-1]  # the SELECT lists every column
        if "contacts.email" in where and "lower_1" in params:
            wanted = params["lower_1"]
            for contact in self.contacts:
                if (contact.email or "").lower() == wanted:
                    return _result(scalar=contact)
            return _result(scalar=None)
        if "contacts.vat_number" in where:
            wanted = params["vat_number_1"]
            for contact in self.contacts:
                if contact.vat_number == wanted:
                    return _result(scalar=contact)
            return _result(scalar=None)
        if "contacts.name" in where and "lower_1" in params:
            wanted = params["lower_1"]
            self.exact_name_lookups.append(wanted)
            for contact in self.contacts:
                if (contact.name or "").lower() == wanted:
                    return _result(scalar=contact)
            return _result(scalar=None)
        return _result(scalar=None)

    async def execute(self, stmt: Any) -> MagicMock:
        params = stmt.compile().params
        sql = str(stmt)
        if "document_reference_1" in params:
            contact_id = params["contact_id_1"]
            reference = params["document_reference_1"]
            statuses = params.get("status_1", [])
            self.duplicate_queries.append((contact_id, reference))
            for tx in self.added:
                if (
                    isinstance(tx, Transaction)
                    and tx.contact_id == contact_id
                    and tx.document_reference == reference
                    and tx.status in statuses
                ):
                    return _result(scalar=tx)
            return _result(scalar=None)
        if "FROM contacts" in sql:
            return self._exact_contact(params, sql)
        return self._queue.pop(0)

    # -- writes ----------------------------------------------------------
    def add(self, obj: Any) -> None:
        if isinstance(obj, Transaction) and obj.id is None:
            obj.id = uuid.uuid4()
        if isinstance(obj, Contact):
            _populate(obj)
            self.contacts.append(obj)
        self.added.append(obj)

    async def flush(self) -> None:
        for obj in self.added:
            if isinstance(obj, Transaction) and obj.id is None:
                obj.id = uuid.uuid4()

    async def commit(self) -> None:
        """The objects ARE the store."""

    async def rollback(self) -> None:
        """Used by the /document storage guard; irrelevant here."""

    async def refresh(self, obj: Any, attribute_names: Any = None) -> None:
        if isinstance(obj, Contact):
            _populate(obj)

    # -- assertions ------------------------------------------------------
    def cards(self) -> list[Contact]:
        return list(self.contacts)

    def drafts(self) -> list[Transaction]:
        return [obj for obj in self.added if isinstance(obj, Transaction)]


def _invoice(supplier: str, reference: str = "STN-0099") -> str:
    return json.dumps(
        {
            "skill_id": "supplier-invoice",
            "facts": {
                "supplier_name": supplier,
                "invoice_ref": reference,
                "invoice_date": "2026-11-20",
                "lines": [
                    {
                        "description": "Printer paper",
                        "net_pence": 10000,
                        "vat_rate": "20%",
                        "expense_account_code": "5000",
                    }
                ],
            },
        }
    )


def _transport(raw: str):
    async def transport(system_prompt: str, user_message: str) -> str:
        return raw

    return transport


# ---------------------------------------------------------------------------
# The scoring
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Ryman", "ryman"),
        ("RYMAN STATIONERY", "ryman stationery"),
        ("  Ryman   Ltd.  ", "ryman"),
        ("Ryman Limited", "ryman"),
        ("Ryman & Co.", "ryman co"),
        ("", ""),
        ("   Ltd  ", ""),
    ],
)
def test_normalisation_folds_case_spaces_punctuation_and_legal_form(
    raw: str, expected: str
) -> None:
    assert normalise_contact_name(raw) == expected


def test_equal_after_normalisation_is_a_certain_match() -> None:
    """A legal suffix is not a different company."""
    assert contact_similarity("Ryman", "ryman") == 1.0
    assert contact_similarity("Ryman", "Ryman Ltd") == 1.0
    assert contact_similarity("Ryman Ltd.", "RYMAN LIMITED") == 1.0


def test_a_name_inside_a_longer_one_is_a_likely_match() -> None:
    """"RYMAN STATIONERY" is Ryman's letterhead, not a new firm."""
    assert contact_similarity("Ryman", "RYMAN STATIONERY") == 0.9
    assert contact_similarity("RYMAN STATIONERY", "Ryman") == 0.9


def test_a_spelling_drift_clears_the_threshold() -> None:
    assert 0.8 <= contact_similarity("Ryman", "Rymans") < 1.0


def test_a_genuinely_different_supplier_scores_nothing() -> None:
    """"Ryder" must NOT block: it is a different company."""
    assert contact_similarity("Ryman", "Ryder") < SIMILAR_CONTACT_THRESHOLD
    assert contact_similarity("Ryman", "Ryder") == 0.0
    assert contact_similarity("Ryman", "Jersey Telecom") == 0.0


@pytest.mark.asyncio
async def test_find_similar_orders_by_score_and_honours_the_limit() -> None:
    db = _BookDB(
        {},
        [
            _contact("Ryman Stationery"),
            _contact("Ryman"),
            _contact("Rymans"),
            _contact("Jersey Telecom"),
        ],
    )

    found = await ContactService.find_similar(db, "RYMAN", limit=3)

    assert [c["score"] for c in found] == [1.0, 0.909, 0.9]
    assert [c["name"] for c in found] == ["Ryman", "Rymans", "Ryman Stationery"]
    assert set(found[0]) == {"id", "name", "type", "score"}
    assert isinstance(found[0]["id"], uuid.UUID)
    assert all(c["name"] != "Jersey Telecom" for c in found)


@pytest.mark.asyncio
async def test_find_similar_ignores_archived_cards() -> None:
    """A merged-away card (F51) must not invite a capture to attach to it."""
    archived = _contact("Ryman", status="archived")
    db = _BookDB({}, [archived])

    assert await ContactService.find_similar(db, "RYMAN STATIONERY") == []


@pytest.mark.asyncio
async def test_find_similar_has_nothing_to_say_about_a_blank_name() -> None:
    db = _BookDB({}, [_contact("Ryman")])

    assert await ContactService.find_similar(db, "   ") == []


# ---------------------------------------------------------------------------
# (a) "RYMAN STATIONERY" is not a second Ryman — the preview asks
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_similar_name_asks_instead_of_creating_a_second_card(
    coa: dict[str, Account],
) -> None:
    ryman = _contact("Ryman")
    db = _BookDB(coa, [ryman])

    with patch.object(ContactService, "find_or_create", AsyncMock()) as find_or_create:
        db.queue_preview()
        result = await orchestrate_message(
            db, "Invoice from Ryman Stationery", llm=_transport(_invoice("RYMAN STATIONERY"))
        )

    # NO second card — creation was never even attempted.
    find_or_create.assert_not_awaited()
    assert [c.name for c in db.cards()] == ["Ryman"]

    assert result.status == "preview"
    assert result.contact is None
    # The F46 machinery, exactly: the draft is kept and the box asks ...
    assert result.counterparty_required is True
    # ... pre-filled with the card we already have, not the OCR'd variant.
    assert result.suggested_counterparty == {
        "name": "Ryman",
        "uses": None,
        "suggested_by": "similar_name",
    }
    # ... and the near-twin is disclosed.
    assert result.similar_contacts == [
        {
            "id": str(ryman.id),
            "name": "Ryman",
            "type": "supplier",
            "score": 0.9,
        }
    ]

    draft = db.drafts()[0]
    assert draft.contact_id is None
    assert draft.counterparty_required is True


@pytest.mark.asyncio
async def test_two_equally_close_cards_are_asked_about_not_picked(
    coa: dict[str, Account],
) -> None:
    """Two cards both equal the capture: asking, not whichever sorts first.

    With both "Ryman Ltd" and "Ryman Limited" on the book, a capture of
    "Ryman Ltd." (the OCR keeps the full stop) is equally close to each but
    names neither exactly.  Attaching to the alphabetically first one would
    file the bill against the wrong twin in silence — worse than the
    question, which the human answers in one click.
    """
    ryman_ltd = _contact("Ryman Ltd")
    ryman_limited = _contact("Ryman Limited")
    db = _BookDB(coa, [ryman_ltd, ryman_limited])

    with patch.object(ContactService, "find_or_create", AsyncMock()) as find_or_create:
        db.queue_preview()
        result = await orchestrate_message(
            db, "Invoice from Ryman Ltd.", llm=_transport(_invoice("Ryman Ltd."))
        )

    find_or_create.assert_not_awaited()
    assert result.status == "preview"
    assert result.counterparty_required is True
    assert result.contact is None
    # both twins are disclosed, and the box is pre-filled with one of them
    names = {c["name"] for c in result.similar_contacts or []}
    assert names == {"Ryman Ltd", "Ryman Limited"}
    assert result.suggested_counterparty["name"] in names
    assert [c.name for c in db.cards()] == ["Ryman Ltd", "Ryman Limited"]


@pytest.mark.asyncio
async def test_a_both_typed_card_is_the_supplier_we_already_have(
    coa: dict[str, Account],
) -> None:
    """A card filed as BOTH is a supplier — the bill is still theirs.

    Most cards in a small book are "both": the check ignoring them would
    leave the very card it exists to find invisible, and the twin would be
    created anyway.
    """
    ryman = _contact("Ryman", type_="both")
    db = _BookDB(coa, [ryman])

    with patch.object(ContactService, "find_or_create", AsyncMock()) as find_or_create:
        db.queue_preview()
        result = await orchestrate_message(
            db, "Invoice from RYMAN STATIONERY", llm=_transport(_invoice("RYMAN STATIONERY"))
        )

    find_or_create.assert_not_awaited()
    assert result.status == "preview"
    assert result.counterparty_required is True
    assert result.suggested_counterparty["name"] == "Ryman"
    assert [c.name for c in db.cards()] == ["Ryman"]


@pytest.mark.asyncio
async def test_a_customer_card_is_not_a_supplier_suggestion(
    coa: dict[str, Account],
) -> None:
    """A bill is a supplier's: a customer card must not be offered for one.

    Suggesting a customer card would attach an expense bill to the wrong
    side of the ledger — the two are different parties even when the name
    is the same.
    """
    customer = _contact("Ryman", type_="customer")
    db = _BookDB(coa, [customer])

    with patch.object(
        ContactService, "find_or_create", AsyncMock(return_value=(customer, False))
    ) as find_or_create:
        db.queue_preview()
        result = await orchestrate_message(
            db, "Invoice from Ryman", llm=_transport(_invoice("RYMAN STATIONERY"))
        )

    # Nothing to suggest: no customer card may stand in for the supplier.
    assert result.similar_contacts in (None, [])
    assert result.suggested_counterparty is None
    find_or_create.assert_awaited()


# ---------------------------------------------------------------------------
# (b) "Ryman Ltd" and "ryman" both resolve to the card that exists
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_case_variant_is_the_exact_capture_it_always_was(
    coa: dict[str, Account],
) -> None:
    """Lowercase "ryman" is today's case-insensitive capture: no rewrite."""
    ryman = _contact("Ryman")
    db = _BookDB(coa, [ryman])

    with patch.object(
        ContactService, "find_or_create", AsyncMock(return_value=(ryman, False))
    ) as find_or_create:
        db.queue_preview()
        result = await orchestrate_message(
            db, "Invoice from ryman", llm=_transport(_invoice("ryman"))
        )

    # The name went to find-or-create UNCHANGED — the exact capture.
    assert find_or_create.await_args.args[1] == "ryman"
    assert result.contact == {"id": str(ryman.id), "name": "Ryman", "created": False}
    assert result.counterparty_required is False
    assert result.suggested_counterparty is None
    assert result.similar_contacts is None
    assert db.drafts()[0].contact_id == ryman.id


@pytest.mark.asyncio
async def test_a_legal_suffix_resolves_via_the_similarity_path(
    coa: dict[str, Account],
) -> None:
    """"Ryman Ltd" normalises to "ryman" (score 1.0) — attach, do not ask."""
    ryman = _contact("Ryman")
    db = _BookDB(coa, [ryman])

    with patch.object(
        ContactService, "find_or_create", AsyncMock(return_value=(ryman, False))
    ) as find_or_create:
        db.queue_preview()
        result = await orchestrate_message(
            db, "Invoice from Ryman Ltd", llm=_transport(_invoice("Ryman Ltd"))
        )

    # The lookup used the name that EXISTS ("Ryman"), not "Ryman Ltd" —
    # without F50 this capture would have created a second card.
    assert find_or_create.await_args.args[1] == "Ryman"
    assert result.contact == {"id": str(ryman.id), "name": "Ryman", "created": False}
    assert result.counterparty_required is False
    assert result.suggested_counterparty is None
    assert result.similar_contacts is None
    assert db.drafts()[0].contact_id == ryman.id


@pytest.mark.asyncio
async def test_a_legal_suffix_creates_no_card_with_the_real_service(
    coa: dict[str, Account],
) -> None:
    """The real find-or-create, on the real book: still one Ryman card."""
    ryman = _contact("Ryman")
    db = _BookDB(coa, [ryman])

    db.queue_preview()
    result = await orchestrate_message(
        db, "Invoice from Ryman Ltd", llm=_transport(_invoice("Ryman Ltd"))
    )

    assert [c.name for c in db.cards()] == ["Ryman"]
    # "ryman ltd" — the OCR'd name — was never looked up; "ryman" was.
    assert "ryman ltd" not in db.exact_name_lookups
    assert result.contact == {"id": str(ryman.id), "name": "Ryman", "created": False}


# ---------------------------------------------------------------------------
# (c) A genuinely new supplier is still created, silently
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_different_supplier_is_created_as_today(
    coa: dict[str, Account],
) -> None:
    db = _BookDB(coa, [_contact("Ryman")])

    db.queue_preview()
    result = await orchestrate_message(
        db, "Invoice from Ryder", llm=_transport(_invoice("Ryder"))
    )

    assert result.status == "preview"
    assert result.counterparty_required is False
    assert result.suggested_counterparty is None
    assert result.similar_contacts is None
    assert result.contact is not None
    assert result.contact["name"] == "Ryder"
    assert result.contact["created"] is True
    # The card really exists, and it is a second card — because it is a
    # second company.
    assert {c.name for c in db.cards()} == {"Ryman", "Ryder"}
    assert db.drafts()[0].contact_id == uuid.UUID(result.contact["id"])


# ---------------------------------------------------------------------------
# (d) An exact capture still does not ask (no F46 regression)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_exact_name_capture_still_does_not_ask(
    coa: dict[str, Account],
) -> None:
    ryman = _contact("Ryman")
    db = _BookDB(coa, [ryman])

    db.queue_preview()
    result = await orchestrate_message(
        db, "Invoice from Ryman", llm=_transport(_invoice("Ryman"))
    )

    assert result.contact == {"id": str(ryman.id), "name": "Ryman", "created": False}
    assert result.counterparty_required is False
    assert result.suggested_counterparty is None
    assert result.similar_contacts is None
    assert [c.name for c in db.cards()] == ["Ryman"]
    assert db.drafts()[0].contact_id == ryman.id


# ---------------------------------------------------------------------------
# Composition with the F48 duplicate gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_near_duplicate_supplier_with_a_duplicate_bill_is_refused(
    coa: dict[str, Account],
) -> None:
    """Both gates at once: ask first, refuse at posting.

    While the near-duplicate card is the human's to choose, the capture only
    ASKS — refusing the bill against a card nobody picked would block a
    legitimate first bill at a supplier the capture merely resembled.  Once
    the card is on the row the pair (supplier, number) is complete, and the
    posting gate refuses the second bill: asking "which supplier?" must not
    become a way to enter the bill twice.
    """
    ryman = _contact("Ryman")
    db = _BookDB(coa, [ryman])
    already = Transaction(
        id=uuid.uuid4(),
        reference="JE-2026-0007",
        description="Ryman stationery bill",
        contact_id=ryman.id,
        document_reference="STN-0099",
        currency="GBP",
        status="posted",
        effective_date=date(2026, 11, 1),
        total_amount=12000,
        created_at=NOW,
        updated_at=NOW,
    )
    db.added.append(already)

    with patch.object(ContactService, "find_or_create", AsyncMock()) as find_or_create:
        db.queue_preview()
        result = await orchestrate_message(
            db, "Invoice STN-0099", llm=_transport(_invoice("RYMAN STATIONERY"))
        )

    find_or_create.assert_not_awaited()
    # the ask, not a refusal
    assert result.status == "preview"
    assert result.counterparty_required is True
    assert result.suggested_counterparty["name"] == "Ryman"
    # no card was resolved, so nothing was checked against a guess
    assert db.duplicate_queries == []
    draft = next(t for t in db.drafts() if t.status == "draft")
    assert draft.contact_id is None
    # the human picks the existing Ryman — and the bill is refused at posting
    draft.contact_id = ryman.id
    with pytest.raises(DuplicateDocumentError) as refused:
        await _enforce_approval(db, draft, uuid.uuid4())
    assert refused.value.existing_id == already.id
    assert refused.value.status_code == 409
    assert str(already.id) in str(refused.value)
    assert [c.name for c in db.cards()] == ["Ryman"]


# ---------------------------------------------------------------------------
# Robustness: the guard may fail, the capture may not
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_failing_similarity_lookup_creates_as_before(
    coa: dict[str, Account],
) -> None:
    db = _BookDB(coa, [_contact("Ryman")])

    with patch.object(
        ContactService, "find_similar", AsyncMock(side_effect=RuntimeError("boom"))
    ):
        db.queue_preview()
        result = await orchestrate_message(
            db, "Invoice from Ryder", llm=_transport(_invoice("Ryder"))
        )

    assert result.status == "preview"
    assert result.contact["created"] is True
    assert {c.name for c in db.cards()} == {"Ryman", "Ryder"}


# ---------------------------------------------------------------------------
# The payload the UI reads
# ---------------------------------------------------------------------------


def test_the_preview_payload_carries_similar_contacts() -> None:
    result = OrchestrateResult.preview(
        transaction_id=uuid.uuid4(),
        skill_id="supplier-invoice",
        legs=[PreviewLeg("5000", "Office Expenses", "Expense", 10000, 0, "paper")],
        total_pence=10000,
        formance_preview=[],
        counterparty_required=True,
        suggested_counterparty={"name": "Ryman", "uses": None},
        similar_contacts=[
            {"id": str(uuid.uuid4()), "name": "Ryman", "type": "supplier", "score": 0.9}
        ],
    )

    payload = _preview_content(result)

    assert payload["counterparty_required"] is True
    assert payload["suggested_counterparty"] == {"name": "Ryman", "uses": None}
    assert payload["similar_contacts"][0]["name"] == "Ryman"
    assert payload["similar_contacts"][0]["score"] == 0.9
