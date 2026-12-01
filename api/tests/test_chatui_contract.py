# /Users/johnpellew/agentic-accounting-v3/api/tests/test_chatui_contract.py

"""Contract F7 + F10 — static DOM contract test for the chat-ui frontend.

Reads chat-ui/index.html directly (no browser harness) and asserts the
7 required preview/approval DOM ids exist, and that the JavaScript
references all 4 orchestrator endpoints.  Also asserts the F10 reports
pane: the 8 report DOM ids and the /api/reports/formance/ endpoint
reference.  Prevents UI drift: if a pane is renamed or the wiring is
removed, this fails.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

CHATUI_INDEX = Path(__file__).resolve().parents[2] / "chat-ui" / "index.html"

REQUIRED_DOM_IDS = [
    "orchestrator-preview",
    "preview-legs",
    "preview-total",
    "preview-approve",
    "preview-reject",
    "preview-status",
    "pending-drafts",
]

ORCHESTRATOR_ENDPOINTS = [
    "/api/orchestrator/message",
    "/api/orchestrator/approve",
    "/api/orchestrator/reject",
    "/api/orchestrator/pending",
]

REPORT_DOM_IDS = [
    "reports-pane",
    "report-type-select",
    "report-period-start",
    "report-period-end",
    "report-as-at",
    "report-fetch",
    "report-output",
    "report-crosscheck",
]

REPORT_ENDPOINTS = [
    "/api/reports/formance/",
]

# Contract F20 — the entity switcher: stable DOM ids, the entity list
# endpoint, and the entity_id query wiring in the JS.
ENTITY_DOM_IDS = [
    "entity-select",
    "entity-label",
]

ENTITY_ENDPOINTS = [
    "/api/entities",
]

# Contract F23 — the Books-in-plain-English panel + the mock-world strings
# that must be GONE from the rebuilt page.
BOOKS_DOM_IDS = [
    "books-panel",
    "books-output",
]

BOOKS_ENDPOINTS = [
    "/api/books",
]

# Contract F27 — the restored admin surface: add company, company details,
# contacts (per selected company since issue #6) and the users list, all
# wired to the real pipeline.
ADMIN_DOM_IDS = [
    "add-company-btn",
    "add-company-overlay",
    "company-admin-btn",
    "company-admin-overlay",
    # Issue #9 — the company modal's Delete company button.
    "delete-company-btn",
    "contacts-panel",
    "contacts-list",
    "contact-name",
    "contact-type",
    "contact-email",
    "contact-add",
    "users-list",
]

ADMIN_ENDPOINTS = [
    "/api/contacts",
    "/api/users",
]

# Contract F37 — the account drill-down modal: clicking a 4-digit code cell
# opens it (it no longer fills the chat input) and it fetches the proxy
# route with the current entity.
ACCOUNT_DOM_IDS = [
    "account-modal",
    "account-modal-title",
    "account-modal-body",
]

ACCOUNT_ENDPOINTS = [
    "/api/accounts/",
]

# Contract F38 — document upload: the paperclip + hidden file input post
# multipart to the proxy, and the preview pane carries the collapsible
# "Extracted text" panel fed by the response's source_text.
DOCUMENT_DOM_IDS = [
    "attach-btn",
    "file-input",
    "extract-panel",
    "extract-text",
]

DOCUMENT_ENDPOINTS = [
    "/api/orchestrator/document",
]

FORBIDDEN_STRINGS = [
    "brightwork",
    "/api/companies",
    "/api/dashboard",
    "/ws/chat",
]

# Contract F42 — rich + editable contacts: the add form gains the model's
# optional fields, and each row's Edit button opens a modal pre-filled with
# ALL fields that PATCHes the new proxy.
CONTACT_RICH_ADD_DOM_IDS = [
    "contact-company",
    "contact-phone",
    "contact-address1",
    "contact-address2",
    "contact-city",
    "contact-postcode",
    "contact-country",
]

CONTACT_EDIT_DOM_IDS = [
    "contact-edit-overlay",
    "contact-edit-name",
    "contact-edit-type",
    "contact-edit-company",
    "contact-edit-email",
    "contact-edit-phone",
    "contact-edit-address1",
    "contact-edit-address2",
    "contact-edit-city",
    "contact-edit-postcode",
    "contact-edit-country",
    "contact-edit-submit",
]


@pytest.fixture(scope="module")
def html() -> str:
    assert CHATUI_INDEX.exists(), f"chat-ui/index.html missing at {CHATUI_INDEX}"
    return CHATUI_INDEX.read_text(encoding="utf-8")


@pytest.mark.parametrize("dom_id", REQUIRED_DOM_IDS)
def test_required_dom_id_present(html: str, dom_id: str) -> None:
    assert f'id="{dom_id}"' in html


@pytest.mark.parametrize("endpoint", ORCHESTRATOR_ENDPOINTS)
def test_js_references_orchestrator_endpoint(html: str, endpoint: str) -> None:
    assert endpoint in html


# Issue #22 — the page and the API must agree on the statuses of a successful
# /orchestrator/message.  F66 added "advice" to the API while a page built
# before the deploy could only print "Unexpected orchestrator response (200)".
# Every 2xx status the route can return must have a renderer in the page (and
# the page's answer fallback covers a future one, which this pins).

ORCHESTRATOR_ROUTE = (
    Path(__file__).resolve().parents[1] / "src" / "routes" / "orchestrator.py"
)


def _message_statuses() -> list[str]:
    """The status values the /message route can put in a 200 body."""
    source = ORCHESTRATOR_ROUTE.read_text(encoding="utf-8")
    # The message route's own 200 branches, plus the clarification branch in
    # _error_response (also a 200), and nothing else.
    start = source.index("async def message(")
    end = source.index("async def document(")
    message_body = source[start:end]
    error_response = source[source.index("def _error_response("):start]
    statuses = set(re.findall(r'"status":\s*"([a-z_]+)"', message_body))
    statuses |= set(re.findall(r'"status":\s*"([a-z_]+)"', error_response))
    return sorted(statuses)


def test_every_orchestrator_message_status_is_rendered_by_the_page() -> None:
    """Issue #22 — adding a status to the API must not strand the page."""
    statuses = _message_statuses()
    assert {"advice", "answer", "preview", "clarification"} <= set(statuses)

    html = CHATUI_INDEX.read_text(encoding="utf-8")
    for status in statuses:
        assert "data.status === '" + status + "'" in html, (
            f"the API can answer status {status!r} but chat-ui/index.html has "
            "no branch for it — the page would show 'Unexpected orchestrator "
            "response (200)'"
        )
    # And a status this page has never heard of still renders an answer body.
    assert "function isAnswerBody(data)" in html
    assert "if (data.status === 'advice' || isAnswerBody(data))" in html


