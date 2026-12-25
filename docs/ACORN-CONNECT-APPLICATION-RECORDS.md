# Acorn Connect application records

[Acorn Connect](https://github.com/trbouma/mainstay/blob/main/docs/ACORN-CONNECT.md)
provides a Python storage API for trusted wallet hosts. Taskwell illustrates
the requirement. Once an assignment has been paid for and completed, the
user may want to keep a report and later open it without downloading every
other assignment. Saving or reopening a report must never trigger inference,
reserve a token or rerun a payment.

Acorn stores application records independently of the harness, model,
provider and payment method. The caller decides what to save. This storage
change adds no automatic integration, spending permissions or migration.

## Use a collection

Start with the Acorn instance for the authorized wallet. The gateway must
derive the registered application ID and opaque pairwise account ID from
the verified grant. Keep this pair stable across renewals. Never derive it
from an email address, temporary session, display name or grant ID.

```python
records = wallet.app_records("taskwell", "acct_7d32a6")

created = await records.put(
    "settings", {"language": "en", "compact": True},
    record_type="preferences", idempotency_key="setup_001",
)
updated = await records.update(
    "settings", {"language": "fr", "compact": True},
    expected_version=created["version"], idempotency_key="edit_002",
)
saved = await records.put(
    "plan_17", {"title": "Community barbecue", "markdown": "# Volunteer plan"},
    record_type="report", idempotency_key="save_003",
)
index = await records.list()
report = await records.get("plan_17")
confirmation = await records.receipt("save_003")
```

The direct Acorn methods are `put_app_record`, `update_app_record`,
`get_app_record` and `list_app_records`. Pass the app ID and account ID as
the first two arguments, followed by the corresponding collection arguments.
No method accepts wallet paths, event kinds, external relays or signing requests.

- **Create** returns a record ID and version 1. Preference updates replace
  the complete settings object and increment the version. Keep a new ID for
  each report revision. Completed reports are immutable through this API.
- **List** returns ID, record type and version in ID order. **Get** adds
  the payload. A missing record or receipt returns `None`.
- **Preferences** contain 1–32 named settings. Values are booleans, integers
  or strings of up to 256 characters. **Reports** contain a title (1–240
  characters), Markdown and an optional nonnegative Unix timestamp
  (`created_at`). Treat Markdown as untrusted text.
- Application IDs use lowercase dot-separated names of up to 128 characters.
  Account IDs, record IDs, setting names and request keys start with an ASCII
  letter or digit and accept letters, digits, underscores and hyphens up to
  96 characters. Use a fresh opaque idempotency key for each logical change.

## Recovery and concurrency

Save the request key, intended content and expected version before publishing.
An identical retry returns the original receipt even after subsequent edits.
A reused key with different content, a duplicate create or a stale version raises
`AppRecordConflict`. Reload the record before reconciling an edit.

On `AppRecordPending` or interruption, keep the request and check
`await records.receipt(key)`. A missing receipt does not prove that publication
failed. Reconcile against the authoritative relay and retry only the original
request. `AppRecordUnavailable` means the collection could not be read safely.
Stop writes until resolved. These exceptions live in `acorn.app_records`.
Never retry a model call or spend credits to reconcile a report.

## Encrypted index and separate events

New collections use schema 2. The home relay stores signed Nostr events
of kind `37376` encrypted to the wallet with NIP-44. Each event has one
opaque wallet-specific `d` tag. Neither the app ID nor any record ID appears
in a plain tag. The relay can observe the author, kind, ciphertext sizes,
access patterns, timing and replacement of the same index coordinate.

| Operation | Relay data read |
| --- | --- |
| List, receipt lookup or missing ID | Encrypted index only |
| Open a saved report | Index and the selected record |
| Save a new report | Index, staging and verification reads for this write |
| Update preferences | As above, plus the current preference record |

The encrypted index contains the scope, record IDs, types, current versions
and receipts. Each receipt binds a request hash to its record, version
and a digest of the validated write. The current receipt's request hash
and scope identify the body coordinate. The body contains its own scope,
request hash, ID, type, version and payload. Acorn checks the signature,
author, kind, tag and those bindings, including the payload digest. An
indexed record whose body cannot be verified raises `AppRecordUnavailable`.
A receipt establishes that the write committed. It cannot prove continued
availability of a body on a relay.

1. Under the collection lock, read the authoritative index, check the
   expected version and retry key, and check the proposed index size.
2. Publish and verify the body at a fresh coordinate for that request.
   A retry reuses an identical staged body. A different body at that
   coordinate causes a conflict.
3. Recheck the previous index and publish its replacement with the new
   entry and receipt together. Verify the canonical encrypted event by
   reading it back. This index update commits the new version.

An interruption before step 3 leaves the previous index authoritative.
Unreferenced bodies stay invisible to the API. After a lost index
acknowledgement the receipt may already exist. Retain all events when
backing up the home relay. Old preference versions and abandoned writes
may remain on the relay. There is no automatic garbage collection or
historical-version API. The index is essential for discovery.

**Single writer required.** Acorn serializes competing writes within one
asyncio event loop. Relay replacement cannot enforce distributed compare
and swap or detect a relay hiding the latest snapshot. The gateway must
serialize each wallet/application/account across workers, reconcile uncertain
writes before proceeding and prevent independent writers or stale replicas.

Each payload is limited to 16 KiB of serialized UTF-8 JSON. The index
has its own 48 KiB limit and retains up to 128 successful writes, including
preference edits. Large IDs can fill the index sooner. Reports no longer
share a single 48 KiB payload budget. The index remains bounded and is
rewritten on each change.

## Existing collections and explicit migration

Schema 1 stores records and receipts together under the original 48 KiB
limit. Existing collections keep that format on reads and writes. Schema 2
uses the same collection coordinate for its index, so there is only one
authoritative head. Older Acorn releases cannot read schema 2. Upgrade
all readers and writers before creating new collections or migrating.

Back up the relay, reconcile pending writes, and take the same exclusive
gateway lock used for writes. For a single authorized collection run

```python
records = wallet.app_records("taskwell", "acct_7d32a6")
await records.migrate()
```

Migration validates the current receipts and stages one event for each
current record. It replaces the snapshot only after all bodies verify.
Record IDs, versions and original receipts survive. Earlier preferences
that were already replaced in schema 1 cannot be recovered from receipts.
After interruption, retry the same migration under the lock. Repeating
it on an indexed or absent collection publishes nothing. Verify with
`list()` and `get()` for each record before releasing the lock.
There is no automatic downgrade. Do not restore a stale snapshot over
newer committed writes.

## Authorization boundary

The Python caller is trusted. Someone holding an Acorn object can select
another scope. Never pass an Acorn or collection object to an untrusted
application. OakGate must authenticate the caller, verify consent and scope
on every operation, filter permitted types and enforce revocation before
offering remote access. The API rejects common credential patterns but cannot
recognize every secret. Allowlist settings and exclude proofs, passwords,
tokens, private keys and recovery journals before invoking it. Keep payment
recovery independent of record storage.
