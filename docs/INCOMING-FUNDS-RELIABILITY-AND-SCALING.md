# Incoming Funds Reliability and Scaling

The September 2026 defects that prompted the current routing, checkpoint, and
spent-replay rules are recorded in
[Relay Migration and Incoming Funds Design Correction](RELAY-MIGRATION-AND-INCOMING-FUNDS-DESIGN-CORRECTION-2026-09.md).

## Summary

Acorn treats relay delivery, receipt persistence, mint finalization, proof
storage, transaction history, and cursor advancement as separate operations.
The receive path is designed to continue past conclusively malformed or spent
messages without allowing temporary infrastructure failures to silently lose
valid funds.

The principal ordering mechanism is a versioned `(created_at, event_id)`
checkpoint combined with paginated, overlapping relay queries.

## Processing invariants

The incoming-funds path follows these rules:

1. Relay events are deduplicated by event ID.
2. Events are ordered by `(created_at, event_id)`.
3. A valid bearer token is stored in the encrypted continuity-receipt journal
   before its event is eligible for checkpoint advancement.
4. Mint finalization happens after provisional receipt storage.
5. A malformed event advances the checkpoint only after an idempotent type `X`
   transaction-history entry has been written.
6. A token conclusively reported already spent becomes a terminal receipt error
   and is not retried indefinitely.
7. Ambiguous mint, relay, lock, or persistence failures remain retryable.
8. Preview mode and explicit event-ID lookup do not alter the receive checkpoint.

The wallet balance changes only after the mint accepts and refreshes the
received proofs. Relay visibility alone is never treated as spendable balance.

## Receiver-created Lightning invoice quotes

Lightning invoices created for a direct Acorn deposit have a separate encrypted
relay-backed journal under the reserved `quote` record. Each entry binds the
mint quote to its amount, BOLT11 invoice, exact issuing mint, creation time, and
finalization stage. The quote is written and read back from the home relay
before an application may expose the invoice to a payer.

This ordering closes the earlier application gap in which a browser could hold
the only usable quote. If the page closes, the process restarts, or the user's
configured home mint later changes, Acorn can still query the mint that actually
issued the invoice. Unpaid and temporarily unreachable quotes remain in the
journal. Multiple outstanding quotes are retained independently.

`finalize_pending_deposit()` is a single idempotent attempt suitable for a CLI,
web executor, or other orchestrator. It asks the recorded mint for settlement,
persists and verifies newly issued proofs, records a credit with a stable
mint-and-quote marker, and removes the journal entry only after durable history.
The orchestrator may safely call it again after an unpaid or interrupted check.

The relay journal does not make a user Acorn into a server-held wallet. An
application such as Safebox Web still needs the user-controlled private key in
memory to decrypt and mutate the record. Its database may coordinate workers by
quote hash, but the raw quote and proof state remain encrypted relay data.

## Same-mint batch finalization

Two or more pending receipts issued by the same mint and denominated in sats
can be finalized through one mint swap. This is the normal gateway case: a
Safebox service Acorn delivers several independently journaled transfers using
the configured application mint. Acorn validates every token, rejects duplicate
proofs, combines the inputs, and requires the refreshed output amount to equal
the combined input amount.

The batch holds one wallet lock, performs one proof refresh, and publishes the
combined replacement proofs through one verified relay-persistence cycle. Only
after those proofs are readable does Acorn replace the receipt journal once to
mark every constituent receipt mint-confirmed and remove its bearer token. Each
receipt still receives its own transaction-history credit, preserving the
user-facing payment trail even though proof maintenance was consolidated.

A mint outage or ambiguous proof-persistence failure leaves the entire group
pending and does not fall back to repeated mint requests. A conclusive
already-spent response falls back to individual processing so Acorn can isolate
the bad receipt and credit unaffected transfers. Receipts from different mints,
single receipts, unsupported units, and tokens that cannot be safely classified
continue through the established individual path.

## Checkpoint representation

The reserved kind `37376` checkpoint record uses a label of the form
`ecash_transfer_latest:<receiver-scope>:<relay-set-digest>` and contains:

```json
{
  "version": 2,
  "created_at": 1780000000,
  "event_id": "0123456789abcdef..."
}
```