@pytest.mark.parametrize("dom_id", REPORT_DOM_IDS)
def test_required_report_dom_id_present(html: str, dom_id: str) -> None:
    assert f'id="{dom_id}"' in html


@pytest.mark.parametrize("endpoint", REPORT_ENDPOINTS)
def test_js_references_report_endpoint(html: str, endpoint: str) -> None:
    assert endpoint in html


@pytest.mark.parametrize("dom_id", ENTITY_DOM_IDS)
def test_required_entity_dom_id_present(html: str, dom_id: str) -> None:
    assert f'id="{dom_id}"' in html


@pytest.mark.parametrize("endpoint", ENTITY_ENDPOINTS)
def test_js_references_entities_endpoint(html: str, endpoint: str) -> None:
    assert endpoint in html


@pytest.mark.parametrize("dom_id", BOOKS_DOM_IDS)
def test_required_books_dom_id_present(html: str, dom_id: str) -> None:
    assert f'id="{dom_id}"' in html


@pytest.mark.parametrize("endpoint", BOOKS_ENDPOINTS)
def test_js_references_books_endpoint(html: str, endpoint: str) -> None:
    assert endpoint in html


@pytest.mark.parametrize("dom_id", ADMIN_DOM_IDS)
def test_required_admin_dom_id_present(html: str, dom_id: str) -> None:
    assert f'id="{dom_id}"' in html


@pytest.mark.parametrize("endpoint", ADMIN_ENDPOINTS)
def test_js_references_admin_endpoint(html: str, endpoint: str) -> None:
    assert endpoint in html


def test_delete_company_is_wired_to_the_real_delete_endpoint(html: str) -> None:
    """Issue #9 — the Delete company button calls DELETE on the proxied
    entity URL and reloads the switcher afterwards.

    Static wiring pin: the button exists, the request is a DELETE, and the
    modal states the transaction rule before the user confirms.
    """
    assert 'id="delete-company-btn"' in html
    assert "window.deleteCompany = async function()" in html
    assert "method: 'DELETE'" in html
    assert "encodeURIComponent(e.id)" in html
    assert "A company with transactions cannot be deleted" in html
    # The switcher is reloaded from the API after a successful delete.
    assert "var items = await loadEntitiesFromAPI();" in html
    assert "AppState.entityId = (items && items.length) ? String(items[0].id) : null;" in html


@pytest.mark.parametrize("forbidden", FORBIDDEN_STRINGS)
def test_mock_world_string_absent(html: str, forbidden: str) -> None:
    """Contract F23: the mock world is gone — no mock company identifiers,
    mock dashboard/companies endpoints, or the WS chat bridge may remain in
    the rebuilt page."""
    assert forbidden not in html


