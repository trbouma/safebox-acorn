# Outbound Cash and Clear sweeps and funding

Experimental library API. Existing Send, token export, incoming
`sweep_ecash_transfers` and `sweep_clear_transfers` keep their ordinary
entry points. No scheduled jobs, storage migration or automatic sends.

Use a freshly loaded source Acorn. Select a trusted mint and, for Clear,
the exact canonical CMU. The quote methods read inventory and advertised
mint fees. They never swap proofs or publish a payment.

~~~python
cash = await wallet.quote_cash_sweep(cash_mint)
credits = await wallet.quote_clear_sweep(clear_mint, "cmu-one")
for leg in (*cash, *credits):
    print(leg.mint, leg.unit, leg.input_keyset, leg.balance,
          leg.sender_fee, leg.receiver_fee, leg.recipient_amount,
          leg.residual, leg.blocked_reason)
~~~

Each immutable leg covers one input keyset. An empty tuple means no matching
proofs in the inventory read. It cannot certify that a wallet is empty.
Keep the plan private. It includes a fingerprint for detecting replaced
inputs. Review the exact destination separately. Do not accept arbitrary
mint or relay URLs from an untrusted client.

For an executable leg, gross token value is the entire input sum less the
mint's input fee. Binary denominations minimize the output proof count.
Cash estimates the receiver fee on those proofs. With 16 sats in one proof
and a rate of 1,000 ppk on both keysets, the sender pays 1 sat, the token
contains 15 sats in four proofs, and the estimated net credit is 11 sats.
All 16 sats leave this input keyset. Clear permits a sender fee but blocks
a nonzero output fee because its current acceptance path expects the full
exported amount. Fees that consume the balance also block a leg. A blocked
leg keeps its full balance and incurs no actual fee.

## One approved submission

For isolated test assets only. Bind the source, destination public key,
reviewed quote and intent together in the calling application. Check for
pending operations and require a new review after changes. If the entire
balance must be transferable, stop before sending anything if any leg
is blocked. No atomic transfer spans several keysets or assets.

~~~python
# One explicitly reviewed SweepLeg from the plan above.
result = await wallet.send_sweep_leg(approved_leg, recipient=recipient_public_key)
~~~

Execution compares locked inputs and fresh fees with the selected leg.
The existing swap checks proof state at the mint. A changed leg requires
a fresh plan. Unrelated keysets are outside the leg. A later deposit can
leave a new balance even after a successful submission.

Treat the returned event ID as submission evidence. Independently verify
the destination receipt, asset and net value, reload both inventories and
reconcile before continuing. Never loop over sends automatically. A timeout
can occur after a swap consumed the inputs. Freeze uncertain operations for
review. This one-shot method has no durable idempotency.
Do not retire a wallet based on these methods alone.

