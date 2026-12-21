# Recoverable Clear payments with change

Acorn can accept one overpaid Clear token, credit a provider's wallet with
the agreed price and return the rest as a new `cashuB` token. The receiver
never needs a float. A ten-credit tender for a one-credit purchase produces
one credit for the receiver and nine for the payer in a single mint swap.

This opt-in Python API supports the [Clear402 005 proposal](https://github.com/trbouma/clear402/blob/main/docs/005-payment-with-change.md).
A gateway must integrate it separately. Existing receipt acceptance,
Cash, exact payments, withdrawals, funding and sweeps keep their own paths.

## Receiver contract

Use a dedicated receiving Acorn and one authoritative journal on local
persistent storage. Generate a Fernet key once, protect it separately from
the database and back up both. Provision the journal once with
`ClearSplitJournal(path, key, create=True)`. Reopen it without `create`.
A missing file or wrong key must stop processing.

The caller obtains the expected mint, unit, full keyset, price and maximum
tender from its trusted offer. Never select a network destination from an
untrusted token. This version accepts plain bearer proofs for one active
zero-fee Clear keyset with mint restore and proof-state support. It requires
`0 < price < received <= max_tender`. Route exact payments to the ordinary
receipt path. Keep the cap small enough to bound the payer's exposure.

Before the first call, save the original token and retry information
securely. Assign a private, unpredictable operation ID for each purchase
(for example, 32 random bytes encoded as hex). Bind a SHA-256 hex digest
to the canonical application request, including the service, route, model,
messages, quoted price and change mode. Authenticate retries at the application
boundary. Keep the saved model answer separate from the wallet journal.

```python
from acorn.clear_split import ClearSplitJournal, SplitPendingError

journal = ClearSplitJournal(path, key)
try:
    result = await receiver.accept_clear_payment_with_change(
        journal, operation_id, original_token,
        mint=offer.mint, unit=offer.unit, keyset=offer.keyset,
        price=1, max_tender=10, request_digest=request_digest,
    )
except SplitPendingError:
    # Keep the original request pending for recovery.
    raise
```

The immutable result contains `mint`, `unit`, `keyset`, `received`, `charged`,
`change`, `change_token`, `proof_event_id` and `history_event_id`. Return the
change token only to the original payer over a secure channel. The token
is omitted from the result's repr but still present in serialization.
Keep it out of logs, prompts, analytics and shared caches. The payer should
check the amount and asset, then promptly refresh it through
`stage_pasted_clear_token` and `accept_pending_clear_receipt`. Deduplicate
by the returned receipt ID. A recovered token may already have been spent.

## Interrupted payments

Call the same method again with **all original arguments** and the same
wallet, home relay and journal. A changed request or token conflicts with
the reservation. `journal.status(receiver, operation_id)` returns only a
state string, or `None` if no record is visible in this journal.

| State | Recovery action |
| --- | --- |
| `swapping` | The journal reserved every input and saved both blinded output sets before submission. Recover only the original signatures through NUT-09. Confirm spent inputs and unspent replacements through NUT-07. |
| `publishing` | Reuse the saved signed, encrypted proof and history events. Read back each event by ID before completing. Only the charged amount appears in wallet state. |
| `complete` | Return the identical change token and event IDs without another swap or wallet write. |

The journal prevents overlapping input claims across split operations on
one host. Serialize all other receipt workflows for these inputs at the
gateway. An exception, cancellation or lost response does not prove that
payment failed. Never fall back to accepting the full tender, generating
fresh change or collecting another payment after an uncertain outcome.

If the process stops after saving the plan but before the mint accepts it,
restore may find no signatures. The operation stays pending for reconciliation.
Acorn never automatically resubmits the inputs. Missing, conflicting or
partial restore records also leave the operation pending. Check the original
mint and journal before resolving any claim. Do not replace the journal
or delete pending rows. Completed rows retain encrypted change for replay.
Define a private retention and acknowledgement policy before public rollout.

## Offline verification

Run `poetry run python -m pytest -q tests/unit/test_clear_split.py` for the
disposable mint and relay tests. They cover reordered equal denominations,
lost responses, incomplete restore, concurrent submission, interrupted
publication, replay and ordinary wallet import of change.

An additional isolated rehearsal used Clear's application and a temporary
SQLite ledger. The first mint reply was dropped after commit. Recovery
returned nine credits from ten. A second provider charged two from those
nine and returned seven. Replaying the original operation left the total
at two swaps and balances of one, two and seven. No live funds were used.
