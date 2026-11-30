# Vendored EN 16931 validation artefacts

These files are **code**, not configuration: the validator must run offline on
a self-hosted install. `SHA256SUMS` pins every vendored file; a test fails if
any digest changes.

## CEN / ConnectingEurope — EUPL 1.2

- Source: https://github.com/ConnectingEurope/eInvoicing-EN16931
- Commit: `b17b2695e5e3e021945c38658326b78a76f80f84` (2026-10-26)
- Licence: European Union Public Licence v1.2 (`LICENSE.txt` upstream)
- Vendored:
  - `cii/CII/uncefact/**` — the UN/CEFACT D16B SCRDM subset XSDs, from
    `cii/schema/D16B SCRDM (Subset)/uncoupled clm/CII` (the uncoupled code
    list variant; 108 → 69 XSD files, imports unchanged).
  - `xslt/EN16931-CII-validation.xslt` — the official compiled Schematron for
    CII (`cii/xslt`).
  - `xslt/EN16931-UBL-validation.xslt` — the official compiled Schematron for
    UBL (`ubl/xslt`).

The compiled XSLT declares `version="1.0"` but uses XSLT 2.0 functions
(`upper-case`, `exists`), so libxslt cannot run it. It is executed with
SaxonC-HE (`saxonche`, MPL 2.0), vendored as a Python dependency, not as a
file here. Proof run with SaxonC-HE 13.1.

## OASIS — UBL 2.1

- Source: https://docs.oasis-open.org/ubl/os-UBL-2.1/UBL-2.1.zip
- Licence: OASIS copyright, free to use and redistribute with attribution
  (see the OASIS UBL 2.1 package).
- Vendored:
  - `ubl/maindoc/UBL-Invoice-2.1.xsd`
  - `ubl/common/*.xsd` — the common modules the invoice schema imports
    (aggregate/basic components, unqualified/qualified datatypes, extension
    and signature components, CCTS). The zip's other 79 document schemas are
    not vendored; only what `UBL-Invoice-2.1.xsd` reaches is kept.

## Reproducing

```sh
curl -sSL -o en16931.tar.gz \
  https://codeload.github.com/ConnectingEurope/eInvoicing-EN16931/tar.gz/b17b2695e5e3e021945c38658326b78a76f80f84
curl -sSL -o ubl.zip https://docs.oasis-open.org/ubl/os-UBL-2.1/UBL-2.1.zip
```

Copy `cii/schema/D16B SCRDM (Subset)/uncoupled clm/CII` to `cii/CII`, the two
`xslt/*.xslt` files, `xsd/maindoc/UBL-Invoice-2.1.xsd` and `xsd/common/*.xsd`;
then regenerate `SHA256SUMS`.