@pytest.mark.parametrize("dom_id", ACCOUNT_DOM_IDS)
def test_required_account_dom_id_present(html: str, dom_id: str) -> None:
    assert f'id="{dom_id}"' in html


@pytest.mark.parametrize("endpoint", ACCOUNT_ENDPOINTS)
def test_js_references_account_drilldown_endpoint(html: str, endpoint: str) -> None:
    assert endpoint in html


def test_table_cell_click_opens_account_modal(html: str) -> None:
    """Contract F37 — sendTableCellQuery opens the account modal via
    openAccount(code) and no longer fills + sends a chat message.  Only
    4-digit codes are accepted; the modal renders the running balance."""
    assert "openAccount(code)" in html
    assert "function openAccount(code)" in html
    assert "function closeAccount()" in html
    # The old chat-input behaviour is REMOVED.
    assert "show account detail for code" not in html
    assert "input.value = query" not in html
    # The 4-digit guard is re-checked before opening.
    assert "/^\\d{4}$/.test(code)" in html
    # The modal table carries the running balance and money formatting.
    assert "running_balance_pence" in html
    assert "balance_pence" in html


def test_entity_id_query_wiring_present(html: str) -> None:
    """The JS wires ?entity_id=<selected> into EVERY orchestrator/report
    call when an entity is selected — pinned per call site so a future
    regression that drops one call site's scope is caught."""
    assert "entity_id=" in html
    # approve / reject / pending fetch through the scoped helper
    assert "entityUrl('/api/orchestrator/approve')" in html
    assert "entityUrl('/api/orchestrator/reject')" in html
    assert "entityUrl('/api/orchestrator/pending')" in html
    # message carries the entity in the request body
    assert "body.entity_id = AppState.entityId" in html
    # report fetch appends the entity param
    assert "var eqs = entityParam();" in html
    assert "'/api/reports/formance/'" in html


def test_message_carries_conversation_history(html: str) -> None:
    """Contract F35 — every orchestrator message carries the bounded
    conversation history (user turns + clarification/preview assistant
    turns), so the clarification loop remembers what was already agreed."""
    assert "body.history = chatHistory" in html
    assert "pushChatHistory('user', text)" in html
    assert "pushChatHistory('assistant', clar)" in html
    assert "chatHistory.length > 14" in html


def test_per_pane_generation_counters(html: str) -> None:
    """Contract F23 — loadFormanceReport() and loadBooks() each own a
    generation counter, and each loader guards BOTH of its DOM writes
    (success path and catch path) against its own counter.

    A single shared reqGen breaks the Formance pane: init() and
    switchEntity() call loadFormanceReport() then loadBooks() synchronously,
    so the books call's increment makes the formance response look stale
    forever and the reports pane sticks on 'Loading…'.  Reverting to a
    shared counter, or removing either guard, must fail this test."""
    assert "var myGen = ++formanceGen" in html
    assert "var myGen = ++booksGen" in html
    assert html.count("myGen !== formanceGen") >= 2
    assert html.count("myGen !== booksGen") >= 2


def test_esc_escapes_double_quotes_for_attribute_contexts(html: str) -> None:
    """Contract F23 — esc() escapes double quotes, so table-cell values
    interpolated into data-value="…" attributes in renderTable cannot
    inject attributes (e.g. a cell containing '" onmouseover=…')."""
    assert ".replace(/\"/g, '&quot;')" in html
    # pin that renderTable's data-value uses the ESCAPED cell (not the raw value)
    assert "data-value=\"' + esc(cells[j].trim()) + '\"" in html


def test_add_company_resolves_the_template_server_side(html: str) -> None:
    """Contract F63-3 — the browser no longer builds a COA template name.

    The old formula ('uk_' + legalType + …) made every non-UK jurisdiction a
    bookless company: the entity was committed, then the template 404'd.  The
    modal now asks the API what the jurisdiction offers and sends
    ``setup`` with no ``template_name``; the server resolves it before the
    entity row is written."""
    assert "template_name: 'uk_' + legalType" not in html
    assert "template_name" not in html
    assert "fetch('/api/entities/setup-options')" in html
    assert 'id="add-company-jurisdiction"' in html


def test_opening_balance_pounds_to_pence(html: str) -> None:
    """Contract F27 — the add-company opening balance is converted from
    pounds to pence with Math.round(parseFloat(...) * 100) before it
    becomes the bank opening_balance (pence) in the setup payload."""
    assert "Math.round(parseFloat(openingStr || '0') * 100)" in html
    assert "opening_balance: openingPence" in html


