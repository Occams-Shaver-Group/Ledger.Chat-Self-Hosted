"""SEC-F4 — the invoice PDF renders book data, so it must not render markup.

Two independent defects, one shared assumption: the PDF pipeline was
configured as a TRUSTED renderer while its input is DATA from the book.

1. ``Environment(loader=...)`` has ``autoescape=False`` by default, so every
   ``{{ ... }}`` reached the HTML verbatim. A customer name of
   ``<img src="file:///etc/passwd">`` — or a line description, or the notes —
   became live markup in a document that is then handed to the caller.
2. ``HTML(string=html).write_pdf()`` uses WeasyPrint's default fetcher, which
   resolves ``file://`` and ``http(s)://``: a ``url()`` in CSS or a tag's
   ``src`` made the API read a local file into the PDF, or issue a request to
   an attacker's host.

Escaping stops the markup. The fetcher is the half that survives a future
``|safe``, so both are asserted here. WeasyPrint cannot load its system
libraries on every machine, so the fetcher wiring is asserted against a fake
``weasyprint`` module; the template needs no external resource, so nothing
legitimate is refused.
"""

from __future__ import annotations

import sys
import types
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.services.invoice_service import (
    InvoiceService,
    _pdf_url_fetcher,
    render_pdf_bytes,
)

PAYLOAD = '<img src="file:///etc/passwd">'


def _line(description: str = "Consulting") -> SimpleNamespace:
    return SimpleNamespace(
        description=description,
        vat_rate="20%",
        quantity=1,
        unit_price=100_000,
        vat_amount=20_000,
        line_total=120_000,
        reverse_charge=False,
    )


def _contact(**overrides) -> SimpleNamespace:
    fields = dict(
        name="Acme Ltd",
        company=None,
        address_line1="1 High Street",
        address_line2=None,
        city="London",
        postcode="E1 1AA",
        country="United Kingdom",
        vat_number=None,
    )
    fields.update(overrides)
    return SimpleNamespace(**fields)


def _invoice(*, lines=None, notes=None, contact=None) -> SimpleNamespace:
    return SimpleNamespace(
        reference="INV-2026-0001",
        status="draft",
        issue_date=date(2026, 6, 27),
        due_date=date(2026, 7, 27),
        currency="GBP",
        contact=contact,
        notes=notes,
        subtotal=100_000,
        vat_total=20_000,
        total=120_000,
        lines=lines or [_line()],
    )


def _seller() -> SimpleNamespace:
    return SimpleNamespace(
        name="Seller Ltd",
        address_line1="1 High Street",
        address_line2=None,
        city="London",
        postcode="E1 1AA",
        country="United Kingdom",
        company_number=None,
        vat_registered=True,
        vat_number="GB123456789",
        email=None,
        phone=None,
    )


async def _render(monkeypatch, invoice) -> str:
    monkeypatch.setattr(
        InvoiceService, "_resolve_invoice_seller", AsyncMock(return_value=_seller())
    )
    return await InvoiceService.render_invoice_html(AsyncMock(), invoice)


@pytest.mark.asyncio
async def test_a_customer_name_cannot_inject_markup(monkeypatch) -> None:
    """The exact exploit: a name that is really a file:// image tag."""
    html = await _render(monkeypatch, _invoice(contact=_contact(name=PAYLOAD)))

    assert "<img" not in html
    assert "&lt;img" in html
    assert 'src="file:///etc/passwd"' not in html


@pytest.mark.asyncio
async def test_a_contact_address_cannot_inject_markup(monkeypatch) -> None:
    html = await _render(
        monkeypatch,
        _invoice(contact=_contact(address_line1="<script>alert(1)</script>")),
    )

    assert "<script" not in html
    assert "&lt;script" in html


@pytest.mark.asyncio
async def test_a_line_description_cannot_inject_markup(monkeypatch) -> None:
    html = await _render(monkeypatch, _invoice(lines=[_line(description=PAYLOAD)]))

    assert "<img" not in html
    assert "&lt;img" in html


@pytest.mark.asyncio
async def test_the_notes_cannot_inject_markup(monkeypatch) -> None:
    html = await _render(
        monkeypatch, _invoice(notes="<iframe src=http://attacker.test></iframe>")
    )

    assert "<iframe" not in html
    assert "&lt;iframe" in html


class _FakeURLFetcher:
    """Stand-in for WeasyPrint 70's URLFetcher; only data: is allowed."""

    def __init__(self, allowed_protocols=None, **kwargs):
        self.allowed_protocols = allowed_protocols

    def __call__(self, url):
        if not str(url).startswith("data:"):
            raise ValueError(f"URI uses disallowed protocol: {url}")
        return {"string": b"x", "mime_type": "text/plain"}


def _install_fake_urls(monkeypatch) -> None:
    fake_urls = types.ModuleType("weasyprint.urls")
    fake_urls.URLFetcher = _FakeURLFetcher
    fake_pkg = types.ModuleType("weasyprint")
    fake_pkg.urls = fake_urls
    monkeypatch.setitem(sys.modules, "weasyprint", fake_pkg)
    monkeypatch.setitem(sys.modules, "weasyprint.urls", fake_urls)


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "http://attacker.test/pixel.png",
        "https://attacker.test/pixel.png",
        "ftp://attacker.test/x",
    ],
)
def test_the_renderer_refuses_file_and_network_resources(
    monkeypatch, url: str
) -> None:
    """WeasyPrint's default fetcher resolves all of these; ours resolves none."""
    _install_fake_urls(monkeypatch)
    fetcher = _pdf_url_fetcher()

    assert fetcher.allowed_protocols == {"data"}
    with pytest.raises(ValueError):
        fetcher(url)


def test_a_data_uri_is_allowed(monkeypatch) -> None:
    """``data:`` carries its own bytes, so it can reach nothing."""
    _install_fake_urls(monkeypatch)
    fetcher = _pdf_url_fetcher()

    result = fetcher("data:text/plain,hello")

    assert result["mime_type"] == "text/plain"


def test_render_pdf_bytes_installs_the_refusing_fetcher(monkeypatch) -> None:
    """The policy is only worth having if the render actually uses it."""
    seen: dict[str, object] = {}

    class _FakeHTML:
        def __init__(self, **kwargs):
            seen.update(kwargs)

        def write_pdf(self) -> bytes:
            return b"%PDF-fake"

    fake_urls = types.ModuleType("weasyprint.urls")
    fake_urls.URLFetcher = _FakeURLFetcher
    fake = types.ModuleType("weasyprint")
    fake.HTML = _FakeHTML
    fake.urls = fake_urls
    monkeypatch.setitem(sys.modules, "weasyprint", fake)
    monkeypatch.setitem(sys.modules, "weasyprint.urls", fake_urls)

    out = render_pdf_bytes("<html></html>")

    assert out == b"%PDF-fake"
    assert seen["string"] == "<html></html>"
    assert callable(seen["url_fetcher"])
