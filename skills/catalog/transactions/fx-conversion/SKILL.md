---
id: fx-conversion
name: Convert one currency into another (FX conversion)
category: transaction
frameworks: [uk-gaap, ifrs, us-gaap]
version: 0.1.0
status: v0
---

# Convert one currency into another (FX conversion)

Records a real conversion of one asset into another — GBP into USD, yen into
pounds, bitcoin into sterling — as two balanced sends, one per asset.

## When to use

- The business converts cash held in one currency into another currency.
- A multi-currency book needs the conversion as a journal entry, not one
  unexplained "FX" line.
- The two amounts are known: what left the source account and what arrived in
  the destination account, each in its own minor units.

Do **not** use it to translate a foreign invoice — that is `supplier-invoice`
or `sales-invoice` with an `exchange_rate`, where the document is in one
currency and the journal posts in the entity's base. Do **not** use it for a
period-end revaluation of a foreign balance: that is a valuation entry, not a
movement of money.

## Facts

| field | meaning |
|---|---|
| `from_account_code` | the bank account the source currency leaves — an `Asset (Bank)` account |
| `from_clearing_code` | the source asset's clearing account — its own account, never the bank |
| `to_account_code` | the bank account the destination currency arrives in — an `Asset (Bank)` account |
| `to_clearing_code` | the destination asset's clearing account — its own account, never the bank |
| `from_asset` | the source asset as `<CODE>/<precision>` (`GBP/2`, `JPY/0`, `BTC/8`) |
| `to_asset` | the destination asset as `<CODE>/<precision>` |
| `from_amount` | source amount in `from_asset`'s minor units |
| `to_amount` | destination amount in `to_asset`'s minor units |
| `reference` | optional narrative shown in every leg description |

The rate is **implied** by the two amounts (`to_amount` per `from_amount`).
It is never passed and never guessed: the bank's two amounts are the facts.

## DR/CR construction

| leg | account class | amount | notes |
|-----|---------------|--------|-------|
| Dr | Asset (Bank) | `to_amount` | `to_account_code`, held in `to_asset` |
| Cr | Asset (CurrentAsset) | `to_amount` | `to_clearing_code`, held in `to_asset` |
| Dr | Asset (CurrentAsset) | `from_amount` | `from_clearing_code`, held in `from_asset` |
| Cr | Asset (Bank) | `from_amount` | `from_account_code`, held in `from_asset` |

Two balanced sends, one per asset: the destination bank is debited against its
clearing, and the source clearing is debited against its bank. A clearing
account may also be a bank-type clearing account (`Asset (Bank)`); what it may
not be is the bank account itself, or the other asset's clearing.

One account may not appear with two assets in a single entry — that is what
forces ONE clearing account per asset and stops an account's balance mixing
pence and cents.

## VAT treatment

A currency conversion is not a supply of goods or services: no VAT leg is
created, and neither an input nor an output tax account is touched. A
conversion fee charged by the bank or broker is a separate supply — book it as
its own expense (for example a `card-purchase` against the clearing account),
never as a reduction of the converted amount. If the fee is withheld from the
proceeds, record the full `to_amount` the rate produced and the fee as a
separate debit, so the conversion's implied rate stays the bank's rate.

## Formance interaction

Each leg carries its OWN asset — `GBP/2`, `USD/2`, `JPY/0`, `BTC/8` — and
`build_formance_postings` converts that leg's minor units at that asset's
precision. The encoder pairs debits with credits within one asset, so the
conversion posts as exactly **two sends**, one per asset: GBP 800.00 from the
bank into the GBP clearing, USD 1,000.00 from the USD clearing into the USD
bank. Neither send nets against the other, because they are different assets.

```json
[
  {"source": "1211", "destination": "1010", "amount": "1000.00", "asset": "USD/2"},
  {"source": "1000", "destination": "1210", "amount": "800.00", "asset": "GBP/2"}
]
```

## Worked example

£800.00 is converted at $1.25/£ into $1,000.00. The GBP bank pays £800.00 into
the GBP clearing; the USD clearing releases $1,000.00 into the USD bank.

```dr-cr
Dr  1010 Bank Deposit Account (USD/2)  100000
Cr  1211 USD Clearing (USD/2)          100000
Dr  1210 GBP Clearing (GBP/2)           80000
Cr  1000 Bank Current Account (GBP/2)   80000
```

Each asset balances in its own units: GBP debits 80000 == credits 80000, and
USD debits 100000 == credits 100000. The entry is also balanced as a whole
(180000 on each side), but the per-asset equality is the rule that makes the
conversion double-entry. The GBP clearing now carries the sterling side of the
trade and the USD clearing the dollar side; their difference is the exchange
position, valued by a later revaluation rather than invented here.

## Verification checks

- Each asset's debits equal that asset's credits, in that asset's minor units
- `from_amount` and `to_amount` are both positive
- `from_asset` and `to_asset` are different assets
- both clearing codes differ from both bank codes and from each other
- no account appears with two assets in the entry
- both bank legs resolve to `Asset (Bank)`; both clearing legs are assets
- the Formance mirror is exactly one send per asset

## Edge cases

- Same asset on both sides: refused — that is a `bank-transfer`, not a
  conversion
- Zero or negative amount: refused; a conversion moves money
- Clearing code equal to a bank code, or the two clearings equal: refused —
  one account cannot hold both assets
- Zero-decimal asset (`JPY/0`): `from_amount` is whole yen, so 100 posts as
  `"100"`, never `"1.00"`
- Eight-decimal asset (`BTC/8`): one minor unit posts as `"0.00000001"`
- Exchange difference: the two clearings keep their own balances; a revaluation
  of a clearing at a closing rate is a separate valuation entry
- Bank or broker fee: a separate expense leg (or `card-purchase`), never a
  smaller `to_amount`, so the implied rate remains the bank's

## Framework variants

- uk-gaap (FRS 102 §30): a transaction denominated in a foreign currency is
  recorded at the spot rate on the transaction date; the conversion is two
  monetary movements, each in its own currency, so the entry records the
  amounts the bank actually exchanged.
- IFRS (IAS 21 §21-22): the foreign currency transaction is recorded by
  applying the spot rate on the transaction date; §28 puts exchange
  differences on monetary items into profit or loss in the period they arise.
  The conversion itself therefore carries no gain or loss — the two clearings
  do, and the revaluation entry recognises it.
- us-gaap (ASC 830-20-30-3): a foreign currency transaction is recorded at the
  spot rate on the transaction date. ASC 830-20-35-1 recognises the resulting
  exchange differences in earnings in the period the rate changes. The
  conversion entry records the amounts exchanged; a later movement in the
  rate is a separate remeasurement.
