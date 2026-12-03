---
id: payout
name: Record a marketplace payout
category: transaction
frameworks: [uk-gaap, ifrs, us-gaap]
version: 0.1.0
status: v0
---

# Record a marketplace payout (many sales, one bank credit)

Records one settlement from a marketplace or payment processor: gross sales,
less fees and refunds, arriving as a single net bank credit.

## When to use

- Shopify, Amazon, eBay, Etsy, Stripe or PayPal pays out a period's takings.
- A processor nets its fee out of the settlement rather than invoicing it.
- Refunds were withheld from the payout rather than charged separately.

Do **not** use it for a single customer's payment — that is `customer-receipt`.
Do **not** use it to recognise an invoice — that is `sales-invoice`.

## Why one entry instead of one per sale

The bank statement has one line. Posting each sale separately leaves sixty
journal lines against one bank line, and reconciling them becomes manual work
forever. This entry is the settlement, with the breakdown explicit in its legs.

## The posting

    Dr  bank / clearing account        net
    Dr  fees account                   fees
    Dr  refunds account (contra-rev)   refunds
    Cr  revenue account                gross - VAT
    Cr  VAT account                    VAT

`net = gross - fees - refunds` is **derived**, never supplied. A payout whose
components do not add up is a reconciliation error, not a rounding difference.

Refunds debit a **Revenue** account (contra-revenue). Posting them as an expense
would inflate both revenue and costs and misstate gross margin.

## Clearing convention

Name the marketplace's holding account as `bank_account_code` to model the lag
between settlement and bank deposit; name the bank account to post straight
through. One account code either way, so the choice is explicit rather than
implied by the platform.

## DR/CR construction

| leg | account class | amount | notes |
|-----|---------------|--------|-------|
| Dr | Asset (Bank) | `net_pence` | settlement account — a bank account, or a clearing account such as `1210` to model the deposit lag |
| Dr | Expense (Expense) | `fees_pence` | commission + processing; omitted when zero |
| Dr | Revenue (Revenue) | `refunds_pence` | contra-revenue, debited; omitted when zero |
| Cr | Revenue (Revenue) | `gross_pence - vat_pence` | the period's sales |
| Cr | Liability (CurrentLiability) | `vat_pence` | output tax; omitted when zero |

Debits total `net + fees + refunds = gross`; credits total `(gross - VAT) +
VAT = gross`. At most one leg per account: a payout is one settlement, not one
entry per sale.

## VAT treatment

- The payout carries tax already recognised on the underlying sales, so
  `vat_pence` is the output tax contained in `gross_pence`, not a new charge.
- Standard scheme: Cr `2210` for that amount; the VAT return boxes are computed
  from this ledger as usual.
- Cash scheme: the tax point is the sale, not the payout; the entry is the same
  and `VatService` derives box 1 from invoice dates.
- Marketplaces that remit tax themselves (marketplace facilitator rules): pass
  `vat_pence = 0` and the tax never enters this book — see Edge cases.

## Formance interaction

The settlement account (`bank_account_code`) is declared as the entry's **hub**
— the account the money actually moved through. The shared encoder therefore
emits one posting per non-hub leg, each credit into the hub and each debit out
of it, instead of pairing legs greedily. The asset is the book's base currency
at `GBP/2` precision and amounts are converted from minor units on the wire.
The payout posts as **one** transaction: the bank statement has one line and
the journal has one line, which is the reason this corrector exists. Metadata
carries the platform and payout date, and the reference is the platform's
payout id where one is available.

```json
[
  {"source": "4000", "destination": "1000", "amount": "1000.00", "asset": "GBP/2"}
]
```

## Worked example

A marketplace that bills its fees separately, so the payout is the gross with no
deductions: £1,000.00 of sales, no VAT on this book, £1,000.00 to the bank.

```dr-cr
Dr  1000 Bank Current Account  100000
Cr  4000 Sales                 100000
```

Debits 100000 == credits 100000. One Formance posting.

A realistic settlement carries fees, refunds and VAT — £1,000.00 gross less
£29.00 fees and £50.00 refunds, with £166.67 of VAT, arrives as £921.00. The
entry then has five legs (`tests/unit/test_payout_constructor.py` asserts that
exact case and its balances). Because the settlement is the declared hub, its
mirror is four sends that tell the settlement story:

```
4000 -> 1000   833.33    revenue paid into the settlement account
2210 -> 1000   166.67    VAT paid into the settlement account
1000 -> 5000    29.00    the settlement account paid the fees
1000 -> 4900    50.00    the settlement account paid the refunds
```

The settlement receives 833.33 + 166.67 and pays 29 + 50, netting its posted
921.00, so no balance moves. The worked example above stays the two-leg,
deduction-free case because it is the one the catalogue harness executes; its
single non-hub leg is the credit into the settlement account, which the hub
shape and the greedy pairing both render as the same one posting. F3 in
`docs/investigation/FORMANCE-COVERAGE.md` records why the old greedy pairing
put the VAT account on the wrong side of the deductions.

## Verification checks

- Sum of Dr legs == sum of Cr legs in integer pence
- `net = gross - fees - refunds` is derived, never accepted as a fact
- exactly one Dr on an Asset (Bank) or Asset (CurrentAsset) class: the
  settlement account
- fees resolve to an `Expense (Expense)` account; refunds to a
  `Revenue (Revenue)` account used as contra-revenue
- VAT is a `Liability (CurrentLiability)` leg and is strictly below gross

## Edge cases

- No fees or refunds: the corresponding legs are omitted, never zero-filled
- VAT-exempt marketplace: `vat_pence = 0`, no tax leg
- Settlement to a clearing account rather than the bank: name it as
  `bank_account_code`; the deposit leg is then the clearing transfer
- Fees billed separately (not netted): use the fee legs of `card-purchase`
  or a `journal-accrual` instead
- Multi-currency payout: out of scope for v0 — the asset is fixed at the
  book's base currency (`GBP/2`); see `docs/investigation/FORMANCE-COVERAGE.md`
  F1 for why, and what closing it requires

## Facts

| field | meaning |
|---|---|
| `platform` | who paid (shown in every leg description) |
| `payout_date` | settlement date |
| `gross_pence` | total sales in this payout |
| `fees_pence` | commission + processing |
| `refunds_pence` | refunds withheld from this payout |
| `vat_pence` | output tax contained in `gross_pence` |
| `bank_account_code` | bank or clearing account |
| `revenue_account_code` | sales account |
| `fees_account_code` | an `Expense (Expense)` account |
| `refunds_account_code` | a `Revenue (Revenue)` account, used as contra |
| `vat_account_code` | output tax liability (default `2210`) |

## Framework variants

- uk-gaap (FRS 102 §23 / FRS 105): revenue is the gross amount receivable,
  measured net of trade discounts; the marketplace's commission is a
  distribution cost, not a reduction of revenue, so it is an expense leg and
  the refund is contra-revenue.
- IFRS (IFRS 15 §47-48): the transaction price is the gross consideration; a
  payment to an agent on the entity's own behalf is a cost, which is why fees
  are not netted against revenue. Refunds reduce the transaction price.
- us-gaap (ASC 606-10-32 / ASC 705-20): same conclusion — consideration is
  gross, consideration paid to a customer or agent is an expense unless it is
  for a distinct good or service. ASC 210-20 permits net presentation on the
  balance sheet only where a right of set-off exists, which a marketplace
  payout does not create.

## Refusals

Raises `ConstructorError` when gross is not positive, fees or refunds are
negative, VAT is negative or not below gross, or fees + refunds reach or exceed
gross (a payout that pays nothing is not a payout).
