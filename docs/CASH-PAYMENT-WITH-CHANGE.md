# Recoverable Cashu payments with satoshi change

A service can take payment from a larger `cashuB` token without creating a
Lightning invoice. Acorn swaps just the incoming proofs once. It appends the
price to the receiver’s Cash balance and returns a fresh bearer token for
the remainder. The payer covers the mint input fee out of the tender.

## Following 100 sats

Suppose the payer sends proofs worth 64, 32 and 4 sats. At 100 parts per
thousand per input proof, the mint rounds the aggregate fee up to one sat.
The rate applies to the number of proofs, regardless of their value.

| Item | Sats |
| --- | ---: |
| Presented by the payer | 100 |
| Credited to the service | 21 |
| Mint input fee | 1 |
| Returned to the payer | **78** |

For one active keyset, `fee = (input_fee_ppk * input_count + 999) // 1000`.
The invariant is `received = charged + fee + change`. The returned token
has a face value of 78 sats. A future swap or wallet import may incur its
own fee. No Lightning routing fees apply to this swap.

## Receiver integration

Use a dedicated receiving Acorn and one authoritative local journal.
Provision `CashSplitJournal(path, key, create=True)` once with a fresh
Fernet key. Protect the key separately. Back up both and preserve the
original token and request securely for retries. The Cash journal has
a distinct seal and file from the [Clear journal](CLEAR-PAYMENT-WITH-CHANGE.md).
Existing wallets require no migration.

The service must bind the payer’s approved price, maximum tender, maximum
fee, mint URL, sat unit and full keyset ID to its offer. Pin the mint from
trusted configuration. Treat token metadata as untrusted. Assign a private
random operation ID per purchase and compute a SHA-256 hex digest over the
canonical request, including its offer. Authenticate the caller before
returning a result, including a replay.

```python
from acorn.cash_split import CashSplitJournal, SplitPendingError

journal = CashSplitJournal(path, key)
try:
    result = await receiver.accept_cash_payment_with_change(
        journal, operation_id, original_token,
        mint=offer.mint, keyset=offer.keyset,
        price=21, max_tender=100, max_fee=1,
        request_digest=request_digest,
    )
except SplitPendingError:
    # Preserve this purchase and resume with identical inputs.
    raise
```

The immutable result includes `mint`, `unit`, `keyset`, `received`, `charged`,
`fee`, `change`, `change_token`, `proof_event_ids` and `history_event_id`.
Only the receiver’s earned proofs enter its encrypted Cash records. The
history entry records the gross tender, price and fee. Keep spendable change
out of prompts, logs and analytics. The encrypted journal can reproduce the
token, so the payer must trust the service until they swap it.

## Limits and recovery

- This method accepts plain sat bearer tokens from one active keyset
  with explicit fee information, proof-state checks and NUT-09 restore.
  It requires positive change after fees. Exact payments use the existing
  receipt flow. The service must never silently switch payment paths.
- The wallet checks input ownership, denomination, fee cap and unspent
  state before submission. The journal reserves the inputs and saves
  blinded output recovery material before the single swap attempt.
- After interruption, check `journal.status(receiver, operation_id)` and
  call the same method with the same arguments and journal. In
  `swapping`, Acorn restores the original outputs and checks proof states.
  In `publishing`, it resumes the saved signed events. In `complete`,
  it returns the same result. The payer may already have spent that change.
- Missing, partial or inconsistent restore data leaves the payment pending.
  Even a crash immediately before the swap can require manual reconciliation.
  Never submit again under a fresh ID or release the service on uncertain
  settlement. A completed payment does not record a model answer. The
  application must persist and recover its own response separately.

The [offline tests](../tests/unit/test_cash_split.py) use disposable keys,
a simulated mint and an in-memory relay. They exercise the 100-sat example,
spending the change, replay, fee limits and interrupted settlement.
Clear402 and its agent SDK require separate integration.
