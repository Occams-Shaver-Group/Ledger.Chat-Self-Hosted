"""Playwright e2e — Year end close -> pack download -> reopen (Slice 7).

Runs the real chat-ui/index.html in headless Chromium against a mocked
HTTP API (Playwright route interception). The server is a tiny local static
server serving the page; no accounting API or database is needed.

The test skips cleanly when Playwright or a Chromium binary is unavailable.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import pytest

CHATUI_INDEX = Path(__file__).resolve().parents[1] / "index.html"
ENTITY_ID = "e1"
PERIOD_ID = "p1"
FILING_ID = "f1"
CLOSE_REQ_ID = "req-close-001"
REOPEN_REQ_ID = "req-reopen-002"


class _StaticHandler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            body = CHATUI_INDEX.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return
        # Chromium downloads bypass page.route in some builds, so the static
        # test server serves the pack bytes for the one downloaded filename.
        if path.startswith(f"/api/year-end/periods/{PERIOD_ID}/pack/"):
            filename = path.rsplit("/", 1)[-1]
            body = (
                b"PK\x03\x04fake-zip"
                if filename.endswith(".zip")
                else b"readme"
            )
            self.send_response(200)
            self.send_header(
                "Content-Type",
                "application/zip"
                if filename.endswith(".zip")
                else "text/plain; charset=utf-8",
            )
            self.send_header(
                "Content-Disposition", f'attachment; filename="{filename}"'
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def log_message(self, *_args):
        pass


@pytest.fixture
def static_page_url():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _StaticHandler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    host, port = httpd.server_address
    try:
        yield f"http://{host}:{port}/"
    finally:
        httpd.shutdown()
        httpd.server_close()


class _MockApi:
    def __init__(self) -> None:
        self.entity = {
            "id": ENTITY_ID,
            "name": "Acme Ltd",
            "legal_type": "limited_company",
            "framework": "uk-gaap",
            "fiscal_year_start": "04-01",
            "accounting_reference_date": "2026-03-31",
            "currency": "GBP",
            "currency_symbol": "\u00a3",
            "currency_locale": "en-GB",
            "vat_registered": True,
            "vat_number": "GB123456789",
            "vat_scheme": "standard",
            "is_active": True,
        }
        self.period = {
            "id": PERIOD_ID,
            "entity_id": ENTITY_ID,
            "fiscal_year_start": "2026-04-01",
            "fiscal_year_end": "2027-03-31",
            "status": "open",
            "retained_earnings_account_id": None,
            "net_profit_minor": None,
            "closing_journal_id": None,
            "reversal_journal_id": None,
            "pack_version": 1,
            "pack_superseded_at": None,
            "closed_at": None,
            "closed_by": None,
            "reopened_at": None,
            "reopened_by": None,
            "reopen_reason": None,
            "approval_request_id": None,
            "created_at": "2026-12-01T09:00:00Z",
            "updated_at": "2026-12-01T09:00:00Z",
        }
        self.filings = [
            {
                "id": FILING_ID,
                "entity_id": ENTITY_ID,
                "regime": "uk_ct",
                "start_date": "2026-04-01",
                "end_date": "2027-03-31",
                "label": "CT accounting period 2026-04-01 to 2027-03-31",
                "statutory_reference": None,
                "created_at": "2026-12-01T09:00:00Z",
                "updated_at": "2026-12-01T09:00:00Z",
            }
        ]
        self.close_calls = 0
        self.reopen_calls = 0
        self.open_bodies: list[dict] = []
        self.filing_posts: list[dict] = []
        self.filing_patches: list[dict] = []
        self.entity_patches: list[dict] = []
        self.reopen_bodies: list[dict] = []
        self.pack_file_requests: list[str] = []

    def json(self, route, status: int, payload) -> None:
        route.fulfill(
            status=status,
            content_type="application/json",
            body=json.dumps(payload),
        )

    def handle(self, route) -> None:
        req = route.request
        url = urlparse(req.url)
        path = url.path
        method = req.method

        try:
            body = json.loads(req.post_data) if req.post_data else None
        except (TypeError, ValueError):
            body = None

        # ---- generic panes ----
        if path == "/api/session":
            return self.json(route, 200, {"authenticated": True})
        if path == "/api/health":
            return self.json(route, 200, {"backend": "connected"})
        if path == "/api/entities" and method == "GET":
            return self.json(route, 200, [self.entity])
        if path == f"/api/entities/{ENTITY_ID}" and method == "PATCH":
            self.entity_patches.append(body or {})
            if body:
                self.entity.update(body)
            return self.json(route, 200, self.entity)
        if path == "/api/contacts":
            return self.json(route, 200, {"contacts": []})
        if path == "/api/invoices":
            return self.json(route, 200, {"invoices": [], "total": 0})
        if path == "/api/orchestrator/pending":
            return self.json(route, 200, {"transactions": []})
        if path.startswith("/api/reports/formance/"):
            return self.json(
                route,
                200,
                {
                    "report_type": "pl",
                    "report": {"sections": {}, "profit": 0},
                    "cross_check": {"ok": True, "diffs": []},
                },
            )
        if path == "/api/books":
            return self.json(
                route, 200, {"status": "ok", "markdown": "Books ready.", "sources": {}}
            )

        # ---- year-end periods ----
        if path == "/api/year-end/periods" and method == "GET":
            return self.json(route, 200, [dict(self.period)])
        if path == "/api/year-end/periods" and method == "POST":
            self.open_bodies.append(body or {})
            return self.json(route, 201, dict(self.period))
        if path == f"/api/year-end/periods/{PERIOD_ID}/review":
            self.period["status"] = "review"
            return self.json(
                route,
                200,
                {
                    "close_id": PERIOD_ID,
                    "ok": False,
                    "checks": [
                        {
                            "key": "draft_journals",
                            "severity": "blocking",
                            "ok": False,
                            "message": "1 draft journal is unposted",
                        },
                        {
                            "key": "open_vat_periods",
                            "severity": "warning",
                            "ok": False,
                            "message": "VAT period is open",
                        },
                        {
                            "key": "retained_earnings",
                            "severity": "blocking",
                            "ok": True,
                            "message": "retained earnings account ready",
                        },
                    ],
                },
            )
        if path == f"/api/year-end/periods/{PERIOD_ID}/close":
            self.close_calls += 1
            if self.close_calls == 1:
                self.period["approval_request_id"] = CLOSE_REQ_ID
                return self.json(
                    route,
                    409,
                    {
                        "detail": {
                            "type": "approval_required",
                            "approval_request_id": CLOSE_REQ_ID,
                            "message": "year-end close requires a second distinct owner or admin approval",
                        }
                    },
                )
            self.period.update(
                {
                    "status": "closed",
                    "closed_at": "2026-12-17T12:00:00Z",
                    "closed_by": "user-1",
                    "net_profit_minor": 123456,
                    "retained_earnings_account_id": "acct-retained",
                    "approval_request_id": CLOSE_REQ_ID,
                }
            )
            return self.json(route, 200, dict(self.period))
        if path == f"/api/year-end/periods/{PERIOD_ID}/reopen":
            self.reopen_calls += 1
            self.reopen_bodies.append(body or {})
            if self.reopen_calls == 1:
                self.period["approval_request_id"] = REOPEN_REQ_ID
                return self.json(
                    route,
                    409,
                    {
                        "detail": {
                            "type": "approval_required",
                            "approval_request_id": REOPEN_REQ_ID,
                            "message": "year-end reopen requires a second distinct owner or admin approval",
                        }
                    },
                )
            self.period.update(
                {
                    "status": "reopened",
                    "reopened_at": "2026-12-17T12:30:00Z",
                    "reopened_by": "user-2",
                    "reopen_reason": (body or {}).get("reason", ""),
                    "pack_superseded_at": "2026-12-17T12:30:00Z",
                    "approval_request_id": REOPEN_REQ_ID,
                }
            )
            return self.json(route, 200, dict(self.period))
        if path == f"/api/year-end/periods/{PERIOD_ID}/pack":
            if self.period["status"] not in ("closed", "reopened"):
                return self.json(
                    route,
                    404,
                    {
                        "detail": {
                            "type": "pack_not_built",
                            "message": "no accounts pack has been built for this close",
                        }
                    },
                )
            superseded = self.period["status"] == "reopened"
            return self.json(
                route,
                200,
                {
                    "close_id": PERIOD_ID,
                    "entity_id": ENTITY_ID,
                    "period": "year ending 2027-03-31",
                    "pack_version": 1,
                    "superseded": superseded,
                    "manifest": {"pack_version": 1},
                    "files": [
                        {
                            "filename": "00-README.txt",
                            "content_type": "text/plain; charset=utf-8",
                            "bytes": 2048,
                            "sha256": "a" * 64,
                        },
                        {
                            "filename": "accounts-pack.zip",
                            "content_type": "application/zip",
                            "bytes": 4096,
                            "sha256": "b" * 64,
                        },
                    ],
                },
            )
        if path.startswith(f"/api/year-end/periods/{PERIOD_ID}/pack/"):
            filename = path.rsplit("/", 1)[-1]
            self.pack_file_requests.append(filename)
            content = b"PK\x03\x04fake-zip" if filename.endswith(".zip") else b"readme"
            route.fulfill(
                status=200,
                body=content,
                headers={
                    "Content-Type": "application/zip"
                    if filename.endswith(".zip")
                    else "text/plain; charset=utf-8",
                    "Content-Disposition": f'attachment; filename="{filename}"',
                    "Content-Length": str(len(content)),
                },
            )
            return

        # ---- filing periods ----
        if path == f"/api/entities/{ENTITY_ID}/filing-periods" and method == "GET":
            return self.json(route, 200, list(self.filings))
        if path == f"/api/entities/{ENTITY_ID}/filing-periods" and method == "POST":
            self.filing_posts.append(body or {})
            new_row = {
                "id": "f2",
                "entity_id": ENTITY_ID,
                "regime": (body or {}).get("regime"),
                "start_date": (body or {}).get("start_date"),
                "end_date": (body or {}).get("end_date"),
                "label": (body or {}).get("label"),
                "statutory_reference": (body or {}).get("statutory_reference"),
                "created_at": "2026-12-17T12:00:00Z",
                "updated_at": "2026-12-17T12:00:00Z",
            }
            self.filings.append(new_row)
            return self.json(route, 201, new_row)
        if path.startswith(f"/api/entities/{ENTITY_ID}/filing-periods/") and method == "PATCH":
            self.filing_patches.append(body or {})
            fid = path.rsplit("/", 1)[-1]
            for row in self.filings:
                if row["id"] == fid:
                    row.update(body or {})
                    return self.json(route, 200, row)
            return self.json(route, 404, {"detail": {"type": "filing_period_not_found"}})

        return self.json(route, 200, {})


def _launch(p):
    try:
        return p.chromium.launch(headless=True)
    except Exception as exc:  # pragma: no cover - environment dependent
        pytest.skip(f"chromium unavailable for Playwright: {exc}")


def test_year_end_close_pack_download_and_reopen_flow(static_page_url):
    sync_api = pytest.importorskip("playwright.sync_api")
    expect = sync_api.expect
    mock = _MockApi()

    with sync_api.sync_playwright() as p:
        browser = _launch(p)
        context = browser.new_context(
            viewport={"width": 1400, "height": 900}, accept_downloads=True
        )
        page = context.new_page()
        page_errors: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))

        # External font requests never leave the test machine.
        page.route(
            lambda url: url.startswith("https://"),
            lambda route: route.abort(),
        )
        page.route("**/api/**", mock.handle)

        page.goto(static_page_url, wait_until="domcontentloaded")
        expect(page.locator("#entity-select")).to_have_value(ENTITY_ID)

        # ---- open the Year end tab next to Reports ----
        page.locator("#tab-year-end").click()
        expect(page.locator("#year-end-pane")).to_be_visible()
        expect(page.locator("#ye-period-details")).to_be_visible()
        expect(page.locator("#ye-status-chip")).to_have_text("Open")
        expect(page.locator("#ye-filing-list")).to_contain_text(
            "Matches accounting year"
        )
        expect(page.locator("#ye-fiscal-start")).to_contain_text("04-01")
        expect(page.locator("#ye-ard-input")).to_have_value("2026-03-31")

        # ---- ARD edit goes through the entity PATCH proxy ----
        page.locator("#ye-ard-input").fill("2027-03-31")
        page.locator("#ye-ard-save").click()
        expect(page.locator("#ye-entity-status")).to_contain_text("ARD saved")
        assert mock.entity_patches[-1] == {
            "accounting_reference_date": "2027-03-31",
            "fiscal_year_start": "04-01",
        }

        # ---- open / select the period ----
        page.locator("#ye-year-ending").fill("2027-03-31")
        page.locator("#ye-open-period-btn").click()
        expect(page.locator("#ye-period-status")).to_contain_text("is open")
        assert mock.open_bodies[-1] == {
            "entity_id": ENTITY_ID,
            "year_ending": "2027-03-31",
        }

        # ---- review checklist: blocking vs warning vs passed ----
        page.locator("#ye-review-btn").click()
        expect(page.locator("#ye-review-result")).to_contain_text("Blocking (1)")
        expect(page.locator("#ye-review-result")).to_contain_text("Warnings (1)")
        expect(page.locator("#ye-review-result")).to_contain_text("Passed (1)")
        expect(page.locator("#ye-review-result")).to_contain_text(
            "1 draft journal is unposted"
        )
        expect(page.locator("#ye-status-chip")).to_have_text("In review")

        # ---- filing periods: client validation, then add a matching period ----
        page.locator("#ye-filing-add-btn").click()
        expect(page.locator("#ye-filing-form")).to_be_visible()
        page.locator("#ye-filing-regime").select_option("uk_income_tax")
        page.locator("#ye-filing-start").fill("2026-04-05")
        page.locator("#ye-filing-end").fill("2027-04-05")
        page.locator("#ye-filing-label").fill("Bad tax year")
        page.locator("#ye-filing-save").click()
        expect(page.locator("#ye-filing-form-error")).to_contain_text("6 April")
        assert mock.filing_posts == []

        page.locator("#ye-filing-regime").select_option("uk_ct")
        page.locator("#ye-filing-start").fill("2026-04-01")
        page.locator("#ye-filing-end").fill("2027-03-31")
        page.locator("#ye-filing-label").fill("New CT period")
        page.locator("#ye-filing-reference").fill("CT-2027")
        page.locator("#ye-filing-save").click()
        expect(page.locator("#ye-filing-list")).to_contain_text("New CT period")
        assert mock.filing_posts[-1]["regime"] == "uk_ct"
        assert mock.filing_posts[-1]["label"] == "New CT period"
        assert mock.filing_posts[-1]["statutory_reference"] == "CT-2027"

        # ---- close: first click approval_required, second click closes ----
        page.locator("#ye-close-btn").click()
        expect(page.locator("#ye-close-overlay")).to_be_visible()
        expect(page.locator("#ye-close-preview")).to_contain_text(
            "2026-04-01 to 2027-03-31"
        )
        page.locator("#ye-close-confirm").click()
        expect(page.locator("#ye-close-error")).to_contain_text(
            "Awaiting second owner/admin approval"
        )
        expect(page.locator("#ye-close-error")).to_contain_text(CLOSE_REQ_ID)
        expect(page.locator("#ye-close-overlay")).to_be_visible()
        expect(page.locator("#ye-close-confirm")).to_be_enabled()

        page.locator("#ye-close-confirm").click()
        expect(page.locator("#ye-close-overlay")).to_be_hidden()
        expect(page.locator("#ye-status-chip")).to_have_text("Closed")
        expect(page.locator("#ye-period-status")).to_contain_text("closed and locked")
        expect(page.locator("#ye-pack-files .ye-item")).to_have_count(2)
        expect(page.locator("#ye-pack-version")).to_contain_text("Pack version 1")
        expect(page.locator("#ye-pack-superseded")).to_be_hidden()
        expect(page.locator("#ye-net-profit")).to_contain_text("1,234.56")
        assert mock.close_calls == 2

        # ---- download a pack file (and the ZIP link is present) ----
        zip_link = page.locator("#ye-pack-zip")
        expect(zip_link).to_have_attribute(
            "href", f"/api/year-end/periods/{PERIOD_ID}/pack/accounts-pack.zip"
        )
        file_link = page.locator("#ye-pack-files .ye-item", has_text="accounts-pack.zip").locator(
            "a.ye-download"
        )
        with page.expect_download() as download_info:
            file_link.click()
        download = download_info.value
        assert download.suggested_filename == "accounts-pack.zip"
        assert download.failure() is None
        downloaded = Path(download.path()).read_bytes()
        assert downloaded.startswith(b"PK\x03\x04")

        # ---- reopen: typed confirmation + reason, then two-call approval ----
        page.locator("#ye-reopen-btn").click()
        expect(page.locator("#ye-reopen-overlay")).to_be_visible()
        expect(page.locator("#ye-reopen-confirm")).to_be_disabled()
        page.locator("#ye-reopen-reason").fill("Fix a misposted invoice")
        expect(page.locator("#ye-reopen-confirm")).to_be_disabled()
        page.locator("#ye-reopen-confirm-text").fill("REOPEN")
        expect(page.locator("#ye-reopen-confirm")).to_be_enabled()
        page.locator("#ye-reopen-confirm").click()
        expect(page.locator("#ye-reopen-error")).to_contain_text(
            "Awaiting second owner/admin approval"
        )
        expect(page.locator("#ye-reopen-error")).to_contain_text(REOPEN_REQ_ID)
        expect(page.locator("#ye-reopen-overlay")).to_be_visible()
        expect(page.locator("#ye-reopen-confirm")).to_be_enabled()

        page.locator("#ye-reopen-confirm").click()
        expect(page.locator("#ye-reopen-overlay")).to_be_hidden()
        expect(page.locator("#ye-status-chip")).to_have_text("Reopened")
        expect(page.locator("#ye-period-status")).to_contain_text("reopened")
        expect(page.locator("#ye-pack-superseded")).to_be_visible()
        expect(page.locator("#ye-pack-superseded")).to_contain_text(
            "Pack superseded"
        )
        expect(page.locator("#ye-pack-superseded")).to_contain_text("do not file")
        expect(page.locator("#ye-pack-files .ye-item")).to_have_count(2)
        assert mock.reopen_calls == 2
        assert all(
            b.get("reason") == "Fix a misposted invoice"
            for b in mock.reopen_bodies
        )

        # ---- tabs switch back to Reports and back again ----
        page.locator("#tab-reports").click()
        expect(page.locator("#reports-pane")).to_be_visible()
        expect(page.locator("#year-end-pane")).to_be_hidden()
        page.locator("#tab-year-end").click()
        expect(page.locator("#year-end-pane")).to_be_visible()

        # ---- 390px layout stays inside the viewport ----
        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_timeout(150)
        fits = page.evaluate(
            """() => {
              var pane = document.getElementById('year-end-pane');
              var body = document.getElementById('year-end-body');
              if (!pane || !body) return false;
              var r = pane.getBoundingClientRect();
              return r.left >= -1 && r.right <= window.innerWidth + 1 &&
                body.scrollWidth <= body.clientWidth + 1;
            }"""
        )
        assert fits is True

        assert page_errors == [], page_errors
        context.close()
        browser.close()
