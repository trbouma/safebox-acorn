# Continuity Payments

## Status

This note defines the first experimental implementation of Continuity Payments
between Safebox wallets. It is intentionally narrow. The purpose is to preserve
useful local payment capability during limited connectivity without describing
a provisional transfer as settled.

## User outcome

A user can choose **Continuity** while paying another Safebox address. Safebox
then transfers previously issued Cashu proofs directly to the recipient without
contacting the mint or attempting a Lightning payment.

This supports a community or facility that remains connected locally while its
outside network path is unavailable. A ship, resort, remote community,
co-working facility, or field site can continue exchanging payment material
over its available relay or mesh and reconcile with the mint after connectivity
returns.

## Two payment modes

Safebox keeps two explicit modes:

- **Confirmed** checks mint spend state and may use Lightning for an address
  outside Safebox.
- **Continuity** does not contact a mint or use Lightning. It works only when
  the address resolves to another Safebox recipient.

Continuity is an affirmative user choice. Mint unavailability does not silently
change a Confirmed payment into a provisional payment.

## Exact in-kind transfer

The first implementation transfers exactly the requested amount or does
nothing. Acorn selects an exact subset of locally held proofs from one mint. It
does not ask the mint to split, combine, refresh, or check those proofs.

If no exact subset exists, the payment fails before wallet state changes. A
failure response may advise the nearest lower and higher amounts that the
current single-mint proof sets can form. The user must submit a new payment for
one of those amounts; Safebox never changes the amount silently.

After selection, the sender removes the transferred proofs from its
relay-backed wallet and publishes the encrypted transfer. This prevents normal
reuse by that Acorn instance. It does not prove that another copy of the same
proof material does not exist.

## Pending receipt

Every valid incoming token is first stored in Acorn's encrypted
`continuity_receipts` reserved record as a pending receipt. This ordering
applies to ecash received through a normal payment as well as a Continuity
Payment. The confirmed balance changes only after the mint accepts and refreshes
the proofs.

A Continuity Payment declares `payment_mode=continuity` and
`settlement=provisional`, so receiving it stops after the durable pending write
and does not contact the mint. For a normal incoming payment, Acorn may attempt
mint finalization immediately after the pending write.

The receiver can therefore preserve the payment evidence locally while keeping
the settlement boundary visible. When the user chooses **Finalize Pending
Transactions**, Acorn attempts to refresh every pending receipt with its mint.
A Safebox finalization action first collects addressed relay transfers into the
pending journal without contacting a mint, then runs reconciliation as a
separate phase. A mint timeout or period of unavailability therefore cannot
interrupt durable collection.

When two or more pending receipts use the same sat-denominated mint, Acorn can
combine their bearer proofs into one finalization swap. This is particularly
useful for application-gateway payments, where the service Acorn issues each
transfer from the configured application mint. Replacement proofs are
published and verified once, while receipt status and transaction history stay
distinct for each payment. Mixed-mint and single-receipt work remains
individual. A conclusive spent-token rejection is also isolated through the
individual path; an unavailable mint leaves the whole batch pending rather than
creating repeated failing requests.

A successful refresh adds replacement proofs to spendable balance, records a
confirmed credit in transaction history, marks the receipt `mint-confirmed`,
and removes the bearer token from the pending journal. If the mint is
unreachable, times out, or rejects the refresh, the receipt and bearer token
remain pending for a later attempt. Mint unavailability does not remove a
receipt or add it to the confirmed balance.

The wallet home screen may perform a read-only preview of addressed transfer
events on the home relay. Preview decrypts and validates the transfer envelope,
token format, and claimed amount, but does not store a receipt, contact a mint,
change proof state, write transaction history, or advance the receive cursor.
The balance remains mint-confirmed; discovered and stored payment material is
presented to the user as one summed pending amount.

## Address boundary

The Safebox app uses its existing NIP-05 resolution flow to determine whether a
payment address identifies a Safebox recipient and to obtain that recipient's
public key and relay. Continuity mode may use locally available name and relay
infrastructure, but it does not fall back to an external Lightning payment.

If the address cannot be resolved as Safebox, the app fails without spending.
This includes an ordinary Lightning address outside the Safebox network.

## Authority and risk

The mint remains the final authority on proof spend state. During a Continuity
Payment neither participant can establish mint finality. A proof may have gone
stale or may exist in competing wallet state. The recipient is accepting a
provisional bearer record and the associated double-spend risk until
reconciliation.

Safebox records what it observed and did:

- sender and recipient public keys;
- encrypted transfer event and relay location;
- amount, mint, nonce, and comment;
- local removal of the sender's proofs;
- provisional receipt state;
- eventual mint reconciliation result.

The application preserves evidence and local intent. It does not replace the
mint's recognition decision.

## Failure rules

The first implementation follows these rules:

- no mint or Lightning request in the Continuity send and receive paths;
- no payment to a recipient that is not resolved as Safebox;
- no approximate amount;
- no addition of provisional proofs to spendable balance;
- no automatic retry after an unresolved delivery outcome;
- no claim of settlement before mint reconciliation.

## When the input fee consumes the receipt

A mint charging 100 fee units per thousand inputs charges 1 sat for a
single proof after rounding up. A 1-sat receipt would leave zero output.
Acorn keeps its bearer token in the existing provisional receipt journal.
It submits no swap and records no credit, loss, or refund. The token remains
subject to the usual provisional receipt risk.

For ordinary recipient-paid sat receipts, `reconcile_continuity_receipts()`
uses the mint's advertised keyset fees after checking swap recovery. If the
total input fee equals or exceeds the value, Acorn saves a verified
`fee_deferral` marker for that exact group of receipt event IDs. An unchanged
group skips mint calls until the first reconciliation at least 24 hours later.
A change to the group, such as a new compatible transfer at the same mint,
allows immediate reassessment. No background timer runs inside Acorn.

For example, adding a 2-sat receipt with one proof at the same rate gives
3 sats across two inputs. The combined fee rounds up to 1 sat. A successful
swap credits **2 sats total**. Acorn never draws on the existing spendable
balance to cover a receipt's fee.

The reconciliation result remains `PARTIAL` while any receipts are deferred.
`deferred_count` counts receipts and `deferred_amount` sums their gross sats.
Each `deferred` item reports the event ID, amount, reason
`input_fee_consumes_value`, Unix timestamp `retry_at`, and `group_input_fee`.
The fee applies once to the entire group. Do not sum it across receipts.
Callers should display deferred value separately from spendable funds and
use `pending_count` for ordinary retries. Existing journals need no migration.

A failed marker write, uncertain swap, or unreachable mint stays on the
existing recovery path. Error text alone cannot trigger a deferral.
Sender-paid receipts, recoverable sweeps and Clear transfers retain their
existing handling.

## Follow-on work

The current reconciliation path distinguishes `provisional` and
`mint-confirmed` receipts. A later milestone should add explicit `spent`,
`pending`, and `unknown` outcomes, strengthen recovery across interruption
between mint refresh and journal update, and define recovery behavior when
relay publication succeeds but delivery confirmation is uncertain.

Related context is in
[Lockbox External Dependencies and Offline Transfer](LOCKBOX-EXTERNAL-DEPENDENCIES-AND-OFFLINE-TRANSFER.md)
and [Proof State and Relay Consistency](PROOF-STATE-RELAY-CONSISTENCY.md).
The deferred sender-online/receiver-offline mechanism is described in
[Deferred P2PK Payments](DEFERRED-P2PK-PAYMENTS-DESIGN.md).