The receiver scope distinguishes the wallet key from an optional transient
receive key. The relay-set digest is a stable hash of the normalized, sorted
relay URLs; it is routing metadata, not a secret. The event ID resolves ties
between events created during the same second.
Earlier integer-only cursor values remain readable. A legacy value represents
the entire recorded second as processed, matching the behavior of earlier
releases that resumed at `timestamp + 1`.

Clear transfers use the same scheme with `clear_transfer_latest` as the base
label. Changing the receive relay set therefore creates a fresh checkpoint and
causes a bounded historical scan of the newly selected relays. This is
intentional: a wallet-wide timestamp from another relay could otherwise hide
older, still-valid transfers. Existing receipt event IDs and transaction
markers make the rescan idempotent.

All checkpoints remain encrypted relay-backed Acorn records. This design does
not introduce a local journal or make application storage authoritative.

## Pagination

Acorn takes a snapshot timestamp when a receive operation begins and queries
backwards using Nostr `until`. Each subsequent page includes the oldest second
from the previous page. This overlap is intentional: it prevents events at a
page boundary from being discarded merely because several events share that
timestamp. Duplicate event IDs are removed before processing.

After collection, events newer than the stored checkpoint are processed from
oldest to newest. This lets Acorn persist the greatest contiguous safe
checkpoint even if a later event encounters an operational failure.

`limit` controls the relay page size. `max_pages` bounds the amount of work in
one receive call. Reaching `max_pages` is a safe failure: no newly collected
events are processed and the stored checkpoint is unchanged.

## Same-second saturation

NIP-01 filters do not provide an event-ID range cursor. If a relay repeatedly
returns a full page consisting of the same timestamp, Acorn cannot prove that
it has observed every event from that second. It therefore stops with a
`saturated same-second page` error and does not advance the checkpoint.

Operators can respond by increasing the page `limit`, querying another relay,
or investigating targeted message spam. This condition should be monitored; it
may indicate either unusually high legitimate volume or denial-of-service
traffic directed at the recipient public key.

## Failure classification

### Terminal event failures

Invalid encryption, invalid JSON, malformed Cashu tokens, missing tokens, and
proof/amount mismatches are structurally terminal. Acorn writes an idempotent
error transaction, credits no balance, and continues.

### Terminal mint failures

A conclusive Cashu `11001` response means the token is already spent. Acorn
first checks the event-ID transaction marker. If that event was previously
credited, Acorn restores the receipt's confirmed status and records no error or
second credit. Otherwise it records a terminal error, removes the bearer token
from the pending receipt, and moves on. The unexplained case may mean a replay,
a duplicate delivery accepted elsewhere, or reuse of spent bearer proofs.

### Retryable operational failures

Timeouts, unreachable relays or mints, unknown keysets, pending mint states,
lock failures, and failed journal writes remain retryable. Acorn does not move
the checkpoint past an event whose safe disposition could not be persisted.

## Scaling limits and follow-up work

The checkpoint and pagination changes remove the immediate timestamp and
single-page backlog risks, but they do not make every data structure unbounded:

- continuity receipts are currently stored as a relay-backed JSON collection;
- idempotency checks may read transaction history before writing an error;
- transaction history and terminal-error records grow over time;
- multiple processes must not independently mutate one Acorn without effective
  wallet locking and a single-writer policy; and
- batching reduces network and relay round trips but increases the amount of
  value exposed to an interruption between mint acceptance and final receipt
  journaling; interruption testing and durable swap recovery remain release
  requirements;
- changing relay pools starts a relay-set-scoped historical scan; large relay
  migrations may therefore require multiple bounded pages before catching up;
  and
- a relay that receives a historically timestamped event only after the
  checkpoint has passed that tuple cannot make it visible to an ordinary
  forward scan; explicit replay is required.

Future scaling work should introduce bounded receipt compaction, indexed
idempotency markers, and metrics for page depth and terminal failures. Live testing should include large backlogs,
page-boundary timestamps, relay duplicates, injected malformed events, and
process interruption at each persistence boundary.

## Relay migration milestone — September 2026

