# Acorn Connect application records

Phase 1 of [Acorn Connect](https://github.com/trbouma/mainstay/blob/main/docs/ACORN-CONNECT.md)
provides a Python storage API for trusted wallet hosts. Taskwell is the first
planned consumer. This release adds no network endpoint, login, pairing,
grant, payment, background job or automatic migration.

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

Each collection uses one versioned, signed, NIP-44 encrypted snapshot on the
home relay under private state kind `37376`. A reserved, wallet-specific
lookup tag separates it from personal records and wallet state. The snapshot
includes record versions and idempotency receipts, so a save publishes them
together. Acorn checks canonical publication and decrypts the result before
returning success. The relay can observe the author, kind, size, timing and
repeated use of the same coordinate. Use a trusted, backed-up home relay.

**Single writer required.** Acorn serializes competing writes within one
asyncio event loop. Relay replacement cannot enforce distributed compare
and swap or detect a relay hiding the latest snapshot. The gateway must
serialize each wallet/application/account across workers, reconcile uncertain
writes before proceeding and prevent independent writers or stale replicas.

Each payload is limited to 16 KiB of serialized UTF-8 JSON. The entire pilot
collection is limited to 48 KiB including receipts, with at most 128 distinct
successful writes over its lifetime. Acorn rejects excess writes before
publication and retains existing receipts. Plan a storage upgrade before
using this design for large or frequently edited collections.

## Authorization boundary

The Python caller is trusted. Someone holding an Acorn object can select
another scope. Never pass an Acorn or collection object to an untrusted
application. OakGate must authenticate the caller, verify consent and scope
on every operation, filter permitted types and enforce revocation before
offering remote access. The API rejects common credential patterns but cannot
recognize every secret. Allowlist settings and exclude proofs, passwords,
tokens, private keys and recovery journals before invoking it. Keep payment
recovery independent of record storage.