def test_fiscal_year_start_never_null(html: str) -> None:
    """Contract F27 — fiscal_year_start never reaches the API as null.

    F63-3: the Add Company default is the JURISDICTION's, not a hard-coded
    UK tax year; the backend applies the profile default when empty.

    Issue #15 made the Company edit form follow the same rule: a blank field
    keeps the entity's own stored MM-DD instead of stamping the UK tax year
    (04-06) on a US company.
    """
    assert "fiscal_year_start: fys || profile.fiscal_year_default" in html
    save = html.split("window.saveCompanyEdit", 1)[1].split("\n};", 1)[0]
    fiscal = save.split("fiscal_year_start:", 1)[1].split(",", 1)[0]
    assert "e.fiscal_year_start" in fiscal
    assert "'04-06'" not in fiscal
    assert "|| null" not in fiscal


# ---------------------------------------------------------------------------
# Contract F38 — document upload (paperclip → /api/orchestrator/document)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dom_id", DOCUMENT_DOM_IDS)
def test_required_document_dom_id_present(html: str, dom_id: str) -> None:
    assert f'id="{dom_id}"' in html


@pytest.mark.parametrize("endpoint", DOCUMENT_ENDPOINTS)
def test_js_references_document_endpoint(html: str, endpoint: str) -> None:
    assert endpoint in html


def test_file_input_accepts_only_pdf_and_images(html: str) -> None:
    """The hidden file input whitelists the extraction formats."""
    assert 'type="file"' in html
    assert 'accept=".pdf,.jpg,.jpeg,.png"' in html


def test_document_upload_pushes_user_chat_history(html: str) -> None:
    """A document upload becomes a 'user' turn ('Uploaded <filename>') in
    the conversation history so the F35 clarification loop stays coherent."""
    assert "pushChatHistory('user', label)" in html
    assert "'Uploaded ' + file.name" in html


def test_document_upload_shows_reading_status(html: str) -> None:
    assert "setPreviewStatus('Reading document…', 'working')" in html


def test_extracted_text_panel_is_escaped(html: str) -> None:
    """The source_text panel is fed ONLY esc()'d text, never raw content."""
    assert "textEl.innerHTML = esc(sourceText)" in html
    assert "textEl.innerHTML = sourceText" not in html


# ---------------------------------------------------------------------------
# Contract F42 — counterparty columns + rich editable contacts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dom_id", CONTACT_RICH_ADD_DOM_IDS)
def test_contact_add_form_field_present(html: str, dom_id: str) -> None:
    """The contacts add form exposes the model's optional fields."""
    assert f'id="{dom_id}"' in html


@pytest.mark.parametrize("dom_id", CONTACT_EDIT_DOM_IDS)
def test_contact_edit_modal_dom_id_present(html: str, dom_id: str) -> None:
    """The contact-edit modal carries every editable field."""
    assert f'id="{dom_id}"' in html


def test_contacts_list_has_edit_button_opening_prefilled_modal(html: str) -> None:
    """Each contact row renders an Edit button wired to openContactEdit(id),
    which pre-fills the modal from the loaded contact record."""
    assert 'class="contact-edit-btn"' in html
    assert "openContactEdit(" in html
    assert "function openContactEdit(contactId)" in html
    assert "function closeContactEdit()" in html
    assert "async function submitContactEdit()" in html
    assert "contactCache[c.id] = c" in html


def test_contact_edit_patches_the_proxy_and_reloads(html: str) -> None:
    """The edit modal PATCHes /api/contacts/{id} (the F42 proxy) and the
    list reloads from the API afterwards."""
    assert "method: 'PATCH'" in html
    assert "'/api/contacts/' + encodeURIComponent(editContactId || '')" in html
    assert "await loadContacts();" in html
    assert "closeContactEdit();" in html


def test_counterparty_column_in_account_modal_and_aging(html: str) -> None:
    """The F37 account-modal items table AND the aging items table each carry
    exactly one Counterparty column, and the name is fed ONLY through esc().

    A missing counterparty is marked "missing", not dashed: an empty cell reads
    as "nothing to show", when it is a gap in the record (F45).
    """
    assert html.count("<th>Counterparty</th>") == 2
    assert "t.contact_name ? esc(t.contact_name)" in html
    assert "it.contact_name ? esc(it.contact_name)" in html
    assert html.count('class="cp-missing">missing</span>') == 2
    # Never interpolated raw.
    assert "esc(t.contact_name) : " not in html.replace("t.contact_name ? esc(t.contact_name)", "")
    assert ") + esc(t.contact_name" not in html
    assert ") + esc(it.contact_name" not in html


def test_contacts_rows_show_company_and_phone(html: str) -> None:
    """F42: the list rows surface the richer data (company + phone)."""
    assert 'class="contact-company"' in html
    assert "esc(c.company)" in html
    assert "if (c.phone) meta.push(esc(c.phone));" in html
