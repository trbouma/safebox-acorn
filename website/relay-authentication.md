# Optional authenticated relay access

For the cross-product policy rationale, see Spurline's
[quantum-threat defense-in-depth brief](https://trbouma.github.io/spurline/policy-briefs/quantum-threat-defense-in-depth/).
Restricting ciphertext collection complements encryption but does not make
NIP-44 or NIP-42 quantum-resistant. Both currently depend on the wallet's
classical key; attachment keys stored inside encrypted records share that
envelope's exposure if the key is later compromised.

Acorn automatically makes its wallet signer available to its **configured home
relay**. Stroma responds to that relay's NIP-42 AUTH challenge when received;
relays without AUTH continue to work without an authentication handshake.
All other relays require an explicit allowlist entry before receiving a signer.
This changes neither encryption nor relay policy and does not enable enforcement.

## Protected kinds

**Protected kinds** are event kinds subject to access restrictions on a particular
relay. The term describes relay policy, not encryption: an encrypted event may
still be publicly retrievable as ciphertext, and a protected kind need not be
encrypted. Acorn continues to encrypt its private records independently.

Spurline supports **author-only reads** for explicitly configured kinds. The
requesting connection must authenticate as the event author. Protection is off
by default. Public kinds remain available under the relay's ordinary read rules.

Spurline enforces and advertises its policy; Acorn selects trusted destinations
and the correct signer; Stroma handles authentication transport. See the
[Spurline protected-kinds design](https://trbouma.github.io/spurline/author-restricted-private-kinds/).

## How private records relate to NIP-78

[NIP-78](https://github.com/nostr-protocol/nips/blob/master/78.md) describes
using a relay of your choice to store application data. Acorn follows the same
pattern with its own event kinds. For example, saving a new version of a record
called "Insurance" reuses the same private lookup tag. The relay can select
the latest version without learning the label or decrypting the record.

| Kind | Purpose |
| --- | --- |
| `30078` | NIP-78 addressable application data, identified by author, kind and `d` tag. |
| `78` | NIP-78 ordinary events for keeping multiple entries, even when grouped by a common tag. |
| `37375` | Acorn's default encrypted record, including the label and payload. |
| `37376` | Acorn's encrypted record catalog and operational state. |
| `39991` | Synthetic access test using disposable keys, not a wallet record. |

Acorn encrypts records with NIP-44 even on an open relay. NIP-42 lets the
relay check who is requesting the ciphertext. NIP-78 recommends authentication
for both publication and retrieval of its two kinds, with reads limited to the
author. Spurline's optional read restrictions apply to the three Acorn and test
kinds above, not to `78` or `30078`. A successful
[canary test](https://trbouma.github.io/spurline/protected-kinds-canary/)
does not establish that your wallet records are protected on that relay.

## Discovery and live authentication

Read-only NIP-11 discovery is available through the command and API below. It is
not a prerequisite or an extra HTTP request on every wallet operation. The live
AUTH challenge drives home-relay authentication, even if metadata is unknown.
Unknown metadata never grants permission to authenticate to an external relay.

The home relay is a trust decision: configuring it authorizes disclosure of the
wallet public key there if challenged. The private key stays inside Acorn's
signer. Schemes, paths and hosts must match; redirects cannot expand this grant.
An AUTH challenge can be sent even for a public operation, so this is not a
promise to disclose identity only for particular protected kinds.

Stroma handles immediate challenges and query-triggered `auth-required:`
responses with bounded authentication/retry. Rejected or incomplete AUTH raises
an error, not an empty wallet. No payment is blindly retried after an uncertain
publication. A relay that silently filters data without challenging cannot be
diagnosed from an empty response alone; use explicit required-auth mode and
deployment tests when that stronger guarantee is needed.

## Configuration

Applications may pass an operator-controlled list at construction:

```python
wallet = Acorn(
    nsec=existing_nsec,
    home_relay="wss://private.example/",
    relay_auth_relays=["wss://additional-trusted.example/"],
)
```

Alternatively, set the deployment environment variable (comma-separated URLs or
a JSON list). This applies to newly constructed CLI, web and worker Acorns:

```sh
ACORN_RELAY_AUTH_RELAYS=wss://private.example/ poetry run acorn get_user_records --labels
```

An explicit constructor list overrides the environment; `[]` removes extra
required-auth destinations but **does not disable automatic home authentication**.
To disable both explicitly, pass `auto_home_relay_auth=False, relay_auth_relays=[]`.
Policy is loaded before wallet retrieval and is not taken from
relay-backed records, user-supplied QR codes, payment requests or recipient tags.
No wallet key is added to configuration beyond the existing Acorn custody model.

Matching uses scheme, host, port and path, with normalized host case, default
ports and root trailing slash. Different paths and ws/wss are distinct. No
wildcard matching, discovery-based trust expansion, credentials, query strings
or fragments are supported. List every approved endpoint explicitly.

Explicitly allowlisted relays use the active wallet's signer with `require_auth=True` on each
query/publication connection. The relay must issue its challenge immediately;
missing AUTH support fails within the operation deadline. Do not set this for a
current unauthenticated deployment merely to prepare for a future release.

The home relay otherwise uses `require_auth=False` with a signer: no handshake
is required until challenged. OakGate no longer needs to repeat the configured
home relay in `ACORN_RELAY_AUTH_RELAYS` after upgrading its Acorn dependency.
Keeping that entry is supported but selects the stricter required-auth mode.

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
consumer locks, then run a canary. Keep production protected-kind settings
unchanged until those checks pass.

Private-network hosting and restricted reads reduce ciphertext exposure; they
do not make NIP-44 or NIP-42 post-quantum secure, nor revoke previously copied data.

## Read-only relay policy discovery

```sh
poetry run acorn relay-policy --relay wss://spurline.safebox.dev --json
```

Applications can call `await wallet.discover_relay_policy()` for the home relay,
or pass an explicit trusted relay URL. The standalone
`acorn.relay_policy.discover_relay_policy()` function needs no wallet.
Discovery is explicit, not an automatic step on every wallet operation.
The wallet method also reports `authentication_mode` (`home-challenge`,
`required`, or `disabled`) and `authentication_authorized`. The standalone CLI
has no selected wallet and reports only the explicit environment opt-in.

The result distinguishes advertised NIP-42 support, global authentication
requirements and the supported `spurline_access` protected-kind policy. If the
policy cannot be determined, `policy` is `unknown` and `protected_kinds` is null,
not an empty list. Discovery never sends AUTH or changes the home-relay grant or
`ACORN_RELAY_AUTH_RELAYS`. The result always includes
`enforcement_verified: false`: a relay's advertisement is not proof of enforcement.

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
Spurline now permits explicit opt-in for 37375/37376 as well as 39991, with
defaults unchanged and proof kinds excluded. The remote counterpart is:

```sh
poetry run acorn test-personal-records --relay wss://spurline.safebox.dev
```

See the [CLI reference](cli/commands.md#test-personal-records) for preflight,
cleanup and failure behavior. It tests actual relay storage/access with
disposable record-only Acorns but does not upload attachments or touch proofs.
Upgrade all readers/workers before enabling the policy on an existing relay;
this affects every author's records, not just the test identity. Deployed
application, attachment and worker checks remain necessary.