The isolated suite uses fixture balances, an in-memory relay and a simulated
mint. Run with `python -m pytest tests/unit/test_sweep.py`. See the
[live recovery results](#live-cash-and-clear-recovery-results) for Cash
and Clear tested separately.

## Recoverable exact-amount funding

Use a fresh source Acorn and the same protected `TransferJournal` described
below. The giver chooses the **net amount** the recipient should receive.
The fee limit covers both the source swap and the recipient refresh in
the same unit. Require a separate approval and operation ID for each asset.

~~~python
cash = await giver.quote_cash_funding(cash_mint, 1000, max_fee=10)
clear = await giver.quote_clear_funding(clear_mint, unit, 20, max_fee=0)

# Present each quote, destination and total debit for review before sending.
for quote in (cash, clear):
    print(quote.mint, quote.unit, quote.recipient_amount,
          quote.total_fee, quote.debit, quote.residual)

# Submit only the approved quote. Keep the original ID for recovery.
progress = await giver.send_recoverable_funding(
    journal, operation_id, approved_quote,
    recipient=gift_public_key, relay=trusted_wss_relay,
)
~~~

A quote covers one input keyset. `balance` is that keyset's balance.
`debit` equals the requested amount plus both fees. `change` is the
value returned from the selected inputs after the debit. `residual`
includes that change and any untouched inputs in the keyset. An exact
debit can exhaust the selected balance. Check the approved total before
submission. A quote does not reserve funds.

The planner prefers lower fees, then smaller change among feasible
keysets. It rejects amounts that require combining keysets. Clear requires
a zero-fee output keyset. The sender checks the approved proof snapshot
and fees again under the wallet lock. A stale quote requires review.
Unrecognized mints and unsupported restore capabilities block submission.

Use `journal.status`, `resume_sweep` and `reconcile_sweep` for both
funding and full sweeps. Follow the state table below. Funding records
the payment boundary and private recovery material for **all** blinded
outputs before the swap. When the mint returns signatures out of order,
Acorn matches the original outputs before separating change. Only payment
proofs enter the recipient token. A retry merges already persisted change
once and checks for the original history entry. Missing retained inputs
or incomplete restore data leave the operation unresolved.

The caller must serialize spending from this wallet until settlement.
Keep the same journal, key and operation ID across restarts. Ordinary
Send does not consult the journal. A submitted payment needs independent
receipt confirmation. A mixed gift needs confirmation for every leg.
There is no atomic multi-asset commit or automatic refund.

### Checked journal reads and reservation guards

Both Cash and Clear support the same two optional controls. Keep the exact
approved `FundingQuote` or `SweepLeg` and original operation ID. Do not
recalculate a quote from a balance after an interrupted payment.

~~~python
progress = journal.checked_status(
    giver, operation_id, approved_quote,
    recipient=gift_public_key, relay=trusted_wss_relay,
)
~~~

The read checks the sender-scoped operation, recipient, relay, transfer
type and every quote field, including mint, unit, keysets, fees and input
snapshot. It returns only `state`, `event_id` and `recipient_amount`.
A different intent raises `ValueError`. A missing operation for this sender
returns `None`. Treat a missing entry after possible dispatch as unresolved.
Never infer permission to spend from an absent record. The existing
`status` method still raises `KeyError` for an absent operation.

For a separately authorized **new** operation, the caller can fence a stale
worker with a synchronous callback. In this example the application owns
the lease and the transaction that validates and consumes its permission.

~~~python
def authorize_reservation(ref):
    return reservations.consume_if_current(ref, worker_token)

progress = await giver.send_recoverable_funding(
    journal, operation_id, approved_quote,
    recipient=gift_public_key, relay=trusted_wss_relay,
    before_reserve=authorize_reservation,
)
~~~

`send_recoverable_sweep` accepts the same keyword. The journal calls the
guard with only the operation ID after a tentative insert wins the
uniqueness checks, before committing the reservation and before any swap.
For partial funding this follows the locked inventory and fee recheck.
The guard must return the literal boolean `True`. Other responses raise
`PermissionError`. A raised exception propagates. Both failures roll back
the tentative journal row. Existing operations, recovery, receipt checks
and input conflicts skip the guard. The guard controls new reservations
only. It does not prevent publication of an existing prepared transfer.

Keep the callback short. It runs inside a SQLite write transaction.
Do not call back into the journal, wait for a network service or hold
an application lock while waiting for a journal write. A separate
application database cannot commit atomically with the journal. Make
the permission check conditional on the exact current operation and
worker token. If the callback commits and the journal commit fails,
hold the operation for review. Never assume the callback ran exactly
once across crashes. Retain the ordinary spending reservation until
settlement or a verified pre-dispatch failure.

Run `python -m pytest tests/unit/test_public_journal.py` for the isolated
Cash and Clear guard and recovery cases. No journal migration is required.

### Isolated partial funding checks

Run `python -m pytest tests/unit/test_funding.py`. The fixtures exercise
reordered restore output, equal payment and change denominations, missing
signatures, a crash after change persistence, fee limits and stale quotes.

In separate local process-restart trials on 15 December 2026, a disposable
giver funded another Acorn through a local Spurline relay. Each trial
discarded a successful source swap reply and resumed twice. Each mint
recorded two swaps (funding and acceptance) and one restore.

| Local mint | Starting balance | Giver retained | Recipient received | Fees |
| --- | ---: | ---: | ---: | ---: |
| Simulated Cash mint | 1,024 sats | 1,019 sats | 3 sats | 2 sats |
| Clear with disposable database | 8 credits | 5 credits | 3 credits | 0 credits |

### Live partial funding on 15 December 2026

Both live tests deliberately lost the successful **funding** swap reply
after the encrypted checkpoint reached `swapping`. A fresh process
recovered the original signatures with NUT-09 and verified the debit and
recipient credit. Each disposable Acorn then swept its balance back to
the giver. The [earlier tests](#live-cash-and-clear-recovery-results)
interrupted the return instead.

| Asset | Selected input | Change | Gift received | Returned to giver | Round-trip fees |
| --- | ---: | ---: | ---: | ---: | ---: |
| Cash at `mint.safebox.dev` | 8 sats | 3 sats | 3 sats | 1 sat | 4 sats |
| ImagineIF at `clear.safebox.dev` | 1 credit | 0 | 1 credit | 1 credit | 0 |

Cash funding cost two sats and the return cost two more. The Clear
wallet already had a one-credit proof, so the live test preserved its
other inputs without creating change. The local Clear trial above
exercised nonzero change recovery.

Both journals confirmed funding and return. A fresh process resumed
each confirmed operation with further swaps disabled, checked the
mint-reported unspent balances and verified both disposable balances
were zero. Other Clear balances were unchanged. These were individual
Acorn transfers. Gift activation and mixed-asset settlement in OakGate
require separate verification.

## Recoverable submission for one sweep leg

This optional API adds an encrypted, local SQLite outbox. Use it **instead
of** `send_sweep_leg` for a new transfer. It cannot retroactively recover
an ordinary send. It neither starts a worker nor changes OakGate's database.

Provision one private, persistent local file with
`TransferJournal(path, key, create=True)` exactly once. Supply a dedicated
Fernet key from separate protected storage. Never derive it from wallet
credentials. All processes for this source must share the same file and
key. Opening without `create=True` requires an existing initialized file.
Protect the directory and backups. The journal can temporarily contain
encrypted spendable tokens. Treat loss of the journal or key, rollback to
an older backup, and unreadable records as incidents. Never initialize a
replacement and replay pending payments.

~~~python
from acorn.outbox import TransferJournal

journal = TransferJournal(path, key)
# Persist a unique application operation ID and the consented terms first.
progress = await sender.send_recoverable_sweep(
    journal, operation_id, approved_leg,
    recipient=destination_public_key, relay=trusted_wss_relay,
)
~~~

Select a trusted secure relay and a fixed recipient public key (hex or
npub). No address discovery occurs here. Use an opaque, stable operation ID
per source and leg. The journal rejects a different quote, destination or
relay for an existing ID. It also reserves the exact proof snapshot and
blocks another recoverable operation on the same source, mint, unit and
keyset until confirmation. Ordinary wallet calls and separate journal files
cannot see those reservations. The application must serialize all competing
wallet activity and keep its own approval and settlement records.

### Resume after a lost response

Reopen the same journal and restore the same sender identity. No replacement
quote or source proof selection is needed for resume.

~~~python
progress = journal.status(sender, operation_id)
# If the recipient is available, check delivery before replaying.
if progress["state"] in ("prepared", "submitted"):
    progress = await sender.reconcile_sweep(journal, operation_id, receiver)
if progress["state"] in ("swapping", "exported", "prepared"):
    progress = await sender.resume_sweep(journal, operation_id)
~~~

| State | Meaning and action |
| --- | --- |
| No record | An unknown ID raises KeyError. Check the original file, source and reference. A failed initial relay preflight makes no reservation. |
| exporting | A sender has exclusive permission to export. Wait if it is running. If interrupted, freeze and investigate the mint and source records. Resume cannot issue another token. |
| swapping | Original blinded outputs were saved before submission. Resume can restore the original swap without a second debit. |
| exported | Encrypted token is durable. Resume constructs the recipient envelope without a mint operation. |
| prepared | A signed, wrapped event is durable. Publication may already have happened. Resume republishes the same event ID and bytes of the signed payload. Concurrent resumers may publish that event more than once. |
| submitted | Relay submission returned. Resume returns the saved result. Check the receiver independently. No automatic replacement if the event disappears. |
| confirmed | Matching receipt evidence has been checked. The journal removes the wrapped event from the current record and retains the outcome. |

The recipient uses its normal Acorn inbox discovery and acceptance methods.
It can target the returned event ID. Reconciliation requires an independently
authenticated receiving Acorn, checks the sender, intended recipient, outer
event ID, nonce, exact mint, unit and amount, and never initiates receipt
acceptance. Cash requires the actual credited amount from a compatible
receiver's mint-confirmed journal. Clear requires accepted proof and history
references. Missing or pending receipts leave the operation unresolved.
Conflicting evidence requires review. An external recipient without a
verifiable receipt cannot be marked confirmed by this API.

### Mint recovery and limits

A new recoverable submission requires the selected mint to advertise
NUT-09 in `GET /v1/info`. Also verify that it actually persists swap
signatures and supports matching `POST /v1/restore`, key lookup and
`POST /v1/checkstate` for the chosen unit. The deployed Clear mint
at `clear.safebox.dev` supported both NUT-07 and NUT-09 during the
[15 December 2026 live tests](#live-cash-and-clear-recovery-results).
Check each deployment before use. Do not silently substitute a
one-shot transfer. The existing ordinary send APIs have no new requirement.

Immediately before the mint request, Acorn commits the exact blinded
outputs, private recovery material and original input identifiers inside
the encrypted journal. A failed commit prevents submission. Keep this
record private. Outgoing replacements bypass regular Cash inventory so
another payment cannot accidentally use them while delivery is pending.

If the reply is lost or the process stops before the token commit, reopen
the original source Acorn, relay and journal and call `resume_sweep` with
the same operation ID. It requests the original signatures, matches every
output, unblinds using the saved material and checks for spent inputs and
unspent replacement proofs. It reconciles the source inventory and outgoing
history under the wallet lock before delivery. It never calls swap again.
The encrypted token replaces the recovery checkpoint after export.

If the mint is offline, returns only some signatures, reports pending
proofs or has lost its restore data, keep the operation frozen. An empty
restore reply also occurs if the process stopped just before sending the
request. It cannot establish that retrying the debit is safe. Recheck the
same operation later or investigate. There is no automatic unlock.
Recovery relies on the original mint's records, correct mint responses,
the source wallet and intact journal. Protect against deletion or rollback
of any of these. Confirmation does not prove the source is empty.

### Isolated rehearsal

Run `python -m pytest tests/unit/test_outbox.py tests/unit/test_sweep_restore.py`.
The latter exercises disposable Acorn identities, a reopened encrypted
SQLite journal, in-memory wallet and relay fixtures, and two simulated
HTTP mints with real blind signing and spent-proof checks. It interrupts
the mint response **after** the debit. Each successful transfer has one
source swap and a separate recipient refresh. It also tests a crash after
source cleanup, failed checkpoint writes, missing restore support, partial
or duplicate outputs, changed denominations and uncertain proof states.

For the mixed case, the giver starts with 16 test sats and 16 test Clear
credits. The gift receives 11 sats and 16 credits. A second transfer goes
either to a fresh recipient or back to the giver. Both cases verify the
gift is empty and destination credit plus cumulative fees equals the
original amount for each asset. Both transfers use the same opt-in
primitive. The tests do not run an expiry scheduler or certify a live
mint, production relay, physical card or real-value settlement.

## Live Cash and Clear recovery results

On 15 December 2026, both live round trips reached `confirmed` after
the client deliberately discarded a successful mint swap response.
Each run used a separate disposable Acorn and the same development
wallet as the funding source and final recipient. Both used
`wss://spurline.safebox.dev` for delivery.

| Asset and mint | Funding wallet debit | Disposable wallet received | Returned to funding wallet | Total fees |
| --- | ---: | ---: | ---: | ---: |
| Cash at `mint.safebox.dev` | 5 sats | 3 sats | 1 sat | 4 sats |
| ImagineIF Credits at `clear.safebox.dev` | 1 credit | 1 credit | 1 credit | 0 credits |

The debit includes funding fees. For Cash, the mint charged one sat
for each of four swaps. Funding and acceptance cost two sats. The
return sweep converted the disposable wallet's three sats into a
two-sat token, and the final recipient refresh credited one sat.
The net cost matched the approved four-sat cap. The Clear unit
`cmu-00edb0f368474cc2` returned in full.

### What was interrupted and verified

1. The development wallet funded the disposable Acorn with an ordinary
   transfer. The test verified the received proofs at the mint.
2. Only the disposable Acorn ran `send_recoverable_sweep`. The client
   checked that the encrypted journal was in `swapping`, waited for
   HTTP 200 from `POST /v1/swap`, then raised a read timeout before
   Acorn could process the response.
3. A fresh process reopened the journal with the original operation ID.
   `resume_sweep` recovered the original signatures through NUT-09
   (`POST /v1/restore`), checked proof states through NUT-07 and
   submitted the return payment without repeating the source swap.
4. The development wallet accepted the matching transfer. Acorn
   reconciled the receipt to `confirmed`. A separate status check
   reloaded both wallets and verified the final proofs as unspent.

Both disposable wallets ended empty. The development wallet's Cash
balance fell by exactly four sats in the Cash run, and all four Clear
balances stayed unchanged. In the Clear run, the ImagineIF balance
returned to its starting value and the other three Clear balances
stayed unchanged.

### Scope and limits

These were two independent, single-asset tests of a lost reply after
the mint committed a swap. The local rehearsals also repeated resume
after confirmation and observed no extra swap. The live runs used
private test drivers and a final read-only status check. The Clear
drill below uses two disposable wallets and leaves the credit in the
second wallet.

These results cover the Acorn transfer primitive needed for gift
expiry and claims. Atomic settlement across assets, recovery after
loss of the journal or mint records, and the OakGate claim, expiry
and wallet retirement workflows remain outside this test.

## One-credit Clear interruption drill

From the Acorn checkout run `bash tests/rehearse_clear_recovery.sh`.
This is the local rehearsal. It needs OpenSSL and sibling Clear and
Spurline checkouts with their own development virtual environments.
It creates a private temporary directory, a disposable Clear SQLite
database and a Spurline relay. Both servers listen on loopback with
temporary TLS. It uses fixture issuance only, runs the exercise in
separate Python processes, then stops the servers and removes the lab.

The drill counts four successful swaps (funding, acceptance, sender
sweep and receiver refresh) and one restore. The client drops a successful
swap response only after checking the encrypted journal has reached
`swapping`. The next process recovers the original signatures. A second
resume checks for idempotence. The final checks require a matching receipt,
zero sender inventory and one unspent recipient credit at the mint.

### Optional live exercise with two disposable wallets

Keep the state directory and its separate Fernet key outside version
control in private, backed-up locations. Use a fresh directory name,
a dedicated trusted relay and operator-approved test credits. No existing
Acorn or OakGate account configuration is read. The two generated keys
are retained in the encrypted pair file. This drill does not return the
credit automatically or burn either wallet.

~~~sh
exercise() {
    .venv/bin/python -B -m tests.clear_recovery --state "$STATE" --key "$KEY" "$@"
}
exercise prepare --mint "$MINT" --unit "$UNIT" --relay "$RELAY"
~~~

Supply the HTTPS mint base URL without a trailing slash, exact CMU and WSS
relay. Preparation reads public mint capabilities and prints a new sender
address. Only after separate approval, send exactly one credit to that
address using that relay and save the outer transfer event ID. The following
commands consume value and deliberately interrupt the outbound transfer.

~~~sh
exercise interrupt --event "$FUNDING_EVENT" --allow-one-credit
exercise status
exercise resume --allow-one-credit
exercise status
~~~

If interrupted, check status first. Never fund a second time. While
`swapping`, the old sender proof may still appear on the relay even though
the mint has spent it. Resume against the original state and key. If
the result is ambiguous or no operation is recorded, investigate the funding
receipt and journal before further action. A credit remains in the receiving
Acorn on success. Preserve its recovery material and relay records.
