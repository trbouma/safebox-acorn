# Optional authenticated relay access

Acorn can use Stroma's NIP-42 client support for explicitly selected relay URLs.
Authentication is **off by default**. This changes neither record encryption nor
relay access policy. It does not enable Spurline enforcement.

## Protected kinds

**Protected kinds** are event kinds subject to access restrictions on a particular
relay. The term describes relay policy, not encryption: an encrypted event may
still be publicly retrievable as ciphertext, and a protected kind need not be
encrypted. Acorn continues to encrypt its private records independently.

The initial Spurline proposal is **author-only reads** for kind 37375: the
requesting connection must authenticate as the event author. Public kinds remain
available under the relay's ordinary public-read rules. Recipient-only reads and
delegated access are potential future policies, not automatic capabilities.

Spurline enforces and advertises its policy; Acorn selects trusted destinations
and the correct signer; Stroma handles authentication transport. See the
[Spurline protected-kinds design](https://trbouma.github.io/spurline/author-restricted-private-kinds/).

## Discovery: proposed, not implemented

Acorn currently uses the explicit relay URL configuration below. It **does not
yet fetch NIP-11 or discover protected kinds automatically**. The environment
variable selects destinations for authentication, not a list of protected kinds.

A future discovery flow would inspect the relay information document for a
versioned Spurline extension describing protected kinds and their read rules.
The draft uses `spurline_access`, `version`, `enforcement` and `protected_kinds`,
with `read: "author"` and `authentication: "nip42"` for kind 37375. These are
proposed extension fields, not standard NIP-11 fields or a deployed contract.

Discovery must follow these boundaries:

- Treat metadata as a relay claim, not proof that access controls work.
- Only authenticate to destinations approved by local application/operator policy.
  Advertisement cannot approve its own relay or disclose the wallet identity to
  an arbitrary address learned from a QR code, message or payment request.
- Use bounded retrieval and caching; preserve explicit required-auth settings
  when metadata is absent, invalid, stale, unsupported or temporarily unavailable.
- Distinguish global `auth_required` from per-kind restrictions. A false global
  flag does not prove that every kind is public.
- Handle NIP-42 responses when policy changes. Refresh/retry within bounds;
  never interpret access denial as absence, recreate a wallet, or repeat a payment.
- Resolve the handshake for a mixed-access relay before enabling automatic
  required-auth queries: the current client waits for an immediate challenge,
  whereas a relay may otherwise wait for a protected query before challenging.

Discovery changes when Acorn authenticates, not encryption, key custody, or the
relay's authorization decision. It cannot give one wallet access to another
author's protected records. Public-data queries and private-state queries must
not be conflated when interpreting partial results.

## Configuration

Applications may pass an operator-controlled list at construction:

```python
wallet = Acorn(
    nsec=existing_nsec,
    home_relay="wss://private.example/",
    relay_auth_relays=["wss://private.example/"],
)
```

Alternatively, set the deployment environment variable (comma-separated URLs or
a JSON list). This applies to newly constructed CLI, web and worker Acorns:

```sh
ACORN_RELAY_AUTH_RELAYS=wss://private.example/ poetry run acorn get_user_records --labels
```

An explicit constructor list overrides the environment; `[]` disables AUTH for
that object. Policy is loaded before wallet retrieval and is not taken from
relay-backed records, user-supplied QR codes, payment requests or recipient tags.
No wallet key is added to configuration beyond the existing Acorn custody model.

Matching uses scheme, host, port and path, with normalized host case, default
ports and root trailing slash. Different paths and ws/wss are distinct. No
wildcard matching, discovery-based trust expansion, credentials, query strings
or fragments are supported. List every approved endpoint explicitly.

Selected relays use the active wallet's signer with `require_auth=True` on each
query/publication connection. The relay must issue its challenge immediately;
missing AUTH support fails within the operation deadline. Do not set this for a
current unauthenticated deployment merely to prepare for a future release.

Other destinations retain unsigned connection access (published events remain
signed as before). Mixed private/public route sets use separate pools so the
private AUTH signer is not disclosed to an unrelated relay. The key is chosen
from the current Acorn object on each operation, including after key changes;
there is no global signer or connection-authentication cache.

## Covered paths and errors

Wallet relay-pool operations use a shared policy-aware helper, including wallet
configuration, proof reads, exact records, paginated discovery, publication and
readback, record deletion, replication and payment journals. Record-copy
inventory uses each source/destination Acorn's own signer. Direct incoming-payment
relay operations and wallet-message publication use the same destination policy.
Public-only utilities without a wallet identity remain unauthenticated.

`RelayAuthenticationError` and `RelayAuthorizationError` originate in Stroma.
Record listing and direct retrieval must not treat these as an empty wallet.
Readback and lock acquisition preserve access denials; bootstrap must not create
a replacement wallet because authentication failed. Copy diagnostics identify
access failures without displaying secrets. Higher-level payment workflows may
retain their existing pending/error reporting: no access failure authorizes a
new mint swap, payment or automatic resend.

Mixed-pool queries preserve any access denial, even if a public relay returns
an empty result. Other transport errors retain best-effort merging. Publication
retains the existing any-relay acknowledgement semantics; a returned success is
not confirmation of every destination. Record verification must still establish
readback on the required relays. Ambiguous writes require reconciliation.

Legacy long-lived listener APIs remain outside Stroma's subscription support.
This feature covers operation-scoped queries/publications, including worker
polling; it does not revive the legacy `subscribe()`/`on_auth` listener interface.

## OakGate compatibility gate

OakGate continues to construct Acorn through its existing custody adapter. It
does not sign AUTH itself or gain new direct private-key operations. Its process
can supply the environment policy above after upgrading its Acorn/Stroma
dependencies. All relevant worker processes need the same explicit policy.

The development validation uses the candidate checkouts without changing
OakGate's installed packages or deployment lock:

```sh
# Run from the OakGate repository. Adapt checkout locations if necessary.
PYTHONPATH=../safebox-acorn:../stroma/src poetry run pytest \
  tests/test_acorn_relay_auth.py tests/test_acorn_boundary.py
```

The focused adapter test uses real Acorn encryption and signer-aware transport
with a simulated network boundary. Acorn additionally tests a disposable local
NIP-42 relay, including encrypted record create/read/edit/delete, configuration
loading, copy inventory and two-wallet isolation. No real mint funds are used.
Full record-copy attachments, deployed worker recovery and funded payment flows
still require staged integration checks before relay enforcement.

Acorn's tested Stroma lock revision is
`93f9562e7c3777aad465c4c6d71d69af066319f1`. A source checkout does not upgrade
OakGate's dependencies automatically. Publish the Acorn change, update the tested
consumer locks, then run a canary. Keep Spurline unchanged until those checks pass.

Private-network hosting and restricted reads reduce ciphertext exposure; they
do not make NIP-44 or NIP-42 post-quantum secure, nor revoke previously copied data.

## Disposable personal-record protection test

Run from the safebox-acorn checkout:

```sh
poetry run pytest tests/unit/test_personal_record_protection.py -v
```

This test generates disposable keys and starts an in-memory WebSocket relay
harness bound to loopback on an ephemeral port. It enforces author-only reads
for **37375 and 37376** and exercises real Acorn record APIs and Stroma NIP-42
authentication. It does not need a wallet config, funded wallet, mint, external
relay, or configured Blossom server.

Coverage includes:

- Encrypted personal-record creation, listing, owner retrieval and editing.
- Automatic catalog use, explicit rebuild and encrypted kind-37376 readback.
- Reopening records and attachments in a fresh Acorn context with the same key.
- Anonymous kind-query rejection, anonymous exact-ID isolation and isolation
  from another authenticated key for both kinds.
- Authentication failures propagated by record, catalog and attachment reads,
  rather than interpreted as missing data.
- Record deletion, empty catalog rebuild and catalog deletion.
- No proof-kind queries or writes; published events are limited to 37375,
  37376 and owner deletion requests (kind 5).

Attachment transport uses an in-memory substitute. Acorn still performs the
actual blob encryption, digest calculation, relay-backed key storage, integrity
verification and decryption. This does **not** certify a real Blossom deployment.
All test relay and blob storage is discarded at teardown, including on failure.

These are disposable **record-only Acorn instances**, not fully bootstrapped
wallets. The test deliberately avoids bootstrap, proof loading, balances and
payment flows. Kind **7375/7380**, deployment settings and wallet files remain
unchanged.

This is client-side integration coverage, **not deployed Spurline certification**.
Spurline's current configuration still accepts only kind 39991 as its protected
canary. Do not set production protection to 37375/37376 on the strength of this
test; a separately staged relay-policy change and deployed application/worker
checks are still required.