Testing an independently deployed Safebox Web instance revealed that a public
handle still pointed to an older home relay after its Acorn had moved. A manual
historical scan found four older delivery events, while the ordinary receive
scan found none because its wallet-wide checkpoint had advanced on the newer
relay. Replaying those events then exposed a second issue: the mint correctly
reported their proofs spent, but first-pass receipt handling classified every
error as retryable and displayed them as pending.

The resulting design changes are deliberately general:

- receive checkpoints are scoped to the receiver and selected relay set;
- a new relay selection gets a safe, idempotent historical scan;
- receipts already confirmed by event ID are ignored during replay;
- unexplained spent tokens are retired immediately as terminal errors; and
- operational failures such as unavailable relays or mints remain pending.

This incident did not indicate a loss of the wallet's confirmed proof balance.
It demonstrated that delivery routing, receive position, receipt identity, and
mint state must remain separate and explicitly reconciled.

## Background mint request audit - December 2026

Repeated HTTP 429 responses were observed at the mint's shared source-IP limit.
That IP cannot distinguish OakGate, Safebox Web, Mainstay workers, or CLI tests
behind the same exit node. Source review identifies these request paths, not
their measured contribution on the deployed versions:

| Caller | Mint activity |
| --- | --- |
| OakGate ecash inbox | Relay-only discovery; provisional receipt settlement can check existing proofs and redeem tokens. Empty receipt lists do not trigger proof-state checks. |
| OakGate Lightning worker | Durable minting checks pending invoice quotes, normally every five seconds; expired quotes are checked hourly. These are not NUT-07 checks. |
| Safebox Web service worker | Due quote discovery, paid-quote reconciliation, and delivery. Discovery has per-mint transient-error cooldowns and persisted deadlines. The 0.5-second worker tick is not itself a mint request. |
| Safebox reserve funding | Pending funding requests are checked at ten-second intervals. |
| Foreground wallet actions and tests | Explicit verification, payment preflight, receipt acceptance, and maintenance can call `/v1/checkstate`. |

OakGate now translates Acorn's `pending_count` into its worker's `retry_pending`
signal. Previously, settlement could return unresolved receipts without raising
and be treated as a successful poll. With the default 30-second inbox interval,
repeated unresolved settlement now backs off to 60, 120, 240, then 300 seconds.
Its database retains the retry count; successful resolution resets it. Explicit
wakes can bring work forward. The backoff applies to the whole wallet inbox,
so new external transfers can take longer to discover while older receipts remain
unresolved. Pending tokens are preserved.

Acorn's read-only NUT-07 helper retains its limit of three requests and ten
seconds of backoff per call. After exhausting retries it applies at least a
60-second endpoint cooldown, retaining any longer `Retry-After`. Concurrent
successes cannot clear a newer rate-limit deadline, and sleepers recheck it
before sending. Deadlines are process-local, not shared across containers or
durable across restarts. They cover NUT-07, not every mint endpoint.
Successful proof states are never cached, and mint mutations are not retried by
this helper. Rate limiting remains inconclusive: it does not justify pruning
proofs, crediting pending funds, or bypassing spend verification.

### Deployment verification

Deploy the Acorn changes into each application image that uses it, plus the
OakGate adapter change. Updating a development environment does not change
running containers. Confirm installed versions before comparing traffic.
No mint configuration or proof-state migration is needed.

During a quiet observation window, avoid funded tests and manual refresh loops.
Compare equal-duration mint access-log counts by endpoint and HTTP status with
each application's timestamped logs. OakGate should report
`phase=settle_ecash status=retry` for unresolved receipts, with progressively
longer intervals. Its separate Lightning worker logs `Payment retry` errors;
Safebox logs provider settlement failures separately. Neither a phase completion
nor a worker tick means a mint request was sent.

For definitive per-service attribution behind shared egress, use trusted
proxy-side metrics or separately identifiable service routes. Record only
service, endpoint class, status, count, and latency. Never record proof secrets,
tokens, keys, request/response bodies, invoices, or quote identifiers. Do not
rotate exit nodes to evade the limit. A shared cross-process request budget and
bounded settlement queues remain follow-up work if aggregate demand still
exceeds the mint's limit.
