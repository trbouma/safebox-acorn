from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Union
import asyncio, json, requests
from time import sleep, time, monotonic
import secrets
import re
from datetime import datetime, timedelta
import urllib.parse
import random
from mnemonic import Mnemonic
import bolt11
import aioconsole
import logging
import httpx
from acorn import clear_consolidation
from acorn.mint_checks import checkstate, MintRateLimitedError
from acorn.relay_access import auth_relays, pool as wallet_relay_pool, ACCESS_ERRORS
import math
from zoneinfo import ZoneInfo
from datetime import timezone
import filetype

from hotel_names import hotel_names
# from coolname import generate, generate_slug
from binascii import unhexlify
import hashlib
import signal, sys, string, base64,os
import contextlib



from stroma import Keys, NIP44Encrypt, Client, ClientPool, Event, RelayRejectedError


from stroma import BasicKeySigner, GiftWrap, util_funcs, Entities, DeduplicateAcceptor

from acorn.issue_timing import measure, stage_time
from acorn.withdrawal_relay import current_connection, home_pool, withdrawal_session
from acorn import sweep, withdrawal_mint
from acorn.stroma_compat import KindOtherGiftWrap, ExtendedNIP44Encrypt
from acorn.func_utils import (
    decrypt_and_verify_record_blob,
    decrypt_bytes,
    encrypt_bytes,
    normalize_mint_url,
    npub_to_hex,
)
from acorn.record_transfer import (
    RECORD_PRESENTATION_PREFIX,
    RecordTransferDescriptor,
    RecordTransferEnvelope,
    RecordTransferError,
    decode_record_transfer_descriptor,
    decode_record_presentation_descriptor,
    decrypt_record_transfer_envelope,
    derive_record_transfer_authority_hex,
    encode_record_transfer_descriptor,
    encode_record_presentation_descriptor,
    encrypt_record_transfer_envelope,
    verify_record_transfer_ciphertext,
)
from acorn.record_protection import validate_record_protection_key
from acorn.payment_request import (
    is_public_relay_url,
    is_internal_mint_url,
    PaymentRequest,
    decode_payment_request,
    encode_payment_request,
    nostr_nip17_transport,
)
from acorn.token_codec import decode_cashu_token, encode_cashu_token, normalize_cashu_token
from acorn.service_resolution import (
    BLOSSOM_CAPABILITIES,
    CONTEXT_ENDPOINTS_LABEL,
    SERVICE_BINDINGS_LABEL,
    SERVICE_ENDPOINTS_LABEL,
    SERVICE_RESOLUTION_RECORD_KIND,
    ContextEndpointHint,
    ContextEndpointsRecord,
    ServiceEndpoint,
    ServiceBindingsRecord,
    ServiceEndpointsRecord,
    blossom_server_from_blobref,
    resolve_service_urls,
)


tail = util_funcs.str_tails

from acorn.b_dhke import (
    hash_to_curve,
    legacy_hash_to_curve,
    step1_alice,
    step3_alice,
)
from acorn.secp import PrivateKey, PublicKey
from acorn.lightning import (
    InvalidLightningAddressError,
    lightning_address_pay,
    lnaddress_to_lnurl,
    zap_address_pay,
)
from acorn.nostr import bech32_to_hex, hex_to_bech32, nip05_to_npub, create_nembed_compressed,parse_nembed_compressed

from acorn.models import nostrProfile, SafeboxItem, mintRequest, mintQuote, BlindedMessage, Proof, Proofs, proofEvent, proofEvents, KeysetsResponse, PostMeltQuoteResponse, walletQuote, NIP60Proofs, ClearProofState, ClearTransactionHistory
from acorn.models import TokenV3, TokenV3Token, cliQuote, proofsByKeyset, Zevent
from acorn.models import TokenV4, TokenV4Token
from acorn.models import WalletConfig, WalletRecord,WalletReservedRecords
from acorn.models import TxHistory, SafeboxRecord, ParseRecord, EncryptionParms, EncryptionResult, OriginalRecordTransfer

from acorn.func_utils import (
    generate_access_key_from_hex,
    generate_name_from_hex,
    generate_seed_phrase_and_nsec,
    name_to_hex,
    recover_nsec_from_seed,
    seed_phrase_matches_nsec,
    batch_proofs_by_size,
)

from python_blossom import BlossomClient, Blob as BlossomBlob
from tempfile import NamedTemporaryFile
import mimetypes

DEFAULT_BLOB_MIME = "application/octet-stream"


def _positive_limit(value: object, *, name: str) -> int:
    """Return a positive integer configuration limit with a clear error."""

    try:
        normalized = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if normalized <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return normalized


def _normalize_mime_type(value: object) -> str | None:
    if value is None:
        return None
    normalized = str(value).split(";", 1)[0].strip().lower()
    return normalized or None


def _detect_blob_mime(blob_data: bytes | None) -> str | None:
    if not blob_data:
        return None
    return _normalize_mime_type(filetype.guess_mime(blob_data))


def _effective_blob_mime(
    blob_data: bytes | None,
    *,
    declared_mime: str | None = None,
) -> tuple[str, str, str | None]:
    detected_mime = _detect_blob_mime(blob_data)
    normalized_declared = _normalize_mime_type(declared_mime)
    if normalized_declared:
        return normalized_declared, "declared", detected_mime
    if detected_mime:
        return detected_mime, "detected", detected_mime
    return DEFAULT_BLOB_MIME, "default", None


def _record_effective_mime(
    record: SafeboxRecord,
    blob_data: bytes | None = None,
) -> str:
    return (
        _normalize_mime_type(getattr(record, "effective_mime", None))
        or _normalize_mime_type(getattr(record, "blobtype", None))
        or _detect_blob_mime(blob_data)
        or DEFAULT_BLOB_MIME
    )


def _positive_timeout(value: object, *, name: str) -> float:
    """Return a positive timeout with a clear configuration error."""
    try:
        normalized = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a positive number") from exc
    if normalized <= 0:
        raise ValueError(f"{name} must be a positive number")
    return normalized


def _exception_detail(exc: BaseException) -> str:
    """Return useful diagnostics even when a dependency raises a blank error."""

    message = str(exc).strip()
    return message if message else repr(exc)


RECORD_LIMIT: int = _positive_limit(
    os.getenv("ACORN_RECORD_LIMIT", "1024"),
    name="ACORN_RECORD_LIMIT",
)
RECORD_EXACT_LOOKUP_LIMIT: int = _positive_limit(
    os.getenv("ACORN_RECORD_EXACT_LOOKUP_LIMIT", "16"),
    name="ACORN_RECORD_EXACT_LOOKUP_LIMIT",
)
RELAY_VERIFY_TIMEOUT_SECONDS: float = _positive_timeout(
    os.getenv("ACORN_RELAY_VERIFY_TIMEOUT_SECONDS", "60"),
    name="ACORN_RELAY_VERIFY_TIMEOUT_SECONDS",
)
RELAY_QUERY_TIMEOUT_SECONDS: float = _positive_timeout(
    os.getenv("ACORN_RELAY_QUERY_TIMEOUT_SECONDS", "10"),
    name="ACORN_RELAY_QUERY_TIMEOUT_SECONDS",
)


def _bounded_client_pool(relays: List[str]) -> ClientPool:
    """Create a relay pool whose initial connection cannot wait forever."""

    try:
        return ClientPool(
            relays,
            timeout=RELAY_QUERY_TIMEOUT_SECONDS,
            error_min_con_fail=True,
        )
    except TypeError:
        # Keep compatibility with narrow ClientPool-compatible test and
        # downstream adapters while the production client supports bounds.
        return ClientPool(relays)


async def _bounded_client_query(client: ClientPool, filters: List[dict]):
    """Run one relay query with both client-native and outer deadlines."""

    try:
        query = client.query(filters, timeout=RELAY_QUERY_TIMEOUT_SECONDS)
    except TypeError:
        query = client.query(filters)
    return await asyncio.wait_for(
        query,
        timeout=RELAY_QUERY_TIMEOUT_SECONDS + 1.0,
    )


def _end_client_pool(client: ClientPool) -> None:
    """Stop compatibility clients explicitly, including narrow test doubles."""

    end = getattr(client, "end", None)
    if callable(end):
        end()
CLEAR_RECEIPT_RECOVERY_TIMEOUT_SECONDS: float = _positive_timeout(
    os.getenv("ACORN_CLEAR_RECEIPT_RECOVERY_TIMEOUT_SECONDS", "120"),
    name="ACORN_CLEAR_RECEIPT_RECOVERY_TIMEOUT_SECONDS",
)
CLEAR_RECEIPT_RECOVERY_POLL_SECONDS: float = _positive_timeout(
    os.getenv("ACORN_CLEAR_RECEIPT_RECOVERY_POLL_SECONDS", "1"),
    name="ACORN_CLEAR_RECEIPT_RECOVERY_POLL_SECONDS",
)
PROOF_LIMIT: int = 32
ECASH_TRANSFER_KIND: int = 7378
ECASH_TRANSFER_GIFT_WRAP_KIND: int = 1059
ECASH_TRANSFER_CURSOR_LABEL: str = "ecash_transfer_latest"
ECASH_TRANSFER_CURSOR_VERSION: int = 2
ECASH_TRANSFER_LEGACY_EVENT_ID: str = "f" * 64
NIP17_INBOX_RELAYS_KIND: int = 10050
CLEAR_TRANSFER_KIND: int = 7379
CLEAR_TRANSFER_CURSOR_LABEL: str = "clear_transfer_latest"
CLEAR_RECEIPTS_LABEL: str = "clear_receipts"
CLEAR_PROOF_KIND: int = 7380
CLEAR_HISTORY_KIND: int = 7381
BALANCE_SNAPSHOT_LABEL: str = "balance_snapshot"
BALANCE_SNAPSHOT_VERSION: int = 1
RECORD_CATALOG_LABEL: str = "record_catalog"
RECORD_CATALOG_VERSION: int = 1
RECORD_CATALOG_REFRESH_TIMEOUT_SECONDS: float = _positive_timeout(
    os.getenv("ACORN_RECORD_CATALOG_REFRESH_TIMEOUT_SECONDS", "5"),
    name="ACORN_RECORD_CATALOG_REFRESH_TIMEOUT_SECONDS",
)
RECORD_PUBLISH_VERIFY_TIMEOUT_SECONDS: float = _positive_timeout(
    os.getenv("ACORN_RECORD_PUBLISH_VERIFY_TIMEOUT_SECONDS", "15"),
    name="ACORN_RECORD_PUBLISH_VERIFY_TIMEOUT_SECONDS",
)
RECORD_QUERY_ATTEMPT_TIMEOUT_SECONDS: float = _positive_timeout(
    os.getenv("ACORN_RECORD_QUERY_ATTEMPT_TIMEOUT_SECONDS", "5"),
    name="ACORN_RECORD_QUERY_ATTEMPT_TIMEOUT_SECONDS",
)
BALANCE_SNAPSHOT_REFRESH_TIMEOUT_SECONDS: float = _positive_timeout(
    os.getenv("ACORN_BALANCE_SNAPSHOT_REFRESH_TIMEOUT_SECONDS", "5"),
    name="ACORN_BALANCE_SNAPSHOT_REFRESH_TIMEOUT_SECONDS",
)
TRANSFER_RELAY_TIMEOUT_SECONDS: float = _positive_timeout(
    os.getenv("ACORN_TRANSFER_RELAY_TIMEOUT_SECONDS", "5"),
    name="ACORN_TRANSFER_RELAY_TIMEOUT_SECONDS",
)


class MalformedIncomingTransfer(ValueError):
    """An incoming transfer is structurally invalid and safe to skip."""


class TransferRelayUnavailable(ConnectionError):
    """No selected recipient relay was reachable before value export."""


BURN_DEFAULT_KINDS: List[int] = [
    0,
    5,
    NIP17_INBOX_RELAYS_KIND,
    37375,
    37376,
    7375,
    ECASH_TRANSFER_KIND,
    CLEAR_PROOF_KIND,
    CLEAR_HISTORY_KIND,
    30000,
    30001,
    30002,
]
RECEIVE_PROOF_MAINTENANCE_ENABLED: bool = os.getenv(
    "RECEIVE_PROOF_MAINTENANCE_ENABLED",
    "false",
).strip().lower() in ("1", "true", "yes", "on")
RECEIVE_PROOF_MAINTENANCE_TOTAL_LIMIT: int = int(
    os.getenv("RECEIVE_PROOF_MAINTENANCE_TOTAL_LIMIT", str(PROOF_LIMIT))
)
RECEIVE_PROOF_MAINTENANCE_KEYSET_LIMIT: int = int(
    os.getenv("RECEIVE_PROOF_MAINTENANCE_KEYSET_LIMIT", "16")
)
RECEIVE_PROOF_MAINTENANCE_EAGER_TOTAL_LIMIT: int = int(
    os.getenv("RECEIVE_PROOF_MAINTENANCE_EAGER_TOTAL_LIMIT", "12")
)
RECEIVE_PROOF_MAINTENANCE_EAGER_BATCH_LIMIT: int = int(
    os.getenv("RECEIVE_PROOF_MAINTENANCE_EAGER_BATCH_LIMIT", "4")
)
DEFAULT_BLOSSOM_HOME_SERVER: str = "https://blossom.getsafebox.app"
DEFAULT_BLOSSOM_XFER_SERVER: str = "https://blossomx.getsafebox.app"
DEFAULT_HOME_MINT: str = "https://mint.getsafebox.app"
PENDING_MELTS_LABEL: str = "pending_melts"
PENDING_SWAPS_LABEL: str = "pending_swaps"
PENDING_DEPOSITS_LABEL: str = "quote"
PROOF_PERSISTENCE_PREFLIGHT_LABEL: str = "proof_persistence_preflight"
CONTINUITY_RECEIPTS_LABEL: str = "continuity_receipts"
_FEE_RECHECK_SECONDS = 24 * 60 * 60
WALLET_LOCK_LABEL: str = "lock"
WALLET_LOCK_LEASE_SECONDS: int = int(os.getenv("ACORN_WALLET_LOCK_LEASE_SECONDS", "300"))
_PROCESS_WALLET_LOCKS: dict[str, asyncio.Lock] = {}
DEFERRED_RECOVERY_LABEL: str = "deferred_recovery"
RECORD_PROTECTION_STATUS_LABEL: str = "record_protection_status"
MELT_RECOVERY_ATTEMPTS: int = 4
INTERNAL_RECORD_LABELS: frozenset[str] = frozenset(
    {
        "balance",
        BALANCE_SNAPSHOT_LABEL,
        RECORD_CATALOG_LABEL,
        CONTINUITY_RECEIPTS_LABEL,
        CLEAR_RECEIPTS_LABEL,
        clear_consolidation.LABEL,
        "default",
        DEFERRED_RECOVERY_LABEL,
        RECORD_PROTECTION_STATUS_LABEL,
        "ecash_latest",
        "ecash_transfer_latest",
        CLEAR_TRANSFER_CURSOR_LABEL,
        "home_relay",
        "index",
        # Retired NIP-04 cursor; keep legacy records out of user-visible lists.
        "last_dm",
        "lock",
        "mints",
        "payment_request",
        PENDING_MELTS_LABEL,
        PENDING_SWAPS_LABEL,
        PENDING_DEPOSITS_LABEL,
        PROOF_PERSISTENCE_PREFLIGHT_LABEL,
        "privkey",
        "profile",
        "public_relays",
        SERVICE_BINDINGS_LABEL,
        SERVICE_ENDPOINTS_LABEL,
        CONTEXT_ENDPOINTS_LABEL,
        "relays",
        "trusted_mints",
        "user_records",
        "wallet",
        "wallet_config",
    }
)


class PaymentProcessingError(RuntimeError):
    """Payment error carrying only fees known to have been consumed."""

    def __init__(
        self,
        message: str,
        *,
        fees: Any = 0,
        history_recorded: bool = False,
    ) -> None:
        super().__init__(message)
        self.fees = fees
        self.history_recorded = bool(history_recorded)


class PaymentOutcomeUnknownError(PaymentProcessingError):
    """The mint may have paid, so retrying the payment is unsafe."""


class PaymentFinalizationError(PaymentProcessingError):
    """The mint paid, but local/relay wallet finalization is incomplete."""


class PaymentFailedError(PaymentProcessingError):
    """The mint definitively reports that the payment was not paid."""


class PaymentFees(int):
    """Numeric total fees with a structured Lightning payment breakdown."""

    def __new__(
        cls,
        total: int,
        *,
        mint_fees: int,
        lightning_fee_reserve: int,
        lightning_fee: int | None = None,
        lightning_fee_return: int = 0,
    ):
        value = int(total)
        instance = super().__new__(cls, value)
        instance.mint_fees = int(mint_fees)
        instance.lightning_fee_reserve = int(lightning_fee_reserve)
        instance.lightning_fee = int(
            lightning_fee_reserve if lightning_fee is None else lightning_fee
        )
        instance.lightning_fee_return = int(lightning_fee_return)
        return instance


class _FeeConsumesValue(RuntimeError):
    """The mint's advertised input fee leaves no sats to swap."""

    def __init__(self, amount: int, fee: int):
        self.fee = fee
        super().__init__(
            f"Incoming proofs total {amount} sats cannot cover the mint's {fee} sat input fee"
        )


class RetryablePreSwapError(RuntimeError):
    """A transient failure occurred before a mint swap was submitted."""


class AmbiguousSwapError(RuntimeError):
    """A mint swap may have completed, so repeating it is unsafe."""


class SwapRejectedCleanupError(AmbiguousSwapError):
    """The mint rejected a swap, but its recovery journal is not yet retired."""

def powers_of_2_sum(amount):
    powers = []
    while amount > 0:
        power = 1
        while power * 2 <= amount:
            power *= 2
        powers.append(power)
        amount -= power
    return sorted(powers)




    return "hello"
class Acorn:
    clear_consolidation_threshold: int | None = 64
    # Safe attachment preservation and public-only record capability reads.
    record_workflows_version = 1
    k: Keys
    nsec: str
    name: str
    handle: str
    unit: str   = "sat" 
    acorn_tags: List = None
    owner: str = None
    proof_event_ids = []
    pubkey_bech32: str
    pubkey_hex: str
    privkey_hex: str
    privkey_bech32: str 
    seed_phrase: str | None = None
    access_key: str =""
    pqc_self_secret: str = None
    home_relay: str
    home_mint: str
    known_mints: dict = {}
    local_currency: str = "SAT"
    latest_ecash: int = 0
    emergency_contacts: List[str] = None
    authorities: List[str] = None
    providers: List[str] = None
    trusted_entities: List[str] = None
    user_records = []
    relays: List[str]
    public_relays: List[str]
    mints: List[str]
    max_proof_event_size: int
    safe_box_items: List[SafeboxItem]
    proofs: List[Proof]
    profile_found_on_home_relay = False
    events: int
    balance: int
    proof_events: proofEvents 
    replicate: bool
    RESERVED_RECORDS: List[str] = sorted(INTERNAL_RECORD_LABELS)
    wallet_reserved_records: object
    logger: logging.Logger
    TZ: str = "America/New_York"

    def _default_blossom_home_server(self) -> str:
        return self.blossom_home_server

    def _default_blossom_xfer_server(self) -> str:
        return self.blossom_xfer_server

    async def discover_blossom_service_identity(self, server: str) -> str | None:
        """Return the Grove service npub advertised by a Blossom endpoint."""

        normalized = str(server).strip().rstrip("/")
        cache = getattr(self, "_blossom_service_identity_cache", None)
        if cache is None:
            cache = {}
            self._blossom_service_identity_cache = cache
        if normalized in cache:
            return cache[normalized]

        discovered: str | None = None
        try:
            async with httpx.AsyncClient(
                timeout=3.0,
                follow_redirects=False,
                trust_env=False,
            ) as client:
                response = await client.get(
                    normalized,
                    headers={"Accept": "application/json"},
                )
                response.raise_for_status()
            report = response.json()
            identity = report.get("service_identity") if isinstance(report, dict) else None
            candidate = identity.get("npub") if isinstance(identity, dict) else None
            service_type = identity.get("type") if isinstance(identity, dict) else None
            if service_type == "blossom" and isinstance(candidate, str):
                discovered = Keys(pub_k=candidate.strip()).public_key_bech32()
        except (httpx.HTTPError, TypeError, ValueError, json.JSONDecodeError):
            discovered = None

        cache[normalized] = discovered
        return discovered

    async def resolve_blob_servers(
        self,
        record: SafeboxRecord,
        *,
        capability: str = "blossom.read",
    ) -> List[str]:
        """Resolve stable Grove identities to usable Blossom base URLs."""

        if capability not in BLOSSOM_CAPABILITIES:
            raise ValueError(f"unsupported Blossom capability: {capability}")

        resolved: List[str] = []
        service_npubs = list(getattr(record, "blob_service_npubs", []) or [])
        if service_npubs:
            try:
                endpoint_record = await self.get_service_endpoints()
                context_record = await self.get_context_endpoints()
                resolved.extend(
                    resolve_service_urls(
                        service_npubs=service_npubs,
                        capability=capability,
                        service_endpoints=endpoint_record,
                        context_endpoints=context_record,
                        context_npub=getattr(self, "service_context_npub", None),
                    )
                )
            except RuntimeError as exc:
                if "record is invalid" in str(exc):
                    raise
                self.logger.warning(
                    "op=resolve_blob_servers status=records_unavailable error=%s",
                    exc,
                )
            except Exception as exc:
                self.logger.warning(
                    "op=resolve_blob_servers status=records_unavailable error=%s",
                    exc,
                )

        legacy_server = blossom_server_from_blobref(
            getattr(record, "blobref", None),
            getattr(record, "blobsha256", None),
        )
        fallback_servers = [legacy_server, *getattr(self, "blossom_servers", [])]
        for server in fallback_servers:
            if not server:
                continue
            normalized = str(server).rstrip("/")
            if normalized in resolved:
                continue
            if service_npubs:
                discovered = await self.discover_blossom_service_identity(normalized)
                if discovered not in service_npubs:
                    continue
            resolved.append(normalized)
        return resolved

    @staticmethod
    def _is_cashu_token(token: str) -> bool:
        return isinstance(token, str) and (token.startswith("cashuA") or token.startswith("cashuB"))

    



    def __init__(   self, 
                    nsec: str, 
                    relays: List[str]|None=None, 
                    public_relays: List[str]|None=None,
                    mints: List[str]|None=None,
                    home_relay:str|None=None, 
                    max_proof_event_size: int = 16384,
                    replicate = False, 
                    logging_level=logging.INFO,
                    blossom_home_server: str | None = None,
                    blossom_xfer_server: str | None = None,
                    blossom_servers: List[str] | None = None,
                    record_limit: int | None = None,
                    service_context_npub: str | None = None,
                    relay_auth_relays: List[str] | None = None,
                    auto_home_relay_auth: bool = True,
                    clear_consolidation_threshold: int | None = 64) -> None:
        if clear_consolidation_threshold is not None and (
            type(clear_consolidation_threshold) is not int or clear_consolidation_threshold < 2
        ):
            raise ValueError("clear_consolidation_threshold must be an integer >= 2 or None")
        self.clear_consolidation_threshold = clear_consolidation_threshold
        
        self.max_proof_event_size = max_proof_event_size
        self.relay_auth_relays = auth_relays(relay_auth_relays)
        if type(auto_home_relay_auth) is not bool:
            raise ValueError('auto_home_relay_auth must be a boolean')
        self.auto_home_relay_auth = auto_home_relay_auth
        self.record_limit = _positive_limit(
            RECORD_LIMIT if record_limit is None else record_limit,
            name="record_limit",
        )
        self.service_context_npub = (
            Keys(pub_k=service_context_npub).public_key_bech32()
            if service_context_npub
            else None
        )
        self._blossom_service_identity_cache: dict[str, str | None] = {}
        self.logger = logging.getLogger(self.__class__.__name__)
        self.logger.setLevel(logging_level)  
        # Configure the logger's handler and format
        if not self.logger.handlers:
            handler = logging.StreamHandler()  # Output to console
            formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
            handler.setFormatter(formatter)
            self.logger.addHandler(handler)
        # This logger owns its console handler. Propagating the same record to
        # the root logger produces duplicate CLI messages under Poetry/pytest.
        self.logger.propagate = False

        
        access_key_digest = hashlib.sha256()    
        
        self.logger.info(f"Wallet initialized: {self.__class__.__name__}")
        self.blossom_home_server = (
            blossom_home_server
            or os.getenv("BLOSSOM_HOME_SERVER")
            or DEFAULT_BLOSSOM_HOME_SERVER
        )
        self.blossom_xfer_server = (
            blossom_xfer_server
            or os.getenv("BLOSSOM_XFER_SERVER")
            or DEFAULT_BLOSSOM_XFER_SERVER
        )
        if blossom_servers:
            self.blossom_servers = blossom_servers
        else:
            env_servers = os.getenv("BLOSSOM_SERVERS", "").strip()
            if env_servers:
                parsed_servers: List[str] = []
                try:
                    loaded = json.loads(env_servers)
                    if isinstance(loaded, list):
                        parsed_servers = [str(s).strip() for s in loaded if str(s).strip()]
                except Exception:
                    parsed_servers = []
                if not parsed_servers:
                    parsed_servers = [s.strip() for s in env_servers.split(",") if s.strip()]
                self.blossom_servers = parsed_servers
            else:
                self.blossom_servers = [self.blossom_home_server]
        if self.blossom_home_server not in self.blossom_servers:
            self.blossom_servers.insert(0, self.blossom_home_server)

        if nsec.startswith('nsec'):
            self.k = Keys(priv_k=nsec)
            self.pubkey_bech32  =   self.k.public_key_bech32()
            self.pubkey_hex     =   self.k.public_key_hex()
            self.privkey_bech32 =   self.k.private_key_bech32()
            self.privkey_hex    =   self.k.private_key_hex()
            self.relays         =   relays
            self.public_relays  =   public_relays or []
            self.mints          =   [normalize_mint_url(each) for each in (mints or [DEFAULT_HOME_MINT])]
            self.home_mint      =   self.mints[0]
            self.safe_box_items = []
            self.proofs: List[Proof] = []
            self.balance: int = 0
            self.proof_events = proofEvents()
            self.proof_event_ids = []
            self.trusted_mints = {}
            self.trusted_entities = []
            self.home_relay = home_relay
            self.replicate = replicate
            self.wallet_config = None
            self.seed_phrase = None
            self.handle = generate_name_from_hex(self.pubkey_hex)
            access_key_digest.update(self.privkey_hex.encode())
            access_key_hash = access_key_digest.hexdigest()
            self.access_key = generate_access_key_from_hex(access_key_hash)

            self.wallet_reserved_records = {}
            self._lock_acquired_at: float | None = None
            self._lock_owner: str | None = None
            self._lock_token: str | None = None
            self._lease_event_id: str | None = None
            self._lock_depth: int = 0
            self._process_wallet_lock: asyncio.Lock | None = None
            self._active_swap_intent_id: str | None = None
        else:
            return "Need nsec" 

        
 
        
        # asyncio.run(self._load_proofs())
        

        
        return None

    async def discover_relay_policy(self, relay: str | None = None, *, timeout: float = 5) -> dict:
        """Read advertised policy without changing authentication permission."""
        from acorn.relay_policy import discover_relay_policy
        target = relay or self.home_relay
        result = await discover_relay_policy(
            target, timeout=timeout,
            relay_auth_relays=list(self.relay_auth_relays),
        )
        from acorn.relay_access import options
        configured = options(self, target)
        result['authentication_mode'] = ('required' if configured.get('require_auth') else
                                         'home-challenge' if configured else 'disabled')
        result['authentication_authorized'] = bool(configured)
        if configured:
            result['warning'] = None
        return result

    def _build_discovery_relays(self) -> List[str]:
        relay_pool: List[str] = []
        for each in (
            [self.home_relay]
            + list(getattr(self, "relays", None) or [])
            + list(getattr(self, "public_relays", None) or [])
        ):
            if each and each not in relay_pool:
                relay_pool.append(each)
        return relay_pool

    async def resolve_inbox_relays(
        self,
        recipient_pubkey: str,
        lookup_relays: List[str] | None = None,
    ) -> Dict[str, Any]:
        """Resolve a recipient's signed NIP-17 kind 10050 inbox relay list."""

        pubkey = str(recipient_pubkey or "").strip().lower()
        if len(pubkey) != 64 or any(
            character not in string.hexdigits for character in pubkey
        ):
            raise ValueError("recipient_pubkey must be 64-character hex")
        relay_pool = self._normalize_relays(
            lookup_relays or self._build_discovery_relays()
        )
        if not relay_pool:
            return {
                "recipient_pubkey": pubkey,
                "lookup_relays": [],
                "relays": [],
                "found": False,
                "reason": "no_lookup_relays",
            }

        query_filter = [{
            "limit": 16,
            "authors": [pubkey],
            "kinds": [NIP17_INBOX_RELAYS_KIND],
        }]
        async with self._client_pool(relay_pool) as client:
            events: List[Event] = await client.query(query_filter)

        candidates: List[Event] = []
        for event in events:
            if int(event.kind) != NIP17_INBOX_RELAYS_KIND:
                continue
            if str(event.pub_key or "").lower() != pubkey:
                continue
            try:
                if not event.is_valid():
                    continue
            except Exception:
                continue
            candidates.append(event)
        if not candidates:
            return {
                "recipient_pubkey": pubkey,
                "lookup_relays": relay_pool,
                "relays": [],
                "found": False,
                "reason": "kind10050_not_found",
            }

        latest_timestamp = max(self._event_timestamp(event) for event in candidates)
        latest = min(
            (
                event
                for event in candidates
                if self._event_timestamp(event) == latest_timestamp
            ),
            key=lambda event: str(event.id or "").lower(),
        )
        inbox_relays = self._normalize_relays([
            str(tag[1])
            for tag in latest.tags
            if len(tag) >= 2 and tag[0] == "relay"
        ])
        if not inbox_relays:
            return {
                "recipient_pubkey": pubkey,
                "lookup_relays": relay_pool,
                "event_id": str(latest.id),
                "relays": [],
                "found": False,
                "reason": "kind10050_has_no_relays",
            }
        return {
            "recipient_pubkey": pubkey,
            "lookup_relays": relay_pool,
            "event_id": str(latest.id),
            "created_at": self._event_timestamp(latest),
            "relays": inbox_relays,
            "found": True,
            "reason": None,
        }

    async def _announce_new_inbox(self) -> None:
        """Best effort, only for a fresh identity. Never fan out to discovery peers."""
        # A home URL can include private routing information or an access token.
        # Only advertise a plain secure DNS origin, never a path or credentials.
        home = self.home_relay
        if not isinstance(home, str) or not re.fullmatch(
            r"wss://(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+"
            r"[a-zA-Z]{2,63}(?::443)?/?", home
        ) or not is_public_relay_url(home):
            return

        relay = home.rstrip("/")
        try:
            async with asyncio.timeout(TRANSFER_RELAY_TIMEOUT_SECONDS):
                sent = await self.publish_inbox_relays([relay], publish_relays=[relay])
                observed = await self.resolve_inbox_relays(self.pubkey_hex, lookup_relays=[relay])
                if observed.get("event_id") == sent["event_id"]:
                    return
        except Exception as exc:
            # Do not log exception text, which may contain connection details.
            self.logger.warning("op=new_inbox status=failed error=%s", type(exc).__name__)
            return
        self.logger.warning("op=new_inbox status=unconfirmed")

    async def publish_inbox_relays(
        self,
        inbox_relays: List[str],
        publish_relays: List[str] | None = None,
    ) -> Dict[str, Any]:
        """Publish this wallet's replaceable NIP-17 inbox relay list."""

        normalized_inbox_relays = self._normalize_relays(inbox_relays)
        if not normalized_inbox_relays:
            raise ValueError("at least one inbox relay is required")
        destinations = self._normalize_relays(
            publish_relays
            or (self._build_discovery_relays() + normalized_inbox_relays)
        )
        if not destinations:
            raise ValueError("at least one publication relay is required")

        event = Event(
            kind=NIP17_INBOX_RELAYS_KIND,
            content="",
            pub_key=self.pubkey_hex,
            tags=[["relay", relay] for relay in normalized_inbox_relays],
        )
        event.sign(self.privkey_hex)
        async with self._client_pool(destinations) as client:
            client.publish(event)
            await asyncio.sleep(0.2)
        return {
            "status": "OK",
            "kind": NIP17_INBOX_RELAYS_KIND,
            "event_id": str(event.id),
            "pubkey": self.pubkey_hex,
            "relays": normalized_inbox_relays,
            "published_to": destinations,
        }

    def _build_zap_request_relays(self) -> List[str]:
        relay_pool: List[str] = []
        for each in [self.home_relay] + list(self.public_relays or []):
            if each and each not in relay_pool:
                relay_pool.append(each)
        return relay_pool

    async def replicate_to_relay(
        self,
        target_relay: str,
        source_relay: str | None = None,
        kinds: List[int] | None = None,
        limit: int = 1024,
    ) -> Dict[str, Any]:
        """Copy this wallet's signed events from one relay to another.

        Replication preserves original event IDs and signatures. It is intended
        for migration or backup when a home relay becomes unreliable,
        unavailable, or adversarial.
        """

        source = self._normalize_relays([source_relay or self.home_relay])
        target = self._normalize_relays([target_relay])
        if not source:
            raise ValueError("source relay is required")
        if not target:
            raise ValueError("target relay is required")

        event_kinds = kinds or [
            0,
            5,
            NIP17_INBOX_RELAYS_KIND,
            17375,
            37375,
            37376,
            7375,
            CLEAR_PROOF_KIND,
            CLEAR_HISTORY_KIND,
            30000,
            30001,
            30002,
        ]
        normalized_kinds = sorted({int(each) for each in event_kinds})
        if not normalized_kinds:
            raise ValueError("at least one event kind is required")

        query_limit = int(limit)
        if query_limit <= 0:
            raise ValueError("limit must be greater than zero")

        query_filter = [{
            "limit": query_limit,
            "authors": [self.pubkey_hex],
            "kinds": normalized_kinds,
        }]

        async with self._client_pool(source) as c:
            events: List[Event] = await c.query(query_filter)

        seen_event_ids: set[str] = set()
        unique_events: List[Event] = []
        for event in events:
            event_id = str(event.id)
            if event_id in seen_event_ids:
                continue
            seen_event_ids.add(event_id)
            unique_events.append(event)

        async with self._client_pool(target) as c:
            for event in unique_events:
                c.publish(event)
            await asyncio.sleep(0.3)

        async with self._client_pool(target) as c:
            target_events: List[Event] = await c.query(query_filter)
        target_event_ids = {str(each.id) for each in target_events}
        missing_event_ids = [
            str(each.id)
            for each in unique_events
            if str(each.id) not in target_event_ids
        ]
        source_may_be_truncated = len(events) >= query_limit

        by_kind: Dict[str, int] = {}
        for event in unique_events:
            kind_key = str(event.kind)
            by_kind[kind_key] = by_kind.get(kind_key, 0) + 1

        return {
            "status": (
                "OK"
                if not missing_event_ids and not source_may_be_truncated
                else "PARTIAL"
            ),
            "source_relay": source[0],
            "target_relay": target[0],
            "kinds": normalized_kinds,
            "queried": len(events),
            "replicated": len(unique_events),
            "verified": not missing_event_ids,
            "missing_event_ids": missing_event_ids,
            "source_may_be_truncated": source_may_be_truncated,
            "by_kind": by_kind,
            "event_ids": [str(event.id) for event in unique_events],
        }

    async def _query_authored_events_for_burn(
        self,
        relays: List[str],
        kinds: List[int],
        limit: int = RECORD_LIMIT,
    ) -> List[Event]:
        query_filter = [{
            "limit": int(limit),
            "authors": [self.pubkey_hex],
            "kinds": sorted({int(each) for each in kinds}),
        }]
        async with self._client_pool(relays) as c:
            events: List[Event] = await c.query(query_filter)

        seen: set[str] = set()
        unique_events: List[Event] = []
        for event in events:
            event_id = str(event.id)
            if event_id in seen:
                continue
            seen.add(event_id)
            unique_events.append(event)
        return unique_events

    async def _max_payable_lightning_amount(
        self,
        lnaddress: str,
        balance: int,
        comment: str,
    ) -> Dict[str, Any]:
        """Return the largest Lightning payment amount that fits mint fees.

        Cashu Lightning payments require paying both the recipient amount and
        the mint's melt fee reserve from one spendable keyset. When a caller
        wants to sweep a wallet, the intuitive request is "send everything",
        but the actual Lightning amount often needs to be reduced by the fee
        reserve. This helper quotes the recipient invoice and mint melt before
        mutating proofs, then returns the largest amount that can be paid.
        """

        if balance <= 0:
            raise ValueError("wallet balance must be positive")

        _keyset_proofs, keyset_amounts = self._proofs_by_keyset()
        if not keyset_amounts:
            raise ValueError("wallet has no spendable keysets")

        headers = {"Content-Type": "application/json"}
        timeout = httpx.Timeout(30.0, connect=5.0)
        candidate = min(int(balance), max(int(each) for each in keyset_amounts.values()))
        last_error: str | None = None

        while candidate > 0:
            try:
                callback, safebox, nonce = lightning_address_pay(candidate, lnaddress, comment=comment)
            except Exception as exc:
                raise RuntimeError(f"Lightning address lookup failed for {lnaddress}: {exc}") from exc

            if not isinstance(callback, dict):
                raise RuntimeError(f"Lightning address callback returned an invalid response for {lnaddress}")
            if callback.get("status") == "ERROR":
                raise RuntimeError(callback.get("reason") or f"Lightning address lookup failed for {lnaddress}")
            if safebox:
                return {
                    "amount": candidate,
                    "fee_reserve": 0,
                    "total": candidate,
                    "mode": "safebox",
                    "nonce": nonce,
                }

            pr = callback.get("pr")
            if not pr:
                raise RuntimeError(f"Lightning address callback did not return an invoice for {lnaddress}")

            next_candidates: List[int] = []
            for keyset, available in sorted(keyset_amounts.items(), key=lambda item: int(item[1]), reverse=True):
                available = int(available)
                if available < candidate:
                    continue
                mint = self.known_mints.get(keyset)
                if not mint:
                    continue

                melt_quote_url = f"{mint}/v1/melt/quote/bolt11"
                data_to_send = {"request": pr, "unit": "sat"}
                try:
                    async with httpx.AsyncClient(timeout=timeout) as client:
                        response = await client.post(url=melt_quote_url, json=data_to_send, headers=headers)
                        response.raise_for_status()
                        post_melt_response = PostMeltQuoteResponse(**response.json())
                except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
                    last_error = f"{mint}: {exc}"
                    continue

                fee_reserve = int(post_melt_response.fee_reserve)
                total_needed = candidate + fee_reserve
                if total_needed <= available:
                    return {
                        "amount": candidate,
                        "fee_reserve": fee_reserve,
                        "total": total_needed,
                        "mode": "lightning",
                        "keyset": keyset,
                        "mint": mint,
                        "quote": post_melt_response.quote,
                    }
                next_candidates.append(max(0, available - fee_reserve))

            smaller_candidates = [each for each in next_candidates if 0 < each < candidate]
            if smaller_candidates:
                candidate = max(smaller_candidates)
            else:
                candidate -= 1

        detail = f"; last quote error: {last_error}" if last_error else ""
        raise ValueError(
            f"no payable Lightning amount fits wallet balance {balance} sats and mint fee reserve{detail}"
        )

    async def burn_wallet(
        self,
        send_to: str | None = None,
        send_relay: str | None = None,
        pay_to: str | None = None,
        pay_amount: int | None = None,
        relays: List[str] | None = None,
        kinds: List[int] | None = None,
        allow_funded: bool = False,
        limit: int = RECORD_LIMIT,
    ) -> Dict[str, Any]:
        """Burn this wallet's relay-backed data by publishing NIP-09 deletions.

        If `send_to` is provided and the wallet has a spendable balance, the
        balance is first sent as a kind 7378 ecash transfer. If `pay_to` is
        provided, funds are paid to a Lightning address using the wallet's mint
        melt flow. NIP-09 deletion is advisory: relays and clients ultimately
        decide whether matching events are hidden, retained, or
        garbage-collected.
        """

        if send_to and pay_to:
            raise ValueError("provide only one of send_to or pay_to")

        burn_relays = self._normalize_relays(relays or [self.home_relay])
        if not burn_relays:
            raise ValueError("at least one burn relay is required")

        burn_kinds = sorted({int(each) for each in (kinds or BURN_DEFAULT_KINDS)})
        if not burn_kinds:
            raise ValueError("at least one burn kind is required")

        balance_before = int(self.get_balance())
        sweep_result: Dict[str, Any] | None = None
        payment_result: Dict[str, Any] | None = None
        if balance_before > 0:
            if send_to:
                # Issuing an ecash token spends mint input fees in addition to
                # its face value. Never request the gross balance as the token.
                keyset_proofs, _ = self._proofs_by_keyset()
                if len(keyset_proofs) != 1:
                    raise ValueError("Ecash burn sweep requires one keyset; transfer funds separately before burning")
                keyset, proofs = next(iter(keyset_proofs.items()))
                gross = sum(int(proof.amount) for proof in proofs)
                if gross != balance_before:
                    raise RuntimeError("Burn sweep proof balance disagrees with wallet balance; reload before retrying")
                input_fee = self._input_fee_sats(
                    await self._keyset_input_fee_ppk(keyset), len(proofs)
                )
                sweep_amount = gross - input_fee
                if sweep_amount <= 0:
                    raise ValueError("Wallet balance cannot cover the burn sweep mint input fee; wallet was not burned")
                sweep_result = await self.send_ecash_transfer(
                    amount=sweep_amount,
                    recipient=send_to,
                    relay=send_relay,
                    comment="acorn wallet burn sweep",
                )
                sweep_result["estimated_mint_input_fee"] = input_fee
                # A stale plan or dust can leave value behind. Failed readback
                # must not permit deletion of uncertain wallet state.
                await self.load_data()
                if self.get_balance() != 0:
                    raise RuntimeError("Burn sweep left a nonzero balance; wallet records retained. Inspect the outgoing transfer before retrying")
            elif pay_to:
                lightning_sweep_quote: Dict[str, Any] | None = None
                if pay_amount is None:
                    lightning_sweep_quote = await self._max_payable_lightning_amount(
                        lnaddress=pay_to,
                        balance=balance_before,
                        comment="acorn wallet burn lightning sweep",
                    )
                    amount_to_pay = int(lightning_sweep_quote["amount"])
                else:
                    amount_to_pay = int(pay_amount)
                if amount_to_pay <= 0:
                    raise ValueError("pay_amount must be positive")
                if amount_to_pay > balance_before:
                    raise ValueError(
                        f"pay_amount exceeds wallet balance: pay_amount={amount_to_pay}, balance={balance_before}"
                    )
                msg_out, fees = await self.pay_multi(
                    amount=amount_to_pay,
                    lnaddress=pay_to,
                    comment="acorn wallet burn lightning sweep",
                )
                payment_result = {
                    "status": "OK",
                    "pay_to": pay_to,
                    "amount": amount_to_pay,
                    "unit": "sat",
                    "fees": fees,
                    "auto_amount": pay_amount is None,
                    "balance_before": balance_before,
                    "message": msg_out,
                }
                if lightning_sweep_quote:
                    payment_result["estimated_fees"] = lightning_sweep_quote.get("fee_reserve")
                    payment_result["estimated_total"] = lightning_sweep_quote.get("total")
                    payment_result["mint"] = lightning_sweep_quote.get("mint")
                    payment_result["mode"] = lightning_sweep_quote.get("mode")
                    payment_result["advisory"] = (
                        "Lightning sweep amount was automatically reduced, if needed, "
                        "so amount plus mint fee reserve fit the wallet's spendable proofs."
                    )
                else:
                    payment_result["advisory"] = (
                        "Explicit Lightning pay amounts can fail if amount plus mint fee reserve "
                        "exceeds the wallet's spendable proofs."
                    )
                with contextlib.suppress(Exception):
                    await self.load_data()
            elif not allow_funded:
                raise ValueError(
                    "wallet has a positive balance; provide send_to, pay_to, or set allow_funded=True"
                )

        events = await self._query_authored_events_for_burn(
            relays=burn_relays,
            kinds=burn_kinds,
            limit=limit,
        )
        event_ids = [str(event.id) for event in events]
        by_kind: Dict[str, int] = {}
        for event in events:
            kind_key = str(event.kind)
            by_kind[kind_key] = by_kind.get(kind_key, 0) + 1

        delete_request: Dict[str, Any] | None = None
        if event_ids:
            delete_request = await self.publish_deletion_request(
                event_ids=event_ids,
                kinds=burn_kinds,
                reason="burn acorn wallet data",
                relays=burn_relays,
            )

        balance_after = int(self.get_balance())
        return {
            "status": "OK",
            "pubkey": self.pubkey_hex,
            "npub": self.pubkey_bech32,
            "relays": burn_relays,
            "kinds": burn_kinds,
            "limit": int(limit),
            "balance_before": balance_before,
            "balance_after": balance_after,
            "sweep": sweep_result,
            "payment": payment_result,
            "matched": len(event_ids),
            "deleted": len(event_ids),
            "by_kind": by_kind,
            "event_ids": event_ids,
            "delete_event_id": delete_request.get("event_id") if delete_request else None,
            "delete_request": delete_request,
            "advisory": "NIP-09 deletion requests are advisory; relay retention behavior can vary.",
        }
   
    async def load_data(self, force_profile_creation: bool=False, *, load_cash: bool=True,
                        _wallet_info: str | None = None):
        self.logger.debug(f"load data. Force profile creation {force_profile_creation}")

        try:

          
            # wallet_config= await self.get_wallet_config()
            wallet_config=None
            if wallet_config:
                self.acorn_tags = wallet_config
            else:
                #FIXME get rid of this eventually
                wallet_info = _wallet_info
                if wallet_info is None:
                    wallet_info = await self.get_wallet_info(label="wallet")
                if wallet_info is None:
                    if force_profile_creation:
                        self.logger.info("op=load_data status=create_profile_on_missing_data relay=%s", self.home_relay)
                        await self.create_instance(keepkey=True)
                        await self._load_proofs()
                        return
                    raise RuntimeError(f"No wallet data found on {self.home_relay}")
                self.acorn_tags = json.loads(wallet_info)


            

            for each in self.acorn_tags:
                if each[0]== "balance":
                    self.balance = int(each[1])
                    self.unit = each[2]
                if each[0] == "mint":
                    self.home_mint = normalize_mint_url(each[1])
                    # print(f"home mint: {self.home_mint}")
                if each[0] == "name":
                    self.name = each[1]
                if each[0] == "local_currency":
                    self.local_currency = each[1]
                    # print(f"name: {self.name}")
                if each[0] == "owner":
                    self.owner = each[1]
                    # print(f"owner: {self.owner}")
                if each[0] == "privkey":                    
                    # print(f"privkey: {each[1]}")
                    # print(f"pubkey: {Keys(priv_k=each[1]).public_key_hex()}")
                    pass
                if each[0] == "seedphrase":
                    candidate_seed_phrase = each[1]
                    if seed_phrase_matches_nsec(candidate_seed_phrase, self.privkey_bech32):
                        self.seed_phrase = candidate_seed_phrase
                    else:
                        self.seed_phrase = None
                        self.logger.warning(
                            "op=load_data status=invalid_recovery_phrase "
                            "reason=phrase_does_not_match_active_key"
                        )
                if each[0] == "local_currency":
                    self.local_currency = each[1]
                if each[0] == "user_record":
                    self.user_records.append(each[1])  
                if each[0] == "latest_ecash":
                    self.latest_ecash = each[1] 

        except (ValueError, TypeError, KeyError, json.JSONDecodeError) as e:
            # await self.set_wallet_info(label="wallet",label_info=json.dumps(self.acorn_tags))
            if force_profile_creation:
                self.logger.info("op=load_data status=create_profile_on_missing_data relay=%s", self.home_relay)
                await self.create_instance(keepkey=True)
                
            else:
                self.logger.warning("op=load_data status=failed relay=%s error=%s", self.home_relay, e)
                raise RuntimeError(f"No wallet data found on {self.home_relay}")


        if load_cash:
            await self._load_proofs()
        self._cash_deferred = not load_cash
        
        return
    
    async def set_owner_data(self, npub:str = None, local_currency=None):

        update_tags = []
        if npub ==None and local_currency== None:
            return
        if npub:            
            try:
                npub_obj = Keys(pub_k=npub)
                update_tags.append(["owner",npub])                
            except (ValueError, TypeError) as exc:
                raise ValueError("npub is not a valid format")
        if local_currency:
            update_tags.append(["local_currency",local_currency])
        
        await self.update_tags(update_tags)
        return "OK"

    def _client_pool(self, relays, **kwargs):
        shared = home_pool(self, relays, ClientPool, kwargs.get("timeout"))
        return shared or wallet_relay_pool(self, relays, ClientPool, **kwargs)

    def _bounded_pool(self, relays):
        shared = home_pool(self, relays, ClientPool, RELAY_QUERY_TIMEOUT_SECONDS)
        if shared is not None:
            return shared
        if not getattr(self, 'relay_auth_relays', None) and not getattr(self, 'auto_home_relay_auth', False):
            return _bounded_client_pool(relays)
        # Never fall back to an unsigned client when an adapter rejects AUTH.
        return self._client_pool(relays, timeout=RELAY_QUERY_TIMEOUT_SECONDS,
                                 error_min_con_fail=True)

    def __repr__(self):
        out_str = json.dumps(self.wallet_reserved_records)

        return out_str
    
    def powers_of_2_sum(self, amount: int):
        powers = []
        while amount > 0:
            power = 1
            while power * 2 <= amount:
                power *= 2
            powers.append(power)
            amount -= power
        return sorted(powers)
    
    def create_profile(self, nostr_profile_create: bool=False, keepkey:bool=False):
        init_index = {}
        wallet_info = {}
        n_profile = {}
        seed_phrase = self.seed_phrase
        if keepkey==False:
            seed_phrase, generated_nsec = generate_seed_phrase_and_nsec()
            self.k = Keys(priv_k=generated_nsec)
            self.pubkey_bech32 = self.k.public_key_bech32()
            self.privkey_bech32 = self.k.private_key_bech32()
            self.pubkey_hex = self.k.public_key_hex()
            self.privkey_hex = self.k.private_key_hex()
            self.seed_phrase = seed_phrase
            

        
        local_name = generate_name_from_hex(self.pubkey_hex)
        hotel_name = hotel_names.get_hotel_name()
       
        # Create nprofile
        n_profile['pubkey'] = self.k.public_key_hex()
        n_profile['relay'] = [self.home_relay]
        n_profile_str = Entities.encode('nprofile', n_profile)
        self.logger.debug("op=create_profile status=nprofile_created nprofile=%s", n_profile_str)

        nostr_profile = nostrProfile(   name=local_name,
                                        display_name=local_name,
                                        about = f"Resident of {hotel_name}",
                                        picture=f"https://robohash.org/{local_name}/?set=set4",
                                        lud16= f"{local_name}@openbalance.app",
                                        website=f"https://njump.me/{self.pubkey_bech32}",
                                        nprofile=n_profile_str

                                         )
        if nostr_profile_create:
            out = asyncio.run(self._async_create_profile(nostr_profile))
            hello_msg = f"Hello World from {local_name}! #introductions"
            self.logger.info("op=create_profile status=hello_post msg=%s", hello_msg)
            asyncio.run(self._async_send_post(hello_msg))
            self.logger.debug("op=create_profile status=post_result result=%s", out)

        # init_index = "[{\"root\":\"init\"}]"
        init_index["root"] = local_name
        # self.set_index_info(json.dumps(init_index))
        asyncio.run(self.set_wallet_info(label="default", label_info=local_name))
        asyncio.run(self.set_wallet_info(label="profile", label_info=json.dumps(nostr_profile.model_dump())))
        
        self.wallet_config = WalletConfig(  kind_cashu = 7375,
                                            seed_phrase=seed_phrase)                
        asyncio.run(self.set_wallet_info(label="wallet_config", label_info=json.dumps(self.wallet_config.model_dump())))
        asyncio.run(self.set_wallet_info(label="mints", label_info=json.dumps(self.mints)))
        asyncio.run(self.set_wallet_info(label="relays", label_info=json.dumps(self.relays)))
        asyncio.run(self.set_wallet_info(label="quote", label_info='[]'))
        asyncio.run(self.set_wallet_info(label="index", label_info='{}'))
        asyncio.run(self.set_wallet_info(label="user_records", label_info='[]'))
        asyncio.run(self.set_wallet_info(label="payment_request", label_info='[]'))

        self._load_record_events()
        
 
        return self.k.private_key_bech32()

    async def _async_create_profile(self, nostr_profile: nostrProfile, replicate_relays: List[str]=None):
        out_msg = "ok"
        try:
            profile_payload = nostr_profile.model_dump(mode="json")
            await self._publish_kind0_event(profile_payload=profile_payload, relays=replicate_relays)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            self.logger.warning("op=create_profile status=publish_failed error=%s", exc)
            out_msg = "error"
        return out_msg

    async def _publish_kind0_event(self, profile_payload: Dict[str, Any], relays: List[str] | None = None) -> str:
        if relays:
            write_relays = relays
        else:
            write_relays = []
            for each in [self.home_relay] + list(self.public_relays or []):
                if each and each not in write_relays:
                    write_relays.append(each)
        if not write_relays:
            raise RuntimeError("No relays configured for kind0 publish")

        profile_content = json.dumps(profile_payload)
        async with self._client_pool(write_relays) as c:
            n_msg = Event(
                kind=0,
                content=profile_content,
                pub_key=self.pubkey_hex,
            )
            n_msg.sign(self.privkey_hex)
            c.publish(n_msg)
            self.logger.debug("op=publish_kind0 status=published event_id=%s relays=%s", n_msg.id, write_relays)
            return str(n_msg.id)

    async def publish_kind0_metadata(
        self,
        name: str | None = None,
        about: str | None = None,
        picture: str | None = None,
        extra_fields: Dict[str, Any] | None = None,
        relays: List[str] | None = None,
        persist_profile_record: bool = True,
    ) -> Dict[str, Any]:
        profile_payload: Dict[str, Any] = {}
        try:
            profile_raw = await self.get_wallet_info(label="profile")
            if profile_raw:
                profile_payload = json.loads(profile_raw)
        except Exception:
            profile_payload = {}

        if not profile_payload:
            profile_payload = nostrProfile().model_dump(mode="json")

        if name is not None:
            profile_payload["name"] = name
            if not profile_payload.get("display_name"):
                profile_payload["display_name"] = name
        if about is not None:
            profile_payload["about"] = about
        if picture is not None:
            profile_payload["picture"] = picture

        if extra_fields:
            for key, value in extra_fields.items():
                if key:
                    profile_payload[str(key)] = value

        event_id = await self._publish_kind0_event(profile_payload=profile_payload, relays=relays)

        if persist_profile_record:
            await self.set_wallet_info(label="profile", label_info=json.dumps(profile_payload))

        result_relays: List[str] = []
        for each in (relays if relays else [self.home_relay] + list(self.public_relays or [])):
            if each and each not in result_relays:
                result_relays.append(each)

        return {
            "status": "OK",
            "event_id": event_id,
            "profile": profile_payload,
            "relays": result_relays,
        }

    @staticmethod
    def generate_recovery_material(strength: int = 256) -> dict:
        """Generate custody material without publishing or exposing key operations to hosts."""
        phrase, nsec = generate_seed_phrase_and_nsec(strength=strength)
        return {'phrase': phrase, 'nsec': nsec,
                'npub': Keys(priv_k=nsec).public_key_bech32(), 'legacy': False}

    @staticmethod
    def recover_material(phrase: str, legacy: bool = False) -> dict:
        """Derive the Acorn identity inside the Acorn boundary, without network I/O."""
        phrase = ' '.join(phrase.strip().split())
        nsec = recover_nsec_from_seed(phrase, legacy=legacy)
        return {'phrase': phrase, 'nsec': nsec,
                'npub': Keys(priv_k=nsec).public_key_bech32(), 'legacy': legacy}

    def default_handle(self, *, attempt: int = 0) -> str:
        """Return a public handle derived from this Acorn's own public key.

        Matches the Mainstay two-word-and-number convention. Applications own
        uniqueness and persistence; attempts 0..999 advance the numeric suffix.
        This performs no network I/O and does not change the wallet's metadata
        or its legacy ``handle`` attribute.
        """
        if type(attempt) is not int or not 0 <= attempt < 1000:
            raise ValueError("Handle allocation attempt must be an integer between 0 and 999.")
        first, second, raw_suffix = generate_name_from_hex(self.pubkey_hex).split('-', 2)
        return f"{first}{second}{(int(raw_suffix) % 1000 + attempt) % 1000}"

    def public_identity(self) -> dict:
        """Expose public identity only; callers need not access private key objects."""
        return {'hex': self.pubkey_hex, 'npub': self.pubkey_bech32}

    async def create_instance(
        self,
        keepkey: bool = False,
        name: str = "wallet",
        seed_phrase: str | None = None,
        retain_seed_phrase: bool = True,
        *,
        publish_inbox: bool = True,
    ):
        """Advertise only a newly generated identity, never a supplied seed or key."""
        out_msg = "This is another instance"
        access_key_digest = hashlib.sha256()
        if keepkey==False:
            new_identity = seed_phrase is None
            if new_identity:
                seed_phrase, generated_nsec = generate_seed_phrase_and_nsec()
            else:
                generated_nsec = recover_nsec_from_seed(seed_phrase)
            self.k = Keys(priv_k=generated_nsec)
            self.pubkey_bech32 = self.k.public_key_bech32()
            self.privkey_bech32 = self.k.private_key_bech32()
            self.pubkey_hex = self.k.public_key_hex()
            self.privkey_hex = self.k.private_key_hex()
            
            nut_key = Keys()
            self.seed_phrase = seed_phrase
            self.acorn_tags = [ [ "balance", "0", "sat" ],
                                [ "privkey", nut_key.private_key_hex() ],
                                [ "mint", self.mints[0]],
                                [ "name", name ],
                                ["owner",self.pubkey_bech32],
                                ["local_currency", self.local_currency]
                            ]
            if retain_seed_phrase:
                self.acorn_tags.insert(4, ["seedphrase", seed_phrase])
            
            self.handle = generate_name_from_hex(self.pubkey_hex)
            access_key_digest.update(self.privkey_hex.encode())
            access_key_hash = access_key_digest.hexdigest()
            self.access_key = generate_access_key_from_hex(access_key_hash)
            self.logger.debug("op=create_instance status=wallet_metadata_created npub=%s", self.pubkey_bech32)
            await self.set_wallet_info(label=name,label_info=json.dumps(self.acorn_tags))
            if new_identity and publish_inbox:
                await self._announce_new_inbox()
        else:
            #keepkey = true # we already have a private key
            # need to check if a profile exists, if not create one
            try:
            
                wallet_config= await self.get_wallet_config()
                if  wallet_config:
                    return self.privkey_bech32
                else:
                    nut_key = Keys()
                    self.acorn_tags = [ [ "balance", "0", "sat" ],
                                [ "privkey", nut_key.private_key_hex() ], 
                                [ "mint", self.mints[0]],
                                [ "name", name ],
                                ["owner",self.pubkey_bech32],
                                ["local_currency", self.local_currency]
                            ]
                    self.handle = generate_name_from_hex(self.pubkey_hex)
                    access_key_digest.update(self.privkey_hex.encode())
                    access_key_hash = access_key_digest.hexdigest()
                    self.access_key = generate_access_key_from_hex(access_key_hash)
                    self.seed_phrase = None
                    self.logger.debug(
                        "op=create_instance status=imported_key_metadata_created npub=%s",
                        self.pubkey_bech32,
                    )
                    await self.set_wallet_info(label=name,label_info=json.dumps(self.acorn_tags))
                    


            except (ValueError, TypeError, KeyError, json.JSONDecodeError) as e:
                self.logger.warning("op=create_instance status=no_profile error=%s", e)

            pass
        return self.privkey_bech32

    def get_profile(self, name="wallet"):
        mints = []
        lock_pubkey = None
        try:
            for each in self.acorn_tags:
                if each[0] == "balance":
                    self.balance = int(each[1])
                    self.unit = each[2]
                elif each[0] == "privkey":
                    lock_pubkey = Keys(priv_k=each[1]).public_key_hex()
                elif each[0] == "mint":
                    mints.append(each[1])
                elif each[0] == "name":
                    name = each[1]

            out_string = f"""   \nnpub: {self.pubkey_bech32}
                                \npubhex: {self.pubkey_hex}  
                                \nhandle: {self.handle}   
                                \nowner: {self.owner}                     
                                \nlock pubkey: {lock_pubkey}
                                \nlocal currency: {self.local_currency}
                                \nhome mints: {mints}
                                \nknown mints: {self.known_mints}
                                \nbalance: {self.balance} {self.unit}
                                \nhome relay: {self.home_relay}
                                \nuser records: {self.user_records}
                                \nname: {name}
                                \n{"*"*75}

            """
        except (ValueError, TypeError, KeyError) as exc:
            self.logger.warning("op=get_profile status=missing_profile error=%s", exc)
            raise RuntimeError("No profile on relay")
        return out_string
    
    def get_instance(self):
        pass
        return "this is the instance"
    
    def get_balance(self):
        
        balance_tally = 0
        for each in self.proofs:                
            balance_tally += each.amount
            self.balance = balance_tally
        return self.balance

    @staticmethod
    def _snapshot_event_ids(values: object) -> List[str]:
        """Return valid event IDs without making a display cache authoritative."""

        if not isinstance(values, list):
            return []
        result: List[str] = []
        for value in values:
            event_id = str(value or "").strip().lower()
            if (
                len(event_id) == 64
                and all(character in string.hexdigits for character in event_id)
                and event_id not in result
            ):
                result.append(event_id)
        return result

    def _validate_balance_snapshot(self, payload: object) -> Dict[str, Any]:
        """Validate the encrypted, non-authoritative balance display snapshot."""

        if not isinstance(payload, dict):
            raise ValueError("Balance snapshot must be a JSON object")
        if payload.get("type") != "acorn-balance-snapshot":
            raise ValueError("Unknown balance snapshot type")
        if int(payload.get("version") or 0) != BALANCE_SNAPSHOT_VERSION:
            raise ValueError("Unsupported balance snapshot version")

        observed_at = int(payload.get("observed_at") or 0)
        if observed_at <= 0:
            raise ValueError("Balance snapshot observed_at must be positive")

        cash_raw = payload.get("cash")
        if not isinstance(cash_raw, dict):
            raise ValueError("Balance snapshot cash entry is required")
        cash_amount = int(cash_raw.get("amount") or 0)
        cash_count = int(cash_raw.get("proof_count") or 0)
        if cash_amount < 0 or cash_count < 0:
            raise ValueError("Balance snapshot Cash values cannot be negative")

        clear_raw = payload.get("clear") or []
        if not isinstance(clear_raw, list):
            raise ValueError("Balance snapshot Clear entries must be a list")
        clear: List[Dict[str, Any]] = []
        seen_clear: set[tuple[str, str]] = set()
        for raw in clear_raw:
            if not isinstance(raw, dict):
                raise ValueError("Balance snapshot Clear entry must be an object")
            mint = normalize_mint_url(str(raw.get("mint") or ""))
            unit = self._normalize_clear_unit(str(raw.get("unit") or ""))
            amount = int(raw.get("amount") or 0)
            proof_count = int(raw.get("proof_count") or 0)
            if amount < 0 or proof_count < 0:
                raise ValueError("Balance snapshot Clear values cannot be negative")
            identity = (mint, unit)
            if identity in seen_clear:
                raise ValueError("Balance snapshot contains a duplicate Clear balance")
            seen_clear.add(identity)
            clear.append(
                {
                    "mint": mint,
                    "unit": unit,
                    "amount": amount,
                    "proof_count": proof_count,
                    "event_ids": self._snapshot_event_ids(raw.get("event_ids")),
                }
            )

        return {
            "type": "acorn-balance-snapshot",
            "version": BALANCE_SNAPSHOT_VERSION,
            "observed_at": observed_at,
            "cash": {
                "amount": cash_amount,
                "proof_count": cash_count,
                "event_ids": self._snapshot_event_ids(cash_raw.get("event_ids")),
            },
            "clear": sorted(clear, key=lambda row: (row["mint"], row["unit"])),
        }

    async def get_balance_snapshot(self) -> Dict[str, Any] | None:
        """Read the latest relay-backed display snapshot without loading proofs."""

        raw = await self.get_wallet_info(
            BALANCE_SNAPSHOT_LABEL,
            record_kind=37376,
        )
        if raw is None:
            return None
        try:
            return self._validate_balance_snapshot(json.loads(raw))
        except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            raise RuntimeError("The relay-backed balance snapshot is invalid") from exc

    def _validate_record_catalog(self, payload: object) -> Dict[str, Any]:
        """Validate the encrypted, non-authoritative user-record catalog."""

        if not isinstance(payload, dict):
            raise ValueError("Record catalog must be a JSON object")
        if payload.get("type") != "acorn-record-catalog":
            raise ValueError("Unknown record catalog type")
        if int(payload.get("version") or 0) != RECORD_CATALOG_VERSION:
            raise ValueError("Unsupported record catalog version")
        if int(payload.get("record_kind") or 0) != 37375:
            raise ValueError("Record catalog kind must be 37375")
        observed_at = int(payload.get("observed_at") or 0)
        if observed_at <= 0:
            raise ValueError("Record catalog observed_at must be positive")

        raw_records = payload.get("records") or []
        if not isinstance(raw_records, list):
            raise ValueError("Record catalog records must be a list")
        limit = _positive_limit(
            getattr(self, "record_limit", RECORD_LIMIT),
            name="record limit",
        )
        if len(raw_records) > limit:
            raise ValueError("Record catalog exceeds the configured record limit")

        newest_by_label: Dict[str, Dict[str, Any]] = {}
        for raw in raw_records:
            if not isinstance(raw, dict):
                raise ValueError("Record catalog entries must be JSON objects")
            label = str(raw.get("label") or "").strip()
            if (
                not label
                or label in INTERNAL_RECORD_LABELS
                or label.startswith("__acorn_")
            ):
                raise ValueError("Record catalog contains an invalid label")
            modified_at = int(raw.get("modified_at") or 0)
            if modified_at < 0:
                raise ValueError("Record catalog modified_at cannot be negative")
            event_id = str(raw.get("event_id") or "").strip().lower()
            if event_id and (
                len(event_id) != 64
                or not all(character in string.hexdigits for character in event_id)
            ):
                raise ValueError("Record catalog event_id must be 64-character hex")
            candidate = {
                "label": label,
                "modified_at": modified_at,
                "event_id": event_id or None,
            }
            current = newest_by_label.get(label)
            if current is None or (
                candidate["modified_at"], candidate["event_id"] or ""
            ) > (
                current["modified_at"], current["event_id"] or ""
            ):
                newest_by_label[label] = candidate

        return {
            "type": "acorn-record-catalog",
            "version": RECORD_CATALOG_VERSION,
            "record_kind": 37375,
            "observed_at": observed_at,
            "records": sorted(
                newest_by_label.values(),
                key=lambda entry: (
                    -int(entry["modified_at"]),
                    str(entry["label"]).casefold(),
                    str(entry["label"]),
                ),
            ),
        }

    async def get_record_catalog(self) -> Dict[str, Any] | None:
        """Read the latest relay-backed record catalog without loading wallet state."""

        raw = await self.get_wallet_info(
            RECORD_CATALOG_LABEL,
            record_kind=37376,
        )
        if raw is None:
            return None
        try:
            return self._validate_record_catalog(json.loads(raw))
        except (ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
            raise RuntimeError("The relay-backed record catalog is invalid") from exc

    async def publish_record_catalog(
        self,
        records: List[dict],
        *,
        verify: bool = False,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
    ) -> Dict[str, Any]:
        """Publish a replaceable encrypted catalog derived from user records."""

        payload = self._validate_record_catalog(
            {
                "type": "acorn-record-catalog",
                "version": RECORD_CATALOG_VERSION,
                "record_kind": 37375,
                "observed_at": int(time()),
                "records": records,
            }
        )
        published = await self.set_wallet_info(
            RECORD_CATALOG_LABEL,
            json.dumps(payload, separators=(",", ":")),
            record_kind=37376,
            verify=verify,
            verify_timeout=verify_timeout,
        )
        return {
            **payload,
            "relay_event_id": (
                published.get("event_id") if isinstance(published, dict) else None
            ),
            "verified": bool(verify),
        }

    async def rebuild_record_catalog(
        self,
        *,
        publish: bool = True,
    ) -> Dict[str, Any]:
        """Rebuild the display catalog from authoritative encrypted records."""

        records = await self.get_user_records(record_kind=37375, reverse=True)
        entries = [
            {
                "label": str(record.get("tag", [""])[0]).strip(),
                "modified_at": int(
                    record.get("timestamp") or record.get("created_at") or 0
                ),
                "event_id": str(record.get("id") or "").strip().lower() or None,
            }
            for record in records
            if isinstance(record, dict)
            and isinstance(record.get("tag"), list)
            and record.get("tag")
            and str(record.get("tag")[0]).strip()
        ]
        payload = self._validate_record_catalog(
            {
                "type": "acorn-record-catalog",
                "version": RECORD_CATALOG_VERSION,
                "record_kind": 37375,
                "observed_at": int(time()),
                "records": entries,
            }
        )
        if not publish:
            return payload
        return await self.publish_record_catalog(payload["records"], verify=False)

    async def _update_record_catalog_best_effort(
        self,
        *,
        label: str,
        modified_at: int | None = None,
        event_id: str | None = None,
        remove: bool = False,
    ) -> None:
        """Update an existing catalog without making it authoritative."""

        async def update() -> None:
            catalog = await self.get_record_catalog()
            if catalog is None:
                # A new wallet has no catalog until its first record exists.
                # Rebuild once here so the successful first write immediately
                # becomes navigable. Existing pre-catalog wallets receive the
                # same bounded best-effort migration without coupling the
                # authoritative record write to catalog availability.
                await self.rebuild_record_catalog()
                return
            records = [
                dict(entry)
                for entry in catalog.get("records", [])
                if str(entry.get("label") or "") != label
            ]
            if not remove:
                records.append(
                    {
                        "label": label,
                        "modified_at": int(modified_at or time()),
                        "event_id": event_id,
                    }
                )
            await self.publish_record_catalog(records, verify=False)

        try:
            await asyncio.wait_for(
                update(),
                timeout=RECORD_CATALOG_REFRESH_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            self.logger.warning(
                "op=record_catalog status=refresh_failed error_type=%s",
                type(exc).__name__,
            )

    async def publish_balance_snapshot(
        self,
        *,
        _display_cash: dict | None = None,
        clear_balances: List[dict] | None = None,
        refresh_clear: bool = False,
        verify: bool = False,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
    ) -> Dict[str, Any]:
        """Publish an encrypted display cache derived from current proof state.

        This snapshot is informational. Callers must load and validate the
        authoritative proof events before spending, swapping, or repairing.
        """

        if clear_balances is None:
            if refresh_clear:
                clear_balances = await self.get_clear_balances()
            else:
                existing = await self.get_balance_snapshot()
                clear_balances = (
                    list(existing.get("clear") or [])
                    if isinstance(existing, dict)
                    else await self.get_clear_balances()
                )
        cash = _display_cash
        if cash is None and getattr(self, "_cash_deferred", False):
            # Clear-only CLI startup skipped Cash proofs. Never publish a false
            # zero or use cached amounts for spending.
            existing = await self.get_balance_snapshot()
            if existing is not None:
                cash = existing["cash"]
            else:
                await self._load_proofs()
        if cash is None:
            cash = {
                "amount": sum(int(proof.amount) for proof in self.proofs),
                "proof_count": len(self.proofs),
                "event_ids": [str(each) for each in getattr(self, "proof_event_ids", [])],
            }
        payload = self._validate_balance_snapshot(
            {
                "type": "acorn-balance-snapshot",
                "version": BALANCE_SNAPSHOT_VERSION,
                "observed_at": int(time()),
                "cash": cash,
                "clear": [
                    {
                        "mint": row.get("mint"),
                        "unit": row.get("unit"),
                        "amount": row.get("amount", 0),
                        "proof_count": row.get("proof_count", 0),
                        "event_ids": row.get("event_ids", []),
                    }
                    for row in clear_balances
                ],
            }
        )
        published = await self.set_wallet_info(
            BALANCE_SNAPSHOT_LABEL,
            json.dumps(payload, separators=(",", ":")),
            record_kind=37376,
            verify=verify,
            verify_timeout=verify_timeout,
        )
        return {
            **payload,
            "relay_event_id": (
                published.get("event_id") if isinstance(published, dict) else None
            ),
            "verified": bool(verify),
        }

    async def _publish_balance_snapshot_best_effort(
        self,
        *,
        refresh_clear: bool = False,
        clear_records: list[dict] | None = None,
        snapshot_events: list | None = None,
    ) -> None:
        """Refresh the display cache without changing transaction outcome."""

        try:
            kwargs = {}
            if snapshot_events:
                event = self._canonical_record_events(snapshot_events)[0]
                raw = NIP44Encrypt(self.k).decrypt(event.content, self.pubkey_hex)
                kwargs["_display_cash"] = self._validate_balance_snapshot(json.loads(raw))["cash"]
            if clear_records is not None:
                kwargs["clear_balances"] = self._clear_balances_from_records(clear_records)
            await asyncio.wait_for(
                self.publish_balance_snapshot(
                    **kwargs,
                    refresh_clear=refresh_clear,
                    verify=False,
                ),
                timeout=BALANCE_SNAPSHOT_REFRESH_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            self.logger.warning(
                "op=balance_snapshot status=refresh_failed error_type=%s",
                type(exc).__name__,
            )

    async def get_current_balance(self) -> int:
        await self.load_data()
        return self.get_balance()
    

    async def listen_for_record(self, record_kind:int=37375, since:int = None, reverse: bool=False, relays:List=None):
        # Listen for a record and return it
        self.logger.info("op=listen_for_record status=start kind=%s", record_kind)

        def incoming_handler(the_client: Client, sub_id: str, evt: Event):
            self.logger.debug("op=listen_for_record status=event sub_id=%s event_id=%s", sub_id, evt.id)
            return

        url = relays[0]
        c = self._client_pool(url)
        asyncio.create_task(c.run())
   
        await c.wait_connect()

        c.subscribe(
        handlers=incoming_handler,
        filters={
            'limit': 1024,
            'kinds': [record_kind],
            '#p': [self.pubkey_hex]
            
        }
        )
        while True:
            self.logger.debug("op=listen_for_record status=waiting kind=%s relay=%s", record_kind, url)
            await asyncio.sleep(3)
        return

    async def listen_for_record_sub(
    self,
    record_kind: int = 37375,
    since: int | None = None,
    reverse: bool = False,
    relays: List[str] | None = None,
    timeout: int = 60
    ):
        my_gift = KindOtherGiftWrap(BasicKeySigner(self.k), kind_gift_wrap=record_kind)
        self.logger.info("op=listen_for_record_sub status=start kind=%s", record_kind)

        relays_to_use = relays if relays else [self.home_relay]
        if not relays_to_use:
            self.logger.warning("op=listen_for_record_sub status=no_relays kind=%s", record_kind)
            return None, None

        loop = asyncio.get_running_loop()
        record_future = loop.create_future()

        def incoming_handler(the_client: ClientPool, sub_id: str, evt: Event):
            if not record_future.done():
                self.logger.debug("op=listen_for_record_sub status=received event_id=%s", evt.id)
                record_future.set_result(evt)

        client = self._client_pool(relays_to_use)

        # Run client in background
        client_task = asyncio.create_task(client.run())
        sub_id = secrets.token_hex(4)
        connect_timeout = max(3, min(timeout, 12))
        try:
            await asyncio.wait_for(client.wait_connect(), timeout=connect_timeout)
        except asyncio.TimeoutError:
            self.logger.warning(
                "op=listen_for_record_sub status=connect_timeout kind=%s timeout=%s relays=%s",
                record_kind,
                connect_timeout,
                relays_to_use,
            )
            return None, None
        except Exception as exc:
            self.logger.warning(
                "op=listen_for_record_sub status=connect_failed kind=%s error=%s relays=%s",
                record_kind,
                exc,
                relays_to_use,
            )
            return None, None

        record_filter = {
            "limit": 1,
            "kinds": [record_kind],
            "#p": [self.pubkey_hex],
        }
        if since is not None:
            record_filter["since"] = since

        client.subscribe(
            sub_id=sub_id,
            handlers=incoming_handler,
            filters=record_filter,
        )

        try:
            # Wait until first record arrives
            evt = await asyncio.wait_for(record_future, timeout=timeout)
            unwrapped_event = await my_gift.unwrap(evt)
            nauth_split = unwrapped_event.content.split(':')
            nauth = nauth_split[0]
            if len(nauth_split)>1:
                nembed = nauth_split[1]
            else:
                nembed = None  
               
            return nauth, nembed
        except (asyncio.TimeoutError, ValueError, TypeError) as exc:
            self.logger.debug("op=listen_for_record_sub status=timeout_or_invalid kind=%s error=%s", record_kind, exc)
            return None, None

        finally:
            # Clean shutdown no matter what
            self.logger.debug("op=listen_for_record_sub status=shutdown")
            # await client.unsubscribe(sub_id=sub_id)
            client_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await client_task
    
    async def get_user_records(
        self,
        record_kind: int = 37375,
        since: int = None,
        reverse: bool = False,
        relays: List = None,
        limit: int | None = None,
    ) -> List[Any]:

        events_out = []
        query_limit = _positive_limit(
            getattr(self, "record_limit", RECORD_LIMIT) if limit is None else limit,
            name="record limit",
        )
        my_enc = NIP44Encrypt(self.k)
        my_gift = KindOtherGiftWrap(BasicKeySigner(self.k), kind_gift_wrap=record_kind)
        m = hashlib.sha256()
        m.update(self.privkey_hex.encode())
        # m.update(label.encode())
        # label_hash = m.digest().hex()
        decrypt_content = None

        # Normalize relay inputs to avoid runtime failures from malformed config/env values.
        # Accepts:
        # - None -> [home_relay]
        # - "wss://a,wss://b" -> ["wss://a","wss://b"]
        # - ["relay.getsafebox.app", "wss://relay.damus.io"] -> normalized wss urls
        relays_to_use: List[str] = []
        if relays is None:
            relays_to_use = [self.home_relay] if self.home_relay else []
        elif isinstance(relays, str):
            relays_to_use = [each.strip() for each in relays.split(",") if each and each.strip()]
        elif isinstance(relays, (list, tuple, set)):
            relays_to_use = [str(each).strip() for each in relays if each and str(each).strip()]
        else:
            raise ValueError("relays must be None, comma-separated string, or list-like")

        normalized_relays: List[str] = []
        for each in relays_to_use:
            if each.startswith("wss://") or each.startswith("ws://"):
                normalized_relays.append(each)
            else:
                normalized_relays.append(f"wss://{each}")
        relays_to_use = normalized_relays
        if not relays_to_use:
            if self.home_relay:
                relays_to_use = [self.home_relay]
            else:
                raise ValueError("No relays configured for get_user_records")

        # handle records that are coming in via giftwraps
        # 1059 are regular DMs
        # 1060 are health records
        # 1061 are health authentication messages
        # 1062 are shared notes
        # 1063 are official docs and credentials
        # 1400-1499: regular events
        # 21400-21400: emphemeral events

        if record_kind in [1059,1060,1061,1062,1063,21059,21060,21061,21062,21063] or \
            (1400 <= record_kind <= 1499) or (21400 <= record_kind <= 21499):
            
           if since:        
                FILTER = [{
                'limit': query_limit,
                '#p'  :  [self.pubkey_hex],              
                'kinds': [record_kind],
                'since': since
                
                }]
           else:
                FILTER = [{
                'limit': query_limit,
                '#p'  :  [self.pubkey_hex],              
                'kinds': [record_kind]
                
                }]
               
        else:
                record_filter = {
                'limit': query_limit,
                'authors': [self.pubkey_hex],
                'kinds': [record_kind]   
                }
                if since is not None:
                    record_filter["since"] = int(since)
                FILTER = [record_filter]

        # print(f"kind: {record_kind} relays to use: {relays_to_use}")
        self.logger.debug(
            "op=get_user_records status=query kind=%s relays=%s filters=%s",
            record_kind,
            len(relays_to_use),
            len(FILTER),
        )
        events = []
        try:
            async with self._client_pool(relays_to_use) as c:
                events = await c.query(FILTER)
        except asyncio.CancelledError:
            raise
        except ACCESS_ERRORS:
            raise
        except Exception as exc:
            self.logger.warning(
                "op=get_user_records status=query_failed kind=%s relays=%s error=%s",
                record_kind,
                relays_to_use,
                exc,
            )
            return []

        if 30000 <= int(record_kind) < 40000:
            events = self._canonical_record_events(events)
            internal_labels = set(INTERNAL_RECORD_LABELS)
            if getattr(self, "name", None):
                internal_labels.add(str(self.name))
            internal_hashes = {
                self._record_label_hash(label)
                for label in internal_labels
            }
            events = [
                each
                for each in events
                if self._record_event_tag(each, "d") not in internal_hashes
            ]
        else:
            deduplicated: dict[str, Event] = {
                str(each.id): each for each in events
            }
            events = list(deduplicated.values())
            events.sort(
                key=lambda each: (
                    -self._event_timestamp(each),
                    str(each.id),
                )
            )

        each: Event
        for each in events:
            
            # check to see if record originates from elsewhere
            if record_kind in [1059,1060,1061,1062,1063,21059,21060,21061,21062,21063] or \
                (1400 <= record_kind <= 1499) or (21400 <= record_kind <= 21499):
                # print(f"need to  unwrap {type(each.content)} {each.content} ")
                try:
                    pass
                    # print(f"content to decrypt: {each.content}")
                    # decrypt_content = my_enc.decrypt(each.content,self.pubkey_hex)
                    # print(f"decrypt content {decrypt_content}")

                    unwrapped_event = await my_gift.unwrap(each)
                    # print(f"unwrapped event content: {unwrapped_event.content}")
                    try:
                        parsed_record = json.loads(unwrapped_event.content)
                        parsed_record['created_at'] = unwrapped_event.created_at.strftime("%Y-%m-%d %H:%M:%S")
                        parsed_record['id']=unwrapped_event.id
                        parsed_record['sender']=unwrapped_event.pub_key
                        
                        

                    except (json.JSONDecodeError, TypeError) as exc:
                        parsed_record = {   "tag": ["message"],
                                            "type": "dm",
                                            "created_at": unwrapped_event.created_at.strftime("%Y-%m-%d %H:%M:%S"),
                                            "payload":unwrapped_event.content,
                                            "id": unwrapped_event.id,
                                            "timestamp": int(unwrapped_event.created_at.timestamp())
                                            }

                    
                    parsed_record['presenter'] = unwrapped_event.pub_key
                    parsed_record['sender'] = unwrapped_event.pub_key
                    parsed_record['social_name'] = None
                    parsed_record['timestamp'] = int(unwrapped_event.created_at.timestamp())

                except (ValueError, TypeError, RuntimeError) as e:
                    self.logger.warning("op=get_user_records status=unwrap_failed kind=%s event=%s error=%s", record_kind, each.id, e)
                    continue
            
                #Add in sender detais
                if record_kind in [1059]:
                    try:
                        social_profile = await self.get_social_profile(
                            npub=unwrapped_event.pub_key,
                            relays=relays_to_use,
                        )
                        parsed_record['social_name'] = social_profile.get('display_name', None)
                    except Exception as exc:
                        self.logger.debug(
                            "op=get_user_records status=social_profile_lookup_failed sender=%s error=%s",
                            unwrapped_event.pub_key,
                            exc,
                        )
                        parsed_record['social_name'] = None
                else:
                    parsed_record['social_name'] = None


            else: # otherwise record is self-originating
                try:
                    decrypt_content = my_enc.decrypt(each.content, self.pubkey_hex)
                except (ValueError, TypeError, RuntimeError) as exc:
                    # Try Gift Unwrapping
                    try:
                        decrypt_event = my_enc.decrypt_event(each)
                        decrypt_content = decrypt_event.content
                    except Exception as fallback_exc:
                        self.logger.warning(
                            "op=get_user_records status=decrypt_failed "
                            "event=%s error=%s fallback_error=%s",
                            each.id,
                            exc,
                            fallback_exc,
                        )
                        continue
            
                try:
                    parsed_record = json.loads(decrypt_content)
                except (json.JSONDecodeError, TypeError) as exc:
                    #It's just a raw string stored - map into the fields    
                    parsed_record = {}           
                    parsed_record['payload'] = decrypt_content
                    #add the extra fields
                    parsed_record['created_at'] = each.created_at.strftime("%Y-%m-%d %H:%M:%S")
                    parsed_record['id'] = each.id
                    parsed_record['presenter'] = self.pubkey_hex
                    parsed_record['sender'] = each.pub_key
                    parsed_record['timestamp'] = int(each.created_at.timestamp())

                # check for special wallet record which is a list
                if isinstance(parsed_record,list):
                    #FIXME not sure if in a list
                    pass
                else:
                    #FIXME - I think this logic is in the wrong place
                    parsed_record['created_at'] = each.created_at.strftime("%Y-%m-%d %H:%M:%S")
                    parsed_record['id'] = each.id
                    parsed_record['presenter'] = self.pubkey_hex
                    parsed_record['sender'] = each.pub_key
                    parsed_record['timestamp'] = int(each.created_at.timestamp())

            # Normalize structured direct messages that are valid JSON but are not
            # wrapped in the older {"payload": ...} record envelope.
            if isinstance(parsed_record, dict) and "payload" not in parsed_record:
                payload_copy = dict(parsed_record)
                parsed_record["payload"] = payload_copy

            # Convert payload to json
            # See if payload is in stringifed json and convert
                    
            if isinstance(parsed_record, dict) and "payload" in parsed_record:
                try:
                    payload_obj = json.loads(parsed_record["payload"])
                    parsed_record["payload"] = payload_obj
                except (json.JSONDecodeError, TypeError) as exc:
                    self.logger.debug(
                        "Payload is not JSON for event_id=%s",
                        parsed_record.get("id", "unknown"),
                    )
            else:
                self.logger.debug(
                    "Skipping payload JSON parse for record_type=%s",
                    type(parsed_record).__name__,
                )

            #check to see if wallet record and skip
            if isinstance(parsed_record,list):
                pass
            else:
                
                #Inspect Payload and decide what to show
                payload_value = parsed_record.get("payload")
                if isinstance(payload_value, dict):
                    if "content" in payload_value:
                        parsed_record["content"] = payload_value["content"]
                    elif "type" in payload_value:
                        parsed_record["content"] = str(payload_value.get("type") or "structured_dm")
                    else:
                        parsed_record["content"] = json.dumps(payload_value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                else:
                    # string so just show string
                    parsed_record["content"] = payload_value
                    

                
                events_out.append(parsed_record)
              
        
        if events_out:
            events_out.sort(key=lambda r: int(r.get("timestamp", 0)), reverse=reverse)
        return events_out

    async def get_user_records_page(self, *, page_size=100, cursor=None, relay=None):
        """Discover user records newest-first with an opaque, inclusive cursor.

        Empty pages may have next_cursor; continue until next_cursor is None.
        Uses one authoritative relay and never returns internal wallet records.
        """
        from .record_discovery import page
        return await page(self, page_size=page_size, cursor=cursor, relay=relay)

    async def get_user_record(self, *, event_id=None, label=None, relay=None):
        """Read one user record safely, by exact event ID or label.

        Unlike get_record_safebox, this rejects internal wallet state.
        Missing/protected records return None; relay/decode failures propagate.
        """
        from .record_discovery import retrieve
        return await retrieve(self, event_id=event_id, label=label, relay=relay)

    async def get_user_record_labels(
        self,
        record_kind: int = 37375,
        since: int = None,
        reverse: bool = False,
        relays: List = None,
        limit: int | None = None,
    ) -> List[str]:
        """Return only user record labels for the requested record kind."""

        records = await self.get_user_records(
            record_kind=record_kind,
            since=since,
            reverse=reverse,
            relays=relays,
            limit=limit,
        )
        labels: List[str] = []
        for each in records:
            tag = each.get("tag") if isinstance(each, dict) else None
            if isinstance(tag, list) and tag:
                labels.append(str(tag[0]))
            elif isinstance(tag, str):
                labels.append(tag)
        return labels

    async def set_public_relays(self, relays: List[str]) -> List[str]:
        """Store preferred public relays as an encrypted reserved record."""

        normalized = self._normalize_relays(relays)
        await self.set_wallet_info("public_relays", json.dumps(normalized))
        self.wallet_reserved_records["public_relays"] = json.dumps(normalized)
        self.public_relays = normalized
        return normalized

    async def get_public_relays(self) -> List[str]:
        """Return preferred public relays from reserved record or instance config."""

        configured = self.wallet_reserved_records.get("public_relays")
        if not configured:
            configured = await self.get_wallet_info("public_relays")
            if configured:
                self.wallet_reserved_records["public_relays"] = configured
        if configured:
            try:
                parsed = json.loads(configured)
                if isinstance(parsed, list):
                    return self._normalize_relays(parsed)
            except (json.JSONDecodeError, TypeError):
                if isinstance(configured, str):
                    return self._normalize_relays([each for each in configured.split(",") if each.strip()])
        return self._normalize_relays(self.public_relays or [])

    async def _get_service_resolution_record(self, label: str, model_type):
        raw = await self.get_wallet_info(
            label,
            record_kind=SERVICE_RESOLUTION_RECORD_KIND,
        )
        if raw is None:
            return model_type()
        try:
            return model_type.model_validate_json(raw)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError(
                f"The relay-backed {label} record is invalid"
            ) from exc

    async def _publish_service_resolution_record(
        self,
        label: str,
        record,
        model_type,
        *,
        replicate_relays: List[str] | None = None,
        verify: bool = True,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
    ) -> Dict[str, Any]:
        validated = model_type.model_validate(record)
        payload = validated.model_dump(mode="json", exclude_none=True)
        published = await self.set_wallet_info(
            label,
            json.dumps(payload, sort_keys=True, separators=(",", ":")),
            replicate_relays=replicate_relays,
            record_kind=SERVICE_RESOLUTION_RECORD_KIND,
            verify=verify,
            verify_timeout=verify_timeout,
        )
        return {
            **payload,
            "relay_event_id": (
                published.get("event_id") if isinstance(published, dict) else None
            ),
            "verified_write": bool(verify),
        }

    async def get_service_bindings(self) -> ServiceBindingsRecord:
        """Load keyset-to-service identity bindings from private relay state."""

        return await self._get_service_resolution_record(
            SERVICE_BINDINGS_LABEL,
            ServiceBindingsRecord,
        )

    async def publish_service_bindings(
        self,
        record: ServiceBindingsRecord | dict,
        *,
        replicate_relays: List[str] | None = None,
        verify: bool = True,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
    ) -> Dict[str, Any]:
        """Replace the private keyset-to-service binding record."""

        return await self._publish_service_resolution_record(
            SERVICE_BINDINGS_LABEL,
            record,
            ServiceBindingsRecord,
            replicate_relays=replicate_relays,
            verify=verify,
            verify_timeout=verify_timeout,
        )

    async def get_service_endpoints(self) -> ServiceEndpointsRecord:
        """Load service descriptors and endpoint candidates from private state."""

        return await self._get_service_resolution_record(
            SERVICE_ENDPOINTS_LABEL,
            ServiceEndpointsRecord,
        )

    async def publish_service_endpoints(
        self,
        record: ServiceEndpointsRecord | dict,
        *,
        replicate_relays: List[str] | None = None,
        verify: bool = True,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
    ) -> Dict[str, Any]:
        """Replace the private service endpoint descriptor record."""

        return await self._publish_service_resolution_record(
            SERVICE_ENDPOINTS_LABEL,
            record,
            ServiceEndpointsRecord,
            replicate_relays=replicate_relays,
            verify=verify,
            verify_timeout=verify_timeout,
        )

    async def get_context_endpoints(self) -> ContextEndpointsRecord:
        """Load context-qualified endpoint hints from private relay state."""

        return await self._get_service_resolution_record(
            CONTEXT_ENDPOINTS_LABEL,
            ContextEndpointsRecord,
        )

    async def publish_context_endpoints(
        self,
        record: ContextEndpointsRecord | dict,
        *,
        replicate_relays: List[str] | None = None,
        verify: bool = True,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
    ) -> Dict[str, Any]:
        """Replace the private context-qualified endpoint hint record."""

        return await self._publish_service_resolution_record(
            CONTEXT_ENDPOINTS_LABEL,
            record,
            ContextEndpointsRecord,
            replicate_relays=replicate_relays,
            verify=verify,
            verify_timeout=verify_timeout,
        )

    async def ensure_context_service_endpoint(
        self,
        *,
        context_npub: str,
        service_npub: str,
        endpoint: ServiceEndpoint | dict,
        source: str = "mainstay",
        source_npub: str | None = None,
    ) -> bool:
        """Install or refresh one context-qualified endpoint hint.

        Existing unrelated hints are preserved, and an unchanged hint is not
        republished. The return value reports whether the record changed.
        """

        normalized_context = Keys(pub_k=context_npub).public_key_bech32()
        normalized_service = Keys(pub_k=service_npub).public_key_bech32()
        normalized_source = (
            Keys(pub_k=source_npub).public_key_bech32()
            if source_npub
            else normalized_context
        )
        normalized_endpoint = ServiceEndpoint.model_validate(endpoint)
        current = await self.get_context_endpoints()
        key = (
            normalized_context,
            normalized_service,
            normalized_endpoint.endpoint_id,
        )
        existing = next(
            (
                hint
                for hint in current.hints
                if (
                    hint.context_npub,
                    hint.service_npub,
                    hint.endpoint.endpoint_id,
                )
                == key
            ),
            None,
        )
        if (
            existing is not None
            and existing.endpoint == normalized_endpoint
            and existing.source == source
            and existing.source_npub == normalized_source
            and existing.state != "rejected"
        ):
            self.service_context_npub = normalized_context
            return False

        replacement = ContextEndpointHint(
            context_npub=normalized_context,
            service_npub=normalized_service,
            endpoint=normalized_endpoint,
            source=source,
            source_npub=normalized_source,
            state="candidate",
            sequence=(existing.sequence + 1 if existing is not None else 0),
            updated_at=int(time()),
        )
        hints = [
            hint
            for hint in current.hints
            if (
                hint.context_npub,
                hint.service_npub,
                hint.endpoint.endpoint_id,
            )
            != key
        ]
        hints.append(replacement)
        await self.publish_context_endpoints(ContextEndpointsRecord(hints=hints))
        self.service_context_npub = normalized_context
        return True

    def _normalize_relays(self, relays: List[str]) -> List[str]:
        normalized: List[str] = []
        for each in relays or []:
            relay = str(each).strip()
            if not relay:
                continue
            if not relay.startswith(("wss://", "ws://")):
                relay = f"wss://{relay}"
            if relay not in normalized:
                normalized.append(relay)
        return normalized

    def _scoped_transfer_cursor_label(
        self,
        base_label: str,
        *,
        receive_pubkey: str,
        relays: List[str],
    ) -> str:
        """Return a stable cursor label scoped to its receiver and relay set.

        A wallet-wide timestamp can hide older transfers when a wallet changes
        relays. Scoping the relay-backed checkpoint makes a newly selected
        relay set start with a safe historical scan. Receipt event IDs keep
        that scan idempotent.
        """

        receiver_scope = (
            "wallet"
            if receive_pubkey == self.pubkey_hex
            else hashlib.sha256(receive_pubkey.encode("utf-8")).hexdigest()[:16]
        )
        normalized_relays = sorted(self._normalize_relays(relays))
        relay_scope = hashlib.sha256(
            "\n".join(normalized_relays).encode("utf-8")
        ).hexdigest()[:16]
        return f"{base_label}:{receiver_scope}:{relay_scope}"


    async def _async_query_client_profile(self, filter: List[dict]): 
    # does a one off query to relay prints the events and exits
        json_obj = {}
        # print("are we here today", self.relays)
        async with self._client_pool([self.home_relay]+self.relays) as c:
            events = await c.query(filter)
        try:    
            json_str = events[0].content
            # print("json_str", json_str)
            # json_obj = json.loads(json_str)
            json_obj = json.loads(json_str)
        except (IndexError, json.JSONDecodeError, TypeError) as exc:
            self.logger.debug("op=query_client_profile status=missing_or_invalid error=%s", exc)
            {"staus": "could not access profile"}
            pass
       
        # print("json_obj", json_obj)
        
        return json_str
        
    def replicate_safebox(self, replicate_relays: List[str] | None = None):
        
        self.logger.info("op=replicate_safebox status=start relays=%s", replicate_relays)

        FILTER = [{
            'limit': 1,
            'authors': [self.pubkey_hex],
            'kinds': [0]
        }]
        
        async def _async_replicate_safebox():
            try:
                profile = await self._async_query_client_profile(FILTER)
                profile_obj = nostrProfile(**json.loads(profile))
                self.logger.debug("op=replicate_safebox status=profile_loaded")
                await self._async_create_profile(profile_obj, replicate_relays=replicate_relays)
            except (ValueError, TypeError, IndexError, json.JSONDecodeError) as exc:
                self.logger.warning("op=replicate_safebox status=no_profile error=%s", exc)
                return "No profile found!"

            await self.set_wallet_info(label="test", label_info="test record booga", replicate_relays=replicate_relays)
            # replicate the reserved records

            profile = await self.get_wallet_info(label="profile")
            self.logger.debug("op=replicate_safebox status=replicate_profile")
            await self.set_wallet_info(label="profile", label_info=profile, replicate_relays=replicate_relays)

            await self.set_wallet_info(label="home_relay", label_info=json.dumps(self.home_relay), replicate_relays=replicate_relays)

            default = await self.get_wallet_info(label="default")
            await self.set_wallet_info(label="default", label_info=default, replicate_relays=replicate_relays)

            wallet_config = await self.get_wallet_info(label="wallet_config")
            await self.set_wallet_info(label="wallet_config", label_info=wallet_config, replicate_relays=replicate_relays)
            
            mints = await self.get_wallet_info(label="mints")
            await self.set_wallet_info(label="mints", label_info=mints,replicate_relays=replicate_relays)
            
            read_relays = await self.get_wallet_info(label="relays")
            await self.set_wallet_info(label="relays", label_info=read_relays, replicate_relays=replicate_relays)
            
            trusted_mints = await self.get_wallet_info(label="trusted_mints")
            self.logger.debug("op=replicate_safebox status=trusted_mints")
            await self.set_wallet_info(label="trusted_mints", label_info=json.dumps(self.trusted_mints), replicate_relays=replicate_relays)
            
            quote = await self.get_wallet_info(label="quote")
            self.logger.debug("op=replicate_safebox status=quote")
            await self.set_wallet_info(label="quote", label_info=quote,replicate_relays=replicate_relays)
            
            index = await self.get_wallet_info(label="index")
            self.logger.debug("op=replicate_safebox status=index")
            await self.set_wallet_info(label="index", label_info=index, replicate_relays=replicate_relays)
            
            self.logger.debug("op=replicate_safebox status=proofs count=%s", len(self.proofs))
            await self.add_proofs_obj(self.proofs, replicate_relays=replicate_relays)
            return profile

        return asyncio.run(_async_replicate_safebox())
    
    async def _async_store_event(self, event_content_str:str, event_kind: int, relays: List[str]):

        async with self._client_pool(relays) as c:
      
            self.logger.debug("op=store_event status=publish kind=%s", event_kind)
      
            n_msg = Event(kind=event_kind,
                        content=event_content_str,
                        pub_key=self.pubkey_hex)
            n_msg.sign(self.privkey_hex)
            c.publish(n_msg)
        return "ok"

    def get_post(self):
        if not self.profile_found_on_home_relay:
            return f"No profile found on {self.home_relay}"
        
        
        FILTER = [{
            'authors': "78733951a0435da2644aa5dbe6230cc0624844132a6fe213e59170bcc7dd3870",
            'limit': RECORD_LIMIT,
            'authors': [self.pubkey_hex],
            'kinds': [1]
        }]
        content =asyncio.run(self.query_client_post(FILTER))
        
        return content
    
    async def query_client_post(self, filter: List[dict]):
    # does a one off query to relay prints the events and exits
        posts = ""
        async with self._client_pool([self.home_relay]+self.relays) as c:
        # async with Client(relay) as c:
            events = await c.query(filter)
            
            for each in events:
                posts += str(each.content) +"\n"
                
           
            return posts

    async def send_ecash(self,amount: int, nrecipient: str, ecash_relays:List[str], comment: str ="Sent!"):
        #FIXME Deprecate this function
        relays = []
        try:
            if '@' in nrecipient:
                npub_hex, relays = nip05_to_npub(nrecipient)
                npub = hex_to_bech32(npub_hex)
                self.logger.debug("op=send_ecash status=resolved_npub npub=%s", npub)
            else:
                npub = nrecipient
        except (ValueError, TypeError) as exc:
            self.logger.warning("op=send_ecash status=invalid_recipient recipient=%s error=%s", nrecipient, exc)
            return "error"
        try:
            token_msg = await self.issue_token(amount=amount)
            # token_msg = comment +"\n\n" + token_amount
        except (RuntimeError, ValueError, TypeError) as exc:
            self.logger.warning("op=send_ecash status=issue_failed amount=%s error=%s", amount, exc)
            return "insufficient funds"
        
        self.logger.debug("op=send_ecash status=sending relays=%s", ecash_relays)
        out_msg = await self.secure_transmittal(nrecipient=npub,message=token_msg,dm_relays=ecash_relays,kind=21401)
        
        return f" {amount} {out_msg}"    

    async def delete_dms(self, tags):
         async with self._client_pool([self.home_relay]+self.relays) as c:
            self.logger.debug("op=delete_dms status=start")
            n_msg = Event(kind=Event.KIND_DELETE,
                        content="",
                        pub_key=self.pubkey_hex,
                        tags=tags)
            self.logger.debug("op=delete_dms status=prepared tags=%s", len(tags))
            n_msg.sign(self.privkey_hex)
            c.publish(n_msg)
            self.logger.debug("op=delete_dms status=published")

            
    async def send_wallet_message(self, recipient, message, *, relays=None, sender=None):
        """Send a wallet message via safebox.json or an explicit wallet binding.

        Uses Stroma's zero-jitter giftwrap; never falls back to social NIP-05.
        Publication is not proof of recipient retrieval. Do not auto-retry.
        """
        from acorn.wallet_messages import send_wallet_message
        return await send_wallet_message(self, recipient, message, relays=relays, sender=sender)

    async def get_wallet_messages(self, limit=50, *, resolver=None):
        """Read authenticated wallet messages and check optional address claims.

        resolver is an optional public wallet-directory/local-registration lookup.
        Unverified claims never replace the authenticated sender public key.
        """
        from acorn.wallet_messages import get_wallet_messages
        return await get_wallet_messages(self, limit, resolver=resolver)

    async def get_private_messages(self, limit: int = 50):
        """Read recent authenticated NIP-17 messages without side effects.

        No replies, token redemption, deletion, or plaintext persistence.
        The bounded relay window is not a complete message archive.
        """
        limit = max(1, min(int(limit), 100))
        relays, _ = await self._resolve_receive_relay_pool(self.pubkey_hex)
        relays = await self._require_reachable_transfer_relays(relays)
        async with self._client_pool(relays) as client:
            events = await asyncio.wait_for(client.query({
                "kinds": [1059], "#p": [self.pubkey_hex], "limit": limit,
            }), timeout=15)
        wrapper = KindOtherGiftWrap(BasicKeySigner(self.k), kind_gift_wrap=1059)
        messages = {}
        for outer in events:
            try:
                if outer.kind != 1059 or not outer.is_valid():
                    continue
                if outer.tags.get_tag_value_pos('p') != self.pubkey_hex:
                    continue
                seal = await wrapper._unwrap(outer)
                if seal.kind != 13 or not seal.is_valid():
                    continue
                rumour = await wrapper._unwrap(seal)
                if (rumour.kind != 14 or rumour.pub_key != seal.pub_key
                        or rumour.sig or self.pubkey_hex not in
                        [tag[1] for tag in rumour.tags if len(tag) > 1 and tag[0] == 'p']):
                    continue
                if self._nut18_message_payload(rumour.content) is not None:
                    # Payment-shaped messages belong to transfer processing,
                    # even when their proofs are malformed. Never redeem here.
                    continue
                messages[rumour.id] = {
                    "id": rumour.id, "sender": rumour.pub_key,
                    "content": rumour.content,
                    "created_at": self._event_timestamp(rumour),
                }
            except Exception:
                # One malformed or unrelated envelope must not hide the inbox.
                continue
        return sorted(messages.values(), key=lambda item: item["created_at"], reverse=True)[:limit]

    async def secure_dm(
        self, nrecipient: str, message: str, dm_relays: List[str] | None = None,
    ):
        """Send an encrypted DM using recipient inbox discovery or explicit routes.

        Keeps the legacy success string. Success means relay acknowledgement,
        not recipient retrieval. No automatic retry is made after publication.
        """
        if not isinstance(message, str) or not message.strip():
            raise ValueError("Message must not be empty")
        if dm_relays is not None:
            relays = self._normalize_relays(dm_relays)
            if not relays:
                raise ValueError("Explicit message relays must not be empty")
            npub_hex, _ = self._resolve_pubkey_and_relays(nrecipient)
            source = "explicit"
        else:
            destination = await self._resolve_transfer_destination(nrecipient)
            if destination["relay_source"] == "sender-home-fallback":
                raise ValueError(
                    "No recipient inbox relay was found. Ask the recipient to publish "
                    "an inbox relay, or supply an explicit message relay."
                )
            npub_hex = destination["recipient_pubkey"]
            relays = destination["relays"]
            source = destination["relay_source"]
        try:
            relays = await self._require_reachable_transfer_relays(relays)
        except TransferRelayUnavailable as exc:
            raise RuntimeError(
                "Recipient message relays are unavailable. No message was published."
            ) from exc
        self.logger.debug("op=secure_dm status=resolved recipient=%s relay_source=%s", npub_hex, source)
        await self._async_secure_dm(npub_hex=npub_hex, message=message, dm_relays=relays)
        return "message sent"

    async def _async_secure_dm(self, npub_hex, message: str, dm_relays: List[str]):
        wrapper = KindOtherGiftWrap(
            BasicKeySigner(self.k), kind_gift_wrap=1059, preserve_rumour_kind=True,
        )
        inner = Event(kind=14, content=message, pub_key=self.pubkey_hex,
                      tags=[["p", npub_hex]])
        wrapped, _ = await wrapper.wrap(inner, to_pub_k=npub_hex)
        try:
            async with self._client_pool(dm_relays) as client:
                await client.publish(wrapped)
        except Exception as exc:
            raise RuntimeError(
                "Message delivery could not be confirmed. It may already have reached "
                "a relay; check with the recipient before resending."
            ) from exc
        self.logger.info("op=secure_dm status=published event_id=%s", wrapped.id)
                
    async def secure_transmittal(   self,
                                    nrecipient:str, 
                                    message: str,  
                                    dm_relays: List[str],
                                    kind: int=1060, ):
        try:
            if '@' in nrecipient:
                npub_hex, relays = nip05_to_npub(nrecipient)
                npub = hex_to_bech32(npub_hex)
                self.logger.debug("op=share_record status=resolved_npub npub=%s", npub)
                dm_relays = dm_relays
            else:
                npub_hex = bech32_to_hex(nrecipient)
        except (ValueError, TypeError) as exc:
            self.logger.warning("Invalid transmittal recipient=%s error=%s", nrecipient, exc)
            raise ValueError("invalid transmittal recipient") from exc
        self.logger.debug(
            "op=secure_transmittal status=prepared relays=%s message_bytes=%s",
            len(dm_relays),
            len(message.encode("utf-8")),
        )

        await self._async_secure_transmittal(npub_hex=npub_hex, message=message, dm_relays=dm_relays, kind=kind) 
        return "message sent" 
    
    async def _async_secure_transmittal(self, npub_hex, message:str,  dm_relays: List[str],kind):
       
        my_gift = KindOtherGiftWrap(BasicKeySigner(self.k),kind_gift_wrap=kind)
        
        # relays = [self.home_relay]
        relays = dm_relays

        async with self._client_pool(relays) as c:


            send_evt = Event(content=message,
                         tags=[
                             ['p', npub_hex]
                         ],
                         created_at=int(datetime.now(timezone.utc).timestamp()))
           
            self.logger.debug(f"sending dm to {npub_hex} via {dm_relays}")
            wrapped_evt, trans_k = await my_gift.wrap(send_evt,
                                                  to_pub_k=npub_hex)
            # wrapped_evt.sign(self.privkey_hex)
            c.publish(wrapped_evt)
            await asyncio.sleep(0.2)                


    def send_post(self,text):
        asyncio.run(self._async_send_post(text))  
    
    def _build_kind1_publish_relays(self, relays: List[str] | None = None) -> List[str]:
        relay_pool: List[str] = []
        candidates = relays if relays else [self.home_relay] + list(self.public_relays or []) + list(self.relays or [])
        for each in candidates:
            if each and each not in relay_pool:
                relay_pool.append(each)
        return relay_pool

    async def _async_send_post(self, text:str, relays: List[str] | None = None):
        """Publish a kind-1 text note."""
        publish_relays = self._build_kind1_publish_relays(relays=relays)
        if not publish_relays:
            raise RuntimeError("No relays configured for kind1 publish")

        async with self._client_pool(publish_relays) as c:
            n_msg = Event(
                kind=Event.KIND_TEXT_NOTE,
                content=text,
                pub_key=self.pubkey_hex
            )
            n_msg.sign(self.privkey_hex)
            c.publish(n_msg)
            self.logger.debug("op=publish_kind1 status=published event_id=%s relays=%s", n_msg.id, publish_relays)
            return str(n_msg.id)

    async def publish_kind1_post(self, content: str, relays: List[str] | None = None) -> Dict[str, Any]:
        if not content or not str(content).strip():
            raise ValueError("Content is required")
        event_id = await self._async_send_post(str(content), relays=relays)
        return {
            "status": "OK",
            "event_id": event_id,
            "content": str(content),
            "relays": self._build_kind1_publish_relays(relays=relays),
        }

    async def publish_event(
        self,
        content: str,
        tags: List[List[str]] | None = None,
        kind: int = Event.KIND_TEXT_NOTE,
        relays: List[str] | None = None,
    ) -> Dict[str, Any]:
        body = str(content or "").strip()
        if not body:
            raise ValueError("content is required")

        try:
            event_kind = int(kind)
        except Exception as exc:
            raise ValueError("kind must be integer") from exc
        if event_kind < 0:
            raise ValueError("kind must be >= 0")

        normalized_tags: List[List[str]] = []
        for each in tags or []:
            if not each or not isinstance(each, list):
                continue
            normalized_tags.append([str(x) for x in each if x is not None])

        publish_relays = self._build_kind1_publish_relays(relays=relays)
        if not publish_relays:
            raise RuntimeError("No relays configured for event publish")

        async with self._client_pool(publish_relays) as c:
            n_msg = Event(
                kind=event_kind,
                content=body,
                tags=normalized_tags,
                pub_key=self.pubkey_hex,
            )
            n_msg.sign(self.privkey_hex)
            c.publish(n_msg)
            self.logger.debug(
                "op=publish_event status=published event_id=%s kind=%s relays=%s",
                n_msg.id,
                event_kind,
                publish_relays,
            )

        return {
            "status": "OK",
            "event_id": str(n_msg.id),
            "kind": event_kind,
            "content": body,
            "tags": normalized_tags,
            "relays": publish_relays,
        }

    @staticmethod



    @staticmethod

    @staticmethod

    @staticmethod

    @staticmethod




    @staticmethod

    @staticmethod

    @staticmethod

    @staticmethod



    async def publish_reply(
        self,
        target_event_id: str,
        content: str,
        target_pubkey: str | None = None,
        target_kind: int | None = None,
        relay_hint: str | None = None,
        extra_tags: List[List[str]] | None = None,
        relays: List[str] | None = None,
    ) -> Dict[str, Any]:
        target_id = (target_event_id or "").strip()
        if not target_id:
            raise ValueError("target_event_id is required")
        if target_id.startswith("note"):
            target_id = bech32_to_hex(target_id)
        if len(target_id) != 64 or not all(ch in string.hexdigits for ch in target_id):
            raise ValueError("target_event_id must be note1... or 64-char hex id")
        target_id = target_id.lower()
        reply_content = (content or "").strip()
        if not reply_content:
            raise ValueError("content is required")

        resolved_pubkey = target_pubkey
        resolved_kind = target_kind
        if resolved_pubkey and resolved_pubkey.startswith("npub"):
            resolved_pubkey = bech32_to_hex(resolved_pubkey)
        if resolved_pubkey and (len(resolved_pubkey) != 64 or not all(ch in string.hexdigits for ch in resolved_pubkey)):
            raise ValueError("target_pubkey must be npub or 64-char hex")
        if resolved_pubkey:
            resolved_pubkey = resolved_pubkey.lower()

        # Optional lookup so caller can provide event id only.
        if resolved_pubkey is None or resolved_kind is None:
            lookup_relays = relays if relays else self._build_discovery_relays()
            if lookup_relays:
                query_filter = [{
                    "limit": 1,
                    "ids": [target_id],
                }]
                try:
                    async with self._client_pool(lookup_relays) as c:
                        lookup_events: List[Event] = await c.query(query_filter)
                    if lookup_events:
                        target_evt = lookup_events[0]
                        if resolved_pubkey is None:
                            resolved_pubkey = str(target_evt.pub_key).lower()
                        if resolved_kind is None:
                            resolved_kind = int(target_evt.kind)
                except Exception as exc:
                    self.logger.debug("op=publish_reply status=lookup_failed error=%s", exc)

        tags: List[List[str]] = []
        # Reply marker included for client interoperability.
        e_tag: List[str] = ["e", target_id]
        if relay_hint:
            e_tag.append(relay_hint)
        e_tag.append("reply")
        if resolved_pubkey:
            e_tag.append(resolved_pubkey)
        tags.append(e_tag)

        if resolved_pubkey:
            p_tag: List[str] = ["p", resolved_pubkey]
            if relay_hint:
                p_tag.append(relay_hint)
            tags.append(p_tag)

        if resolved_kind is not None:
            tags.append(["k", str(resolved_kind)])

        if extra_tags:
            for each in extra_tags:
                if each and isinstance(each, list):
                    tags.append([str(x) for x in each])

        publish_relays = self._build_kind1_publish_relays(relays=relays)
        if not publish_relays:
            raise RuntimeError("No relays configured for reply publish")

        async with self._client_pool(publish_relays) as c:
            n_msg = Event(
                kind=Event.KIND_TEXT_NOTE,
                content=reply_content,
                tags=tags,
                pub_key=self.pubkey_hex,
            )
            n_msg.sign(self.privkey_hex)
            c.publish(n_msg)
            self.logger.debug("op=publish_reply status=published event_id=%s relays=%s", n_msg.id, publish_relays)

        return {
            "status": "OK",
            "event_id": str(n_msg.id),
            "target_event_id": target_id,
            "content": reply_content,
            "tags": tags,
            "relays": publish_relays,
        }

    async def publish_reaction(
        self,
        target_event_id: str,
        content: str = "❤️",
        reacted_pubkey: str | None = None,
        reacted_kind: int | None = None,
        relay_hint: str | None = None,
        a_tag: str | None = None,
        extra_tags: List[List[str]] | None = None,
        relays: List[str] | None = None,
    ) -> Dict[str, Any]:
        target_id = (target_event_id or "").strip()
        if not target_id:
            raise ValueError("target_event_id is required")
        if target_id.startswith("note"):
            target_id = bech32_to_hex(target_id)
        if len(target_id) != 64 or not all(ch in string.hexdigits for ch in target_id):
            raise ValueError("target_event_id must be note1... or 64-char hex id")
        target_id = target_id.lower()

        target_pubhex = reacted_pubkey
        target_kind = reacted_kind
        if target_pubhex and target_pubhex.startswith("npub"):
            target_pubhex = bech32_to_hex(target_pubhex)
        if target_pubhex and (len(target_pubhex) != 64 or not all(ch in string.hexdigits for ch in target_pubhex)):
            raise ValueError("reacted_pubkey must be npub or 64-char hex pubkey")
        if target_pubhex:
            target_pubhex = target_pubhex.lower()

        # Optional lookup so callers can provide only event id.
        if target_pubhex is None or target_kind is None:
            lookup_relays = relays if relays else self._build_discovery_relays()
            if lookup_relays:
                query_filter = [{
                    "limit": 1,
                    "ids": [target_id],
                }]
                try:
                    async with self._client_pool(lookup_relays) as c:
                        lookup_events: List[Event] = await c.query(query_filter)
                    if lookup_events:
                        target_evt = lookup_events[0]
                        if target_pubhex is None:
                            target_pubhex = str(target_evt.pub_key).lower()
                        if target_kind is None:
                            target_kind = int(target_evt.kind)
                except Exception as exc:
                    self.logger.debug("op=publish_reaction status=lookup_failed error=%s", exc)

        tags: List[List[str]] = []
        prefix_tags: List[List[str]] = []
        if extra_tags:
            for each in extra_tags:
                if each and isinstance(each, list):
                    prefix_tags.append([str(x) for x in each])
        # Preserve NIP-25 recommendation that target e/p tags are last when
        # additional e/p tags exist.
        if prefix_tags:
            tags.extend(prefix_tags)

        e_tag: List[str] = ["e", target_id]
        if relay_hint:
            e_tag.append(relay_hint)
        if target_pubhex:
            if not relay_hint:
                e_tag.append("")
            e_tag.append(target_pubhex)
        tags.append(e_tag)

        if target_pubhex:
            p_tag: List[str] = ["p", target_pubhex]
            if relay_hint:
                p_tag.append(relay_hint)
            tags.append(p_tag)

        if target_kind is not None:
            tags.append(["k", str(target_kind)])

        if a_tag:
            tags.append(["a", a_tag])

        publish_relays = self._build_kind1_publish_relays(relays=relays)
        if not publish_relays:
            raise RuntimeError("No relays configured for reaction publish")

        reaction_content = "❤️" if content is None else str(content)
        async with self._client_pool(publish_relays) as c:
            n_msg = Event(
                kind=7,
                content=reaction_content,
                tags=tags,
                pub_key=self.pubkey_hex,
            )
            n_msg.sign(self.privkey_hex)
            c.publish(n_msg)
            self.logger.debug("op=publish_reaction status=published event_id=%s relays=%s", n_msg.id, publish_relays)

        return {
            "status": "OK",
            "event_id": str(n_msg.id),
            "target_event_id": target_id,
            "content": reaction_content,
            "tags": tags,
            "relays": publish_relays,
        }

    async def publish_external_reaction(
        self,
        content: str,
        external_tags: List[List[str]],
        extra_tags: List[List[str]] | None = None,
        relays: List[str] | None = None,
    ) -> Dict[str, Any]:
        """
        Publish external-content reaction event (NIP-25 kind 17).

        Requires external content tags (`k` + `i` pairs per NIP-73 pattern).
        """
        reaction_content = "" if content is None else str(content)

        tags: List[List[str]] = []
        has_k = False
        has_i = False
        for each in external_tags or []:
            if not each or not isinstance(each, list):
                continue
            normalized = [str(x) for x in each if x is not None]
            if not normalized:
                continue
            if normalized[0] == "k":
                has_k = True
            if normalized[0] == "i":
                has_i = True
            tags.append(normalized)

        if not has_k or not has_i:
            raise ValueError("external_tags must include at least one 'k' and one 'i' tag")

        if extra_tags:
            for each in extra_tags:
                if each and isinstance(each, list):
                    tags.append([str(x) for x in each if x is not None])

        publish_relays = self._build_kind1_publish_relays(relays=relays)
        if not publish_relays:
            raise RuntimeError("No relays configured for external reaction publish")

        async with self._client_pool(publish_relays) as c:
            n_msg = Event(
                kind=17,
                content=reaction_content,
                tags=tags,
                pub_key=self.pubkey_hex,
            )
            n_msg.sign(self.privkey_hex)
            c.publish(n_msg)
            self.logger.debug("op=publish_external_reaction status=published event_id=%s relays=%s", n_msg.id, publish_relays)

        return {
            "status": "OK",
            "event_id": str(n_msg.id),
            "kind": 17,
            "content": reaction_content,
            "tags": tags,
            "relays": publish_relays,
        }

    async def publish_deletion_request(
        self,
        event_ids: List[str] | None = None,
        a_tags: List[str] | None = None,
        kinds: List[int | str] | None = None,
        reason: str | None = None,
        relays: List[str] | None = None,
    ) -> Dict[str, Any]:
        """
        Publish a NIP-09 deletion request (kind 5).

        Notes:
        - Clients/relays ultimately decide deletion visibility semantics.
        - Callers SHOULD include `k` tags for referenced event kinds when known.
        """
        normalized_event_ids: List[str] = []
        for each_id in event_ids or []:
            value = str(each_id or "").strip()
            if not value:
                continue
            if value.startswith("note"):
                value = bech32_to_hex(value)
            if len(value) != 64 or not all(ch in string.hexdigits for ch in value):
                raise ValueError("event_ids must be note1... or 64-char hex ids")
            normalized = value.lower()
            if normalized not in normalized_event_ids:
                normalized_event_ids.append(normalized)

        normalized_a_tags: List[str] = []
        for each_a in a_tags or []:
            value = str(each_a or "").strip()
            if not value:
                continue
            # NIP-09 `a` tag is <kind>:<pubkey>:<d-identifier>.
            if value.count(":") < 2:
                raise ValueError("a_tags must be NIP-01 coordinates: <kind>:<pubkey>:<d-identifier>")
            if value not in normalized_a_tags:
                normalized_a_tags.append(value)

        if not normalized_event_ids and not normalized_a_tags:
            raise ValueError("at least one event id or a-tag is required")

        tags: List[List[str]] = []
        for each_id in normalized_event_ids:
            tags.append(["e", each_id])
        for each_a in normalized_a_tags:
            tags.append(["a", each_a])

        normalized_kinds: List[str] = []
        for each_kind in kinds or []:
            try:
                kind_value = str(int(each_kind))
            except Exception as exc:
                raise ValueError("kinds must be integers") from exc
            if kind_value not in normalized_kinds:
                normalized_kinds.append(kind_value)
        for each_kind in normalized_kinds:
            tags.append(["k", each_kind])

        publish_relays = self._build_kind1_publish_relays(relays=relays)
        if not publish_relays:
            raise RuntimeError("No relays configured for delete request publish")

        delete_reason = str(reason or "").strip()
        async with self._client_pool(publish_relays) as c:
            n_msg = Event(
                kind=Event.KIND_DELETE,
                content=delete_reason,
                tags=tags,
                pub_key=self.pubkey_hex,
            )
            n_msg.sign(self.privkey_hex)
            c.publish(n_msg)
            self.logger.debug("op=publish_delete_request status=published event_id=%s relays=%s", n_msg.id, publish_relays)

        return {
            "status": "OK",
            "event_id": str(n_msg.id),
            "kind": Event.KIND_DELETE,
            "content": delete_reason,
            "tags": tags,
            "event_ids": normalized_event_ids,
            "a_tags": normalized_a_tags,
            "kinds": [int(each) for each in normalized_kinds],
            "relays": publish_relays,
        }

    async def add_tx_history(   self, 
                                tx_type:str, 
                                amount:int, 
                                comment:str = "", 
                                tendered_amount: float=None,
                                tendered_currency: str = "SAT",
                                fees: int =0,
                                invoice:str=None,
                                payment_preimage: str = None,
                                payment_hash: str = None,
                                description_hash: str = None,
                                error_code: str = None,
                                verify: bool = True,
                                verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
                                prepare_only: bool = False,
                                prepared_event: dict | None = None,
                                created_at: int | None = None,
                                use_wallet_balance: bool = True,
                                ):
        if prepare_only or prepared_event is not None:
            from .incoming import history_event, validate_history
            raw = prepared_event
            if raw is None:
                payload = TxHistory(create_time=created_at if created_at is not None else int(time()),
                    tx_type=tx_type, amount=amount, comment=comment or '',
                    tendered_amount=amount if tendered_amount is None else tendered_amount,
                    tendered_currency=tendered_currency, fees=fees,
                    current_balance=self.balance if use_wallet_balance else None,
                    invoice=invoice, preimage=payment_preimage, payment_hash=payment_hash,
                    description_hash=description_hash, error_code=error_code)
                raw = history_event(self, payload)
            validate_history(self, raw, tx_type, amount, invoice)
            if prepare_only:
                return raw
            if not await self._publish_incoming_event(self.home_relay, raw, private=True):
                raise RuntimeError('Acorn history delivery not confirmed')
            return {'status': 'OK', 'event_id': raw['id'], 'verified': True}
        self.logger.debug("op=add_tx_history status=start type=%s amount=%s", tx_type, amount)
        my_enc = NIP44Encrypt(self.k)
        if comment == None: #sometimes none get passed in
            comment = ""

        if tendered_amount == None:
            tendered_amount = amount
        created_at = int(datetime.now().timestamp())

        # Calculate current balance - need to refresh data

        # await self.load_data()
        

       
        tx_history = TxHistory( create_time=created_at,
                                tx_type=tx_type,
                                amount= amount,
                                comment= comment,
                                tendered_amount=tendered_amount,
                                tendered_currency=tendered_currency,
                                fees=fees,
                                current_balance=self.balance,
                                invoice=invoice,
                                payment_hash=payment_hash,
                                preimage=payment_preimage,
                                description_hash=description_hash,
                                error_code=error_code,
                               
                                 
                                )
        tx_history_str = json.dumps(tx_history.model_dump())
        tx_history_encrypt = my_enc.encrypt(tx_history_str,to_pub_k=self.pubkey_hex)
        n_msg = Event(
                    kind=7377,
                    content=tx_history_encrypt,
                    pub_key=self.pubkey_hex)
        n_msg.sign(self.privkey_hex)
        event_id = str(n_msg.id)

        async with self._client_pool([self.home_relay]) as c:
            c.publish(n_msg)
            await asyncio.sleep(0.2)

        if verify:
            verify_filter = [{
                "limit": 1,
                "authors": [self.pubkey_hex],
                "kinds": [7377],
                "ids": [event_id],
            }]
            deadline = monotonic() + max(0.5, float(verify_timeout))
            observed = False
            last_error = None
            while monotonic() < deadline:
                try:
                    async with self._client_pool([self.home_relay]) as c:
                        readback = await c.query(verify_filter)
                    observed = any(
                        str(event.id) == event_id for event in readback
                    )
                    if observed:
                        break
                    # Retry the same signed event. Its ID is unchanged, so this
                    # is idempotent even when the first publish was accepted.
                    async with self._client_pool([self.home_relay]) as c:
                        c.publish(n_msg)
                except Exception as exc:
                    last_error = exc
                await asyncio.sleep(0.4)

            if not observed:
                detail = f" Last relay error: {last_error}" if last_error else ""
                raise RuntimeError(
                    "Transaction-history publish could not be verified on: "
                    f"{self.home_relay}. Event ID: {event_id}. The funds state "
                    "is unaffected; do not repeat the financial operation."
                    + detail
                )

        self.logger.debug(
            "op=add_tx_history status=complete event_id=%s verified=%s",
            event_id,
            verify,
        )
        result = {
            "status": "OK",
            "event_id": event_id,
            "relay": self.home_relay,
            "verified": bool(verify),
        }
        await self._publish_balance_snapshot_best_effort()
        return result
            


    async def _publish_incoming_event(self, relay, event, *, private=False):
        from .incoming import publish_event
        return await publish_event(self, relay, event, private=private)

    async def add_zap_receipt(self, request_json, invoice, paid_at, *, relay=None,
                              prepare_only=False, prepared_event=None):
        """Prepare or deliver a receipt only after the caller confirms credit."""
        from .incoming import zap_event, validate_event
        raw = prepared_event if prepared_event is not None else zap_event(self, request_json, invoice, paid_at)
        event = validate_event(self, raw, 9735)
        tags = list(event.tags)
        if (['description', request_json] not in tags or ['bolt11', invoice] not in tags
                or raw.get('created_at') != paid_at):
            raise ValueError('Prepared receipt does not match its payment')
        if prepare_only:
            return raw
        if not relay:
            raise ValueError('Receipt relay required')
        if not await self._publish_incoming_event(relay, raw):
            raise RuntimeError('Zap receipt delivery not confirmed')
        return {'status': 'OK', 'event_id': raw['id'], 'verified': True}

    async def get_tx_history(self):
        self.logger.debug("Get tx history")
        tx_history = []
        my_enc = NIP44Encrypt(self.k)
        decrypt_content = None

        filter = [{
            'limit': RECORD_LIMIT,
            'authors': [self.pubkey_hex],
            'kinds': [7377] 
            
        }]

        async with self._client_pool([self.home_relay]) as c:
            events = await c.query(filter) 
            for each in events:
                decrypt_content = my_enc.decrypt(each.content, self.pubkey_hex)
                
                json_obj = json.loads(decrypt_content) 
                # Convert create_time to datetime
                json_obj['create_time'] = datetime.fromtimestamp(json_obj['create_time']).strftime('%Y-%m-%d %H:%M:%S')
               
                tx_history.append(json_obj)         
           
        return tx_history


    @staticmethod
    def _normalize_clear_unit(unit: str) -> str:
        normalized = str(unit or "").strip()
        if not normalized or len(normalized) > 128 or not normalized.startswith("cmu-"):
            raise ValueError("Clear unit must be a canonical CMU beginning with 'cmu-'")
        if any(character.isspace() for character in normalized):
            raise ValueError("Clear unit must not contain whitespace")
        return normalized

    @staticmethod
    def _normalize_clear_event_ids(values: List[str] | None, *, field: str) -> List[str]:
        normalized: List[str] = []
        for value in values or []:
            event_id = str(value or "").strip().lower()
            if len(event_id) != 64 or any(character not in string.hexdigits for character in event_id):
                raise ValueError(f"{field} must contain 64-character hexadecimal event IDs")
            if event_id not in normalized:
                normalized.append(event_id)
        return normalized

    @classmethod
    def _validate_clear_proof_state(cls, payload: object) -> ClearProofState:
        state = ClearProofState.model_validate(payload)
        state.mint = normalize_mint_url(state.mint)
        state.unit = cls._normalize_clear_unit(state.unit)
        state.deleted_event_ids = cls._normalize_clear_event_ids(
            state.deleted_event_ids,
            field="del",
        )
        state.source_receipts = cls._normalize_clear_event_ids(
            state.source_receipts,
            field="source_receipts",
        )
        if not state.proofs:
            raise ValueError("Clear proof state must contain at least one proof")
        identities: set[tuple[str, str]] = set()
        for proof in state.proofs:
            if not proof.id or not str(proof.secret) or not str(proof.C):
                raise ValueError("Every Clear proof requires id, secret, and C")
            if int(proof.amount) <= 0:
                raise ValueError("Every Clear proof amount must be positive")
            identity = (str(proof.id), str(proof.secret))
            if identity in identities:
                raise ValueError("Clear proof state contains a duplicate proof")
            identities.add(identity)
        return state

    @classmethod
    def _validate_clear_history(cls, payload: object) -> ClearTransactionHistory:
        entry = ClearTransactionHistory.model_validate(payload)
        entry.mint = normalize_mint_url(entry.mint)
        entry.unit = cls._normalize_clear_unit(entry.unit)
        if int(entry.amount) <= 0:
            raise ValueError("Clear transaction amount must be positive")
        if int(entry.timestamp) <= 0:
            raise ValueError("Clear transaction timestamp must be positive")
        entry.created = cls._normalize_clear_event_ids(entry.created, field="created")
        entry.destroyed = cls._normalize_clear_event_ids(
            entry.destroyed,
            field="destroyed",
        )
        if entry.source_event:
            entry.source_event = cls._normalize_clear_event_ids(
                [entry.source_event],
                field="source_event",
            )[0]
        return entry

    async def _publish_clear_event(
        self,
        *,
        kind: int,
        payload_json: str,
        verify: bool,
        verify_timeout: float,
        snapshot_events: list | None = None,
    ) -> dict:
        encrypted = NIP44Encrypt(self.k).encrypt(
            payload_json,
            to_pub_k=self.pubkey_hex,
        )
        event = Event(kind=kind, content=encrypted, pub_key=self.pubkey_hex)
        event.sign(self.privkey_hex)
        event_id = str(event.id)

        async with self._client_pool([self.home_relay]) as client:
            client.publish(event)
            # The pool awaits publication acknowledgements on context exit.

        if verify:
            verify_filter = [{
                "limit": 1,
                "authors": [self.pubkey_hex],
                "kinds": [kind],
                "ids": [event_id],
            }]
            deadline = monotonic() + max(0.5, float(verify_timeout))
            observed = False
            last_error = None
            while monotonic() < deadline:
                try:
                    async with self._client_pool([self.home_relay]) as client:
                        if snapshot_events is not None:
                            readback = await self._history_readback(client, verify_filter, snapshot_events)
                        else:
                            readback = await client.query(verify_filter)
                    observed = any(str(each.id) == event_id for each in readback)
                    if observed:
                        break
                    async with self._client_pool([self.home_relay]) as client:
                        client.publish(event)
                except Exception as exc:
                    last_error = exc
                await asyncio.sleep(0.4)
            if not observed:
                detail = f" Last relay error: {last_error}" if last_error else ""
                raise RuntimeError(
                    f"Clear kind {kind} publish could not be verified on "
                    f"{self.home_relay}. Event ID: {event_id}." + detail
                )

        return {
            "status": "OK",
            "kind": kind,
            "event_id": event_id,
            "relay": self.home_relay,
            "verified": bool(verify),
        }

    async def add_clear_proof_event(
        self,
        *,
        mint: str,
        unit: str,
        proofs: List[Proof | dict],
        deleted_event_ids: List[str] | None = None,
        source_receipts: List[str] | None = None,
        verify: bool = True,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
    ) -> dict:
        """Publish one encrypted spendable Clear proof-state event."""

        state = self._validate_clear_proof_state(
            {
                "type": "clear-proof-state",
                "version": 1,
                "mint": mint,
                "unit": unit,
                "proofs": proofs,
                "del": deleted_event_ids or [],
                "source_receipts": source_receipts or [],
            }
        )
        return await self._publish_clear_event(
            kind=CLEAR_PROOF_KIND,
            payload_json=state.model_dump_json(by_alias=True, exclude_none=True),
            verify=verify,
            verify_timeout=verify_timeout,
        )

    async def _load_clear_proof_state(self) -> List[dict]:
        proof_filter = [{
            "limit": RECORD_LIMIT,
            "authors": [self.pubkey_hex],
            "kinds": [CLEAR_PROOF_KIND],
        }]
        deletion_filter = [{
            "limit": RECORD_LIMIT,
            "authors": [self.pubkey_hex],
            "kinds": [Event.KIND_DELETE],
        }]
        async with self._client_pool([self.home_relay]) as client:
            events = await measure("clear_proof_read", client.query(proof_filter))
            if not events:
                return []
            # Every valid replacement suppresses its predecessors, even when
            # the replacement is itself later deleted. Decode the whole chain
            # before asking about deletions of the remaining candidates.
            with stage_time("clear_decode"):
                candidates = self._decode_clear_records(events)
            if not candidates:
                return []
            if current_connection(self) and len(candidates) <= 128:
                deletion_filter[0]["#e"] = [row["event_id"] for row in candidates]
            deletion_events = await measure("clear_deletion_read", client.query(deletion_filter))

        deleted_event_ids = {
            str(tag[1]).lower()
            for deletion_event in deletion_events
            for tag in (deletion_event.tags or [])
            if len(tag) >= 2 and tag[0] == "e"
        }
        return [row for row in candidates if row["event_id"] not in deleted_event_ids]

    def _decode_clear_records(self, events):
        decryptor = NIP44Encrypt(self.k)
        # Every record is self-encrypted. Derive once for this batch only.
        conversation = decryptor.conversation_key(self.pubkey_hex)
        parsed: List[dict] = []
        superseded_event_ids: set[str] = set()
        for event in events:
            event_id = str(event.id).lower()
            try:
                content = decryptor.decrypt_with_conversation_key(
                    event.content, conversation, max_plaintext_size=decryptor.max_plaintext_size,
                )
                state = self._validate_clear_proof_state(json.loads(content))
            except Exception as exc:
                raise RuntimeError(
                    f"Clear proof-state event {event_id} is invalid"
                ) from exc
            superseded_event_ids.update(state.deleted_event_ids)
            parsed.append({"event_id": event_id, "state": state})

        return [
            record
            for record in parsed
            if record["event_id"] not in superseded_event_ids
        ]

    async def get_clear_proofs(self, mint: str, unit: str) -> List[Proof]:
        """Return deduplicated proofs for one exact Clear balance."""

        normalized_mint = normalize_mint_url(mint)
        normalized_unit = self._normalize_clear_unit(unit)
        unique: dict[tuple[str, str], Proof] = {}
        for record in await self._load_clear_proof_state():
            state: ClearProofState = record["state"]
            if state.mint != normalized_mint or state.unit != normalized_unit:
                continue
            for proof in state.proofs:
                unique.setdefault((str(proof.id), str(proof.secret)), proof)
        return list(unique.values())

    async def consolidate_clear_proofs(self, mint: str, unit: str, keyset: str) -> int:
        """Resume interrupted maintenance and consolidate eligible Clear proof batches."""
        return await clear_consolidation.run(self, mint, unit, keyset)

    async def wait_for_clear_consolidation(self) -> None:
        """Let scheduled maintenance finish before closing a short-lived event loop."""
        await clear_consolidation.wait(self)

    async def get_clear_balances(self) -> List[dict]:
        """Return spendable Clear balances grouped by exact mint and CMU."""

        return self._clear_balances_from_records(await self._load_clear_proof_state())

    @staticmethod
    def _clear_balances_from_records(records: list[dict]) -> list[dict]:
        balances: dict[tuple[str, str], dict] = {}
        seen: set[tuple[str, str, str, str]] = set()
        for record in records:
            state: ClearProofState = record["state"]
            key = (state.mint, state.unit)
            row = balances.setdefault(
                key,
                {
                    "mint": state.mint,
                    "unit": state.unit,
                    "amount": 0,
                    "proof_count": 0,
                    "event_ids": [],
                    "keysets": {},
                },
            )
            if record["event_id"] not in row["event_ids"]:
                row["event_ids"].append(record["event_id"])
            for proof in state.proofs:
                identity = (state.mint, state.unit, str(proof.id), str(proof.secret))
                if identity in seen:
                    continue
                seen.add(identity)
                amount = int(proof.amount)
                row["amount"] += amount
                row["proof_count"] += 1
                keyset = row["keysets"].setdefault(
                    str(proof.id),
                    {"keyset": str(proof.id), "amount": 0, "proof_count": 0},
                )
                keyset["amount"] += amount
                keyset["proof_count"] += 1

        result: List[dict] = []
        for row in balances.values():
            row["event_ids"] = sorted(row["event_ids"])
            row["keysets"] = sorted(
                row["keysets"].values(),
                key=lambda keyset: keyset["keyset"],
            )
            result.append(row)
        return sorted(result, key=lambda row: (row["mint"], row["unit"]))

    async def export_clear_token(
        self,
        *,
        mint: str,
        unit: str,
        amount: int,
        memo: str = "Clear transfer",
        counterparty: str = "",
        keyset: str | None = None,
        token_format: str = "auto",
        _sweep: sweep.SweepLeg | None = None,
        _checkpoint=None,
    ) -> dict:
        """Export an exact amount from one Clear balance as a bearer token.

        The operation leaves ordinary Cash proofs unspent. It consumes
        proofs from exactly one normalized mint and canonical CMU,
        persists the replacement Clear state, and appends an outgoing Clear
        history event before returning bearer material to the caller.
        """

        if token_format not in {"auto", "cashuA"}:
            raise ValueError("Token format must be auto or cashuA")
        normalized_mint = normalize_mint_url(mint)
        normalized_unit = self._normalize_clear_unit(unit)
        transfer_amount = int(amount)
        if transfer_amount <= 0:
            raise ValueError("Clear transfer amount must be greater than zero")
        transfer_memo = str(memo or "Clear transfer").strip()
        if len(transfer_memo) > 200:
            raise ValueError("Clear transfer memo must be 200 characters or fewer")

        async with withdrawal_session(self):
            lock_acquired = False
            try:
                await measure("lock", self.acquire_lock())
                lock_acquired = True
                records = await measure("load_clear", self._load_clear_proof_state())
                active_records = [
                    record for record in records
                    if record["state"].mint == normalized_mint
                    and record["state"].unit == normalized_unit
                ]
                if not active_records:
                    raise ValueError("The selected Clear balance was not found")

                unique: dict[tuple[str, str], Proof] = {}
                source_receipts: set[str] = set()
                for record in active_records:
                    state: ClearProofState = record["state"]
                    source_receipts.update(state.source_receipts)
                    for proof in state.proofs:
                        unique.setdefault((str(proof.id), str(proof.secret)), proof)
                balance_proofs = list(unique.values())
                available_amount = sum(int(proof.amount) for proof in balance_proofs)
                if transfer_amount > available_amount:
                    raise ValueError(
                        "Clear transfer amount exceeds the selected Clear balance"
                    )

                proofs_by_keyset: dict[str, List[Proof]] = {}
                amounts_by_keyset: dict[str, int] = {}
                for proof in balance_proofs:
                    keyset_id = str(proof.id)
                    proofs_by_keyset.setdefault(keyset_id, []).append(proof)
                    amounts_by_keyset[keyset_id] = (
                        amounts_by_keyset.get(keyset_id, 0) + int(proof.amount)
                    )
                requested_keyset = str(keyset or "").strip()
                if requested_keyset:
                    chosen_keyset = (
                        requested_keyset
                        if amounts_by_keyset.get(requested_keyset, 0) >= transfer_amount
                        else None
                    )
                else:
                    chosen_keyset = next(
                        (
                            keyset_id
                            for keyset_id in sorted(
                                amounts_by_keyset,
                                key=lambda candidate: amounts_by_keyset[candidate],
                            )
                            if amounts_by_keyset[keyset_id] >= transfer_amount
                        ),
                        None,
                    )
                if chosen_keyset is None:
                    raise ValueError(
                        "Clear transfer amount is not available within one keyset"
                    )

                swap_inputs = list(proofs_by_keyset[chosen_keyset])
                sweep_options = {}
                if _sweep is not None:
                    sweep_options["fee_quote"] = await sweep.verify(
                        self, _sweep, normalized_mint, normalized_unit, chosen_keyset, swap_inputs, transfer_amount,
                    )
                if _checkpoint is not None:
                    sweep_options["_checkpoint"] = _checkpoint
                self.known_mints[chosen_keyset] = normalized_mint
                replacements = await self.swap_for_payment_multi(
                    chosen_keyset,
                    swap_inputs,
                    transfer_amount,
                    unit=normalized_unit,
                    persist_cash=False,
                    **sweep_options,
                )
                payment_proof_count = len(self.powers_of_2_sum(transfer_amount))
                spend_proofs = replacements[:payment_proof_count]
                keep_proofs = replacements[payment_proof_count:]
                if sum(int(proof.amount) for proof in spend_proofs) != transfer_amount:
                    raise RuntimeError("Mint swap returned the wrong Clear transfer amount")

                unaffected_proofs = [
                    proof
                    for proof in balance_proofs
                    if str(proof.id) != chosen_keyset
                ]
                retained_proofs = [*unaffected_proofs, *keep_proofs]
                destroyed_event_ids = sorted(
                    str(record["event_id"]) for record in active_records
                )
                created_event_ids: List[str] = []
                if retained_proofs:
                    proof_result = await measure("save_change", self.add_clear_proof_event(
                        mint=normalized_mint,
                        unit=normalized_unit,
                        proofs=retained_proofs,
                        deleted_event_ids=destroyed_event_ids,
                        source_receipts=sorted(source_receipts),
                        verify=True,
                    ))
                    created_event_ids = [str(proof_result["event_id"])]
                else:
                    await measure("save_deletion", self.delete_clear_proof_events(
                        destroyed_event_ids,
                        verify=True,
                    ))

                # Derive display state only after verified replacement or deletion.
                remaining = [row for row in records if row["event_id"] not in destroyed_event_ids]
                if retained_proofs:
                    remaining.append({
                        "event_id": created_event_ids[0],
                        "state": active_records[0]["state"].model_copy(update={"proofs": retained_proofs}),
                    })

                token = encode_cashu_token(TokenV3(
                    token=[
                        TokenV3Token(
                            mint=normalized_mint,
                            proofs=spend_proofs,
                        )
                    ],
                    memo=transfer_memo,
                    unit=normalized_unit,
                ), token_format=token_format)
                history_result = await measure("history_and_snapshot", self.add_clear_transaction_history(
                    direction="out",
                    operation="send",
                    amount=transfer_amount,
                    mint=normalized_mint,
                    unit=normalized_unit,
                    memo=transfer_memo,
                    created=created_event_ids,
                    destroyed=destroyed_event_ids,
                    counterparty=str(counterparty or ""),
                    snapshot_records=remaining,
                    verify=True,
                ))
                replacement_amount = sum(int(proof.amount) for proof in replacements)
                return {
                    "status": "OK",
                    "token": token,
                    "amount": transfer_amount,
                    "mint": normalized_mint,
                    "unit": normalized_unit,
                    "fee": sum(int(proof.amount) for proof in swap_inputs)
                    - replacement_amount,
                    "balance": sum(int(proof.amount) for proof in retained_proofs),
                    "created_event_ids": created_event_ids,
                    "destroyed_event_ids": destroyed_event_ids,
                    "history_event_id": str(history_result.get("event_id") or ""),
                }
            finally:
                if lock_acquired:
                    await measure("unlock", self.release_lock())

    async def send_clear_transfer(
        self,
        *,
        amount: int,
        recipient: str,
        mint: str,
        unit: str,
        relay: str | None = None,
        comment: str = "Clear transfer",
        expiration: int | None = None,
        relay_hints: List[str] | None = None,
        _sweep: sweep.SweepLeg | None = None,
    ) -> Dict[str, Any]:
        """Send one exact Clear balance transfer using a NIP-59 gift wrap."""

        if expiration is not None:
            expiration = int(expiration)
            if expiration <= int(time()):
                raise ValueError("expiration must be a future Unix timestamp")
        if relay:
            recipient_pubkey, recipient_relays = self._resolve_pubkey_and_relays(
                recipient
            )
            transfer_relays = self._normalize_relays([relay])
            relay_source = "explicit"
            inbox_resolution = None
        else:
            destination = await self._resolve_transfer_destination(
                recipient,
                relay_hints=relay_hints,
            )
            recipient_pubkey = destination["recipient_pubkey"]
            recipient_relays = destination["relays"]
            transfer_relays = destination["relays"]
            relay_source = destination["relay_source"]
            inbox_resolution = destination.get("inbox_resolution")
        if not transfer_relays:
            raise ValueError("No relay available for Clear transfer")
        transfer_relays = await self._require_reachable_transfer_relays(
            transfer_relays
        )

        exported = await self.export_clear_token(
            mint=mint,
            unit=unit,
            amount=amount,
            memo=comment,
            counterparty=recipient_pubkey,
            **({"keyset": _sweep.input_keyset, "_sweep": _sweep} if _sweep is not None else {}),
        )
        payload = {
            "version": 1,
            "type": "clear-token",
            "token": exported["token"],
            "mint": exported["mint"],
            "unit": exported["unit"],
            "amount": int(exported["amount"]),
            "keyset_ids": sorted(
                str(keyset_id)
                for keyset_id in decode_cashu_token(exported["token"]).get_keysets()
            ),
            "comment": str(comment or ""),
        }
        gift_wrapper = KindOtherGiftWrap(
            BasicKeySigner(self.k),
            kind_gift_wrap=ECASH_TRANSFER_GIFT_WRAP_KIND,
            preserve_rumour_kind=True,
        )
        inner_event = Event(
            kind=CLEAR_TRANSFER_KIND,
            content=json.dumps(payload, separators=(",", ":")),
            pub_key=self.pubkey_hex,
            tags=[
                ["p", recipient_pubkey],
                ["protocol", "clear-token-transfer"],
                ["v", "1"],
            ],
        )
        outer_event, transient_key = await gift_wrapper.wrap(
            inner_event,
            to_pub_k=recipient_pubkey,
            expiration=expiration,
        )
        try:
            async with self._client_pool(transfer_relays) as client:
                client.publish(outer_event)
                await asyncio.sleep(0.2)
        except Exception as exc:
            raise RuntimeError(
                "Clear value was exported from the wallet, but relay delivery "
                "did not complete. Do not repeat the transfer blindly; inspect "
                "Clear transaction history first."
            ) from exc

        return {
            "status": "OK",
            "kind": outer_event.kind,
            "transfer_kind": CLEAR_TRANSFER_KIND,
            "gift_wrap_kind": ECASH_TRANSFER_GIFT_WRAP_KIND,
            "event_id": str(outer_event.id),
            "recipient_pubkey": recipient_pubkey,
            "relays": transfer_relays,
            "recipient_relays": recipient_relays,
            "relay_source": relay_source,
            "inbox_event_id": (
                inbox_resolution.get("event_id") if inbox_resolution else None
            ),
            "mode": "gift-wrapped",
            "transient_pubkey": transient_key.public_key_hex(),
            "expiration": expiration,
            "amount": int(exported["amount"]),
            "unit": exported["unit"],
            "mint": exported["mint"],
            "fee": int(exported.get("fee") or 0),
            "history_event_id": exported.get("history_event_id"),
        }

    def _nut18_nostr_destination(self, request: PaymentRequest) -> tuple[str, List[str]]:
        """Return the pubkey and relay hints for a supported NUT-18 transport."""

        transport = next(
            (
                candidate
                for candidate in request.transports
                if candidate.transport_type == "nostr"
                and any(tag[0] == "n" and "17" in tag[1:] for tag in candidate.tags)
            ),
            None,
        )
        if transport is None:
            raise ValueError("Payment request does not offer a Nostr NIP-17 transport")
        try:
            target = Entities.decode(transport.target)
        except Exception as exc:
            raise ValueError("Payment request contains an invalid nprofile") from exc
        if transport.target.startswith("npub1") and isinstance(target, str):
            target = {"pubkey": target}
        if not isinstance(target, dict):
            raise ValueError("Payment request contains an invalid nprofile")
        pubkey = str(target.get("pubkey") or "").lower()
        if len(pubkey) != 64 or any(
            character not in string.hexdigits for character in pubkey
        ):
            raise ValueError("Payment request nprofile has an invalid public key")
        raw_relays = target.get("relay")
        if isinstance(raw_relays, str):
            relay_values = [raw_relays]
        elif isinstance(raw_relays, list):
            relay_values = raw_relays
        else:
            relay_values = []
        relays = self._normalize_relays(relay_values)
        return pubkey, relays

    async def inspect_payment_request(self, encoded_request: str) -> Dict[str, Any]:
        """Validate a NUT-18 request against one spendable Clear balance."""

        request = decode_payment_request(encoded_request)
        if request.amount is None or request.unit is None:
            raise ValueError("Payment request must specify an amount and unit")
        requested_amount = int(request.amount)
        requested_unit = self._normalize_clear_unit(request.unit)
        recipient_pubkey, relays = self._nut18_nostr_destination(request)
        if not relays:
            resolution = await self._resolve_transfer_destination(recipient_pubkey)
            if resolution["relay_source"] == "sender-home-fallback" or not resolution["relays"]:
                raise ValueError("Payment request recipient has no discoverable inbox relay")
            relays = resolution["relays"]
        listed_mints = tuple(normalize_mint_url(mint) for mint in request.mints)
        strict_mints = bool(listed_mints) and request.mint_list_preferred is not True

        balances = [
            balance
            for balance in await self.get_clear_balances()
            if str(balance.get("unit") or "") == requested_unit
            and (
                not strict_mints
                or normalize_mint_url(balance.get("mint")) in listed_mints
            )
        ]
        if listed_mints:
            mint_order = {mint: index for index, mint in enumerate(listed_mints)}
            balances.sort(
                key=lambda balance: (
                    mint_order.get(normalize_mint_url(balance.get("mint")), len(mint_order)),
                    normalize_mint_url(balance.get("mint")),
                )
            )

        choices: List[Dict[str, Any]] = []
        for balance in balances:
            mint = normalize_mint_url(balance.get("mint"))
            for keyset_row in balance.get("keysets") or []:
                keyset_id = str(keyset_row.get("keyset") or "").strip()
                keyset_amount = int(keyset_row.get("amount") or 0)
                if not keyset_id:
                    continue
                self.known_mints[keyset_id] = mint
                try:
                    input_fee_ppk = await self._keyset_input_fee_ppk(keyset_id)
                except RetryablePreSwapError as exc:
                    if is_internal_mint_url(mint):
                        message = (
                            "This request uses an internal mint that isn't accessible "
                            "from your wallet. Ask the recipient for a request using "
                            "a publicly accessible mint."
                        )
                    else:
                        message = (
                            "The requested mint isn't accessible from your wallet right now. "
                            "Try again later or ask the recipient to check the mint."
                        )
                    raise ValueError(message) from exc
                gross_amount, receiver_input_fee = self._melt_amount_with_input_fee(
                    requested_amount,
                    input_fee_ppk,
                )
                if keyset_amount >= gross_amount:
                    choices.append(
                        {
                            "mint": mint,
                            "unit": requested_unit,
                            "keyset": keyset_id,
                            "available_amount": keyset_amount,
                            "requested_amount": requested_amount,
                            "proof_amount": gross_amount,
                            "receiver_input_fee": receiver_input_fee,
                        }
                    )
        if not choices:
            if not balances:
                if strict_mints and all(is_internal_mint_url(mint) for mint in listed_mints):
                    raise ValueError(
                        "This request uses an internal mint, and your wallet has no matching "
                        "Clear balance. The mint must be accessible from your wallet's network. "
                        "Ask the recipient for a request using a publicly accessible mint "
                        "if you are outside that network."
                    )
                raise ValueError(
                    "Your wallet has no matching Clear balance for this request. "
                    "You need credits in the requested currency from a mint accepted "
                    "by the request. Credits from another mint cannot be substituted "
                    "unless the request allows it."
                )
            raise ValueError(
                "No single Clear keyset has enough credits to cover this request and its fees. "
                "The amount must fit within one supported keyset, even if your total "
                "Clear balance is higher. Try a smaller amount."
            )
        selected = min(
            choices,
            key=lambda choice: (
                listed_mints.index(choice["mint"])
                if choice["mint"] in listed_mints
                else len(listed_mints),
                int(choice["available_amount"]),
                str(choice["keyset"]),
            ),
        )
        return {
            **selected,
            "payment_request_id": request.payment_id,
            "description": request.description or "",
            "single_use": request.single_use,
            "recipient_pubkey": recipient_pubkey,
            "relays": relays,
            "transport": "nostr-nip17",
        }

    async def send_payment_request(
        self,
        encoded_request: str,
        *,
        memo: str = "Paid from Acorn",
    ) -> Dict[str, Any]:
        """Pay a NUT-18 Clear request through its advertised NIP-17 transport."""

        request = decode_payment_request(encoded_request)
        prepared = await self.inspect_payment_request(encoded_request)
        payment_memo = str(memo or "Paid from Acorn").strip()
        if len(payment_memo) > 200:
            raise ValueError("Payment memo must be 200 characters or fewer")
        # Check delivery before removing any value from the wallet.
        prepared["relays"] = await self._require_reachable_transfer_relays(
            prepared["relays"]
        )
        exported = await self.export_clear_token(
            mint=prepared["mint"],
            unit=prepared["unit"],
            amount=prepared["proof_amount"],
            memo=payment_memo,
            counterparty=prepared["recipient_pubkey"],
            keyset=prepared["keyset"],
        )
        token = decode_cashu_token(exported["token"])
        if len(token.get_mints()) != 1:
            raise RuntimeError("NUT-18 payment export must contain exactly one mint")
        payment_payload: Dict[str, Any] = {
            "mint": exported["mint"],
            "unit": exported["unit"],
            "proofs": [proof.model_dump() for proof in token.get_proofs()],
        }
        if request.payment_id is not None:
            payment_payload["id"] = request.payment_id
        if payment_memo:
            payment_payload["memo"] = payment_memo

        gift_wrapper = KindOtherGiftWrap(
            BasicKeySigner(self.k),
            kind_gift_wrap=ECASH_TRANSFER_GIFT_WRAP_KIND,
            preserve_rumour_kind=True,
        )
        inner_event = Event(
            kind=14,
            content=json.dumps(payment_payload, separators=(",", ":")),
            pub_key=self.pubkey_hex,
            tags=[["p", prepared["recipient_pubkey"]]],
        )
        outer_event, transient_key = await gift_wrapper.wrap(
            inner_event,
            to_pub_k=prepared["recipient_pubkey"],
        )
        try:
            async with self._client_pool(prepared["relays"]) as client:
                client.publish(outer_event)
                await asyncio.sleep(0.2)
        except Exception as exc:
            raise RuntimeError(
                "Clear value was exported from the wallet, but NUT-18 delivery "
                "did not complete. Do not repeat the payment blindly; inspect "
                "Clear transaction history first."
            ) from exc

        return {
            "status": "OK",
            "protocol": "cashu-nut18-nip17",
            "kind": outer_event.kind,
            "transfer_kind": 14,
            "event_id": str(outer_event.id),
            "payment_request_id": request.payment_id,
            "recipient_pubkey": prepared["recipient_pubkey"],
            "relays": prepared["relays"],
            "requested_amount": int(prepared["requested_amount"]),
            "proof_amount": int(prepared["proof_amount"]),
            "receiver_input_fee": int(prepared["receiver_input_fee"]),
            "mint": exported["mint"],
            "unit": exported["unit"],
            "fee": int(exported.get("fee") or 0),
            "history_event_id": exported.get("history_event_id"),
            "transient_pubkey": transient_key.public_key_hex(),
        }

    async def delete_clear_proof_events(
        self,
        event_ids: List[str],
        *,
        verify: bool = True,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
    ) -> dict:
        normalized_ids = self._normalize_clear_event_ids(event_ids, field="event_ids")
        return await self._async_delete_events_by_ids(
            normalized_ids,
            record_kind=CLEAR_PROOF_KIND,
            verify=verify,
            verify_timeout=verify_timeout,
        )

    async def _history_readback(self, client, filters, snapshot_events):
        """Fetch the display cache on the history read-back round trip."""
        label = self._record_label_hash(BALANCE_SNAPSHOT_LABEL)
        snapshot_filter = self._record_lookup_filter(label, 37376)
        try:
            with stage_time("history_and_cash_read"):
                events = await client.query(filters + snapshot_filter)
        except ACCESS_ERRORS:
            raise
        except Exception:
            # A relay may reject multi-filter subscriptions.
            return await client.query(filters)
        if not any(str(event.id) == filters[0]["ids"][0] for event in events):
            # A shared result limit can hide history. Retry before republishing.
            return await client.query(filters)
        snapshot_events.extend(
            event for event in events
            if event.kind == 37376 and event.pub_key == self.pubkey_hex
            and self._record_event_tag(event, "d") == label
        )
        return events

    async def add_clear_transaction_history(
        self,
        *,
        direction: str,
        operation: str,
        amount: int,
        mint: str,
        unit: str,
        memo: str = "",
        created: List[str] | None = None,
        destroyed: List[str] | None = None,
        source_event: str = "",
        counterparty: str = "",
        timestamp: int | None = None,
        snapshot_records: list[dict] | None = None,
        verify: bool = True,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
    ) -> dict:
        """Append one encrypted, informational Clear transaction entry."""

        entry = self._validate_clear_history(
            {
                "type": "clear-transaction",
                "version": 1,
                "direction": direction,
                "operation": operation,
                "amount": amount,
                "mint": mint,
                "unit": unit,
                "timestamp": int(timestamp or time()),
                "memo": str(memo or ""),
                "created": created or [],
                "destroyed": destroyed or [],
                "source_event": source_event,
                "counterparty": str(counterparty or ""),
            }
        )
        snapshot_events = []
        batch = (verify and snapshot_records is not None
                 and getattr(self, "_cash_deferred", False) and current_connection(self))
        result = await self._publish_clear_event(
            kind=CLEAR_HISTORY_KIND,
            **({"snapshot_events": snapshot_events} if batch else {}),
            payload_json=entry.model_dump_json(exclude_none=True),
            verify=verify,
            verify_timeout=verify_timeout,
        )
        await measure("snapshot", self._publish_balance_snapshot_best_effort(
            refresh_clear=True, clear_records=snapshot_records,
            **({"snapshot_events": snapshot_events} if snapshot_events else {}),
        ))
        return result

    async def get_clear_transaction_history(
        self,
        *,
        mint: str | None = None,
        unit: str | None = None,
        direction: str | None = None,
        operation: str | None = None,
    ) -> List[dict]:
        """Read the append-only Clear journal newest-first."""

        normalized_mint = normalize_mint_url(mint) if mint else None
        normalized_unit = self._normalize_clear_unit(unit) if unit else None
        if direction is not None and direction not in {"in", "out"}:
            raise ValueError("Clear history direction must be 'in' or 'out'")
        allowed_operations = {"accept", "send", "receive", "retire", "repair"}
        if operation is not None and operation not in allowed_operations:
            raise ValueError("Unknown Clear history operation")

        history_filter = [{
            "limit": RECORD_LIMIT,
            "authors": [self.pubkey_hex],
            "kinds": [CLEAR_HISTORY_KIND],
        }]
        async with self._client_pool([self.home_relay]) as client:
            events = await client.query(history_filter)

        decryptor = NIP44Encrypt(self.k)
        entries: List[dict] = []
        for event in events:
            event_id = str(event.id).lower()
            try:
                content = decryptor.decrypt(event.content, self.pubkey_hex)
                entry = self._validate_clear_history(json.loads(content))
            except Exception as exc:
                raise RuntimeError(
                    f"Clear transaction-history event {event_id} is invalid"
                ) from exc
            if normalized_mint is not None and entry.mint != normalized_mint:
                continue
            if normalized_unit is not None and entry.unit != normalized_unit:
                continue
            if direction is not None and entry.direction != direction:
                continue
            if operation is not None and entry.operation != operation:
                continue
            rendered = entry.model_dump(mode="json")
            rendered["event_id"] = event_id
            entries.append(rendered)
        return sorted(
            entries,
            key=lambda entry: (int(entry["timestamp"]), entry["event_id"]),
            reverse=True,
        )


    async def set_wallet_config(self):
        # this function will eventually get rid of set_wallet_info_wallet("wallet")     
        m = hashlib.sha256()
        m.update(self.privkey_hex.encode())
        wallet_config_data = json.dumps(self.acorn_tags)
        m.update(wallet_config_data.encode())
                 
        label_name_hash = m.digest().hex()
        
        # print(label, label_info)
        my_enc = NIP44Encrypt(self.k)
        wallet_config_data_encrypt = my_enc.encrypt(wallet_config_data,to_pub_k=self.pubkey_hex) 
        write_relays = [self.home_relay]
        async with self._client_pool(write_relays) as c:
        # async with Client(relay) as c:
            n_msg = Event(kind=17375,
                        content=wallet_config_data_encrypt,
                        pub_key=self.pubkey_hex
                        )
            
            # n_msg = my_enc.encrypt_event(evt=n_msg,
            #                         to_pub_k=self.pubkey_hex)
            
            n_msg.sign(self.privkey_hex)
            # print("label, event id:", label, n_msg.id)
            c.publish(n_msg)
            await asyncio.sleep(0.2)
            self.logger.debug(
                "op=set_wallet_config status=published event_id=%s relays=%s fields=%s",
                n_msg.id,
                len(write_relays),
                len(self.acorn_tags),
            )

    async def get_wallet_config(self):  
        wallet_config_info = None
        events = None  
        my_enc = NIP44Encrypt(self.k)
        decrypt_content = None
        FILTER = [{
            'limit': 1,
            'authors': [self.pubkey_hex],
            'kinds': [17375] 
        }]
        async with self._client_pool([self.home_relay]) as c:
            
            events = await c.query(FILTER)
            
            self.logger.debug(f"get wallet info no of events: {len(events)}")

        if events:
            wallet_config_info = json.loads(my_enc.decrypt(events[0].content, self.pubkey_hex))
       
        
        return wallet_config_info

       

    @staticmethod
    def _record_event_tag(event: Event, tag_name: str) -> str:
        for tag in event.tags:
            if len(tag) > 1 and tag[0] == tag_name:
                return str(tag[1])
        return ""

    def _canonical_record_events(self, events: List[Event]) -> List[Event]:
        """Return one canonical event for each addressable record coordinate."""
        unique: dict[str, Event] = {}
        for event in events:
            unique[str(event.id)] = event

        grouped: dict[tuple, List[Event]] = {}
        for event in unique.values():
            d_tag = self._record_event_tag(event, "d")
            if 30000 <= int(event.kind) < 40000 and d_tag:
                coordinate = (int(event.kind), str(event.pub_key), d_tag)
            else:
                coordinate = ("event", str(event.id))
            grouped.setdefault(coordinate, []).append(event)

        canonical: List[Event] = []
        for candidates in grouped.values():
            candidates.sort(
                key=lambda each: (-self._event_timestamp(each), str(each.id))
            )
            canonical.append(candidates[0])
        canonical.sort(
            key=lambda each: (-self._event_timestamp(each), str(each.id))
        )
        return canonical

    def _record_relay_pool(self, relays: List[str] | str | None = None) -> List[str]:
        if relays is None:
            candidates = [self.home_relay]
        elif isinstance(relays, str):
            candidates = [
                each.strip() for each in relays.split(",") if each.strip()
            ]
        else:
            candidates = [
                str(each).strip() for each in relays if str(each).strip()
            ]
        normalized = self._normalize_relays(candidates)
        if not normalized:
            raise ValueError("at least one record relay is required")
        return normalized

    def _record_label_hash(self, label: str) -> str:
        """Return the legacy-compatible private record lookup tag."""
        if not isinstance(label, str) or not label:
            raise ValueError("record label must be a non-empty string")
        digest = hashlib.sha256()
        digest.update(self.privkey_hex.encode())
        digest.update(label.encode())
        return digest.hexdigest()

    async def set_wallet_info(
        self,
        label: str,
        label_info: str,
        replicate_relays: List[str] = None,
        record_kind: int = 37375,
        verify: bool = False,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
        preflight_existing: bool = True,
        previous_created_at: int | None = None,
    ) -> dict:
        return await self._async_set_wallet_info(
            label,
            label_info,
            replicate_relays=replicate_relays,
            record_kind=record_kind,
            verify=verify,
            verify_timeout=verify_timeout,
            preflight_existing=preflight_existing,
            previous_created_at=previous_created_at,
        )

    async def _record_timestamp_after(self, previous: int | None, deadline: float) -> int:
        """Order replacements without publishing a future-dated event.

        Wall time determines event timestamps; monotonic time bounds waiting
        even if the local clock stops or moves backwards.
        """
        while True:
            now = time()
            if previous is None or int(now) > previous:
                return int(now)
            remaining = deadline - monotonic()
            delay = previous + 1 - now
            if remaining <= 0 or delay > remaining:
                raise RuntimeError(
                    "Record timestamp cannot advance within the write timeout; "
                    "no event was published. Check clock synchronization and "
                    "future-dated existing records before retrying."
                )
            await asyncio.sleep(min(0.25, delay, remaining))

    async def _async_set_wallet_info(
        self,
        label: str,
        label_info: str,
        replicate_relays: List[str] = None,
        record_kind: int = 37375,
        verify: bool = False,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
        preflight_existing: bool = True,
        previous_created_at: int | None = None,
    ) -> dict:
        label_name_hash = self._record_label_hash(label)

        my_enc = NIP44Encrypt(self.k)
        wallet_info_encrypt = my_enc.encrypt(
            label_info,
            to_pub_k=self.pubkey_hex,
        )
        tags = [["d", label_name_hash]]
        write_relays = self._record_relay_pool(
            replicate_relays if replicate_relays else [self.home_relay]
        )

        timestamp_deadline = monotonic() + max(0.5, float(verify_timeout))
        previous_timestamp = previous_created_at
        stage = None
        if label == WALLET_LOCK_LABEL:
            stage = "unlock" if label_info == "FALSE" else "lock"
        elif label == PROOF_PERSISTENCE_PREFLIGHT_LABEL:
            stage = "preflight"
        elif label == CLEAR_RECEIPTS_LABEL:
            stage = "receipt"
        elif label == PENDING_SWAPS_LABEL:
            stage = "pending"

        def timing(part):
            return stage_time(f"{stage}_{part}" if stage else None)

        if verify and preflight_existing:
            existing_filter = self._record_lookup_filter(
                label_name_hash,
                record_kind,
            )
            with timing("prior"):
                async with self._client_pool(write_relays) as c:
                    try:
                        existing = await asyncio.wait_for(
                            c.query(existing_filter),
                            timeout=min(
                                RECORD_QUERY_ATTEMPT_TIMEOUT_SECONDS,
                                max(0.5, float(verify_timeout)),
                            ),
                        )
                    except TimeoutError as exc:
                        raise RuntimeError(
                            "Record preflight query timed out on: "
                            + ", ".join(write_relays)
                        ) from exc
            canonical_existing = self._canonical_record_events(existing)
            if canonical_existing:
                previous_timestamp = self._event_timestamp(canonical_existing[0])

        with timing("timestamp_wait"):
            created_at = await self._record_timestamp_after(previous_timestamp, timestamp_deadline)

        with timing("publish"):
            async with self._client_pool(write_relays) as c:
                n_msg = Event(
                    kind=record_kind,
                    content=wallet_info_encrypt,
                    pub_key=self.pubkey_hex,
                    tags=tags,
                    created_at=created_at,
                )
                n_msg.sign(self.privkey_hex)
                c.publish(n_msg)
                # The pool awaits publication acknowledgements on context exit.
                self.logger.debug(
                    "op=set_wallet_info status=published event_id=%s kind=%s relays=%s",
                    n_msg.id,
                    record_kind,
                    len(write_relays),
                )

        verification = {
            relay: {"readable": False, "canonical": False}
            for relay in write_relays
        }
        decrypted = False
        if verify:
            deadline = monotonic() + max(0.5, float(verify_timeout))
            verify_filter = self._record_lookup_filter(
                label_name_hash,
                record_kind,
            )
            while monotonic() < deadline:
                for relay in write_relays:
                    if verification[relay]["canonical"]:
                        continue
                    try:
                        with timing("verify"):
                            async with self._client_pool([relay]) as c:
                                remaining = deadline - monotonic()
                                if remaining <= 0:
                                    break
                                observed = await asyncio.wait_for(
                                    c.query(verify_filter),
                                    timeout=min(
                                        RECORD_QUERY_ATTEMPT_TIMEOUT_SECONDS,
                                        max(0.1, remaining),
                                    ),
                                )
                        canonical = self._canonical_record_events(observed)
                        verification[relay]["readable"] = any(
                            str(each.id) == str(n_msg.id)
                            for each in observed
                        )
                        matches = bool(canonical and str(canonical[0].id) == str(n_msg.id))
                        if (matches and current_connection(self) and write_relays == [self.home_relay]
                                and record_kind == 37375
                                and label in (WALLET_LOCK_LABEL, PENDING_SWAPS_LABEL, CLEAR_RECEIPTS_LABEL)):
                            # Verify the decrypted canonical relay response itself.
                            decoded = my_enc.decrypt(canonical[0].content, self.pubkey_hex)
                            decrypted = decoded == label_info
                            matches = decrypted
                        verification[relay]["canonical"] = matches
                    except TimeoutError:
                        verification[relay]["error"] = (
                            "canonical readback query timed out"
                        )
                    except ACCESS_ERRORS:
                        raise
                    except Exception as exc:
                        verification[relay]["error"] = str(exc)
                if all(
                    each["canonical"] for each in verification.values()
                ):
                    break
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                with timing("retry_wait"):
                    await asyncio.sleep(min(0.4, remaining))

            failed = [
                relay for relay, state in verification.items()
                if not state["canonical"]
            ]
            if failed:
                raise RuntimeError(
                    "Record publish could not be verified as canonical on: "
                    + ", ".join(failed)
                )

        return {
            "status": "OK",
            "event_id": str(n_msg.id),
            "kind": int(record_kind),
            "label_hash": label_name_hash,
            "relays": write_relays,
            **({"confirmed_at": created_at} if decrypted else {}),
            "verified": bool(verify),
            "verification": verification,
        }

    async def get_label_hash(self, label:str=None):
        """get label hash used for d tag"""
        return self._record_label_hash(label)

    async def get_wallet_info(
        self,
        label: str = None,
        record_kind: int = 37375,
        record_by_hash: str = None,
        record_origin: str = None,
        relays: List[str] | str | None = None,
        _metadata: dict | None = None,
    ):
        my_enc = NIP44Encrypt(self.k)

        if record_origin:
            label = ':'.join([record_origin,label])

        if record_by_hash:
            label_hash = record_by_hash
        else:
            label_hash = self._record_label_hash(label)
        
        decrypt_content = None
        
        # d_tag_encrypt = my_enc.encrypt(d_tag,to_pub_k=self.pubkey_hex)
        # a_tag = ["a", label_hash]
        # print("a_tag:",a_tag)
       
        self.logger.debug("op=get_wallet_info status=query kind=%s", record_kind)
        
        # DEFAULT_RELAY = self.relays[0]
        FILTER = self._record_lookup_filter(label_hash, record_kind)

        # print("are we here?", label_hash)
        event = await self._async_get_wallet_info(
            FILTER,
            label_hash,
            relays=relays,
        )
        if _metadata is not None:
            _metadata["created_at"] = self._event_timestamp(event) if event else None
            _metadata["event_id"] = str(event.id) if event else None
        if not event:
            self.logger.debug(
                "op=get_wallet_info status=missing kind=%s",
                record_kind,
            )
            return None
        
        # print(event.data())
        try:
            decrypt_content = my_enc.decrypt(event.content, self.pubkey_hex)
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            self.logger.warning(
                "op=get_wallet_info status=decrypt_failed kind=%s error=%s",
                record_kind,
                exc,
            )
            if label == WALLET_LOCK_LABEL:
                raise RuntimeError("Cannot decrypt wallet lock") from exc
            if label in (PENDING_SWAPS_LABEL, CLEAR_RECEIPTS_LABEL, clear_consolidation.LABEL):
                raise RuntimeError("Cannot decrypt wallet recovery journal") from exc
            return None

        return decrypt_content

    def _record_lookup_filter(
        self,
        label_hash: str,
        record_kind: int,
    ) -> List[dict]:
        """Build a tightly bounded filter for one parameterized record."""

        return [{
            "limit": RECORD_EXACT_LOOKUP_LIMIT,
            "authors": [self.pubkey_hex],
            "kinds": [int(record_kind)],
            "#d": [str(label_hash)],
        }]

    async def record_exists(
        self,
        label: str,
        record_kind: int = 37375,
        record_origin: str | None = None,
        relays: List[str] | str | None = None,
    ) -> bool:
        """Check authoritative relay state for one label without loading proofs."""

        record_label = str(label or "").strip()
        if not record_label:
            raise ValueError("record label is required")
        if record_origin:
            record_label = f"{record_origin}:{record_label}"
        label_hash = self._record_label_hash(record_label)
        event = await self._async_get_wallet_info(
            self._record_lookup_filter(label_hash, record_kind),
            label_hash,
            relays=relays,
        )
        return event is not None

    async def store_deferred_recovery(
        self,
        *,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
    ) -> dict:
        """Persist only the non-secret state of a deferred backup ceremony."""

        payload = {
            "version": 1,
            "status": "pending",
            "created_at": int(time()),
        }
        result = await self.set_wallet_info(
            DEFERRED_RECOVERY_LABEL,
            json.dumps(payload, separators=(",", ":"), sort_keys=True),
            verify=True,
            verify_timeout=verify_timeout,
        )
        return {
            "status": "PENDING",
            "pending": True,
            "created_at": payload["created_at"],
            "event_id": result.get("event_id"),
            "verified": bool(result.get("verified")),
        }

    async def get_deferred_recovery(self) -> dict:
        """Return validated deferred recovery state for the active Acorn."""

        raw = await self.get_wallet_info(DEFERRED_RECOVERY_LABEL)
        if raw is None:
            return {"status": "ABSENT", "pending": False}
        try:
            payload = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("deferred recovery state is malformed") from exc
        if payload.get("version") != 1:
            raise ValueError("deferred recovery state is not supported")
        status = str(payload.get("status", "")).lower()
        if status == "complete":
            return {
                "status": "COMPLETE",
                "pending": False,
                "completed_at": int(payload.get("completed_at", 0)),
            }
        if status == "pending":
            return {
                "status": "PENDING",
                "pending": True,
                "created_at": int(payload.get("created_at", 0)),
            }
        raise ValueError("deferred recovery state is not supported")

    async def get_deferred_recovery_status(self) -> dict:
        """Return the persistent recovery state without returning secrets."""

        raw = await self.get_wallet_info(DEFERRED_RECOVERY_LABEL)
        if raw is None:
            return {"status": "ABSENT", "pending": False}
        try:
            payload = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("deferred recovery state is malformed") from exc
        if payload.get("version") != 1:
            raise ValueError("deferred recovery state is not supported")
        status = str(payload.get("status", "")).lower()
        if status == "pending":
            return {
                "status": "PENDING",
                "pending": True,
                "created_at": int(payload.get("created_at", 0)),
            }
        if status == "complete":
            return {
                "status": "COMPLETE",
                "pending": False,
                "completed_at": int(payload.get("completed_at", 0)),
            }
        raise ValueError("deferred recovery state is not supported")

    async def activate_record_protection(
        self,
        *,
        record_protection_key: str,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
    ) -> dict:
        """Publish non-secret state indicating that an RPK has been activated."""

        canonical_key = validate_record_protection_key(record_protection_key)
        activated_at = int(time())
        fingerprint = hashlib.sha256(bytes.fromhex(canonical_key)).hexdigest()[:16]
        payload = {
            "version": 1,
            "status": "active",
            "activated_at": activated_at,
            "key_fingerprint": fingerprint,
        }
        result = await self.set_wallet_info(
            RECORD_PROTECTION_STATUS_LABEL,
            json.dumps(payload, separators=(",", ":"), sort_keys=True),
            verify=True,
            verify_timeout=verify_timeout,
        )
        return {
            "status": "ACTIVE",
            "active": True,
            "activated_at": activated_at,
            "key_fingerprint": fingerprint,
            "event_id": result.get("event_id"),
            "verified": bool(result.get("verified")),
        }

    async def get_record_protection_status(self) -> dict:
        """Read record-protection capability state without returning the RPK."""

        raw = await self.get_wallet_info(RECORD_PROTECTION_STATUS_LABEL)
        if raw is None:
            return {"status": "DISABLED", "active": False}
        try:
            payload = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError("record protection status is malformed") from exc
        if payload.get("version") != 1 or payload.get("status") != "active":
            raise ValueError("record protection status is not supported")
        return {
            "status": "ACTIVE",
            "active": True,
            "activated_at": int(payload.get("activated_at", 0)),
            "key_fingerprint": str(payload.get("key_fingerprint", "")),
        }

    async def complete_deferred_recovery(
        self,
        *,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
    ) -> dict:
        """Remove current recovery secrets after the user confirms backup."""

        recovery = await self.get_deferred_recovery()
        if not recovery.get("pending"):
            return {
                "status": recovery.get("status", "ABSENT"),
                "pending": False,
                "completed": recovery.get("status") == "COMPLETE",
            }

        current_tags = list(getattr(self, "acorn_tags", []) or [])
        scrubbed_tags = [
            tag
            for tag in current_tags
            if not (
                isinstance(tag, list)
                and len(tag) > 0
                and tag[0] == "seedphrase"
            )
        ]
        self.acorn_tags = scrubbed_tags
        self.seed_phrase = None
        wallet_label = str(getattr(self, "name", "") or "wallet")
        await self.set_wallet_info(
            wallet_label,
            json.dumps(scrubbed_tags),
            verify=True,
            verify_timeout=verify_timeout,
        )
        await self.set_wallet_config()

        deletion = await self.delete_record(
            DEFERRED_RECOVERY_LABEL,
            relays=[self.home_relay],
        )
        completed_at = int(time())
        marker = await self.set_wallet_info(
            DEFERRED_RECOVERY_LABEL,
            json.dumps(
                {
                    "version": 1,
                    "status": "complete",
                    "completed_at": completed_at,
                },
                separators=(",", ":"),
                sort_keys=True,
            ),
            verify=True,
            verify_timeout=verify_timeout,
        )
        return {
            "status": "COMPLETE",
            "pending": False,
            "completed": True,
            "completed_at": completed_at,
            "delete_request": deletion,
            "marker_event_id": marker.get("event_id"),
            "advisory": (
                "Recovery secrets were removed from current Acorn state. "
                "NIP-09 deletion is advisory; relays or replicas may retain "
                "historical encrypted events."
            ),
        }
    
    async def delete_record(
        self,
        label: str = None,
        record_kind: int = 37375,
        record_origin: str = None,
        relays: List[str] | str | None = None,
        delete_blob: bool = False,
    ):
        if record_origin:
            label = ":".join([record_origin, label])

        label_hash = self._record_label_hash(label)
        delete_relays = self._record_relay_pool(relays)
        FILTER = self._record_lookup_filter(label_hash, record_kind)

        # print("are we here?", label_hash)
        event = await self._async_get_wallet_info(
            FILTER,
            label_hash,
            relays=delete_relays,
        )
        if not event:
            return {
                "status": "NOT_FOUND",
                "label": label,
                "kind": int(record_kind),
                "relays": delete_relays,
                "message": f"{label} not found.",
            }

        blob_cleanup = None
        if delete_blob:
            try:
                record = await self.get_record_safebox(
                    record_name=label,
                    record_kind=record_kind,
                    relays=delete_relays,
                )
                if record.blobsha256:
                    blob_servers = await self.resolve_blob_servers(
                        record,
                        capability="blossom.delete",
                    )
                    blob_cleanup = {
                        "requested": True,
                        "sha256": record.blobsha256,
                        "deleted": False,
                        "servers": [],
                    }
                    client = BlossomClient(
                        nsec=self.privkey_bech32,
                        default_servers=blob_servers,
                    )
                    for server in blob_servers:
                        try:
                            client.delete_blob(
                                server=server,
                                sha256=record.blobsha256,
                            )
                            blob_cleanup["servers"].append(
                                {"server": server, "deleted": True}
                            )
                            blob_cleanup["deleted"] = True
                        except Exception as exc:
                            blob_cleanup["servers"].append(
                                {
                                    "server": server,
                                    "deleted": False,
                                    "error": str(exc),
                                }
                            )
            except Exception as exc:
                blob_cleanup = {
                    "requested": True,
                    "deleted": False,
                    "error": str(exc),
                }
        
        tags = [
            ["e", str(event.id)],
            ["a", f"{int(record_kind)}:{self.pubkey_hex}:{label_hash}"],
            ["k", str(int(record_kind))],
        ]
        self.logger.debug("op=delete_record status=prepared kind=%s tags=%s", record_kind, len(tags))
        async with self._client_pool(delete_relays) as c:
        
            n_msg = Event(kind=Event.KIND_DELETE,
                        content=f"Delete Acorn record {label_hash}",
                        pub_key=self.pubkey_hex,
                        tags=tags)
            n_msg.sign(self.privkey_hex)
            c.publish(n_msg)
            # added a delay here so the delete event get published
            await asyncio.sleep(1)
        
        hidden_on: List[str] = []
        for relay in delete_relays:
            try:
                async with self._client_pool([relay]) as c:
                    remaining = await c.query(FILTER)
                if not remaining:
                    hidden_on.append(relay)
            except ACCESS_ERRORS:
                raise
            except Exception:
                continue

        index_updated = False
        index_error = None
        if isinstance(getattr(self, "acorn_tags", None), list):
            original_tags = list(self.acorn_tags)
            self.acorn_tags = [
                tag
                for tag in self.acorn_tags
                if not (
                    isinstance(tag, list)
                    and len(tag) > 1
                    and tag[0] == "user_record"
                    and tag[1] == label
                )
            ]
            if self.acorn_tags != original_tags:
                try:
                    await self.set_wallet_info(
                        label=self.name,
                        label_info=json.dumps(self.acorn_tags),
                    )
                    await self.set_wallet_config()
                    index_updated = True
                except Exception as exc:
                    index_error = str(exc)

        if int(record_kind) == 37375 and label not in INTERNAL_RECORD_LABELS:
            await self._update_record_catalog_best_effort(
                label=label,
                remove=True,
            )

        return {
            "status": "DELETE_REQUESTED",
            "label": label,
            "kind": int(record_kind),
            "event_id": str(event.id),
            "delete_event_id": str(n_msg.id),
            "relays": delete_relays,
            "hidden_on": hidden_on,
            "advisory": (
                "NIP-09 deletion is advisory; relays and clients may retain "
                "the original event."
            ),
            "blob_cleanup": blob_cleanup,
            "index_updated": index_updated,
            "index_error": index_error,
            "message": f"{label} deletion requested.",
        }
    
    async def _async_get_wallet_info(
        self,
        filter: List[dict],
        label_hash,
        relays: List[str] | str | None = None,
    ):
    # does a one off query to relay prints the events and exits
        self.logger.debug("op=get_wallet_info status=query_prepared filters=%s", len(filter))
        # my_enc = NIP44Encrypt(self.k)
        # target_tag = filter[0]['d']
        target_tag = label_hash
        events = []
        query_started = monotonic()
        
        relay_pool = self._record_relay_pool(relays)
        async with self._bounded_pool(relay_pool) as c:
            events = await _bounded_client_query(c, filter)

            self.logger.debug(
                "op=get_wallet_info status=query_complete events=%s duration_ms=%s",
                len(events),
                int((monotonic() - query_started) * 1000),
            )

            # print(f"_async event xoxoxo: type: {type(events[0])} data: {events[0].data()}")

        if not events:
            self.logger.debug("op=get_wallet_info status=no_events")
            return None

        canonical = self._canonical_record_events(events)
        return canonical[0] if canonical else None


    async def set_lock(self, lock: bool):
        if lock:
            await self.acquire_lock()
        else:
            await self.release_lock()

    @staticmethod
    def _parse_wallet_lock(raw_value: Any) -> dict:
        if raw_value is None:
            return {"active": False, "legacy": False}
        normalized = str(raw_value).strip()
        if normalized.upper() == "TRUE":
            # The former boolean lock had no owner or expiry and was commonly
            # left behind after an interrupted request. It cannot safely prove
            # ownership, so migrate it as unlocked into the owned-lease model.
            return {"active": False, "legacy": True, "expires_at": None}
        if normalized.upper() in {"FALSE", ""}:
            return {"active": False, "legacy": True, "expires_at": None}
        try:
            parsed = json.loads(normalized)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {"active": True, "legacy": True, "expires_at": None}
        if not isinstance(parsed, dict) or parsed.get("version") != 1:
            return {"active": True, "legacy": True, "expires_at": None}
        expires_at = int(parsed.get("expires_at") or 0)
        return {
            "active": expires_at > int(time()),
            "legacy": False,
            "token": str(parsed.get("token") or ""),
            "owner": str(parsed.get("owner") or ""),
            "expires_at": expires_at,
        }

    async def _read_wallet_lock(self) -> dict:
        try:
            metadata = {}
            kwargs = {"_metadata": metadata} if current_connection(self) else {}
            raw_value = await self.get_wallet_info(label=WALLET_LOCK_LABEL, **kwargs)
        except ACCESS_ERRORS:
            raise
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            raise RuntimeError(f"Unable to read wallet lock: {exc}") from exc
        return {**self._parse_wallet_lock(raw_value), **metadata}

    @staticmethod
    def _lock_write_options(state):
        # The ownership read just fetched this exact canonical coordinate.
        # Preserve timestamp ordering even when release follows within a second.
        if "created_at" in state:
            return {"preflight_existing": False, "previous_created_at": state["created_at"]}
        return {}

    def _lock_actor(self) -> str:
        task = asyncio.current_task()
        if task is None:
            return "sync"
        try:
            task_name = task.get_name()
        except Exception:
            task_name = None
        return task_name or f"task-{id(task)}"

    async def check_lock(self):
        return bool((await self._read_wallet_lock())["active"])

    async def _load_clear_wallet_and_lock(self):
        """Read both coordinates only after acquiring the process mutex."""
        labels = [self._record_label_hash(name) for name in ("wallet", WALLET_LOCK_LABEL)]
        filters = [self._record_lookup_filter(label, 37375)[0] for label in labels]
        try:
            async with self._bounded_pool([self.home_relay]) as client:
                events = await _bounded_client_query(client, filters)
        except ACCESS_ERRORS:
            raise
        except Exception:
            events = []  # Retry unsupported combined queries individually.
        matches = {}
        for event in self._canonical_record_events(events):
            tag = self._record_event_tag(event, "d")
            if event.kind == 37375 and event.pub_key == self.pubkey_hex and tag in labels:
                matches[tag] = event
        decryptor = NIP44Encrypt(self.k)
        profile = matches.get(labels[0])
        raw = decryptor.decrypt(profile.content, self.pubkey_hex) if profile else None
        await self.load_data(load_cash=False, _wallet_info=raw)
        lease = matches.get(labels[1])
        if lease is None:
            return await self._read_wallet_lock()
        value = decryptor.decrypt(lease.content, self.pubkey_hex)
        return {**self._parse_wallet_lock(value), "event_id": str(lease.id),
                "created_at": self._event_timestamp(lease)}

    async def acquire_lock(self, attempts=30):
        start_wait = monotonic()
        actor = self._lock_actor()
        current_depth = getattr(self, "_lock_depth", 0)

        # Re-entrant acquire for the same in-process actor.
        # This avoids false lock contention when a locked flow calls another
        # method that also acquires the wallet lock.
        if self._lock_owner == actor and current_depth > 0:
            self._lock_depth = current_depth + 1
            self.logger.debug(
                "op=acquire_lock status=reentrant handle=%s actor=%s depth=%s",
                self.handle,
                actor,
                self._lock_depth,
            )
            return

        process_lock = _PROCESS_WALLET_LOCKS.setdefault(
            self.pubkey_hex,
            asyncio.Lock(),
        )
        attempts = max(1, int(attempts))
        try:
            await asyncio.wait_for(
                process_lock.acquire(),
                timeout=float(attempts),
            )
        except asyncio.TimeoutError as exc:
            wait_ms = int((monotonic() - start_wait) * 1000)
            raise RuntimeError(
                f"Wallet is busy; could not acquire its process lock after {wait_ms} ms"
            ) from exc
        self._process_wallet_lock = process_lock

        token = secrets.token_hex(16)
        try:
            for attempt in range(1, attempts + 1):
                connection = current_connection(self)
                if connection and connection.load_wallet:
                    connection.load_wallet = False
                    lock_state = await measure("load_wallet", self._load_clear_wallet_and_lock())
                else:
                    lock_state = await measure("lock_read", self._read_wallet_lock())
                if not lock_state["active"]:
                    now = int(time())
                    lock_value = json.dumps({
                        "version": 1,
                        "token": token,
                        "owner": actor,
                        "acquired_at": now,
                        "expires_at": now + WALLET_LOCK_LEASE_SECONDS,
                    }, separators=(",", ":"))
                    before_write = connection.socket if connection else None
                    write_started = monotonic()
                    result = await self.set_wallet_info(
                        label=WALLET_LOCK_LABEL,
                        label_info=lock_value,
                        verify=True,
                        **self._lock_write_options(lock_state),
                    )
                    if connection and result and "confirmed_at" in result:
                        observed = {**self._parse_wallet_lock(lock_value), "event_id": result["event_id"]}
                    else:
                        observed = await measure("lock_confirm", self._read_wallet_lock())
                    if observed.get("active") and observed.get("token") == token:
                        self._lock_acquired_at = monotonic()
                        if (connection and before_write is not None
                                and connection.socket is before_write and result
                                and result.get("verified") and result.get("event_id")
                                and result.get("relays") == [self.home_relay]):
                            connection.verified_lease = (
                                token, before_write, write_started, result["event_id"]
                            )
                        self._lock_owner = actor
                        self._lock_token = token
                        self._lease_event_id = observed.get("event_id")
                        self._lock_depth = 1
                        self.logger.info(
                            "op=acquire_lock status=acquired handle=%s actor=%s attempt=%s",
                            self.handle,
                            actor,
                            attempt,
                        )
                        return
                if attempt < attempts:
                    await measure("lock_retry_wait", asyncio.sleep(1))

            wait_ms = int((monotonic() - start_wait) * 1000)
            raise RuntimeError(
                f"Wallet is busy; could not acquire its owned lease after {wait_ms} ms"
            )
        except BaseException:
            # Cancellation also owns this local lock. Never clear an unverified
            # relay lease here: publication may have succeeded before cancellation,
            # and its expiry must continue protecting other wallet instances.
            if process_lock.locked():
                process_lock.release()
            self._process_wallet_lock = None
            raise
       

    def _same_second_replacement(self, state, label, value):
        """Prepare one encrypted replacement that sorts ahead of this record."""
        stamp = state.get("created_at")
        lease_id = state.get("event_id")
        # Spurline and Acorn both order tied records by ascending event ID.
        # Each candidate uses an independent NIP-44 encryption.
        # Bound local work and sign only the candidate we intend to publish.
        encryptor = NIP44Encrypt(self.k)
        tags = [["d", self._record_label_hash(label)]]
        for _ in range(64):
            if int(time()) != stamp:
                break
            event = Event(
                kind=37375, pub_key=self.pubkey_hex, created_at=stamp, tags=tags,
                content=encryptor.encrypt(value, to_pub_k=self.pubkey_hex),
            )
            if event.id < lease_id:
                event.sign(self.privkey_hex)
                return event
        return None

    async def _release_clear_lease(self, state):
        """Require canonical read-back even when the relay acknowledges a tie."""
        if (not state.get("active") or self._lock_owner != self._lock_actor()
                or state.get("token") != self._lock_token
                or state["event_id"] != getattr(self, "_lease_event_id", None)):
            raise RuntimeError("Clear lease no longer owned")

        stamp = state["created_at"]
        now = int(time())
        event = None
        if stamp == now:
            with stage_time("unlock_tiebreak"):
                event = self._same_second_replacement(state, WALLET_LOCK_LABEL, "FALSE")
        if event is not None:
            try:
                with stage_time("unlock_publish"):
                    async with self._client_pool([self.home_relay]) as client:
                        client.publish(event)
            except RelayRejectedError:
                # Some relays enforce strictly increasing timestamps.
                pass
            else:
                observed = await measure("unlock_verify", self._read_wallet_lock())
                if observed.get("event_id") == event.id and not observed["active"]:
                    return
                if observed.get("event_id") != state["event_id"]:
                    raise RuntimeError("Lease changed during release")

        # A delayed release must never blindly overwrite another writer.
        if stamp >= now:
            await measure("unlock_timestamp_wait", self._record_timestamp_after(
                stamp, monotonic() + RELAY_VERIFY_TIMEOUT_SECONDS,
            ))
            observed = await measure("unlock_recheck", self._read_wallet_lock())
            if event is not None and observed.get("event_id") == event.id and not observed["active"]:
                return
            if (observed.get("event_id") != state["event_id"]
                    or observed.get("token") != self._lock_token or not observed["active"]):
                raise RuntimeError("Lease changed before release retry")
        await self.set_wallet_info(
            label=WALLET_LOCK_LABEL, label_info="FALSE", verify=True,
            **self._lock_write_options(state),
        )

    async def release_lock(self):
        actor = self._lock_actor()
        current_depth = getattr(self, "_lock_depth", 0)

        if not self._lock_token:
            self.logger.debug(
                "op=release_lock status=not_owned handle=%s actor=%s",
                self.handle,
                actor,
            )
            return

        if self._lock_owner == actor and current_depth > 1:
            self._lock_depth = current_depth - 1
            self.logger.debug(
                "op=release_lock status=reentrant_decrement handle=%s actor=%s depth=%s",
                self.handle,
                actor,
                self._lock_depth,
            )
            return

        held_ms = None
        if self._lock_acquired_at is not None:
            held_ms = int((monotonic() - self._lock_acquired_at) * 1000)
        if held_ms is None:
            self.logger.debug(
                "op=release_lock status=releasing handle=%s actor=%s owner=%s held_ms=unknown",
                self.handle,
                actor,
                self._lock_owner,
            )
        else:
            self.logger.info(
                "op=release_lock status=releasing handle=%s actor=%s owner=%s held_ms=%s",
                self.handle,
                actor,
                self._lock_owner,
                held_ms,
            )
        release_result = {"released": True, "error": None}
        try:
            lock_state = await measure("unlock_read", self._read_wallet_lock())
            if lock_state.get("token") == self._lock_token:
                try:
                    if current_connection(self) and getattr(self, "_lease_event_id", None):
                        if not lock_state.get("event_id") or lock_state.get("created_at") is None:
                            raise RuntimeError("Missing Clear lease metadata")
                        await self._release_clear_lease(lock_state)
                    else:
                        await self.set_wallet_info(
                            label=WALLET_LOCK_LABEL, label_info="FALSE", verify=True,
                            **self._lock_write_options(lock_state),
                        )
                except Exception as exc:
                    release_result = {
                        "released": False,
                        "error": str(exc),
                        "lease_expires_at": lock_state.get("expires_at"),
                    }
                    self.logger.error(
                        "op=release_lock status=remote_release_unverified "
                        "handle=%s actor=%s lease_expires_at=%s error=%s",
                        self.handle,
                        actor,
                        lock_state.get("expires_at"),
                        exc,
                    )
            else:
                self.logger.warning(
                    "op=release_lock status=ownership_lost handle=%s actor=%s",
                    self.handle,
                    actor,
                )
        finally:
            self._lock_acquired_at = None
            self._lock_owner = None
            self._lock_token = None
            self._lease_event_id = None
            self._lock_depth = 0
            if self._process_wallet_lock and self._process_wallet_lock.locked():
                self._process_wallet_lock.release()
            self._process_wallet_lock = None
        return release_result

        
    def app_records(self, app_id: str, account_id: str):
        """Bind a trusted gateway to one Acorn Connect application collection."""
        from .app_records import AppRecords
        return AppRecords(self, app_id, account_id)

    async def put_app_record(self, app_id: str, account_id: str, record_id: str, payload: dict,
                             *, record_type: str, idempotency_key: str):
        return await self.app_records(app_id, account_id).put(
            record_id, payload, record_type=record_type, idempotency_key=idempotency_key)

    async def get_app_record(self, app_id: str, account_id: str, record_id: str):
        return await self.app_records(app_id, account_id).get(record_id)

    async def list_app_records(self, app_id: str, account_id: str):
        return await self.app_records(app_id, account_id).list()

    async def update_app_record(self, app_id: str, account_id: str, record_id: str, payload: dict,
                                *, expected_version: int, idempotency_key: str):
        return await self.app_records(app_id, account_id).update(
            record_id, payload, expected_version=expected_version, idempotency_key=idempotency_key)

    async def get_record(
        self,
        record_name: str = None,
        record_kind: int = 37375,
        record_by_hash=None,
        record_origin: str = None,
        relays: List[str] | str | None = None,
    ):
        #FIXME - not sure if this function is used - get_wallet_info is doing is
        
        record_out = await self.get_wallet_info(
            label=record_name,
            record_kind=record_kind,
            record_by_hash=record_by_hash,
            record_origin=record_origin,
            relays=relays,
        )
        if record_out is None:
            return None
        try:
            record_obj = json.loads(record_out)
            
        except (json.JSONDecodeError, TypeError):
            record_obj = record_out

        return record_obj

    async def get_record_safebox(
        self,
        record_name: str = None,
        record_kind: int = 37375,
        record_by_hash: str = None,
        record_origin: str = None,
        relays: List[str] | str | None = None,
    ) -> SafeboxRecord:
        my_enc = NIP44Encrypt(self.k)

        if record_origin:
            record_name = ':'.join([record_origin,record_name])

        if record_by_hash:
            label_hash = record_by_hash
        else:
            label_hash = self._record_label_hash(record_name)
        
        decrypt_content = None
        
        # d_tag_encrypt = my_enc.encrypt(d_tag,to_pub_k=self.pubkey_hex)
        # a_tag = ["a", label_hash]
        # print("a_tag:",a_tag)
       
        self.logger.debug("op=get_record_safebox status=query kind=%s", record_kind)
        
        # DEFAULT_RELAY = self.relays[0]
        FILTER = self._record_lookup_filter(label_hash, record_kind)

        # print("are we here?", label_hash)
        event = await self._async_get_wallet_info(
            FILTER,
            label_hash,
            relays=relays,
        )
        if not event:
            self.logger.warning(
                "op=get_record_safebox status=missing kind=%s",
                record_kind,
            )
            raise ValueError(f"No event found for {record_kind} {record_name}")

        try:
            decrypt_content = my_enc.decrypt(event.content, self.pubkey_hex)
        except (ValueError, TypeError) as exc:
            self.logger.warning("op=get_record_safebox status=decrypt_failed kind=%s error=%s", record_kind, exc)
            raise ValueError(f"Could not decrypt info for: {record_name}. Does a record exist?") from exc
        
        try:
            safebox_record: SafeboxRecord = SafeboxRecord(**json.loads(decrypt_content))
            self.logger.debug(
                "op=get_record_safebox status=ok kind=%s has_blob=%s",
                record_kind,
                bool(safebox_record.blobsha256),
            )
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            self.logger.warning("op=get_record_safebox status=parse_failed kind=%s error=%s", record_kind, exc)
            raise ValueError(f"Could create safebox record: {record_name}. Does a record exist?") from exc

        return safebox_record
    
    async def get_original_blob(
        self,
        orginal_record: OriginalRecordTransfer,
        delete: bool = True,
        blossom_xfer_server: str | None = None,
        blossom_home_server: str | None = None,
    ):

        blob_data: bytes = None
        blob_type:  str = None
        self.logger.debug("op=get_original_blob status=start")
        fallback_xfer = blossom_xfer_server or self._default_blossom_xfer_server()
        fallback_home = blossom_home_server or self._default_blossom_home_server()
        source_servers: List[str] = []
        for server in [fallback_xfer, fallback_home]:
            if server and server not in source_servers:
                source_servers.append(server)

        client = BlossomClient(nsec=orginal_record.blobnsec, default_servers=source_servers)
        blob_retrieve: BlossomBlob | None = None
        source_server_used: str | None = None
        last_fetch_error: str | None = None
        for source_server in source_servers:
            try:
                blob_retrieve = client.get_blob(
                    server=source_server,
                    sha256=orginal_record.blobsha256,
                )
                source_server_used = source_server
                break
            except Exception as exc:
                last_fetch_error = str(exc)
                if exc.__class__.__name__ == "BlobNotFound":
                    self.logger.info(
                        "op=get_original_blob status=source_missing server=%s sha256=%s",
                        source_server,
                        orginal_record.blobsha256,
                    )
                else:
                    self.logger.warning(
                        "op=get_original_blob status=fetch_failed server=%s sha256=%s error=%s",
                        source_server,
                        orginal_record.blobsha256,
                        exc,
                    )

        if not blob_retrieve:
            self.logger.warning(
                "op=get_original_blob status=not_available sha256=%s tried=%s error=%s",
                orginal_record.blobsha256,
                source_servers,
                last_fetch_error,
            )
            return None, None

        blob_type = _normalize_mime_type(orginal_record.origmimetype)
        self.logger.debug("op=get_original_blob status=mime mime=%s", blob_retrieve.mime_type)
        if blob_retrieve.mime_type == "application/octet-stream":
            self.logger.debug("op=get_original_blob status=decrypting")
            try:
                blob_data = decrypt_bytes(    cipherbytes=blob_retrieve.get_bytes(),
                                                        
                                                        key=bytes.fromhex(orginal_record.encryptparms.key),
                                                        iv = bytes.fromhex(orginal_record.encryptparms.iv)
                                                    )
                blob_type = blob_type or _effective_blob_mime(blob_data)[0]
            except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as e:
                self.logger.warning("op=get_original_blob status=decrypt_failed error=%s", e)
            if delete and blob_data:
                try:
                    delete_result = client.delete_blob(server=source_server_used,sha256=orginal_record.blobsha256)
                    self.logger.debug("op=get_original_blob status=deleted delete=%s result=%s", delete, delete_result)
                except Exception as exc:
                    self.logger.warning(
                        "op=get_original_blob status=delete_failed server=%s sha256=%s error=%s",
                        source_server_used,
                        orginal_record.blobsha256,
                        exc,
                    )
        else:
            self.logger.debug("op=get_original_blob status=no_decrypt_needed")
            blob_data = blob_retrieve.get_bytes()
            blob_type = blob_type or _normalize_mime_type(blob_retrieve.mime_type) or _effective_blob_mime(blob_data)[0]


        return blob_data, blob_type
    
    async def get_record_blobdata(
        self,
        record_name: str = None,
        record_kind: int = 37375,
        record_by_hash: str = None,
        record_origin: str = None,
        relays: List[str] | str | None = None,
        public_only: bool = False,
    ) -> tuple[str | None, bytes | None]:
        blob_data: bytes = None
        blob_type:  str = None
        my_enc = NIP44Encrypt(self.k)

        if record_origin:
            record_name = ':'.join([record_origin,record_name])

        self.logger.debug("op=get_record_blobdata status=start kind=%s", record_kind)

        if record_by_hash:
            label_hash = record_by_hash
        else:
            label_hash = self._record_label_hash(record_name)
        
        decrypt_content = None
        
        # d_tag_encrypt = my_enc.encrypt(d_tag,to_pub_k=self.pubkey_hex)
        # a_tag = ["a", label_hash]
        # print("a_tag:",a_tag)
       
        self.logger.debug("op=get_record_blobdata status=query kind=%s", record_kind)
        
        # DEFAULT_RELAY = self.relays[0]
        FILTER = self._record_lookup_filter(label_hash, record_kind)

        event = await self._async_get_wallet_info(
            FILTER,
            label_hash,
            relays=relays,
        )
        if not event:
            self.logger.warning(
                "op=get_record_blobdata status=missing kind=%s",
                record_kind,
            )
            return None, None
        
        # print(event.data())
        try:
            decrypt_content = my_enc.decrypt(event.content, self.pubkey_hex)
        except (ValueError, TypeError) as exc:
            self.logger.warning("op=get_record_blobdata status=decrypt_failed kind=%s error=%s", record_kind, exc)
            return None, None

        try:
            safebox_record: SafeboxRecord = SafeboxRecord(**json.loads(decrypt_content))
            blob_sha256 = safebox_record.blobsha256
            if not blob_sha256:
                return None, None
            blossom_servers = await self.resolve_blob_servers(
                safebox_record,
                capability="blossom.read",
            )
            blob_type = _record_effective_mime(safebox_record)
            if public_only:
                from stroma import BlossomPool
                result = await BlossomPool(blossom_servers, max_bytes=25 * 1024 * 1024,
                                           operation_timeout=30).retrieve(blob_sha256)
                retrieved_bytes = result.content
            else:
                client = BlossomClient(nsec=None, default_servers=blossom_servers)
                blob_type = _record_effective_mime(safebox_record)
                blob_retrieve: BlossomBlob | None = None
                last_blob_error: Exception | None = None
                for server in blossom_servers:
                    try:
                        blob_retrieve = client.get_blob(
                            server=server,
                            sha256=blob_sha256,
                        )
                        break
                    except Exception as exc:
                        last_blob_error = exc
                if blob_retrieve is None:
                    raise RuntimeError(
                        f"Blob {blob_sha256} was not available from configured "
                        f"servers: {last_blob_error}"
                    )

                retrieved_bytes = blob_retrieve.get_bytes()
            if safebox_record.encryptparms is not None:
                try:
                    blob_data = decrypt_and_verify_record_blob(
                        cipherbytes=retrieved_bytes,
                        encryptparms=safebox_record.encryptparms,
                        blobsha256=blob_sha256,
                        origsha256=safebox_record.origsha256,
                    )
                except (ValueError, TypeError) as exc:
                    self.logger.warning(
                        "op=get_record_blobdata status=blob_integrity_failed kind=%s",
                        record_kind,
                    )
                    raise RuntimeError(
                        "Encrypted blob integrity verification failed"
                    ) from exc
            else:
                # Compatibility path for records created before Acorn's
                # encrypted blob metadata was introduced.
                blob_data = retrieved_bytes
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            self.logger.warning("op=get_record_blobdata status=parse_failed kind=%s error=%s", record_kind, exc)
            return None, None

        if blob_data:
            blob_type = _record_effective_mime(safebox_record, blob_data)
            # with NamedTemporaryFile(
            #   mode="wb",
            #    suffix=guessed_extension,
            #    dir = './tmp',
            #    delete=False
            #) as tmp:
            #    tmp.write(blob_data)
            #    tmp_path = tmp.name
            self.logger.debug(
                "op=get_record_blobdata status=ok kind=%s mime=%s",
                record_kind,
                blob_type,
            )

        return blob_type, blob_data

   
    def get_proofs(self):
        #TODO add in a group by keyset

        
        return self.proofs

    def _event_timestamp(self, event: Event) -> int:
        created_at = event.created_at
        if hasattr(created_at, "timestamp"):
            return int(created_at.timestamp())
        return int(created_at)

    def _event_checkpoint(self, event: Event) -> tuple[int, str]:
        """Return the deterministic ordering key used by incoming-funds cursors."""

        return self._event_timestamp(event), str(event.id or "").lower()

    @staticmethod
    def _parse_ecash_transfer_checkpoint(raw: object) -> tuple[int, str]:
        """Read a v2 checkpoint or safely migrate a timestamp-only cursor."""

        if raw is None or raw == "":
            return 0, ""
        if isinstance(raw, dict):
            payload = raw
        else:
            normalized = str(raw).strip()
            if not normalized:
                return 0, ""
            try:
                payload = json.loads(normalized)
            except (json.JSONDecodeError, TypeError):
                payload = None
            if not isinstance(payload, dict):
                timestamp = int(normalized)
                if timestamp < 0:
                    raise ValueError("incoming funds cursor timestamp cannot be negative")
                # The former cursor represented the whole second as processed.
                return timestamp, ECASH_TRANSFER_LEGACY_EVENT_ID

        timestamp = int(payload.get("created_at", 0))
        event_id = str(payload.get("event_id") or "").strip().lower()
        if timestamp < 0:
            raise ValueError("incoming funds cursor timestamp cannot be negative")
        if event_id and (
            len(event_id) != 64
            or not all(character in string.hexdigits for character in event_id)
        ):
            raise ValueError("incoming funds cursor event_id must be 64-character hex")
        return timestamp, event_id

    @staticmethod
    def _serialize_ecash_transfer_checkpoint(checkpoint: tuple[int, str]) -> str:
        timestamp, event_id = checkpoint
        return json.dumps(
            {
                "version": ECASH_TRANSFER_CURSOR_VERSION,
                "created_at": int(timestamp),
                "event_id": str(event_id),
            },
            separators=(",", ":"),
        )

    async def _resolve_receive_relays_from_kind0(
        self,
        receive_pubkey: str,
        lookup_relays: List[str] | None = None,
    ) -> Dict[str, Any]:
        """Find NIP-05 relay hints for a receiving pubkey via its kind 0 event."""

        relay_pool = self._normalize_relays(lookup_relays or self._build_discovery_relays())
        if not relay_pool:
            return {
                "receive_pubkey": receive_pubkey,
                "lookup_relays": [],
                "nip05": None,
                "relays": [],
                "verified": False,
                "reason": "no_lookup_relays",
            }

        query_filter = [{
            "limit": 1,
            "authors": [receive_pubkey],
            "kinds": [0],
        }]

        async with self._client_pool(relay_pool) as c:
            events: List[Event] = await c.query(query_filter)

        if not events:
            return {
                "receive_pubkey": receive_pubkey,
                "lookup_relays": relay_pool,
                "nip05": None,
                "relays": [],
                "verified": False,
                "reason": "kind0_not_found",
            }

        event = sorted(events, key=self._event_timestamp, reverse=True)[0]
        try:
            profile = json.loads(event.content)
        except (json.JSONDecodeError, TypeError) as exc:
            return {
                "receive_pubkey": receive_pubkey,
                "lookup_relays": relay_pool,
                "kind0_event_id": str(event.id),
                "nip05": None,
                "relays": [],
                "verified": False,
                "reason": f"kind0_invalid_json: {exc}",
            }

        nip05 = profile.get("nip05") or profile.get("NIP05")
        if not nip05:
            return {
                "receive_pubkey": receive_pubkey,
                "lookup_relays": relay_pool,
                "kind0_event_id": str(event.id),
                "nip05": None,
                "relays": [],
                "verified": False,
                "reason": "nip05_not_found",
            }

        resolved_pubkey, resolved_relays = nip05_to_npub(str(nip05))
        if not resolved_pubkey or str(resolved_pubkey).lower() != str(receive_pubkey).lower():
            return {
                "receive_pubkey": receive_pubkey,
                "lookup_relays": relay_pool,
                "kind0_event_id": str(event.id),
                "nip05": str(nip05),
                "relays": [],
                "verified": False,
                "reason": "nip05_pubkey_mismatch",
                "resolved_pubkey": str(resolved_pubkey).lower() if resolved_pubkey else None,
            }

        return {
            "receive_pubkey": receive_pubkey,
            "lookup_relays": relay_pool,
            "kind0_event_id": str(event.id),
            "nip05": str(nip05),
            "relays": self._normalize_relays(resolved_relays),
            "verified": True,
        }

    async def _resolve_receive_relay_pool(
        self,
        receive_pubkey: str,
        *,
        transient_receive_key: bool = False,
    ) -> tuple[List[str], Dict[str, Any]]:
        """Combine the local home relay with a wallet's external inbox routes."""

        lookup_relays = self._normalize_relays(self._build_discovery_relays())
        try:
            inbox_resolution = await self.resolve_inbox_relays(
                receive_pubkey,
                lookup_relays=lookup_relays,
            )
        except Exception as exc:
            self.logger.warning(
                "op=resolve_receive_relays status=inbox_lookup_failed "
                "recipient=%s error=%s",
                receive_pubkey,
                exc,
            )
            inbox_resolution = {
                "recipient_pubkey": receive_pubkey,
                "lookup_relays": lookup_relays,
                "relays": [],
                "found": False,
                "reason": f"kind10050_lookup_failed: {type(exc).__name__}",
            }

        discovered_relays = self._normalize_relays(
            inbox_resolution.get("relays") or []
        )
        relay_source = "nip17-inbox" if discovered_relays else "home-relay"
        nip05_resolution = None
        if not discovered_relays and transient_receive_key:
            nip05_resolution = await self._resolve_receive_relays_from_kind0(
                receive_pubkey,
                lookup_relays=lookup_relays,
            )
            discovered_relays = self._normalize_relays(
                nip05_resolution.get("relays") or []
            )
            if discovered_relays:
                relay_source = "nip05-hint"

        relay_pool = self._normalize_relays(
            [self.home_relay] + discovered_relays
        )
        return relay_pool, {
            "source": relay_source,
            "inbox": inbox_resolution,
            "nip05": nip05_resolution,
        }

    @staticmethod
    def _net_transfer_denominations(amount: int, fee_ppk: int) -> tuple[list[int], int]:
        """Choose binary denominations giving an exact net credit after NUT-02 fees."""
        if amount <= 0 or fee_ppk < 0:
            raise ValueError("Invalid net transfer amount or fee")
        for count in range(1, 257):
            fee = (fee_ppk * count + 999) // 1000
            gross = amount + fee
            if gross.bit_count() <= count <= gross:
                parts = powers_of_2_sum(gross)
                while len(parts) < count:
                    largest = max(parts)
                    parts.remove(largest)
                    parts.extend([largest // 2, largest // 2])
                return parts, fee
        raise ValueError("Mint fee requires too many transfer proofs")

    async def quote_cash_funding(self, mint: str, amount: int, *, max_fee: int):
        """Quote a net sat amount from one keyset in the loaded Cash inventory."""
        from .funding import select
        quote, _ = await select(self, mint, "sat", amount, max_fee)
        return quote

    async def accept_cash_payment_with_change(
        self, journal, operation_id: str, token: str, *, mint: str,
        keyset: str, price: int, max_tender: int, max_fee: int, request_digest: str,
    ):
        """Split incoming sat proofs once. The payer covers the capped mint fee."""
        from .cash_split import accept
        return await accept(self, journal, operation_id, token, mint=mint,
                            keyset=keyset, price=price, max_tender=max_tender,
                            max_fee=max_fee, request_digest=request_digest)

    async def accept_clear_payment_with_change(
        self, journal, operation_id: str, token: str, *, mint: str, unit: str,
        keyset: str, price: int, max_tender: int, request_digest: str,
    ):
        """Accept a Clear overpayment or recover its original result with identical arguments."""
        from .clear_split import accept
        return await accept(self, journal, operation_id, token, mint=mint, unit=unit,
                            keyset=keyset, price=price, max_tender=max_tender,
                            request_digest=request_digest)

    async def quote_clear_funding(self, mint: str, unit: str, amount: int, *, max_fee: int):
        """Quote a net credit amount for one exact Clear mint and CMU."""
        from .funding import select
        quote, _ = await select(self, mint, self._normalize_clear_unit(unit), amount, max_fee)
        return quote

    async def send_recoverable_funding(self, journal, operation_id: str, quote,
                                       *, recipient: str, relay: str,
                                       before_reserve: Callable[[str], bool] | None = None) -> dict:
        """Fund one destination. Resume and reconcile through the shared sweep journal.

        Optional synchronous before_reserve(operation_id) must return True
        to commit a new reservation. Existing operations skip this guard.
        """
        from .outbox import submit
        return await submit(self, journal, operation_id, quote, recipient, relay, exact_amount=True,
                            before_reserve=before_reserve)

    async def quote_cash_sweep(self, mint: str) -> tuple[sweep.SweepLeg, ...]:
        """Plan full-keyset sends from the loaded Cash inventory of one mint."""
        return await sweep.plan(self, mint, "sat")

    async def quote_clear_sweep(self, mint: str, unit: str) -> tuple[sweep.SweepLeg, ...]:
        """Plan full-keyset sends for one exact Clear mint and CMU."""
        return await sweep.plan(self, mint, self._normalize_clear_unit(unit))

    async def send_sweep_leg(
        self, leg: sweep.SweepLeg, *, recipient: str, relay: str | None = None,
    ) -> Dict[str, Any]:
        """Submit one approved keyset once. Reconcile before any further send."""
        if not isinstance(leg, sweep.SweepLeg) or leg.blocked_reason or not recipient.strip():
            raise ValueError("A spendable sweep leg and recipient are required")
        if leg.unit == "sat":
            return await self.send_ecash_transfer(
                leg.recipient_amount, recipient, relay=relay, fee_quote=leg.fee_quote(),
                _sweep=leg,
            )
        return await self.send_clear_transfer(
            amount=leg.recipient_amount, recipient=recipient, relay=relay,
            mint=leg.mint, unit=leg.unit, _sweep=leg,
        )

    async def send_recoverable_sweep(self, journal, operation_id: str, leg: sweep.SweepLeg,
                                     *, recipient: str, relay: str,
                                     before_reserve: Callable[[str], bool] | None = None) -> dict:
        """Bind one stable operation ID to an approved sweep, recipient and relay.

        Optional synchronous before_reserve(operation_id) must return True
        to commit a new reservation. Existing operations skip this guard.
        """
        from .outbox import submit
        return await submit(self, journal, operation_id, leg, recipient, relay,
                            before_reserve=before_reserve)

    async def resume_sweep(self, journal, operation_id: str) -> dict:
        """Continue a saved export or publish the identical prepared event."""
        from .outbox import resume
        return await resume(self, journal, operation_id)

    async def reconcile_sweep(self, journal, operation_id: str, receiver) -> dict:
        """Match the intended receiver's persisted evidence to this exact transfer."""
        from .outbox import reconcile
        return await reconcile(self, journal, operation_id, receiver)

    async def quote_ecash_transfer(self, amount: int) -> Dict[str, Any]:
        """Read-only sender-paid fee quote using this wallet's loaded cash proofs."""
        amount = int(amount)
        if amount <= 0:
            raise ValueError("amount must be positive")
        by_keyset, totals = self._proofs_by_keyset()
        for key in sorted(totals, key=lambda candidate: totals[candidate]):
            mint = self.known_mints.get(key)
            if not mint:
                continue
            async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0)) as client:
                response = await client.get(f"{normalize_mint_url(mint)}/v1/keysets")
                response.raise_for_status()
                rows = response.json()['keysets']
            source = next((row for row in rows if row.get('id') == key), None)
            output = next((row for row in rows if row.get('active') is True
                           and str(row.get('unit') or 'sat').lower() == 'sat'), None)
            if not source or not output or str(source.get('unit') or 'sat').lower() != 'sat':
                continue
            source_fee = int(source.get('input_fee_ppk') or 0)
            output_fee = int(output.get('input_fee_ppk') or 0)
            if min(source_fee, output_fee) < 0:
                raise ValueError("Invalid mint fee")
            denominations, receiver_fee = self._net_transfer_denominations(amount, output_fee)
            gross = sum(denominations)
            selected_total = 0
            for count, proof in enumerate(sorted(by_keyset[key], key=lambda p: int(p.amount), reverse=True), 1):
                selected_total += int(proof.amount)
                sender_fee = self._input_fee_sats(source_fee, count)
                if selected_total >= gross + sender_fee:
                    return {'version': 1, 'recipient_amount': amount, 'token_amount': gross,
                            'receiver_fee': receiver_fee, 'sender_fee': sender_fee,
                            'total_fee': receiver_fee + sender_fee,
                            'total_amount': gross + sender_fee,
                            'mint': normalize_mint_url(mint), 'input_keyset': key,
                            'output_keyset': output['id'], 'input_fee_ppk': source_fee,
                            'output_fee_ppk': output_fee, 'denominations': denominations}
        raise ValueError("Insufficient balance in a single keyset including mint fees")

    async def send_ecash_transfer(
        self,
        amount: int,
        recipient: str,
        relay: str | None = None,
        comment: str = "funds transfer",
        nonce: str | None = None,
        direct: bool = False,
        expiration: int | None = None,
        payment_mode: str = "confirmed",
        tendered_amount: float | None = None,
        tendered_currency: str = "SAT",
        relay_hints: List[str] | None = None,
        fee_quote: Dict[str, Any] | None = None,
        _sweep: sweep.SweepLeg | None = None,
    ) -> Dict[str, Any]:
        """Send ecash to another Acorn via encrypted relay event.

        Direct/debug mode publishes sender-authored kind 7378. Default
        gift-wrapped mode publishes a NIP-59 kind 1059 outer event containing
        an inner Acorn kind 7378 transfer.
        """

        if int(amount) <= 0:
            raise ValueError("amount must be positive")
        if expiration is not None:
            expiration = int(expiration)
            if expiration <= int(time()):
                raise ValueError("expiration must be a future Unix timestamp")

        if relay:
            recipient_pubkey, recipient_relays = self._resolve_pubkey_and_relays(
                recipient
            )
            transfer_relays = self._normalize_relays([relay])
            relay_source = "explicit"
            inbox_resolution = None
        else:
            destination = await self._resolve_transfer_destination(
                recipient,
                relay_hints=relay_hints,
            )
            recipient_pubkey = destination["recipient_pubkey"]
            recipient_relays = destination["relays"]
            transfer_relays = destination["relays"]
            relay_source = destination["relay_source"]
            inbox_resolution = destination.get("inbox_resolution")
        if not transfer_relays:
            raise ValueError("No relay available for funds transfer")
        transfer_relays = await self._require_reachable_transfer_relays(
            transfer_relays
        )
        nonce = nonce or secrets.token_hex(16)

        payment_mode = str(payment_mode).strip().lower()
        if payment_mode not in {"confirmed", "continuity"}:
            raise ValueError("payment_mode must be 'confirmed' or 'continuity'")
        if fee_quote is not None and payment_mode != "confirmed":
            raise ValueError("Sender-paid fees require confirmed payment mode")
        if payment_mode == "continuity":
            token = await self.issue_continuity_token(
                int(amount),
                comment=comment,
                tendered_amount=tendered_amount,
                tendered_currency=tendered_currency,
            )
        else:
            token = await self.issue_token(
                int(amount),
                comment=comment,
                tendered_amount=tendered_amount,
                tendered_currency=tendered_currency,
                **({'fee_quote': fee_quote} if fee_quote is not None else {}),
                **({"_sweep": _sweep} if _sweep is not None else {}),
            )
        token_mint = str(decode_cashu_token(token).get_mints()[0])

        token_amount = int(decode_cashu_token(token).get_amount())

        payload = {
            "version": 1,
            "type": "cashu-token",
            "token": token,
            "mint": token_mint,
            "amount": token_amount,
            "unit": "sat",
            "comment": comment,
            "nonce": nonce,
            "payment_mode": payment_mode,
            "settlement": "provisional" if payment_mode == "continuity" else "mint-confirmed",
        }

        if fee_quote is not None:
            payload.update(fee_payer="sender", recipient_amount=int(amount),
                           receiver_fee=int(fee_quote["receiver_fee"]))

        async with self._client_pool(transfer_relays) as c:
            if direct:
                my_enc = NIP44Encrypt(self.k)
                encrypted_payload = my_enc.encrypt(json.dumps(payload), to_pub_k=recipient_pubkey)
                tags = [
                    ["p", recipient_pubkey],
                    ["protocol", "acorn-ecash-transfer"],
                    ["v", "1"],
                    ["mint", token_mint],
                    ["amount", str(token_amount)],
                    ["unit", "sat"],
                    ["nonce", nonce],
                ]
                if expiration is not None:
                    tags.append(["expiration", str(expiration)])
                n_msg = Event(
                    kind=ECASH_TRANSFER_KIND,
                    content=encrypted_payload,
                    pub_key=self.pubkey_hex,
                    tags=tags,
                )
                n_msg.sign(self.privkey_hex)
                transient_pubkey = None
            else:
                my_gift = KindOtherGiftWrap(
                    BasicKeySigner(self.k),
                    kind_gift_wrap=ECASH_TRANSFER_GIFT_WRAP_KIND,
                    preserve_rumour_kind=True,
                )
                inner_evt = Event(
                    kind=ECASH_TRANSFER_KIND,
                    content=json.dumps(payload),
                    pub_key=self.pubkey_hex,
                    tags=[
                        ["p", recipient_pubkey],
                        ["protocol", "acorn-ecash-transfer"],
                        ["v", "1"],
                    ],
                )
                n_msg, transient_key = await my_gift.wrap(
                    inner_evt,
                    to_pub_k=recipient_pubkey,
                    expiration=expiration,
                )
                transient_pubkey = transient_key.public_key_hex()
            c.publish(n_msg)
            await asyncio.sleep(0.2)

        return {
            "status": "OK",
            "kind": n_msg.kind,
            "transfer_kind": ECASH_TRANSFER_KIND,
            "gift_wrap_kind": ECASH_TRANSFER_GIFT_WRAP_KIND if not direct else None,
            "event_id": n_msg.id,
            "recipient_pubkey": recipient_pubkey,
            "relays": transfer_relays,
            "recipient_relays": recipient_relays,
            "relay_source": relay_source,
            "inbox_event_id": (
                inbox_resolution.get("event_id") if inbox_resolution else None
            ),
            "mode": "direct" if direct else "gift-wrapped",
            "transient_pubkey": transient_pubkey,
            "deletable_by_sender": bool(direct),
            "expiration": expiration,
            "amount": int(amount),
            **({"token_amount": token_amount, "fee_quote": fee_quote} if fee_quote is not None else {}),
            "unit": "sat",
            "mint": token_mint,
            "nonce": nonce,
            "payment_mode": payment_mode,
            "settlement": payload["settlement"],
        }

    async def _store_continuity_receipt(
        self,
        *,
        event_id: str,
        sender_pubkey: str,
        token: str,
        payload: Dict[str, Any],
        timestamp: int,
    ) -> Dict[str, Any]:
        """Persist an incoming token as pending without consulting its mint."""

        token_obj = decode_cashu_token(token)
        if (token_obj.unit or "sat") != "sat" or len(token_obj.get_mints()) != 1:
            raise ValueError("Cash receipts require one mint and sat-denominated proofs")
        token_amount = int(token_obj.get_amount())
        claimed_amount = int(payload.get("amount", token_amount))
        if token_amount <= 0 or claimed_amount != token_amount:
            raise ValueError("Continuity Payment amount does not match its proofs")

        sender_paid = payload.get("fee_payer") == "sender"
        if sender_paid:
            recipient_amount = int(payload.get("recipient_amount", 0))
            receiver_fee = int(payload.get("receiver_fee", -1))
            if recipient_amount <= 0 or receiver_fee < 0 or recipient_amount + receiver_fee != token_amount:
                raise ValueError("Invalid sender-paid receipt amounts")

        lock_acquired = False
        try:
            await self.acquire_lock()
            lock_acquired = True
            raw_receipts = await self.get_wallet_info(CONTINUITY_RECEIPTS_LABEL)
            try:
                receipts = json.loads(raw_receipts) if raw_receipts else []
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                raise RuntimeError("Continuity receipt journal is unreadable") from exc
            if not isinstance(receipts, list) or not all(
                isinstance(item, dict) for item in receipts
            ):
                raise RuntimeError("Continuity receipt journal has an invalid format")

            existing = next(
                (item for item in receipts if str(item.get("event_id")) == str(event_id)),
                None,
            )
            if existing is None:
                existing = {
                    "event_id": str(event_id),
                    "sender_pubkey": str(sender_pubkey),
                    "token": token,
                    "mint": str(token_obj.get_mints()[0]),
                    "amount": token_amount,
                    "unit": "sat",
                    "comment": str(payload.get("comment") or ""),
                    "nonce": payload.get("nonce"),
                    "payment_mode": str(payload.get("payment_mode") or "confirmed").lower(),
                    "settlement": str(payload.get("settlement") or "mint-confirmed"),
                    "timestamp": int(timestamp),
                    "status": "provisional",
                }
                if sender_paid:
                    existing.update(fee_payer="sender", recipient_amount=recipient_amount,
                                    receiver_fee=receiver_fee)
                receipts.append(existing)
                await self.set_wallet_info(
                    CONTINUITY_RECEIPTS_LABEL,
                    json.dumps(receipts, separators=(",", ":")),
                    verify=True,
                )
            return existing
        finally:
            if lock_acquired:
                await self.release_lock()

    async def get_continuity_receipts(
        self,
        *,
        include_tokens: bool = False,
        status: str | None = None,
    ) -> List[Dict[str, Any]]:
        """Return persisted pending receipts without changing wallet balance."""

        raw_receipts = await self.get_wallet_info(CONTINUITY_RECEIPTS_LABEL)
        if not raw_receipts:
            return []
        try:
            receipts = json.loads(raw_receipts)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Continuity receipt journal is unreadable") from exc
        if not isinstance(receipts, list) or not all(
            isinstance(item, dict) for item in receipts
        ):
            raise RuntimeError("Continuity receipt journal has an invalid format")

        visible_receipts: List[Dict[str, Any]] = []
        for receipt in receipts:
            receipt_status = str(receipt.get("status") or "provisional")
            if status is not None and receipt_status != str(status):
                continue
            visible = dict(receipt)
            if not include_tokens:
                visible.pop("token", None)
            visible_receipts.append(visible)
        return sorted(
            visible_receipts,
            key=lambda item: (int(item.get("timestamp") or 0), str(item.get("event_id") or "")),
            reverse=True,
        )

    async def abandon_continuity_receipt(
        self, event_id: str, *, confirm_amount: int, reason: str,
    ) -> Dict[str, Any]:
        """Abandon one provisional receipt without changing proofs or swap recovery."""
        if not re.fullmatch(r"[0-9a-f]{64}", event_id):
            raise ValueError("A full lowercase hexadecimal event ID is required")
        if type(confirm_amount) is not int or confirm_amount <= 0:
            raise ValueError("Confirm the exact positive receipt amount")
        reason = str(reason).strip()
        if not reason or len(reason) > 500:
            raise ValueError("An abandonment reason of 1–500 characters is required")
        await self.acquire_lock()
        try:
            # Read again under the wallet lock, after the user's confirmation.
            receipts = await self.get_continuity_receipts(include_tokens=True)
            matches = [r for r in receipts if str(r.get("event_id")) == event_id]
            if len(matches) != 1:
                raise RuntimeError("Receipt is missing or duplicated; nothing changed")
            receipt = matches[0]
            if int(receipt.get("amount") or 0) != confirm_amount:
                raise RuntimeError("Receipt amount changed; inspect it again")
            status = str(receipt.get("status") or "provisional")
            if status not in {"provisional", "abandoned"}:
                raise RuntimeError("Only provisional incoming receipts can be abandoned")
            if status == "provisional":
                receipt.pop("fee_deferral", None)
                receipt.update(
                    status="abandoned", token=None, abandoned_at=int(time()),
                    abandonment_reason=reason, previous_status="provisional",
                    abandoned_by=self.pubkey_hex,
                    last_error="Owner abandoned receipt; no credit, delivery or refund asserted.",
                )
                await self.set_wallet_info(
                    CONTINUITY_RECEIPTS_LABEL,
                    json.dumps(receipts, separators=(",", ":")), verify=True,
                )
            return {key: receipt.get(key) for key in (
                "event_id", "amount", "unit", "mint", "status",
                "abandoned_at", "abandonment_reason", "abandoned_by",
            )}
        finally:
            await self.release_lock()

    async def _update_continuity_receipt(
        self,
        event_id: str,
        **changes: Any,
    ) -> Dict[str, Any]:
        """Update one receipt using a fresh relay-backed journal read."""

        lock_acquired = False
        try:
            await self.acquire_lock()
            lock_acquired = True
            raw_receipts = await self.get_wallet_info(CONTINUITY_RECEIPTS_LABEL)
            try:
                receipts = json.loads(raw_receipts) if raw_receipts else []
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                raise RuntimeError("Continuity receipt journal is unreadable") from exc
            if not isinstance(receipts, list) or not all(
                isinstance(item, dict) for item in receipts
            ):
                raise RuntimeError("Continuity receipt journal has an invalid format")
            receipt = next(
                (item for item in receipts if str(item.get("event_id")) == str(event_id)),
                None,
            )
            if receipt is None:
                raise RuntimeError(f"Continuity receipt {event_id} was not found")
            if changes.get("status") in {"mint-confirmed", "terminal-error"}:
                receipt.pop("fee_deferral", None)
            receipt.update(changes)
            await self.set_wallet_info(
                CONTINUITY_RECEIPTS_LABEL,
                json.dumps(receipts, separators=(",", ":")),
                verify=True,
            )
            return dict(receipt)
        finally:
            if lock_acquired:
                await self.release_lock()

    async def _update_continuity_receipts_batch(
        self,
        event_ids: List[str],
        **changes: Any,
    ) -> List[Dict[str, Any]]:
        """Update several receipts through one verified journal replacement."""

        normalized_ids = {str(event_id) for event_id in event_ids if event_id}
        if not normalized_ids:
            return []

        lock_acquired = False
        try:
            await self.acquire_lock()
            lock_acquired = True
            raw_receipts = await self.get_wallet_info(CONTINUITY_RECEIPTS_LABEL)
            try:
                receipts = json.loads(raw_receipts) if raw_receipts else []
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                raise RuntimeError("Continuity receipt journal is unreadable") from exc
            if not isinstance(receipts, list) or not all(
                isinstance(item, dict) for item in receipts
            ):
                raise RuntimeError("Continuity receipt journal has an invalid format")

            updated: List[Dict[str, Any]] = []
            found_ids: set[str] = set()
            for receipt in receipts:
                event_id = str(receipt.get("event_id") or "")
                if event_id not in normalized_ids:
                    continue
                if "fee_deferral" in changes and (
                    (receipt.get("status") or "provisional") != "provisional"
                    or not receipt.get("token") or event_id in found_ids
                ):
                    raise RuntimeError("Receipt changed before fee deferral")
                if changes.get("status") == "mint-confirmed":
                    receipt.pop("fee_deferral", None)
                receipt.update(changes)
                found_ids.add(event_id)
                updated.append(dict(receipt))

            missing_ids = normalized_ids - found_ids
            if missing_ids:
                raise RuntimeError(
                    "Continuity receipt batch is incomplete; missing: "
                    + ", ".join(sorted(missing_ids))
                )

            await self.set_wallet_info(
                CONTINUITY_RECEIPTS_LABEL,
                json.dumps(receipts, separators=(",", ":")),
                verify=True,
            )
            return updated
        finally:
            if lock_acquired:
                await self.release_lock()

    @staticmethod
    def _continuity_token_details(receipt: Dict[str, Any]) -> Dict[str, Any]:
        """Parse one receipt token without changing wallet or relay state."""

        token = str(receipt.get("token") or "")
        token_mints: set[str] = set()
        proofs: List[Proof] = []
        if token.startswith("cashuB"):
            token_obj = TokenV4.deserialize(token)
            proofs = list(token_obj.proofs)
            token_unit = str(token_obj.unit or "sat").lower()
            if token_obj.mint:
                token_mints.add(normalize_mint_url(str(token_obj.mint)))
        elif token.startswith("cashuA"):
            token_obj = TokenV3.deserialize(token)
            token_unit = str(token_obj.unit or "sat").lower()
            for token_group in token_obj.token:
                proofs.extend(token_group.proofs)
                if token_group.mint:
                    token_mints.add(normalize_mint_url(str(token_group.mint)))
        else:
            raise ValueError("Not a valid cashu token format")

        if len(token_mints) != 1:
            raise ValueError("Cashu token must identify exactly one issuing mint")
        if not proofs:
            raise ValueError("Cashu token contains no proofs")

        amount = sum(int(proof.amount) for proof in proofs)
        claimed_amount = int(receipt.get("amount", amount))
        if amount <= 0 or claimed_amount != amount:
            raise ValueError("Continuity Payment amount does not match its proofs")
        receipt_unit = str(receipt.get("unit") or "sat").lower()
        if token_unit != "sat" or receipt_unit != token_unit:
            raise ValueError("Continuity token batch supports sat-denominated proofs only")
        return {
            "mint": next(iter(token_mints)),
            "proofs": proofs,
            "amount": amount,
            "unit": token_unit,
        }

    async def accept_continuity_token_batch(
        self,
        receipts: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Refresh same-mint receipt tokens through one mint swap and proof write."""

        if any(receipt.get("fee_payer") == "sender" for receipt in receipts):
            raise ValueError("Sender-paid receipts require individual settlement")

        if len(receipts) < 2:
            raise ValueError("A continuity token batch requires at least two receipts")

        mint: str | None = None
        incoming_proofs: List[Proof] = []
        receipt_amounts: Dict[str, int] = {}
        proof_identities: set[tuple[str, str]] = set()
        for receipt in receipts:
            event_id = str(receipt.get("event_id") or "")
            if not event_id:
                raise ValueError("Continuity receipt is missing its event id")
            details = self._continuity_token_details(receipt)
            receipt_mint = str(details["mint"])
            if mint is None:
                mint = receipt_mint
            elif receipt_mint != mint:
                raise ValueError("Continuity token batch contains multiple mints")
            receipt_amounts[event_id] = int(details["amount"])
            for proof in details["proofs"]:
                identity = (str(proof.id or ""), str(proof.secret))
                if identity in proof_identities:
                    raise ValueError("Continuity token batch contains duplicate proofs")
                proof_identities.add(identity)
                incoming_proofs.append(proof)

        if mint is None:
            raise ValueError("Continuity token batch has no issuing mint")

        lock_acquired = False
        try:
            await self.acquire_lock()
            lock_acquired = True
            await self._reconcile_spent_proofs_locked()
            for proof in incoming_proofs:
                self.known_mints[proof.id] = mint
            refreshed_proofs = await self.swap_proofs(incoming_proofs)
            if not refreshed_proofs:
                raise RuntimeError("Mint batch swap returned no refreshed proofs")
            incoming_amount = sum(int(proof.amount) for proof in incoming_proofs)
            refreshed_amount = sum(int(proof.amount) for proof in refreshed_proofs)
            mint_fee = incoming_amount - refreshed_amount
            if mint_fee < 0:
                raise RuntimeError(
                    "Mint batch swap returned more value than the incoming tokens"
                )
            for proof in refreshed_proofs:
                self.known_mints[proof.id] = mint
            await self.add_proofs_obj(refreshed_proofs, verify=True)
            await self._complete_pending_swap()
            self.proofs = self._deduplicate_proofs(
                [*self.proofs, *refreshed_proofs]
            )
            self.balance = sum(proof.amount for proof in self.proofs)
        except _FeeConsumesValue:
            raise
        except (ValueError, TypeError, RuntimeError, httpx.HTTPError) as exc:
            self.logger.error(
                "op=accept_continuity_token_batch status=failed receipts=%s error=%s",
                len(receipts),
                exc,
            )
            raise RuntimeError(
                f"Unable to accept continuity token batch safely: {exc}"
            ) from exc
        finally:
            if lock_acquired:
                await self.release_lock()

        gross_receipt_amounts = dict(receipt_amounts)
        receipt_fees = {event_id: 0 for event_id in receipt_amounts}
        remaining_fee = mint_fee
        # A batch swap has one aggregate input fee. Attribute it
        # deterministically to the largest receipts first so per-receipt
        # credits and history add up exactly to the refreshed proofs.
        for event_id, gross_amount in sorted(
            gross_receipt_amounts.items(),
            key=lambda item: (-item[1], item[0]),
        ):
            fee_share = min(int(gross_amount), remaining_fee)
            receipt_fees[event_id] = fee_share
            receipt_amounts[event_id] = int(gross_amount) - fee_share
            remaining_fee -= fee_share
            if remaining_fee == 0:
                break
        if remaining_fee:
            raise RuntimeError("Mint batch fee could not be allocated to receipts")

        total_amount = sum(receipt_amounts.values())
        self.logger.info(
            "op=accept_continuity_token_batch status=success receipts=%s "
            "amount=%s mint_fee=%s mint=%s",
            len(receipts),
            total_amount,
            mint_fee,
            mint,
        )
        return {
            "status": "OK",
            "mint": mint,
            "receipt_count": len(receipts),
            "amount": total_amount,
            "receipt_amounts": receipt_amounts,
            "receipt_fees": receipt_fees,
            "mint_fee": mint_fee,
            "proof_count": len(refreshed_proofs),
        }

    @staticmethod
    def _token_already_spent_error(error: object) -> bool:
        """Return whether a mint conclusively rejected a bearer token as spent."""

        cause = error
        seen = set()
        while isinstance(cause, BaseException) and id(cause) not in seen:
            seen.add(id(cause))
            if isinstance(cause, SwapRejectedCleanupError):
                return False
            cause = cause.__cause__ or cause.__context__
        normalized = str(error or "").lower()
        return "token already spent" in normalized or (
            "11001" in normalized and "spent" in normalized
        )

    async def _record_terminal_continuity_error(
        self,
        receipt: Dict[str, Any],
        reason: str,
    ) -> Dict[str, Any]:
        """Journal one non-credit receipt failure and retire its bearer token."""

        event_id = str(receipt.get("event_id") or "")
        amount = int(receipt.get("amount") or 0)
        marker = f"cashu-receipt-error:{event_id}"
        success_marker = f"cashu-receipt:{event_id}"
        history = await self.get_tx_history()
        if any(
            str(entry.get("description_hash") or "") == success_marker
            for entry in history
            if isinstance(entry, dict)
        ):
            await self._update_continuity_receipt(
                event_id,
                status="mint-confirmed",
                token=None,
                last_error=None,
            )
            return {
                "event_id": event_id,
                "amount": amount,
                "reason": "transfer was already credited",
                "status": "already-confirmed",
            }
        if not any(
            str(entry.get("description_hash") or "") == marker
            for entry in history
            if isinstance(entry, dict)
        ):
            await self.add_tx_history(
                tx_type="X",
                amount=amount,
                comment=(
                    "Incoming funds were not credited: the issuing mint reports "
                    f"the token was already spent. Event {event_id[:12]}."
                ),
                tendered_amount=amount,
                tendered_currency=str(receipt.get("unit") or "sat").upper(),
                description_hash=marker,
            )
        await self._update_continuity_receipt(
            event_id,
            status="terminal-error",
            terminal_at=int(time()),
            token=None,
            last_error=reason,
        )
        return {
            "event_id": event_id,
            "amount": amount,
            "reason": reason,
            "status": "terminal-error",
        }

    async def _record_incoming_transfer_error(
        self,
        *,
        event_id: str,
        sender_pubkey: str,
        timestamp: int,
        reason: object,
    ) -> Dict[str, Any]:
        """Journal one malformed incoming transfer before advancing its cursor."""

        normalized_reason = " ".join(str(reason or "unknown processing error").split())
        if len(normalized_reason) > 240:
            normalized_reason = normalized_reason[:237] + "..."
        marker = f"cashu-transfer-error:{event_id}"
        history = await self.get_tx_history()
        if not any(
            str(entry.get("description_hash") or "") == marker
            for entry in history
            if isinstance(entry, dict)
        ):
            await self.add_tx_history(
                tx_type="X",
                amount=0,
                comment=(
                    "Incoming funds transfer was malformed and was skipped. "
                    f"Event {str(event_id)[:12]}. Error: {normalized_reason}"
                ),
                tendered_amount=0,
                tendered_currency="SAT",
                description_hash=marker,
            )
        return {
            "event_id": str(event_id),
            "sender_pubkey": str(sender_pubkey),
            "timestamp": int(timestamp),
            "reason": normalized_reason,
            "status": "terminal-error",
            "error_logged": True,
        }

    async def _fee_deferred_receipts(
        self,
        receipts: List[Dict[str, Any]],
        error: _FeeConsumesValue | None = None,
    ) -> List[Dict[str, Any]]:
        """Defer only this exact group. A new compatible transfer can share a fee."""
        ids = [str(row.get("event_id") or "") for row in receipts]
        if not all(ids) or len(set(ids)) != len(ids):
            return []
        # Keep dedicated recovery operations on their existing retry path.
        if any(not row.get("amount") or str(row.get("nonce")).startswith("sweep-v1-")
               for row in receipts):
            return []
        group = hashlib.sha256(json.dumps(sorted(ids)).encode()).hexdigest()
        now = int(time())
        if error is None:
            marker = receipts[0].get("fee_deferral")
            if (not isinstance(marker, dict) or marker.get("group") != group
                    or type(marker.get("retry_at")) is not int
                    or not now < marker["retry_at"] <= now + _FEE_RECHECK_SECONDS
                    or type(marker.get("input_fee")) is not int
                    or marker["input_fee"] < sum(int(row["amount"]) for row in receipts)
                    or any(row.get("fee_deferral") != marker for row in receipts)):
                return []
        else:
            marker = {"group": group, "retry_at": now + _FEE_RECHECK_SECONDS, "input_fee": error.fee}
            try:
                await self._update_continuity_receipts_batch(ids, fee_deferral=marker)
            except Exception as exc:
                self.logger.warning("op=fee_deferral status=pending error_type=%s", type(exc).__name__)
                return []
        return [
            {"event_id": event_id, "amount": int(row["amount"]),
             "reason": "input_fee_consumes_value", "retry_at": marker["retry_at"],
             "group_input_fee": marker["input_fee"]}
            for event_id, row in zip(ids, receipts)
        ]

    async def reconcile_continuity_receipts(self) -> Dict[str, Any]:
        """Finalize provisional receipts. Fee-deferred sats remain provisional.

        Deferred groups have no positive swap output at the last fee check.
        Report them separately from pending retries and never count them as credit.
        """

        receipts = await self.get_continuity_receipts(
            include_tokens=True,
            status="provisional",
        )
        confirmed: List[Dict[str, Any]] = []
        pending: List[Dict[str, Any]] = []
        terminal_errors: List[Dict[str, Any]] = []
        already_confirmed: List[Dict[str, Any]] = []
        processed_event_ids: set[str] = set()

        deferred: List[Dict[str, Any]] = []
        # Gateway transfers normally arrive as several independently journaled
        # tokens from one application mint. Refresh each same-mint group with a
        # single swap, then replace the receipt journal once. A connectivity or
        # relay-persistence failure leaves the entire group pending. Only a
        # conclusive spent-token rejection falls back to the per-receipt path so
        # the offending transfer can be isolated without blocking valid ones.
        batch_groups: Dict[str, List[Dict[str, Any]]] = {}
        for receipt in receipts:
            # Keep prepaid redemption fees attached to their own transfer. The
            # legacy batch allocation can charge one receipt for other tokens.
            if receipt.get("fee_payer") == "sender":
                continue
            try:
                details = self._continuity_token_details(receipt)
            except Exception:
                # Classification is opportunistic. The established individual
                # path below owns detailed validation and error handling.
                continue
            batch_groups.setdefault(str(details["mint"]), []).append(receipt)

        eligible_ids = {
            str(row.get("event_id") or "")
            for group in batch_groups.values() for row in group
        }
        for mint, batch_receipts in batch_groups.items():
            if any(row.get("fee_deferral") for row in batch_receipts):
                waiting = await self._fee_deferred_receipts(batch_receipts)
                if waiting:
                    deferred.extend(waiting)
                    processed_event_ids.update(row["event_id"] for row in waiting)
                    continue
            if len(batch_receipts) < 2:
                continue
            batch_event_ids = [
                str(receipt.get("event_id") or "")
                for receipt in batch_receipts
            ]
            try:
                batch_result = await self.accept_continuity_token_batch(batch_receipts)
                confirmed_at = int(time())
                await self._update_continuity_receipts_batch(
                    batch_event_ids,
                    status="mint-confirmed",
                    confirmed_at=confirmed_at,
                    token=None,
                    last_error=None,
                    batch_mint=mint,
                    batch_receipt_count=len(batch_receipts),
                )
            except Exception as exc:
                if isinstance(exc, _FeeConsumesValue):
                    waiting = await self._fee_deferred_receipts(batch_receipts, exc)
                    if waiting:
                        deferred.extend(waiting)
                        processed_event_ids.update(row["event_id"] for row in waiting)
                        continue
                reason = str(exc).strip()
                if self._token_already_spent_error(exc):
                    self.logger.warning(
                        "op=reconcile_continuity_receipts_batch "
                        "status=fallback_individual mint=%s receipts=%s error=%s",
                        mint,
                        len(batch_receipts),
                        reason,
                    )
                    continue
                self.logger.warning(
                    "op=reconcile_continuity_receipts_batch status=pending "
                    "mint=%s receipts=%s error=%s",
                    mint,
                    len(batch_receipts),
                    reason,
                )
                for receipt in batch_receipts:
                    event_id = str(receipt.get("event_id") or "")
                    processed_event_ids.add(event_id)
                    pending.append({
                        "event_id": event_id,
                        "amount": int(receipt.get("amount") or 0),
                        "reason": reason,
                    })
                continue

            receipt_amounts = batch_result.get("receipt_amounts", {})
            receipt_fees = batch_result.get("receipt_fees", {})
            for receipt in batch_receipts:
                event_id = str(receipt.get("event_id") or "")
                amount = int(receipt_amounts.get(event_id, receipt.get("amount") or 0))
                mint_fee = int(receipt_fees.get(event_id, 0))
                payment_mode = str(receipt.get("payment_mode") or "continuity").lower()
                if payment_mode == "continuity":
                    history_comment = (
                        "continuity payment confirmed: "
                        + str(receipt.get("comment") or "incoming payment")
                    )
                else:
                    sender_pubkey = str(receipt.get("sender_pubkey") or "")
                    history_comment = (
                        f"funds transfer received from {sender_pubkey[:12]}: "
                        + str(receipt.get("comment") or "incoming payment")
                    )
                try:
                    await self.add_tx_history(
                        tx_type="C",
                        amount=amount,
                        comment=history_comment,
                        tendered_amount=receipt.get("recipient_amount", receipt.get("amount")),
                        tendered_currency=str(receipt.get("unit") or "sat").upper(),
                        fees=mint_fee,
                        description_hash=f"cashu-receipt:{event_id}",
                    )
                except Exception as history_exc:
                    self.logger.error(
                        "op=reconcile_continuity_receipts_batch "
                        "status=tx_history_failed event_id=%s error=%s",
                        event_id,
                        history_exc,
                    )
                processed_event_ids.add(event_id)
                confirmed.append({
                    "event_id": event_id,
                    "amount": amount,
                    "message": (
                        f"Successfully accepted {amount} sats in a batch of "
                        f"{len(batch_receipts)} transfers"
                    ),
                    "batch": True,
                    "mint": mint,
                })
            self.logger.info(
                "op=reconcile_continuity_receipts_batch status=success "
                "mint=%s receipts=%s amount=%s",
                mint,
                len(batch_receipts),
                int(batch_result.get("amount", 0)),
            )

        for receipt in receipts:
            event_id = str(receipt.get("event_id") or "")
            if event_id in processed_event_ids:
                continue
            token = str(receipt.get("token") or "")
            if not event_id or not token:
                pending.append({
                    "event_id": event_id,
                    "amount": int(receipt.get("amount") or 0),
                    "reason": "receipt is missing its bearer token",
                })
                continue
            try:
                payment_mode = str(receipt.get("payment_mode") or "continuity").lower()
                if payment_mode == "continuity":
                    history_comment = (
                        "continuity payment confirmed: "
                        + str(receipt.get("comment") or "incoming payment")
                    )
                else:
                    sender_pubkey = str(receipt.get("sender_pubkey") or "")
                    history_comment = (
                        f"funds transfer received from {sender_pubkey[:12]}: "
                        + str(receipt.get("comment") or "incoming payment")
                    )
                message, amount = await self.accept_token(
                    cashu_token=token,
                    comment=history_comment,
                    tendered_amount=receipt.get("recipient_amount", receipt.get("amount")),
                    tendered_currency=str(receipt.get("unit") or "sat").upper(),
                )
                await self._update_continuity_receipt(
                    event_id,
                    status="mint-confirmed",
                    confirmed_at=int(time()),
                    **({"confirmed_amount": int(amount)}
                       if str(receipt.get("nonce")).startswith("sweep-v1-") else {}),
                    token=None,
                    last_error=None,
                )
                confirmed.append({
                    "event_id": event_id,
                    "amount": int(amount),
                    "message": str(message),
                })
            except Exception as exc:
                if isinstance(exc, _FeeConsumesValue) and event_id in eligible_ids:
                    waiting = await self._fee_deferred_receipts([receipt], exc)
                    if waiting:
                        deferred.extend(waiting)
                        continue
                reason = str(exc).strip()
                if self._token_already_spent_error(exc):
                    try:
                        terminal_error = await self._record_terminal_continuity_error(
                            receipt,
                            reason,
                        )
                    except Exception as journal_exc:
                        journal_reason = (
                            "token is already spent, but terminal error journaling "
                            f"failed: {journal_exc}"
                        )
                        self.logger.warning(
                            "op=reconcile_continuity_receipt status=pending "
                            "event_id=%s error=%s",
                            event_id,
                            journal_reason,
                        )
                        pending.append({
                            "event_id": event_id,
                            "amount": int(receipt.get("amount") or 0),
                            "reason": journal_reason,
                        })
                    else:
                        if terminal_error.get("status") == "already-confirmed":
                            already_confirmed.append(terminal_error)
                            self.logger.info(
                                "op=reconcile_continuity_receipt "
                                "status=already_confirmed event_id=%s",
                                event_id,
                            )
                        else:
                            self.logger.error(
                                "op=reconcile_continuity_receipt status=terminal_error "
                                "event_id=%s amount=%s reason=token_already_spent",
                                event_id,
                                terminal_error["amount"],
                            )
                            terminal_errors.append(terminal_error)
                    continue
                self.logger.warning(
                    "op=reconcile_continuity_receipt status=pending event_id=%s error=%s",
                    event_id,
                    reason,
                )
                pending.append({
                    "event_id": event_id,
                    "amount": int(receipt.get("amount") or 0),
                    "reason": reason,
                })

        return {
            "status": "OK" if not pending and not terminal_errors and not deferred else "PARTIAL",
            "examined_count": len(receipts),
            "deferred": deferred,
            "deferred_count": len(deferred),
            "deferred_amount": sum(item["amount"] for item in deferred),
            "confirmed": confirmed,
            "confirmed_count": len(confirmed),
            "confirmed_amount": sum(item["amount"] for item in confirmed),
            "already_confirmed": already_confirmed,
            "already_confirmed_count": len(already_confirmed),
            "pending": pending,
            "pending_count": len(pending),
            "pending_amount": sum(item["amount"] for item in pending),
            "terminal_errors": terminal_errors,
            "terminal_error_count": len(terminal_errors),
            "terminal_error_amount": sum(item["amount"] for item in terminal_errors),
        }

    async def _store_clear_receipt(
        self,
        *,
        event_id: str,
        sender_pubkey: str,
        token: str,
        payload: Dict[str, Any],
        timestamp: int,
        outer_kind: int,
        inner_kind: int,
    ) -> Dict[str, Any]:
        """Persist an incoming Clear token separately from sats proof state."""

        token_obj = decode_cashu_token(token)
        token_amount = int(token_obj.get_amount())
        claimed_amount = int(payload.get("amount", token_amount))
        if token_amount <= 0 or claimed_amount != token_amount:
            raise ValueError("Clear transfer amount does not match its proofs")
        token_mints = sorted(str(mint).rstrip("/") for mint in token_obj.get_mints())
        if len(token_mints) != 1:
            raise ValueError("Clear transfer must contain exactly one mint")
        token_unit = str(token_obj.unit or payload.get("unit") or "").strip()
        payload_unit = str(payload.get("unit") or token_unit).strip()
        if not token_unit or payload_unit != token_unit:
            raise ValueError("Clear transfer unit does not match its token")
        keyset_ids = sorted(str(keyset) for keyset in token_obj.get_keysets())
        payload_keyset_ids = payload.get("keyset_ids")
        if payload_keyset_ids is not None:
            supplied = sorted(str(keyset) for keyset in payload_keyset_ids)
            if supplied != keyset_ids:
                raise ValueError("Clear transfer keyset_ids do not match its token")

        lock_acquired = False
        try:
            await self.acquire_lock()
            lock_acquired = True
            read = self._clear_journal_read()
            raw_receipts = await self.get_wallet_info(CLEAR_RECEIPTS_LABEL, **read)
            try:
                receipts = json.loads(raw_receipts) if raw_receipts else []
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                raise RuntimeError("Clear receipt journal is unreadable") from exc
            if not isinstance(receipts, list) or not all(
                isinstance(item, dict) for item in receipts
            ):
                raise RuntimeError("Clear receipt journal has an invalid format")

            existing = next(
                (item for item in receipts if str(item.get("event_id")) == str(event_id)),
                None,
            )
            if existing is None:
                existing = {
                    "event_id": str(event_id),
                    "sender_pubkey": str(sender_pubkey),
                    "token": token,
                    "mint": token_mints[0],
                    "amount": token_amount,
                    "unit": token_unit,
                    "keyset_ids": keyset_ids,
                    "comment": str(payload.get("comment") or payload.get("memo") or ""),
                    "payment_request_id": payload.get("payment_request_id"),
                    "nonce": payload.get("nonce"),
                    "timestamp": int(timestamp),
                    "status": "pending",
                    "outer_kind": int(outer_kind),
                    "inner_kind": int(inner_kind),
                    "protocol": (
                        "cashu-nut18-nip17"
                        if int(inner_kind) == 14
                        else "clear-token-transfer"
                    ),
                }
                receipts.append(existing)
                value = json.dumps(receipts, separators=(",", ":"))
                verified = await self._write_clear_journal(CLEAR_RECEIPTS_LABEL, value, read)
                connection = current_connection(self)
                if verified and connection and outer_kind == 0 and self._lock_depth > 1:
                    # Only the immediately following accept on this task and lease
                    # can use the just-decrypted, canonical pending journal.
                    connection.staged_receipt = (
                        event_id, asyncio.current_task(), self._lock_token, connection.socket,
                        monotonic(), value, read,
                    )
            return existing
        finally:
            if lock_acquired:
                await self.release_lock()

    @staticmethod
    async def check_token_status(
        cashu_token: str, *, fetch_states: Callable[[str, list[str]], Awaitable[dict]]
    ) -> str:
        """Read NUT-07 status without staging a receipt or touching wallet state.

        The caller enforces its mint trust and network policy. fetch_states receives
        an untrusted mint base and public Ys only, and returns the JSON response.
        UNSPENT is not a signature check or a reservation. Invalid responses raise.
        """
        token = decode_cashu_token(cashu_token)
        mints = token.get_mints()
        proofs = token.get_proofs()
        if (len(mints) != 1 or not 1 <= len(proofs) <= 4096
                or any(not group.mint or not group.proofs for group in token.token)
                or any(not p.secret or p.amount <= 0 for p in proofs)):
            raise ValueError("Expected a single-mint token with valid proofs")
        ys = [Acorn._canonical_proof_y(proof) for proof in proofs]
        expected = set(ys)
        if len(expected) != len(ys):
            raise ValueError("Duplicate token proof")
        payload = await fetch_states(mints[0].rstrip("/"), ys)
        rows = payload.get("states") if isinstance(payload, dict) else None
        if not isinstance(rows, list) or len(rows) != len(expected):
            raise ValueError("Incomplete mint proof states")
        states = set()
        for row in rows:
            if (not isinstance(row, dict) or not isinstance(row.get("Y"), str)
                    or row["Y"] not in expected
                    or row.get("state") not in ("SPENT", "PENDING", "UNSPENT")):
                raise ValueError("Invalid mint proof states")
            expected.remove(row["Y"])
            states.add(row["state"])
        if "PENDING" in states:
            return "PENDING"
        if len(states) > 1:
            return "PARTIALLY_SPENT"
        return states.pop()

    @staticmethod
    def _pasted_clear_event_id(token: str) -> str:
        return hashlib.sha256(
            b"safebox-pasted-clear-token-v1\x00" + token.encode("utf-8")
        ).hexdigest()

    async def get_pasted_clear_receipt(self, cashu_token: str) -> dict | None:
        """Look up an existing pasted receipt without creating one or exposing tokens."""
        event_id = self._pasted_clear_event_id(normalize_cashu_token(cashu_token))
        return next((row for row in await self.get_clear_receipts()
                     if row["event_id"] == event_id), None)

    async def stage_pasted_clear_token(
        self,
        cashu_token: str,
    ) -> Dict[str, Any]:
        """Validate and journal a pasted Clear token before acceptance."""

        token = normalize_cashu_token(cashu_token)
        if len(token) > 128 * 1024:
            raise ValueError("Clear token is too large")

        token_obj = decode_cashu_token(token)
        proofs = token_obj.get_proofs()
        if not proofs or len(proofs) > 4096:
            raise ValueError("Clear token must contain a bounded, non-empty proof set")
        amount = int(token_obj.get_amount())
        if amount <= 0:
            raise ValueError("Clear token amount must be greater than zero")

        token_mints = {
            normalize_mint_url(str(candidate))
            for candidate in token_obj.get_mints()
        }
        if len(token_mints) != 1:
            raise ValueError("Clear token must contain exactly one mint")
        mint = next(iter(token_mints))

        unit = self._normalize_clear_unit(token_obj.unit)

        event_id = self._pasted_clear_event_id(token)
        return await self._store_clear_receipt(
            event_id=event_id,
            sender_pubkey="",
            token=token,
            payload={
                "type": "clear-token",
                "amount": amount,
                "unit": unit,
                "keyset_ids": sorted(str(keyset) for keyset in token_obj.get_keysets()),
                "comment": str(token_obj.memo or "Pasted Clear token"),
            },
            timestamp=int(time()),
            outer_kind=0,
            inner_kind=CLEAR_TRANSFER_KIND,
        )

    @staticmethod
    def _nut18_message_payload(content: str) -> Dict[str, Any] | None:
        """Recognize NUT-18 structure, without validating or accepting value.

        A malformed payment must not become a chat message merely because
        proof validation fails. Ordinary text and unrelated JSON remain DMs.
        """
        try:
            payment = json.loads(content)
        except (json.JSONDecodeError, TypeError):
            return None
        if isinstance(payment, dict) and {"mint", "unit", "proofs"}.issubset(payment):
            return payment
        return None

    def _clear_payload_from_nut18_message(
        self,
        content: str,
    ) -> Dict[str, Any] | None:
        """Adapt a standard NUT-18 NIP-17 payload to the Clear receipt model."""

        payment = self._nut18_message_payload(content)
        if payment is None:
            return None
        raw_proofs = payment.get("proofs")
        if not isinstance(raw_proofs, list) or not raw_proofs or len(raw_proofs) > 4096:
            raise MalformedIncomingTransfer(
                "NUT-18 payment payload must contain a bounded, non-empty proof array"
            )
        try:
            proofs = [Proof.model_validate(proof) for proof in raw_proofs]
        except Exception as exc:
            raise MalformedIncomingTransfer(
                "NUT-18 payment payload contains an invalid proof"
            ) from exc
        mint = normalize_mint_url(payment.get("mint"))
        unit = self._normalize_clear_unit(payment.get("unit"))
        token = encode_cashu_token(TokenV3(
            token=[TokenV3Token(mint=mint, proofs=proofs)],
            memo=str(payment.get("memo") or ""),
            unit=unit,
        ))
        return {
            "version": 1,
            "type": "clear-token",
            "token": token,
            "mint": mint,
            "unit": unit,
            "amount": sum(int(proof.amount) for proof in proofs),
            "keyset_ids": sorted({str(proof.id) for proof in proofs}),
            "comment": str(payment.get("memo") or ""),
            "payment_request_id": (
                str(payment.get("id")).strip() if payment.get("id") is not None else None
            ),
        }

    async def get_clear_receipts(
        self,
        *,
        include_tokens: bool = False,
        include_deleted: bool = False,
        status: str | None = None,
    ) -> List[Dict[str, Any]]:
        """Return persisted Clear receipts without changing wallet balance."""

        raw_receipts = await self.get_wallet_info(CLEAR_RECEIPTS_LABEL)
        if not raw_receipts:
            return []
        try:
            receipts = json.loads(raw_receipts)
        except (ValueError, TypeError, json.JSONDecodeError) as exc:
            raise RuntimeError("Clear receipt journal is unreadable") from exc
        if not isinstance(receipts, list) or not all(
            isinstance(item, dict) for item in receipts
        ):
            raise RuntimeError("Clear receipt journal has an invalid format")

        visible_receipts: List[Dict[str, Any]] = []
        for receipt in receipts:
            receipt_status = str(receipt.get("status") or "pending")
            if receipt_status == "deleted" and not include_deleted:
                continue
            if status is not None and receipt_status != str(status):
                continue
            visible = dict(receipt)
            if not include_tokens:
                visible.pop("token", None)
            visible_receipts.append(visible)
        return sorted(
            visible_receipts,
            key=lambda item: (
                int(item.get("timestamp") or 0),
                str(item.get("event_id") or ""),
            ),
            reverse=True,
        )

    async def delete_pending_clear_receipt(self, event_id: str) -> Dict[str, Any]:
        """Erase a pending Clear bearer token while retaining a rescan tombstone."""

        normalized_id = self._normalize_clear_event_ids(
            [event_id],
            field="event_id",
        )[0]
        lock_acquired = False
        try:
            await self.acquire_lock()
            lock_acquired = True
            raw_receipts = await self.get_wallet_info(CLEAR_RECEIPTS_LABEL)
            try:
                receipts = json.loads(raw_receipts) if raw_receipts else []
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                raise RuntimeError("Clear receipt journal is unreadable") from exc
            if not isinstance(receipts, list) or not all(
                isinstance(item, dict) for item in receipts
            ):
                raise RuntimeError("Clear receipt journal has an invalid format")

            receipt_index = next(
                (
                    index
                    for index, item in enumerate(receipts)
                    if str(item.get("event_id") or "").lower() == normalized_id
                ),
                None,
            )
            if receipt_index is None:
                raise ValueError("Pending Clear receipt was not found")

            receipt = receipts[receipt_index]
            if str(receipt.get("status") or "pending") != "pending":
                raise ValueError("Only pending Clear receipts can be deleted")

            receipts[receipt_index] = {
                "event_id": normalized_id,
                "status": "deleted",
                "deleted_at": int(datetime.now().timestamp()),
            }
            await self.set_wallet_info(
                CLEAR_RECEIPTS_LABEL,
                json.dumps(receipts, separators=(",", ":")),
                verify=True,
            )
            return {
                "status": "OK",
                "event_id": normalized_id,
                "deleted": True,
            }
        finally:
            if lock_acquired:
                await self.release_lock()

    async def accept_pending_clear_receipt(
        self, event_id: str, *,
        background_fetch_states: Callable[[str, list[str]], Awaitable[dict]] | None = None,
    ) -> Dict[str, Any]:
        """Refresh one pending Clear transfer into spendable Clear proof state.

        A polling worker may supply a network-policy enforcing NUT-07 fetcher.
        It must retry pending results on later passes. Interactive callers keep
        the full relay visibility wait.
        """
        background = background_fetch_states is not None

        normalized_id = self._normalize_clear_event_ids(
            [event_id],
            field="event_id",
        )[0]
        lock_acquired = False
        resources = contextlib.AsyncExitStack()
        try:
            await self.acquire_lock()
            lock_acquired = True
            connection = current_connection(self)
            staged = connection.take_receipt(normalized_id) if connection else None
            if staged is None:
                read = self._clear_journal_read()
                raw_receipts = await measure("receipt_read", self.get_wallet_info(CLEAR_RECEIPTS_LABEL, **read))
            else:
                raw_receipts, read = staged
            try:
                receipts = json.loads(raw_receipts) if raw_receipts else []
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                raise RuntimeError("Clear receipt journal is unreadable") from exc
            if not isinstance(receipts, list) or not all(
                isinstance(item, dict) for item in receipts
            ):
                raise RuntimeError("Clear receipt journal has an invalid format")

            receipt_index = next(
                (
                    index
                    for index, item in enumerate(receipts)
                    if str(item.get("event_id") or "").lower() == normalized_id
                ),
                None,
            )
            if receipt_index is None:
                raise ValueError("Pending Clear receipt was not found")

            receipt = receipts[receipt_index]
            receipt_status = str(receipt.get("status") or "pending")
            if receipt_status == "accepted":
                return {
                    "status": "OK",
                    "event_id": normalized_id,
                    "accepted": True,
                    "already_accepted": True,
                    "amount": int(receipt.get("amount") or 0),
                    "mint": str(receipt.get("mint") or ""),
                    "unit": str(receipt.get("unit") or ""),
                    "proof_event_ids": list(receipt.get("proof_event_ids") or []),
                }
            if receipt_status != "pending":
                raise ValueError("Only pending Clear receipts can be accepted")

            token = str(receipt.get("token") or "")
            if not token:
                raise RuntimeError("Pending Clear receipt has no bearer token")
            token_obj = decode_cashu_token(token)
            mint = normalize_mint_url(str(receipt.get("mint") or ""))
            unit = self._normalize_clear_unit(receipt.get("unit"))
            token_mints = {
                normalize_mint_url(str(candidate))
                for candidate in token_obj.get_mints()
            }
            if token_mints != {mint}:
                raise ValueError("Clear receipt mint does not match its token")
            if self._normalize_clear_unit(token_obj.unit) != unit:
                raise ValueError("Clear receipt unit does not match its token")
            incoming_proofs = token_obj.get_proofs()
            amount = int(token_obj.get_amount())
            if amount <= 0 or amount != int(receipt.get("amount") or 0):
                raise ValueError("Clear receipt amount does not match its token")

            # Keep mint lookups scoped to a validated, pending receipt.
            lookup = None
            if current_connection(self) and getattr(self, "_lock_token", None):
                lookup = await resources.enter_async_context(
                    withdrawal_mint.prefetch_keysets(self, mint, unit)
                )
            snapshot_records = await measure("load_clear", self._load_clear_proof_state())
            proof_records = [
                record
                for record in snapshot_records
                if normalized_id in record["state"].source_receipts
            ]
            if proof_records:
                refreshed_proofs, proof_event_ids = (
                    self._clear_receipt_proofs_from_records(
                        proof_records,
                        mint=mint,
                        unit=unit,
                    )
                )
            else:
                if background_fetch_states is not None:
                    try:
                        state = await self.check_token_status(
                            token, fetch_states=background_fetch_states
                        )
                    except Exception:
                        # Optional check unavailable. Keep normal mint validation.
                        state = None
                    if state in {"SPENT", "PARTIALLY_SPENT", "PENDING"}:
                        # Spent inputs may be OUR interrupted swap. Let swap_proofs
                        # restore or clean up any durable intent before deferring.
                        if not await self._load_pending_swaps():
                            return {"accepted": False, "status": "pending",
                                    "event_id": normalized_id, "token_status": state}
                for proof in incoming_proofs:
                    self.known_mints[str(proof.id)] = mint
                try:
                    refreshed_proofs = await measure("refresh_proofs", self.swap_proofs(
                        incoming_proofs,
                        mint_base=mint,
                        unit=unit,
                    ))
                except RuntimeError as exc:
                    if background and isinstance(exc, AmbiguousSwapError):
                        raise
                    if not self._clear_swap_reports_spent_inputs(exc):
                        raise
                    if not background:
                        self.logger.warning(
                            "op=accept_pending_clear_receipt "
                            "status=waiting_for_relay_recovery event_id=%s "
                            "mint=%s unit=%s timeout_seconds=%s",
                            normalized_id,
                            mint,
                            unit,
                            CLEAR_RECEIPT_RECOVERY_TIMEOUT_SECONDS,
                        )
                    # Delayed visibility invalidates the earlier display baseline.
                    snapshot_records = None
                    proof_records = await measure("relay_recovery", self._wait_for_clear_receipt_proof_state(
                        normalized_id,
                        mint=mint,
                        unit=unit,
                        timeout=0 if background else CLEAR_RECEIPT_RECOVERY_TIMEOUT_SECONDS,
                    ))
                    if not proof_records and background:
                        # Close the race with preflight once, then release the lock.
                        return {"accepted": False, "status": "pending",
                                "event_id": normalized_id, "token_status": "SPENT"}
                    if not proof_records:
                        raise RuntimeError(
                            "Mint reports that the pending Clear inputs are already "
                            "spent, but relay-backed replacement proofs for receipt "
                            f"{normalized_id} did not become visible within "
                            f"{CLEAR_RECEIPT_RECOVERY_TIMEOUT_SECONDS:g} seconds. "
                            "Keep the receipt and retry acceptance later."
                        ) from exc
                    refreshed_proofs, proof_event_ids = (
                        self._clear_receipt_proofs_from_records(
                            proof_records,
                            mint=mint,
                            unit=unit,
                        )
                    )
                    self.logger.info(
                        "op=accept_pending_clear_receipt "
                        "status=recovered_relay_proofs event_id=%s "
                        "proof_events=%s amount=%s",
                        normalized_id,
                        len(proof_event_ids),
                        sum(int(proof.amount) for proof in refreshed_proofs),
                    )
                else:
                    if sum(int(proof.amount) for proof in refreshed_proofs) != amount:
                        raise RuntimeError("Mint swap returned the wrong Clear amount")
                    proof_result = await measure("save_proofs", self.add_clear_proof_event(
                        mint=mint,
                        unit=unit,
                        proofs=refreshed_proofs,
                        source_receipts=[normalized_id],
                        verify=True,
                    ))
                    await measure("complete_swap", self._complete_pending_swap())
                    proof_event_ids = [str(proof_result["event_id"])]
                    snapshot_records = [*snapshot_records, {
                        "event_id": proof_event_ids[0],
                        "state": ClearProofState(mint=mint, unit=unit, proofs=refreshed_proofs,
                                                 source_receipts=[normalized_id]),
                    }]
            if sum(int(proof.amount) for proof in refreshed_proofs) != amount:
                raise RuntimeError("Stored Clear proof amount does not match its receipt")
            for proof in refreshed_proofs:
                self.known_mints[str(proof.id)] = mint

            # A newly journaled paste with a direct successful mint swap
            # cannot have completed this credit before. Restores, retries and
            # relay recovery still need the append-only deduplication scan.
            history_entries = []
            if staged is None or proof_records or lookup is None or not lookup.fresh_swap:
                history_entries = await measure(
                    "history_read", self.get_clear_transaction_history(operation="accept")
                )
            history_result = next(
                (
                    entry
                    for entry in history_entries
                    if str(entry.get("source_event") or "") == normalized_id
                ),
                None,
            )
            if history_result is None:
                history_result = await measure("history_and_snapshot", self.add_clear_transaction_history(
                    direction="in",
                    operation="accept",
                    amount=amount,
                    mint=mint,
                    unit=unit,
                    memo=str(receipt.get("comment") or ""),
                    created=proof_event_ids,
                    source_event=normalized_id,
                    snapshot_records=snapshot_records,
                    counterparty=str(receipt.get("sender_pubkey") or ""),
                    verify=True,
                ))

            accepted_receipt = {
                key: value
                for key, value in receipt.items()
                if key != "token"
            }
            accepted_receipt.update(
                {
                    "status": "accepted",
                    "accepted_at": int(datetime.now().timestamp()),
                    "proof_event_ids": proof_event_ids,
                    "history_event_id": str(history_result.get("event_id") or ""),
                }
            )
            receipts[receipt_index] = accepted_receipt
            await measure("receipt_save", self._write_clear_journal(
                CLEAR_RECEIPTS_LABEL, json.dumps(receipts, separators=(",", ":")), read,
            ))
            clear_consolidation.after_receipt(self, mint, unit, refreshed_proofs, snapshot_records)
            return {
                "status": "OK",
                "event_id": normalized_id,
                "accepted": True,
                "already_accepted": False,
                "amount": amount,
                "mint": mint,
                "unit": unit,
                "proof_event_ids": proof_event_ids,
                "history_event_id": str(history_result.get("event_id") or ""),
            }
        finally:
            try:
                await resources.aclose()
            finally:
                if lock_acquired:
                    await self.release_lock()

    @staticmethod
    def _clear_swap_reports_spent_inputs(exc: BaseException) -> bool:
        detail = str(exc).lower()
        return "already spent" in detail or "proof is spent" in detail

    @staticmethod
    def _clear_receipt_proofs_from_records(
        proof_records: List[dict],
        *,
        mint: str,
        unit: str,
    ) -> tuple[List[Proof], List[str]]:
        if any(
            record["state"].mint != mint or record["state"].unit != unit
            for record in proof_records
        ):
            raise RuntimeError("Existing Clear proof state does not match its receipt")
        unique_refreshed = {
            (str(proof.id), str(proof.secret)): proof
            for record in proof_records
            for proof in record["state"].proofs
        }
        return (
            list(unique_refreshed.values()),
            [str(record["event_id"]) for record in proof_records],
        )

    async def _wait_for_clear_receipt_proof_state(
        self,
        event_id: str,
        *,
        mint: str,
        unit: str,
        timeout: float = CLEAR_RECEIPT_RECOVERY_TIMEOUT_SECONDS,
        poll_interval: float = CLEAR_RECEIPT_RECOVERY_POLL_SECONDS,
    ) -> List[dict]:
        """Wait for relay-backed swap outputs after a spent-input response."""

        deadline = monotonic() + timeout
        while True:
            proof_records = [
                record
                for record in await self._load_clear_proof_state()
                if event_id in record["state"].source_receipts
            ]
            if proof_records:
                # Validate the association before treating relay visibility as
                # successful recovery.
                self._clear_receipt_proofs_from_records(
                    proof_records,
                    mint=mint,
                    unit=unit,
                )
                return proof_records
            remaining = deadline - monotonic()
            if remaining <= 0:
                return []
            await asyncio.sleep(min(poll_interval, remaining))

    async def sweep_clear_transfers(
        self,
        since: int | None = None,
        relays: List[str] | None = None,
        limit: int = RECORD_LIMIT,
        advance_cursor: bool = True,
        receive_nsec: str | None = None,
        event_id: str | None = None,
        preview_only: bool = False,
        max_pages: int = 100,
    ) -> Dict[str, Any]:
        """Store Clear token transfers addressed to this wallet as pending."""

        receive_key = Keys(priv_k=receive_nsec) if receive_nsec else self.k
        receive_pubkey = receive_key.public_key_hex()
        target_event_id = str(event_id or "").strip()
        if target_event_id.startswith("note"):
            target_event_id = bech32_to_hex(target_event_id)
        if target_event_id:
            target_event_id = target_event_id.lower()
            if len(target_event_id) != 64 or not all(ch in string.hexdigits for ch in target_event_id):
                raise ValueError("event_id must be note1... or 64-char hex")
        relay_discovery: Dict[str, Any] | None = None
        if relays:
            relay_pool = self._normalize_relays(relays)
        else:
            relay_pool, relay_discovery = await self._resolve_receive_relay_pool(
                receive_pubkey,
                transient_receive_key=bool(receive_nsec),
            )

        cursor_label = self._scoped_transfer_cursor_label(
            CLEAR_TRANSFER_CURSOR_LABEL,
            receive_pubkey=receive_pubkey,
            relays=relay_pool,
        )
        cursor_from_record = False
        cursor_checkpoint = self._parse_ecash_transfer_checkpoint(since or 0)
        if since is None:
            cursor_from_record = True
            try:
                cursor_raw = await self.get_wallet_info(cursor_label, record_kind=37376)
                cursor_checkpoint = self._parse_ecash_transfer_checkpoint(cursor_raw)
            except (RuntimeError, ValueError, TypeError, KeyError, json.JSONDecodeError, httpx.HTTPError) as exc:
                self.logger.debug("op=sweep_clear_transfers status=no_cursor error=%s", exc)
                cursor_checkpoint = (0, "")

        query_limit = int(limit)
        page_limit = int(max_pages)
        if query_limit <= 0:
            raise ValueError("limit must be greater than zero")
        if page_limit <= 0:
            raise ValueError("max_pages must be greater than zero")

        if target_event_id:
            query_filter = [{
                "limit": 1,
                "ids": [target_event_id],
                "kinds": [ECASH_TRANSFER_GIFT_WRAP_KIND],
            }]
        else:
            query_filter = [{
                "limit": int(limit),
                "kinds": [ECASH_TRANSFER_GIFT_WRAP_KIND],
                "#p": [receive_pubkey],
            }]
        if cursor_checkpoint[0] > 0 and not target_event_id:
            query_filter[0]["since"] = cursor_checkpoint[0]

        query_pages: List[Dict[str, Any]] = []
        seen_events: Dict[str, Event] = {}
        async with self._client_pool(relay_pool) as c:
            if target_event_id:
                query_pages.append(dict(query_filter[0]))
                events: List[Event] = await c.query(query_filter)
                for event in events:
                    seen_events[str(event.id)] = event
            else:
                page_until = int(time())
                for _page_number in range(1, page_limit + 1):
                    page_filter = dict(query_filter[0])
                    page_filter["until"] = page_until
                    query_pages.append(page_filter)
                    page_events: List[Event] = await c.query([page_filter])
                    for event in page_events:
                        seen_events[str(event.id)] = event
                    if len(page_events) < query_limit:
                        break
                    page_until = min(self._event_timestamp(event) for event in page_events)
                else:
                    raise RuntimeError("Clear transfer pagination reached max_pages")

        events_sorted = sorted(
            (
                event
                for event in seen_events.values()
                if target_event_id
                or self._event_checkpoint(event) > cursor_checkpoint
            ),
            key=self._event_checkpoint,
        )
        receive_gift = KindOtherGiftWrap(
            BasicKeySigner(receive_key),
            kind_gift_wrap=ECASH_TRANSFER_GIFT_WRAP_KIND,
        )
        stored: List[Dict[str, Any]] = []
        previewed: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        failed: List[Dict[str, Any]] = []
        latest_checkpoint = cursor_checkpoint

        for each_event in events_sorted:
            event_ts = self._event_timestamp(each_event)
            event_checkpoint = self._event_checkpoint(each_event)
            try:
                try:
                    unwrapped_event = await receive_gift.unwrap(each_event)
                except Exception as unwrap_exc:
                    skipped.append({
                        "event_id": each_event.id,
                        "reason": "gift_wrap_not_addressed_to_receive_key",
                        "timestamp": event_ts,
                        "error": str(unwrap_exc),
                    })
                    latest_checkpoint = max(latest_checkpoint, event_checkpoint)
                    continue
                inner_kind = getattr(unwrapped_event, "kind", None)
                if inner_kind not in (CLEAR_TRANSFER_KIND, 14):
                    skipped.append({
                        "event_id": each_event.id,
                        "reason": "unsupported_inner_kind",
                        "timestamp": event_ts,
                        "outer_kind": each_event.kind,
                        "inner_kind": inner_kind,
                        "expected_inner_kinds": [CLEAR_TRANSFER_KIND, 14],
                    })
                    latest_checkpoint = max(latest_checkpoint, event_checkpoint)
                    continue
                if inner_kind == 14:
                    payload = self._clear_payload_from_nut18_message(
                        unwrapped_event.content
                    )
                    if payload is None:
                        skipped.append({
                            "event_id": each_event.id,
                            "reason": "unsupported_nip17_message",
                            "timestamp": event_ts,
                            "inner_kind": inner_kind,
                        })
                        latest_checkpoint = max(latest_checkpoint, event_checkpoint)
                        continue
                else:
                    try:
                        payload = json.loads(unwrapped_event.content)
                    except (json.JSONDecodeError, TypeError) as payload_exc:
                        raise MalformedIncomingTransfer(
                            f"Clear transfer payload is not valid JSON: {payload_exc}"
                        ) from payload_exc
                    if not isinstance(payload, dict):
                        raise MalformedIncomingTransfer(
                            "Clear transfer payload must be a JSON object"
                        )
                if payload.get("type") != "clear-token":
                    skipped.append({
                        "event_id": each_event.id,
                        "reason": "unsupported_payload_type",
                        "timestamp": event_ts,
                    })
                    latest_checkpoint = max(latest_checkpoint, event_checkpoint)
                    continue
                token = payload.get("token")
                if not isinstance(token, str) or not token:
                    raise MalformedIncomingTransfer(
                        "Clear transfer payload is missing its Cashu token"
                    )
                token_obj = decode_cashu_token(token)
                preview = {
                    "event_id": each_event.id,
                    "sender_pubkey": unwrapped_event.pub_key,
                    "outer_pubkey": each_event.pub_key,
                    "timestamp": event_ts,
                    "amount": int(token_obj.get_amount()),
                    "unit": str(token_obj.unit or payload.get("unit") or ""),
                    "mints": sorted(str(mint).rstrip("/") for mint in token_obj.get_mints()),
                    "keyset_ids": sorted(str(keyset) for keyset in token_obj.get_keysets()),
                    "comment": str(payload.get("comment") or payload.get("memo") or ""),
                    "payment_request_id": payload.get("payment_request_id"),
                    "outer_kind": each_event.kind,
                    "inner_kind": inner_kind,
                }
                if preview_only:
                    previewed.append(preview)
                else:
                    receipt = await self._store_clear_receipt(
                        event_id=each_event.id,
                        sender_pubkey=unwrapped_event.pub_key,
                        token=token,
                        payload=payload,
                        timestamp=event_ts,
                        outer_kind=each_event.kind,
                        inner_kind=inner_kind,
                    )
                    if str(receipt.get("status") or "pending") == "deleted":
                        skipped.append({
                            "event_id": each_event.id,
                            "reason": "pending_receipt_deleted",
                            "timestamp": event_ts,
                        })
                    else:
                        stored.append(
                            {
                                key: value
                                for key, value in receipt.items()
                                if key != "token"
                            }
                        )
                latest_checkpoint = max(latest_checkpoint, event_checkpoint)
            except (RuntimeError, ValueError, TypeError, KeyError, json.JSONDecodeError, httpx.HTTPError) as exc:
                failed.append({
                    "event_id": each_event.id,
                    "sender_pubkey": each_event.pub_key,
                    "timestamp": event_ts,
                    "reason": str(exc),
                })
                break

        if (
            not preview_only
            and advance_cursor
            and not target_event_id
            and latest_checkpoint > cursor_checkpoint
        ):
            await self.set_wallet_info(
                cursor_label,
                self._serialize_ecash_transfer_checkpoint(latest_checkpoint),
                record_kind=37376,
            )

        return {
            "status": "OK" if not failed else "PARTIAL",
            "kind": CLEAR_TRANSFER_KIND,
            "gift_wrap_kind": ECASH_TRANSFER_GIFT_WRAP_KIND,
            "relays": relay_pool,
            "relay_discovery": relay_discovery,
            "cursor_label": cursor_label,
            "query_filter": query_filter,
            "query_pages": query_pages,
            "event_id": target_event_id or None,
            "receive_pubkey": receive_pubkey,
            "wallet_pubkey": self.pubkey_hex,
            "used_transient_receive_key": bool(receive_nsec),
            "cursor_from_record": cursor_from_record,
            "cursor_checkpoint": {
                "created_at": cursor_checkpoint[0],
                "event_id": cursor_checkpoint[1],
            },
            "latest_checkpoint": {
                "created_at": latest_checkpoint[0],
                "event_id": latest_checkpoint[1],
            },
            "queried": len(events_sorted),
            "stored": stored,
            "stored_count": len(stored),
            "stored_amount": sum(int(each["amount"]) for each in stored),
            "preview_only": bool(preview_only),
            "previewed": previewed,
            "previewed_count": len(previewed),
            "previewed_amount": sum(int(each["amount"]) for each in previewed),
            "skipped": skipped,
            "failed": failed,
        }

    async def sweep_ecash_transfers(
        self,
        since: int | None = None,
        relays: List[str] | None = None,
        limit: int = RECORD_LIMIT,
        advance_cursor: bool = True,
        receive_nsec: str | None = None,
        event_id: str | None = None,
        preview_only: bool = False,
        finalize: bool = True,
        max_pages: int = 100,
    ) -> Dict[str, Any]:
        """Accept Acorn ecash transfers addressed to this wallet.

        Receives standard NIP-59 kind 1059 gift wraps containing inner kind
        7378 transfers, legacy kind 7378 gift wraps, and direct sender-authored
        kind 7378 events.
        """

        receive_key = Keys(priv_k=receive_nsec) if receive_nsec else self.k
        receive_pubkey = receive_key.public_key_hex()
        target_event_id = str(event_id or "").strip()
        if target_event_id.startswith("note"):
            target_event_id = bech32_to_hex(target_event_id)
        if target_event_id:
            target_event_id = target_event_id.lower()
            if len(target_event_id) != 64 or not all(ch in string.hexdigits for ch in target_event_id):
                raise ValueError("event_id must be note1... or 64-char hex")
        relay_discovery: Dict[str, Any] | None = None
        if relays:
            relay_pool = self._normalize_relays(relays)
        else:
            relay_pool, relay_discovery = await self._resolve_receive_relay_pool(
                receive_pubkey,
                transient_receive_key=bool(receive_nsec),
            )
        cursor_label = self._scoped_transfer_cursor_label(
            ECASH_TRANSFER_CURSOR_LABEL,
            receive_pubkey=receive_pubkey,
            relays=relay_pool,
        )
        cursor_from_record = False
        cursor_checkpoint = self._parse_ecash_transfer_checkpoint(since or 0)
        if since is None:
            cursor_from_record = True
            try:
                cursor_raw = await self.get_wallet_info(cursor_label, record_kind=37376)
                cursor_checkpoint = self._parse_ecash_transfer_checkpoint(cursor_raw)
            except (RuntimeError, ValueError, TypeError, KeyError, json.JSONDecodeError, httpx.HTTPError) as exc:
                self.logger.debug("op=sweep_ecash_transfers status=no_cursor error=%s", exc)
                cursor_checkpoint = (0, "")

        query_limit = int(limit)
        page_limit = int(max_pages)
        if query_limit <= 0:
            raise ValueError("limit must be greater than zero")
        if page_limit <= 0:
            raise ValueError("max_pages must be greater than zero")

        if target_event_id:
            query_filter = [{
                "limit": 1,
                "ids": [target_event_id],
                "kinds": [ECASH_TRANSFER_GIFT_WRAP_KIND, ECASH_TRANSFER_KIND],
            }]
        else:
            query_filter = [{
                "limit": int(limit),
                "kinds": [ECASH_TRANSFER_GIFT_WRAP_KIND, ECASH_TRANSFER_KIND],
                "#p": [receive_pubkey],
            }]
        if cursor_checkpoint[0] > 0 and not target_event_id:
            # Nostr `since` is inclusive. Re-query the checkpoint second and
            # discard keys at or below the stored (created_at, event_id) tuple.
            query_filter[0]["since"] = cursor_checkpoint[0]

        query_pages: List[Dict[str, Any]] = []
        pagination_exhausted = True
        pagination_snapshot = int(time())
        seen_events: Dict[str, Event] = {}
        async with self._client_pool(relay_pool) as c:
            if target_event_id:
                query_pages.append(dict(query_filter[0]))
                events: List[Event] = await c.query(query_filter)
                for event in events:
                    seen_events[str(event.id)] = event
            else:
                page_until = pagination_snapshot
                previous_page_signature: tuple[str, ...] | None = None
                for _page_number in range(1, page_limit + 1):
                    page_filter = dict(query_filter[0])
                    page_filter["until"] = page_until
                    query_pages.append(page_filter)
                    page_events: List[Event] = await c.query([page_filter])
                    page_signature = tuple(
                        sorted(str(event.id) for event in page_events)
                    )
                    for event in page_events:
                        seen_events[str(event.id)] = event

                    if len(page_events) < query_limit:
                        break

                    oldest_timestamp = min(
                        self._event_timestamp(event) for event in page_events
                    )
                    if oldest_timestamp <= cursor_checkpoint[0]:
                        raise RuntimeError(
                            "Incoming funds pagination could not prove a complete "
                            f"checkpoint-second page at timestamp {oldest_timestamp}; "
                            "increase the page size or use another relay. The cursor "
                            "was not advanced."
                        )
                    if (
                        oldest_timestamp == page_until
                        and page_signature == previous_page_signature
                    ):
                        raise RuntimeError(
                            "Incoming funds pagination could not advance at "
                            f"timestamp {oldest_timestamp}; the relay returned a "
                            "saturated same-second page. The cursor was not advanced."
                        )
                    # Keep the boundary inclusive. The next page may contain
                    # additional events from that second; event IDs deduplicate
                    # the overlap.
                    page_until = oldest_timestamp
                    previous_page_signature = page_signature
                else:
                    pagination_exhausted = False
                    raise RuntimeError(
                        "Incoming funds pagination reached max_pages before the "
                        "stored cursor. The cursor was not advanced."
                    )

        events_sorted = sorted(
            (
                event
                for event in seen_events.values()
                if target_event_id
                or self._event_checkpoint(event) > cursor_checkpoint
            ),
            key=self._event_checkpoint,
        )
        receive_enc = NIP44Encrypt(receive_key)
        receive_gift = KindOtherGiftWrap(BasicKeySigner(receive_key), kind_gift_wrap=ECASH_TRANSFER_GIFT_WRAP_KIND)
        legacy_receive_gift = KindOtherGiftWrap(BasicKeySigner(receive_key), kind_gift_wrap=ECASH_TRANSFER_KIND)
        accepted: List[Dict[str, Any]] = []
        previewed: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        failed: List[Dict[str, Any]] = []
        terminal_errors: List[Dict[str, Any]] = []
        latest_checkpoint = cursor_checkpoint

        for each_event in events_sorted:
            event_ts = self._event_timestamp(each_event)
            event_checkpoint = self._event_checkpoint(each_event)
            try:
                sender_pubkey = each_event.pub_key
                mode = "direct"
                try:
                    gift_unwrapper = receive_gift
                    if getattr(each_event, "kind", None) == ECASH_TRANSFER_KIND:
                        gift_unwrapper = legacy_receive_gift
                    unwrapped_event = await gift_unwrapper.unwrap(each_event)
                    decrypted = unwrapped_event.content
                    sender_pubkey = unwrapped_event.pub_key
                    mode = "gift-wrapped"
                    inner_kind = getattr(unwrapped_event, "kind", None)
                    if inner_kind != ECASH_TRANSFER_KIND:
                        skipped.append({
                            "event_id": each_event.id,
                            "reason": "unsupported_inner_kind",
                            "timestamp": event_ts,
                            "outer_kind": each_event.kind,
                            "inner_kind": inner_kind,
                            "expected_inner_kind": ECASH_TRANSFER_KIND,
                        })
                        latest_checkpoint = max(latest_checkpoint, event_checkpoint)
                        continue
                except Exception as unwrap_exc:
                    self.logger.debug(
                        "op=sweep_ecash_transfers status=unwrap_fallback event_id=%s error=%s",
                        each_event.id,
                        unwrap_exc,
                    )
                    if getattr(each_event, "kind", None) == ECASH_TRANSFER_GIFT_WRAP_KIND:
                        skipped.append({
                            "event_id": each_event.id,
                            "reason": "gift_wrap_not_addressed_to_receive_key",
                            "timestamp": event_ts,
                            "error": str(unwrap_exc),
                        })
                        latest_checkpoint = max(latest_checkpoint, event_checkpoint)
                        continue
                    try:
                        decrypted = receive_enc.decrypt(each_event.content, each_event.pub_key)
                    except Exception as decrypt_exc:
                        raise MalformedIncomingTransfer(
                            f"incoming transfer decryption failed: {decrypt_exc}"
                        ) from decrypt_exc
                try:
                    payload = json.loads(decrypted)
                except (json.JSONDecodeError, TypeError) as payload_exc:
                    raise MalformedIncomingTransfer(
                        f"incoming transfer payload is not valid JSON: {payload_exc}"
                    ) from payload_exc
                if not isinstance(payload, dict):
                    raise MalformedIncomingTransfer(
                        "incoming transfer payload must be a JSON object"
                    )
                if payload.get("type") != "cashu-token":
                    skipped.append({
                        "event_id": each_event.id,
                        "reason": "unsupported_payload_type",
                        "timestamp": event_ts,
                    })
                    latest_checkpoint = max(latest_checkpoint, event_checkpoint)
                    continue

                token = payload.get("token")
                if not token:
                    raise MalformedIncomingTransfer(
                        "incoming transfer payload is missing its Cashu token"
                    )

                try:
                    token_obj = decode_cashu_token(str(token))
                    token_amount = int(token_obj.get_amount())
                    claimed_amount = int(payload.get("amount", token_amount))
                except Exception as token_exc:
                    raise MalformedIncomingTransfer(
                        f"incoming transfer contains an invalid Cashu token: {token_exc}"
                    ) from token_exc
                if token_amount <= 0 or claimed_amount != token_amount:
                    raise MalformedIncomingTransfer(
                        "incoming transfer amount does not match its proofs"
                    )

                comment = payload.get("comment") or "funds transfer received"
                payment_mode = str(payload.get("payment_mode") or "confirmed").lower()
                if preview_only:
                    if token.startswith("cashuB"):
                        token_amount = int(TokenV4.deserialize(token).amount)
                    elif token.startswith("cashuA"):
                        token_amount = int(TokenV3.deserialize(token).get_amount())
                    else:
                        raise ValueError("Not a valid cashu token format")
                    claimed_amount = int(payload.get("amount", token_amount))
                    if token_amount <= 0 or claimed_amount != token_amount:
                        raise ValueError("Incoming payment amount does not match its proofs")
                    previewed.append({
                        "event_id": each_event.id,
                        "sender_pubkey": sender_pubkey,
                        "timestamp": event_ts,
                        "amount": token_amount,
                        "unit": str(payload.get("unit") or "sat").lower(),
                        "comment": str(payload.get("comment") or "").strip(),
                        "payment_mode": payment_mode,
                    })
                    continue
                receipt = await self._store_continuity_receipt(
                    event_id=each_event.id,
                    sender_pubkey=sender_pubkey,
                    token=token,
                    payload=payload,
                    timestamp=event_ts,
                )
                token_amount = int(receipt["amount"])
                receipt_status = str(receipt.get("status") or "provisional")
                if receipt_status == "mint-confirmed":
                    skipped.append({
                        "event_id": each_event.id,
                        "reason": "already_finalized",
                        "timestamp": event_ts,
                    })
                    latest_checkpoint = max(latest_checkpoint, event_checkpoint)
                    continue
                if receipt_status in {"terminal-error", "deleted"}:
                    skipped.append({
                        "event_id": each_event.id,
                        "reason": f"receipt_{receipt_status}",
                        "timestamp": event_ts,
                    })
                    latest_checkpoint = max(latest_checkpoint, event_checkpoint)
                    continue
                provisional = True
                acceptance_error_type = None
                if payment_mode == "continuity" or not finalize:
                    msg_out = (
                        f"Stored a pending payment of {token_amount} sats; "
                        "mint finalization is pending."
                    )
                else:
                    history_comment = f"funds transfer received from {sender_pubkey[:12]}: {comment}"
                    try:
                        msg_out, token_amount = await self.accept_token(
                            cashu_token=token,
                            comment=history_comment,
                            tendered_amount=receipt.get("recipient_amount", payload.get("amount")),
                            tendered_currency=payload.get("unit", "SAT").upper(),
                        )
                        await self._update_continuity_receipt(
                            each_event.id,
                            status="mint-confirmed",
                            confirmed_at=int(time()),
                            **({"confirmed_amount": int(token_amount)}
                               if str(receipt.get("nonce")).startswith("sweep-v1-") else {}),
                            token=None,
                            last_error=None,
                        )
                        provisional = False
                    except Exception as exc:
                        acceptance_error_type = type(exc).__name__
                        if self._token_already_spent_error(exc):
                            terminal = await self._record_terminal_continuity_error(
                                receipt,
                                str(exc),
                            )
                            if terminal.get("status") == "already-confirmed":
                                skipped.append({
                                    "event_id": each_event.id,
                                    "reason": "already_finalized",
                                    "timestamp": event_ts,
                                })
                            else:
                                terminal_errors.append(terminal)
                            latest_checkpoint = max(
                                latest_checkpoint,
                                event_checkpoint,
                            )
                            continue
                        msg_out = (
                            f"Stored a pending payment of {token_amount} sats; "
                            "mint finalization is pending."
                        )
                        self.logger.warning(
                            "op=sweep_ecash_transfers status=pending event_id=%s error=%s",
                            each_event.id,
                            exc,
                        )
                accepted.append({
                    "event_id": each_event.id,
                    "outer_kind": each_event.kind,
                    "inner_kind": getattr(unwrapped_event, "kind", None) if mode == "gift-wrapped" else None,
                    "sender_pubkey": sender_pubkey,
                    "outer_pubkey": each_event.pub_key,
                    "mode": mode,
                    "timestamp": event_ts,
                    "amount": token_amount,
                    "unit": "sat",
                    "message": msg_out,
                    "nonce": payload.get("nonce"),
                    "payment_mode": payment_mode,
                    "settlement": payload.get("settlement") or "mint-confirmed",
                    "provisional": provisional,
                    "acceptance_error_type": acceptance_error_type,
                })
                latest_checkpoint = max(latest_checkpoint, event_checkpoint)
            except MalformedIncomingTransfer as exc:
                if preview_only:
                    failed.append({
                        "event_id": each_event.id,
                        "sender_pubkey": each_event.pub_key,
                        "timestamp": event_ts,
                        "reason": str(exc),
                        "error_logged": False,
                    })
                    continue
                try:
                    terminal_error = await self._record_incoming_transfer_error(
                        event_id=each_event.id,
                        sender_pubkey=sender_pubkey,
                        timestamp=event_ts,
                        reason=exc,
                    )
                except Exception as journal_exc:
                    failed.append({
                        "event_id": each_event.id,
                        "sender_pubkey": each_event.pub_key,
                        "timestamp": event_ts,
                        "reason": str(exc),
                        "error_logged": False,
                        "journal_error": str(journal_exc),
                    })
                    self.logger.error(
                        "op=sweep_ecash_transfers status=error_journal_failed "
                        "event_id=%s error=%s journal_error=%s",
                        each_event.id,
                        exc,
                        journal_exc,
                    )
                    break
                failed.append(terminal_error)
                latest_checkpoint = max(latest_checkpoint, event_checkpoint)
                self.logger.error(
                    "op=sweep_ecash_transfers status=terminal_error "
                    "event_id=%s error=%s",
                    each_event.id,
                    exc,
                )
                continue
            except (RuntimeError, ValueError, TypeError, KeyError, json.JSONDecodeError, httpx.HTTPError) as exc:
                failed.append({
                    "event_id": each_event.id,
                    "sender_pubkey": each_event.pub_key,
                    "timestamp": event_ts,
                    "reason": str(exc),
                })
                self.logger.warning(
                    "op=sweep_ecash_transfers status=failed event_id=%s error=%s",
                    each_event.id,
                    exc,
                )
                break

        if (
            not preview_only
            and advance_cursor
            and not target_event_id
            and latest_checkpoint > cursor_checkpoint
        ):
            await self.set_wallet_info(
                cursor_label,
                self._serialize_ecash_transfer_checkpoint(latest_checkpoint),
                record_kind=37376,
            )

        return {
            "status": "OK" if not failed else "PARTIAL",
            "kind": ECASH_TRANSFER_KIND,
            "relays": relay_pool,
            "relay_discovery": relay_discovery,
            "cursor_label": cursor_label,
            "query_filter": query_filter,
            "query_pages": query_pages,
            "page_count": len(query_pages),
            "pagination_exhausted": pagination_exhausted,
            "pagination_snapshot": pagination_snapshot,
            "event_id": target_event_id or None,
            "receive_pubkey": receive_pubkey,
            "wallet_pubkey": self.pubkey_hex,
            "used_transient_receive_key": bool(receive_nsec),
            "since": cursor_checkpoint[0],
            "cursor_checkpoint": {
                "created_at": cursor_checkpoint[0],
                "event_id": cursor_checkpoint[1],
            },
            "cursor_from_record": cursor_from_record,
            "latest_processed": latest_checkpoint[0],
            "latest_checkpoint": {
                "created_at": latest_checkpoint[0],
                "event_id": latest_checkpoint[1],
            },
            "queried": len(events_sorted),
            "accepted": accepted,
            "preview_only": bool(preview_only),
            "finalize": bool(finalize),
            "previewed": previewed,
            "previewed_count": len(previewed),
            "previewed_amount": sum(each["amount"] for each in previewed),
            "skipped": skipped,
            "failed": failed,
            "terminal_errors": terminal_errors,
            "accepted_count": len(accepted),
            "confirmed_count": sum(
                1 for each in accepted if not each.get("provisional")
            ),
            "provisional_count": sum(
                1 for each in accepted if each.get("provisional")
            ),
            "accepted_amount": sum(
                each["amount"] for each in accepted if not each.get("provisional")
            ),
            "provisional_amount": sum(
                each["amount"] for each in accepted if each.get("provisional")
            ),
        }

    async def delete_ecash_transfer_events(
        self,
        relays: List[str] | None = None,
        recipient: str | None = None,
        since: int | None = None,
        until: int | None = None,
        limit: int = RECORD_LIMIT,
    ) -> Dict[str, Any]:
        """Delete kind 7378 transfer events authored by this wallet."""

        relay_pool = self._normalize_relays(relays or [self.home_relay])
        recipient_pubkey = self._resolve_pubkey_identifier(recipient) if recipient else None
        query_filter: Dict[str, Any] = {
            "limit": int(limit),
            "authors": [self.pubkey_hex],
            "kinds": [ECASH_TRANSFER_KIND],
        }
        if recipient_pubkey:
            query_filter["#p"] = [recipient_pubkey]
        if since is not None:
            query_filter["since"] = int(since)
        if until is not None:
            query_filter["until"] = int(until)

        async with self._client_pool(relay_pool) as c:
            events: List[Event] = await c.query([query_filter])

        events_sorted = sorted(events, key=self._event_timestamp, reverse=True)
        event_ids: List[str] = []
        for each_event in events_sorted:
            event_id = str(each_event.id)
            if event_id not in event_ids:
                event_ids.append(event_id)

        if not event_ids:
            return {
                "status": "OK",
                "kind": ECASH_TRANSFER_KIND,
                "relays": relay_pool,
                "recipient_pubkey": recipient_pubkey,
                "matched": 0,
                "deleted": 0,
                "event_ids": [],
                "delete_event_id": None,
            }

        delete_result = await self.publish_deletion_request(
            event_ids=event_ids,
            kinds=[ECASH_TRANSFER_KIND],
            reason="delete acorn ecash transfer events",
            relays=relay_pool,
        )

        return {
            "status": "OK",
            "kind": ECASH_TRANSFER_KIND,
            "relays": relay_pool,
            "recipient_pubkey": recipient_pubkey,
            "matched": len(event_ids),
            "deleted": len(event_ids),
            "event_ids": event_ids,
            "delete_event_id": delete_result.get("event_id"),
            "delete_request": delete_result,
        }
            
    async def get_ecash_latest(self,since: int|None = None, relays: List[str]|None=None, nonce:str = None):
        ecash_out = []
        ecash_record = {}
        latest_dm = 0
        since_now = int(datetime.now(timezone.utc).timestamp())
      
        if not relays:
                relays = self.relays
        try:
            ecash_latest_raw = await self.get_wallet_info("ecash_latest", record_kind=37376)
            ecash_latest = int(ecash_latest_raw) if ecash_latest_raw is not None else 0
            
            self.logger.debug("op=get_ecash_latest status=start ecash_latest=%s relays=%s", ecash_latest, relays)
           
            
            user_records = await self.get_user_records(record_kind=21401, relays=relays, since=ecash_latest+1, reverse=True)
            
           

            for each in user_records:
                ecash_record["ecash"] = each["payload"]
                ecash_record["timestamp"] = each["timestamp"]
               
                # ecash_out.append(ecash_record)
                latest_dm = each["timestamp"] 
                self.logger.debug(
                    "op=get_ecash_latest status=processing age_seconds=%s timestamp=%s",
                    since_now - latest_dm,
                    latest_dm,
                )
                try:
                    ecash_nembed = parse_nembed_compressed(each["payload"])                    
                    token_to_redeem = ecash_nembed["token"]
                    receive_nonce = ecash_nembed.get("nonce", None)
                    tendered_amount = ecash_nembed.get("tendered_amount", None)
                    tendered_currency = ecash_nembed.get("tendered_currency", "SAT")
                    self.logger.debug(
                        "op=get_ecash_latest status=parsed_token nonce_match=%s",
                        bool(nonce and receive_nonce == nonce),
                    )
                    if nonce and receive_nonce == nonce:
                        self.logger.debug("op=get_ecash_latest status=matching_nonce")
                    else:
                        self.logger.debug("op=get_ecash_latest status=different_nonce")

                    msg_out, token_amount = await self.accept_token(
                        cashu_token=token_to_redeem,
                        comment=ecash_nembed["comment"],
                        tendered_amount=tendered_amount,
                        tendered_currency=tendered_currency,
                    )

                    if token_to_redeem == "nsf":
                        pass
                        self.logger.info("op=get_ecash_latest status=nsf_token")
                        # tendered_amount = ecash_nembed.get("tendered_amount", None)
                        # tendered_currency = ecash_nembed.get("tendered_currency", "SAT")
                        # ecash_out.append(("ERROR", 0,"SAT"))
                        # await self.add_tx_history(tx_type='X',amount=0, comment="PAYMENT UNSUCCESSFUL", tendered_amount=0, tendered_currency="NSF" )
                        ecash_out.append(("ADVISORY", 0, "SAT", "NSF", nonce, 0))
                    else:
                        self.logger.info("op=get_ecash_latest status=redeemed_ok")
                        self.logger.debug("op=get_ecash_latest status=record_payment tendered_currency=%s", tendered_currency)
                        # await self.add_tx_history(tx_type='C',amount=token_amount, comment=ecash_nembed["comment"], tendered_amount=tendered_amount, tendered_currency=tendered_currency )
                        ecash_out.append(("OK", tendered_amount, tendered_currency, "Payment OK", nonce, token_amount))
                    
                    
                except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
                    ecash_out.append(("ERROR", 0,"SAT", "Redemption"))
                    pass
                
                   
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            self.logger.debug("op=get_ecash_latest status=init_latest_record error=%s", exc)
            await self.set_wallet_info("ecash_latest", "0", record_kind=37376)
            
        self.logger.debug("op=get_ecash_latest status=complete latest_dm=%s", latest_dm)
        if latest_dm > 0:
            await self.set_wallet_info("ecash_latest", str(latest_dm), record_kind=37376)
        # print(f"since now: {since_now} {latest_dm} {since_now-latest_dm}")
        # print(f"total messages: {len(ecash_out)} received for {self.handle}")
        

        return ecash_out

        
        
    def set_index_info(self,index_info: str):
        asyncio.run(self._async_set_index_info(index_info))  
    
    async def _async_set_index_info(self, index_info: str):
        
        self.logger.debug("op=set_index_info status=update")
        my_enc = NIP44Encrypt(self.k)
        index_info_encrypt = my_enc.encrypt(index_info,to_pub_k=self.pubkey_hex)
    

        async with self._client_pool([self.home_relay]) as c:
        # async with Client(relay) as c:
            n_msg = Event(kind=17375,
                        content=index_info_encrypt,
                        pub_key=self.pubkey_hex
                        )
            
            # n_msg = my_enc.encrypt_event(evt=n_msg,
            #                         to_pub_k=self.pubkey_hex)
            
            n_msg.sign(self.privkey_hex)
            self.logger.debug("op=set_index_info status=published event_id=%s", n_msg.id)
            c.publish(n_msg)
            # await asyncio.sleep(1)

    def get_index_info(self):
        my_enc = NIP44Encrypt(self.k)
        
        DEFAULT_RELAY = self.relays[0]
        FILTER = [{
            'limit': RECORD_LIMIT,
            'authors': [self.pubkey_hex],
            'kinds': [17375]
            
        }]
        try:
            event =asyncio.run(self._async_get_index_info(FILTER))
        
            # print(event.data())
            decrypt_content = my_enc.decrypt(event.content, self.pubkey_hex)

            index_obj = json.loads(decrypt_content)

            return index_obj
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            return None
    
    async def _async_get_index_info(self, filter: List[dict]):
    # does a one off query to relay prints the events and exits
        # print("filter", filter[0]['d'])
        my_enc = NIP44Encrypt(self.k)
        
        event_select = None
        async with self._client_pool([self.home_relay]) as c:
        # async with Client(relay) as c:
            
            events = await c.query(filter)
            
            # print(f"{filter} events: {len(events)}")
  
            
            return events[0]
        
    async def transfer_blob(
        self,
        record_name,
        record_kind: int = 37375,
        record_origin: str = None,
        blobxfer: str = None,
        blossom_xfer_server: str | None = None,
        blossom_home_server: str | None = None,
    ) -> Dict[str, Any]:
        """Transfer source blob to wallet blob store and attach metadata to record."""
        self.logger.debug("op=transfer_blob status=start kind=%s", record_kind)
        blossom_server = self._default_blossom_home_server()
        default_xfer_server = self._default_blossom_xfer_server()
        source_xfer = blossom_xfer_server or default_xfer_server
        source_home = blossom_home_server or blossom_server
        source_servers: List[str] = []
        for server in [source_xfer, source_home]:
            if server and server not in source_servers:
                source_servers.append(server)

        if record_origin:
            record_name = ':'.join([record_origin, record_name])

        if not blobxfer:
            return {"status": "SKIPPED", "reason": "no_blobxfer"}

        try:
            blobxfer_obj: OriginalRecordTransfer = OriginalRecordTransfer.model_validate_json(blobxfer)
        except (ValueError, TypeError) as exc:
            self.logger.warning(
                "op=transfer_blob status=invalid_blobxfer kind=%s error=%s",
                record_kind,
                exc,
            )
            return {"status": "INVALID_BLOBXFER", "reason": str(exc)}

        self.logger.debug("op=transfer_blob status=validated kind=%s", record_kind)
        try:
            client_xfer = BlossomClient(nsec=blobxfer_obj.blobnsec, default_servers=source_servers)
            blob_retrieve: BlossomBlob | None = None
            source_server_used: str | None = None
            last_fetch_error: str | None = None
            for source_server in source_servers:
                try:
                    blob_retrieve = client_xfer.get_blob(
                        server=source_server,
                        sha256=blobxfer_obj.blobsha256,
                    )
                    source_server_used = source_server
                    break
                except Exception as exc:
                    last_fetch_error = str(exc)
                    if exc.__class__.__name__ == "BlobNotFound":
                        self.logger.info(
                            "op=transfer_blob status=source_missing kind=%s sha256=%s server=%s",
                            record_kind,
                            blobxfer_obj.blobsha256,
                            source_server,
                        )
                    else:
                        self.logger.warning(
                            "op=transfer_blob status=fetch_failed kind=%s server=%s error=%s",
                            record_kind,
                            source_server,
                            exc,
                        )

            if not blob_retrieve:
                self.logger.warning(
                    "op=transfer_blob status=not_available kind=%s sha256=%s tried=%s error=%s",
                    record_kind,
                    blobxfer_obj.blobsha256,
                    source_servers,
                    last_fetch_error,
                )
                return {"status": "NOT_FOUND", "reason": "original_record_not_available"}

            try:
                delete_result = client_xfer.delete_blob(
                    server=source_server_used,
                    sha256=blobxfer_obj.blobsha256,
                )
                self.logger.debug("op=transfer_blob status=source_deleted success=%s", bool(delete_result))
            except Exception as exc:
                self.logger.warning(
                    "op=transfer_blob status=source_delete_failed kind=%s error=%s",
                    record_kind,
                    exc,
                )

            if blob_retrieve.mime_type != "application/octet-stream":
                return {"status": "INVALID_SOURCE_MIME", "reason": blob_retrieve.mime_type}

            try:
                blob_data = decrypt_bytes(
                    cipherbytes=blob_retrieve.get_bytes(),
                    key=bytes.fromhex(blobxfer_obj.encryptparms.key),
                    iv=bytes.fromhex(blobxfer_obj.encryptparms.iv),
                )
            except (ValueError, TypeError) as exc:
                self.logger.warning("op=transfer_blob status=decrypt_failed error=%s", exc)
                return {"status": "DECRYPT_FAILED", "reason": str(exc)}

            resultsha256 = hashlib.sha256(blob_data).hexdigest()
            if resultsha256 != blobxfer_obj.origsha256:
                self.logger.warning(
                    "op=transfer_blob status=hash_mismatch expected=%s got=%s",
                    blobxfer_obj.origsha256,
                    resultsha256,
                )
                return {"status": "HASH_MISMATCH", "reason": "transferred_hash_mismatch"}

            effective_mime, effective_mime_source, detected_mime = _effective_blob_mime(
                blob_data,
                declared_mime=blobxfer_obj.origmimetype,
            )
            self.logger.debug("op=transfer_blob status=decrypted mime=%s", effective_mime)

            safebox_record = await self.get_record_safebox(record_name=record_name, record_kind=record_kind)
            self.logger.debug("op=transfer_blob status=loaded_record")

            blob_key = os.urandom(32)
            encrypt_result: EncryptionResult = encrypt_bytes(blob_data, blob_key)
            encrypt_parms = EncryptionParms(
                alg=encrypt_result.alg,
                key=blob_key.hex(),
                iv=encrypt_result.iv.hex(),
            )

            final_blob_data = encrypt_result.cipherbytes
            client = BlossomClient(nsec=self.privkey_bech32, default_servers=[blossom_server])
            upload_result = client.upload_blob(
                blossom_server,
                data=final_blob_data,
                mime_type=DEFAULT_BLOB_MIME,
                description='Blob to server',
            )
            sha256 = upload_result['sha256']
            uploaded_blob_ref = upload_result.get(
                'url', f"{blossom_server}/{sha256}"
            )
            blob_service_npub = await self.discover_blossom_service_identity(
                blossom_server
            )
            blob_ref = None if blob_service_npub else uploaded_blob_ref

            self.logger.debug("op=transfer_blob status=uploaded sha256=%s", sha256)
            updated_safebox_record = SafeboxRecord(
                tag=safebox_record.tag,
                type=safebox_record.type,
                payload=safebox_record.payload,
                blobref=blob_ref,
                blobtype=effective_mime,
                effective_mime=effective_mime,
                effective_mime_source=effective_mime_source,
                detected_mime=detected_mime,
                blobsha256=sha256,
                blob_service_npubs=(
                    [blob_service_npub] if blob_service_npub else []
                ),
                origsha256=blobxfer_obj.origsha256,
                encryptparms=encrypt_parms,
            )
            record_json_str = updated_safebox_record.model_dump_json(
                exclude={"blobref"} if blob_service_npub else None
            )

            await self.set_wallet_info(record_name, record_json_str, record_kind=record_kind)
            if int(record_kind) == 37375:
                await self._update_record_catalog_best_effort(
                    label=record_name,
                    modified_at=int(time()),
                )
            return {"status": "OK", "blobref": blob_ref, "blobsha256": sha256}

        except (ValueError, TypeError, RuntimeError, KeyError) as exc:
            self.logger.warning(
                "op=transfer_blob status=processing_failed kind=%s error=%s",
                record_kind,
                exc,
            )
            return {"status": "PROCESSING_FAILED", "reason": str(exc)}

    @staticmethod
    def _record_transfer_server_allowed(
        server: str,
        allowed_servers: List[str] | None,
    ) -> bool:
        if not allowed_servers:
            return True
        normalized = server.rstrip("/").lower()
        return normalized in {
            str(candidate).rstrip("/").lower() for candidate in allowed_servers
        }

    def _read_record_transfer(
        self,
        descriptor_value: str,
        *,
        allowed_servers: List[str] | None = None,
        presentation: bool = False,
    ) -> tuple[RecordTransferDescriptor, RecordTransferEnvelope, BlossomClient]:
        descriptor = (
            decode_record_presentation_descriptor(descriptor_value)
            if presentation
            else decode_record_transfer_descriptor(descriptor_value)
        )
        if not self._record_transfer_server_allowed(
            descriptor.server,
            allowed_servers,
        ):
            raise RecordTransferError(
                "Record transfer server is not allowed by this application"
            )
        authority_nsec = Keys(
            priv_k=derive_record_transfer_authority_hex(descriptor.secret)
        ).private_key_bech32()
        client = BlossomClient(
            nsec=authority_nsec,
            default_servers=[descriptor.server],
        )
        try:
            retrieved = client.get_blob(
                server=descriptor.server,
                sha256=descriptor.ciphertext_sha256,
            )
        except Exception as exc:
            raise RecordTransferError(
                "Temporary record transfer is not available"
            ) from exc
        ciphertext = retrieved.get_bytes()
        verify_record_transfer_ciphertext(ciphertext, descriptor)
        envelope = decrypt_record_transfer_envelope(
            ciphertext,
            secret=descriptor.secret,
        )
        expected_capability = "presentation" if presentation else "transfer"
        if envelope.capability != expected_capability:
            raise RecordTransferError(
                f"Record capability is {envelope.capability}, not {expected_capability}"
            )
        return descriptor, envelope, client

    async def create_record_transfer(
        self,
        record_name: str,
        *,
        expires_in: int = 3600,
        blossom_transfer_server: str | None = None,
        _capability: str = "transfer",
        public_only: bool = False,
        originator_handle: str | None = None,
    ) -> Dict[str, Any]:
        """Create a short-lived encrypted bearer transfer for one record."""

        if not isinstance(expires_in, int) or not 60 <= expires_in <= 30 * 24 * 60 * 60:
            raise ValueError("Record transfer lifetime must be between 60 seconds and 30 days")
        record = await self.get_record_safebox(record_name=record_name)
        blob_type = None
        blob_data = None
        if getattr(record, "blobsha256", None) or getattr(record, "blobref", None):
            blob_type, blob_data = await self.get_record_blobdata(record_name=record_name, public_only=public_only)
            if blob_data is None:
                raise RuntimeError("Original Record could not be loaded for sharing")
        ciphertext, secret = encrypt_record_transfer_envelope(
            RecordTransferEnvelope(
                label=record_name,
                originator_handle=originator_handle,
                originator_pubkey=self.pubkey_hex,
                record_type=str(record.type),
                payload=record.payload,
                blob_data=blob_data,
                blob_type=blob_type or _record_effective_mime(record),
                capability=_capability,
            )
        )
        server = (blossom_transfer_server or self._default_blossom_xfer_server()).rstrip("/")
        authority_nsec = Keys(
            priv_k=derive_record_transfer_authority_hex(secret)
        ).private_key_bech32()
        client = BlossomClient(nsec=authority_nsec, default_servers=[server])
        upload = await asyncio.to_thread(
            client.upload_blob, server,
            data=ciphertext,
            mime_type=DEFAULT_BLOB_MIME,
            description=f"Temporary Acorn record {_capability}",
        )
        ciphertext_sha256 = hashlib.sha256(ciphertext).hexdigest()
        uploaded_sha256 = str(upload.get("sha256", "")).lower()
        if uploaded_sha256 != ciphertext_sha256:
            raise RuntimeError("Transfer server returned an unexpected ciphertext hash")
        blob_url = upload.get("url") or f"{server}/{ciphertext_sha256}"
        expires_at = int(time()) + expires_in
        descriptor_value = RecordTransferDescriptor(
                blob_url=str(blob_url),
                ciphertext_sha256=ciphertext_sha256,
                secret=secret,
                expires_at=expires_at,
            )
        descriptor = (
            encode_record_presentation_descriptor(descriptor_value)
            if _capability == "presentation"
            else encode_record_transfer_descriptor(descriptor_value)
        )
        return {
            "descriptor": descriptor,
            "expires_at": expires_at,
            "label": record_name,
            "has_original": blob_data is not None,
            "server": server,
            "ciphertext_sha256": ciphertext_sha256,
        }

    async def create_record_presentation(
        self,
        record_name: str,
        *,
        expires_in: int = 3600,
        blossom_transfer_server: str | None = None,
        public_only: bool = False,
        originator_handle: str | None = None,
    ) -> Dict[str, Any]:
        """Create a view-only record presentation bearer capability."""

        return await self.create_record_transfer(
            record_name,
            expires_in=expires_in,
            blossom_transfer_server=blossom_transfer_server,
            _capability="presentation",
            public_only=public_only,
            originator_handle=originator_handle,
        )

    async def inspect_record_transfer(
        self,
        descriptor_value: str,
        *,
        allowed_servers: List[str] | None = None,
        recipient_pubkey: str | None = None,
    ) -> Dict[str, Any]:
        """Validate and decrypt transfer metadata without storing the record."""

        from .record_transfer import record_fingerprints

        descriptor, envelope, _ = self._read_record_transfer(
            descriptor_value,
            allowed_servers=allowed_servers,
        )
        return {
            **record_fingerprints(envelope, recipient_pubkey or getattr(self, "pubkey_hex", None)),
            "label": envelope.label,
            "originator_handle": envelope.originator_handle,
            "record_type": envelope.record_type,
            "has_original": envelope.blob_data is not None,
            "blob_type": envelope.blob_type,
            "expires_at": descriptor.expires_at,
            "server": descriptor.server,
        }

    async def inspect_record_presentation(
        self,
        descriptor_value: str,
        *,
        allowed_servers: List[str] | None = None,
    ) -> Dict[str, Any]:
        """Decrypt presentation content for display without storing it."""

        descriptor, envelope, _ = self._read_record_transfer(
            descriptor_value,
            allowed_servers=allowed_servers,
            presentation=True,
        )
        return {
            "label": envelope.label,
            "originator_handle": envelope.originator_handle,
            "record_type": envelope.record_type,
            "payload": envelope.payload,
            "has_original": envelope.blob_data is not None,
            "blob_data": envelope.blob_data,
            "blob_type": envelope.blob_type,
            "blob_sha256": (
                hashlib.sha256(envelope.blob_data).hexdigest()
                if envelope.blob_data is not None
                else None
            ),
            "expires_at": descriptor.expires_at,
            "server": descriptor.server,
        }

    async def delete_record_transfer(
        self,
        descriptor_value: str,
        *,
        allowed_servers: List[str] | None = None,
    ) -> Dict[str, Any]:
        """Delete a temporary transfer using its transfer-scoped authority."""

        normalized_descriptor = str(descriptor_value or "").strip()
        descriptor = (
            decode_record_presentation_descriptor(
                normalized_descriptor,
                require_unexpired=False,
            )
            if normalized_descriptor.lower().startswith(RECORD_PRESENTATION_PREFIX)
            else decode_record_transfer_descriptor(
                normalized_descriptor,
                require_unexpired=False,
            )
        )
        if not self._record_transfer_server_allowed(
            descriptor.server,
            allowed_servers,
        ):
            raise RecordTransferError(
                "Record transfer server is not allowed by this application"
            )
        authority_nsec = Keys(
            priv_k=derive_record_transfer_authority_hex(descriptor.secret)
        ).private_key_bech32()
        client = BlossomClient(
            nsec=authority_nsec,
            default_servers=[descriptor.server],
        )
        from python_blossom.errors import NotFound

        def delete_or_confirm_absent():
            try:
                client.delete_blob(server=descriptor.server, sha256=descriptor.ciphertext_sha256)
            except NotFound:
                # A recipient can remove the temporary copy after import. A
                # DELETE 404 alone can also mean wrong owner, so independently
                # confirm absence at the exact blob path before accepting it.
                try:
                    client.head_blob(server=descriptor.server,
                                     sha256=descriptor.ciphertext_sha256, use_auth=True)
                except NotFound:
                    return True
                raise RecordTransferError("Temporary transfer is still available")
            return False

        try:
            already_absent = await asyncio.to_thread(
                delete_or_confirm_absent,
            )
        except Exception as exc:
            self.logger.warning(
                "op=delete_record_transfer status=failed error_type=%s",
                type(exc).__name__,
            )
            raise RecordTransferError(
                "Temporary record transfer deletion could not be confirmed"
            ) from exc
        return {
            "status": "DELETED",
            "transfer_deleted": True,
            "already_absent": already_absent,
            "server": descriptor.server,
            "ciphertext_sha256": descriptor.ciphertext_sha256,
        }

    async def accept_record_transfer(
        self,
        descriptor_value: str,
        *,
        record_name: str | None = None,
        allowed_servers: List[str] | None = None,
        delete_transfer: bool = True,
    ) -> Dict[str, Any]:
        """Import a transfer and delete its temporary ciphertext after storage."""

        descriptor, envelope, client = self._read_record_transfer(
            descriptor_value,
            allowed_servers=allowed_servers,
        )
        destination_label = str(record_name or envelope.label).strip()
        if not destination_label:
            raise RecordTransferError("Record transfer destination label is required")
        await self.put_record(
            destination_label,
            envelope.payload,
            record_type=envelope.record_type,
            blob_data=envelope.blob_data,
            blob_type=envelope.blob_type,
        )
        deleted = False
        delete_error = None
        if delete_transfer:
            try:
                client.delete_blob(
                    server=descriptor.server,
                    sha256=descriptor.ciphertext_sha256,
                )
                deleted = True
            except Exception as exc:
                delete_error = str(exc)
                self.logger.warning(
                    "op=accept_record_transfer status=cleanup_failed error_type=%s",
                    type(exc).__name__,
                )
        return {
            "status": "OK",
            "label": destination_label,
            "has_original": envelope.blob_data is not None,
            "transfer_deleted": deleted,
            "cleanup_error": delete_error,
        }

    async def put_record(
        self,
        record_name,
        record_value,
        record_type="generic",
        record_kind: int = 37375,
        record_origin: str = None,
        blob_data: bytes = None,
        blob_type: str = None,
        relays: List[str] | str | None = None,
        verify_timeout: float = RECORD_PUBLISH_VERIFY_TIMEOUT_SECONDS,
        return_result: bool = False,
        preserve_existing_blob: bool = False,
    ):
        if record_origin:
            record_name = ':'.join([record_origin,record_name])

        self.logger.debug("op=put_record status=start kind=%s", record_kind)
        base_label = record_name.split(":", 1)[-1] if record_origin else record_name
        if (
            record_name in INTERNAL_RECORD_LABELS
            or base_label in INTERNAL_RECORD_LABELS
            or str(record_name).startswith("__acorn_")
        ):
            raise ValueError(
                f"{record_name!r} is reserved for Acorn internal state"
            )

        blossom_server = self._default_blossom_home_server()
        mime_type_guess = None
        effective_mime_source = None
        detected_mime = None
        origsha256 = None
        encrypt_parms = None
        blob_ref = None
        blob_service_npubs: List[str] = []
        sha256 = None
        existing_blob = None
        if preserve_existing_blob:
            try:
                candidate = await self.get_record_safebox(
                    record_name=record_name,
                    record_kind=record_kind,
                    relays=relays,
                )
            except ValueError as exc:
                if "No event found" not in str(exc):
                    raise
            else:
                if candidate.blobsha256:
                    existing_blob = candidate

        if blob_data:
            self.logger.debug("op=put_record status=blob_upload_start")
            origsha256 = hashlib.sha256(blob_data).hexdigest()
            (
                mime_type_guess,
                effective_mime_source,
                detected_mime,
            ) = _effective_blob_mime(
                blob_data,
                declared_mime=blob_type,
            )
            blob_key = os.urandom(32)
            encrypt_result: EncryptionResult = encrypt_bytes(blob_data, blob_key)
            encrypt_parms = EncryptionParms(
                alg=encrypt_result.alg,
                key=blob_key.hex(),
                iv=encrypt_result.iv.hex(),
            )
            client = BlossomClient(
                nsec=self.privkey_bech32,
                default_servers=[blossom_server],
            )
            upload_result = await asyncio.to_thread(
                client.upload_blob, blossom_server,
                data=encrypt_result.cipherbytes,
                mime_type=DEFAULT_BLOB_MIME,
                description="Blob to server",
            )
            sha256 = upload_result["sha256"]
            uploaded_blob_ref = upload_result.get(
                "url",
                f"{blossom_server}/{sha256}",
            )
            blob_service_npub = await self.discover_blossom_service_identity(
                blossom_server
            )
            if blob_service_npub:
                blob_service_npubs = [blob_service_npub]
                blob_ref = None
            else:
                blob_ref = uploaded_blob_ref
            self.logger.debug(
                "op=put_record status=blob_uploaded sha256=%s",
                sha256,
            )
        elif existing_blob is not None:
            # Updating a record's payload must not silently detach its existing
            # encrypted attachment. The relay record remains authoritative for
            # the attachment metadata and decryption material.
            mime_type_guess = _record_effective_mime(existing_blob)
            effective_mime_source = getattr(existing_blob, "effective_mime_source", None)
            detected_mime = getattr(existing_blob, "detected_mime", None)
            sha256 = existing_blob.blobsha256
            blob_service_npubs = list(
                getattr(existing_blob, "blob_service_npubs", []) or []
            )
            blob_ref = (
                None if blob_service_npubs else existing_blob.blobref
            )
            origsha256 = existing_blob.origsha256
            encrypt_parms = existing_blob.encryptparms

        record_obj = SafeboxRecord(
            tag=[record_name],
            type=record_type,
            payload=record_value,
            blobref=blob_ref,
            blobtype=mime_type_guess,
            effective_mime=mime_type_guess,
            effective_mime_source=effective_mime_source,
            detected_mime=detected_mime,
            blobsha256=sha256,
            blob_service_npubs=blob_service_npubs,
            origsha256=origsha256,
            encryptparms=encrypt_parms,
        )
        record_json_str = record_obj.model_dump_json(
            exclude={"blobref"} if blob_service_npubs else None
        )
        write_relays = self._record_relay_pool(relays)

        # A failed verification does not prove the write was rejected. Keep
        # both existing and newly uploaded ciphertext on an uncertain outcome:
        # deleting either could break an event that a relay already accepted.
        publish_result = await self.set_wallet_info(
            record_name,
            record_json_str,
            replicate_relays=write_relays,
            record_kind=record_kind,
            verify=True,
            verify_timeout=verify_timeout,
            preflight_existing=preserve_existing_blob,
        )

        # The encrypted event is authoritative. Do not couple record writes to
        # the legacy wallet tag index: doing so would require loading proofs and
        # funds state before an otherwise independent record operation.
        if int(record_kind) == 37375:
            await self._update_record_catalog_best_effort(
                label=record_name,
                modified_at=int(time()),
                event_id=str(publish_result.get("event_id") or "") or None,
            )

        replaced_blob_cleanup = None
        if (
            existing_blob is not None
            and blob_data
            and existing_blob.blobsha256
            and existing_blob.blobsha256 != sha256
        ):
            replaced_blob_cleanup = {
                "sha256": existing_blob.blobsha256,
                "deleted": False,
                "servers": [],
            }
            cleanup_servers = await self.resolve_blob_servers(
                existing_blob,
                capability="blossom.delete",
            )
            client = BlossomClient(
                nsec=self.privkey_bech32,
                default_servers=cleanup_servers,
            )
            for server in cleanup_servers:
                try:
                    await asyncio.to_thread(client.delete_blob, server=server, sha256=existing_blob.blobsha256)
                    replaced_blob_cleanup["servers"].append(
                        {"server": server, "deleted": True}
                    )
                    replaced_blob_cleanup["deleted"] = True
                except Exception as exc:
                    replaced_blob_cleanup["servers"].append(
                        {"server": server, "deleted": False, "error": str(exc)}
                    )
        if return_result:
            return {
                "status": "OK",
                "label": record_name,
                "kind": int(record_kind),
                "event_id": publish_result["event_id"],
                "relays": publish_result["relays"],
                "verified": publish_result["verified"],
                "verification": publish_result["verification"],
                "blobref": blob_ref,
                "effective_mime": mime_type_guess,
                "blobsha256": sha256,
                "blob_service_npubs": blob_service_npubs,
                "replaced_blob_cleanup": replaced_blob_cleanup,
            }
        return record_name
    
    async def update_tags(self,tag_values):
        
        for tag_value in tag_values:
            if tag_value[0]=="user_record":
                if tag_value in self.acorn_tags:
                    self.logger.debug("op=update_tags status=user_record_exists")
                else:
                    self.acorn_tags.append(tag_value)
            elif tag_value[0]=="balance":
                for index, each in enumerate(self.acorn_tags):
                    if each[0]=="balance":
                        self.acorn_tags[index]=tag_value
            elif tag_value[0] == "owner":
                for index, each in enumerate(self.acorn_tags):
                    if each[0]=="owner":
                        self.acorn_tags[index]=tag_value
            elif tag_value[0] == "local_currency":
                for index, each in enumerate(self.acorn_tags):
                    if each[0]=="local_currency":
                        self.acorn_tags[index]=tag_value
            elif tag_value[0] == "ecash_latest":
                for index, each in enumerate(self.acorn_tags):
                    if each[0]=="ecash_latest":
                        self.acorn_tags[index]=tag_value
            
        
        # print(f"update tags: {self.acorn_tags}")
        await self.set_wallet_info(label=self.name,label_info=json.dumps(self.acorn_tags))

    async def _mint_proofs(self, quote:str, amount:int, mint:str=None):
        # print("mint proofs")
        lock_acquired = False
        try:
            await self.acquire_lock()
            lock_acquired = True
            await self._preflight_proof_persistence()
            headers = { "Content-Type": "application/json"}
            timeout = httpx.Timeout(20.0, connect=5.0)
            mint_base_url = normalize_mint_url(mint or self.home_mint)
            keyset_url = f"{mint_base_url}/v1/keysets"

            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(keyset_url, headers=headers)
                response.raise_for_status()
                keysets_json = response.json()
                keysets_obj = KeysetsResponse(**keysets_json)
                active_sat_keyset = next(
                    (
                        each
                        for each in keysets_obj.keysets
                        if each.active and each.unit.lower() == "sat"
                    ),
                    None,
                )
                if active_sat_keyset is None:
                    raise ValueError("mint does not advertise an active sat keyset")
                keyset = active_sat_keyset.id

            self.known_mints[keyset] = mint_base_url

            # print("id:", keysets_obj.keysets[0].id)

            blinded_messages=[]
            blinded_values =[]
            powers_of_2 = powers_of_2_sum(int(amount))
            
            
            for each in powers_of_2:
                secret = secrets.token_hex(32)
                B_, r, Y = step1_alice(secret)
                blinded_values.append((B_,r, secret, Y))
                
                blinded_messages.append(    BlindedMessage( amount=each,
                                                            id=keyset,
                                                            B_=B_.serialize().hex(),
                                                            ).model_dump(exclude={"Y"})
                                                            
                                        )
            # print("blinded values, blinded messages:", blinded_values, blinded_messages)
            mint_url = f"{mint_base_url}/v1/mint/bolt11"


            # blinded_message = BlindedMessage(amount=amount,id=keyset,B_=B_.serialize().hex())
            # print(blinded_message)
            request_body = {
                                "quote"     : quote,
                                "outputs"   : blinded_messages
                            }
            # print(request_body)
            
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(mint_url, json=request_body, headers=headers)
                response.raise_for_status()
                promises = response.json()['signatures']
                # print("promises:", promises)
           

            
            mint_key_url = f"{mint_base_url}/v1/keys/{keyset}"

            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(mint_key_url, headers=headers)
                response.raise_for_status()
                response_keysets = response.json()["keysets"]
                response_keyset = next(
                    (
                        candidate
                        for candidate in response_keysets
                        if str(candidate.get("id") or "") == str(keyset)
                    ),
                    None,
                )
                if response_keyset is None and len(response_keysets) == 1:
                    # Some mints omit the keyset id from an exact
                    # /v1/keys/<id> response.
                    response_keyset = response_keysets[0]
                if response_keyset is None:
                    raise RuntimeError(
                        f"mint did not return keys for output keyset {keyset}"
                    )
                keys = response_keyset["keys"]

            proof_objs = []
            i = 0
            
            for each in promises:
                pub_key_c = PublicKey()
                # print("each:", each['C_'])
                pub_key_c.deserialize(unhexlify(each['C_']))
                promise_amount = each['amount']
                A = keys[str(int(promise_amount))]
                # A = keys[str(j)]
                pub_key_a = PublicKey()
                pub_key_a.deserialize(unhexlify(A))
                r = blinded_values[i][1]
                # print(pub_key_c, promise_amount,A, r)
                C = step3_alice(pub_key_c,r,pub_key_a)
                
                proof = Proof ( amount= promise_amount,
                            id = keyset,
                            secret=blinded_values[i][2],
                            C=C.serialize().hex(),
                            Y=blinded_values[i][3].serialize().hex()
                )

                proof_objs.append(proof)
                
                i+=1
            
            self.logger.debug(
                "op=mint_proofs status=received proofs=%s amount=%s",
                len(proof_objs),
                sum(each.amount for each in proof_objs),
            )

            # Persist and verify the newly minted bearer proofs before exposing
            # them through the in-memory wallet state. Callers such as the CLI
            # and Safebox Web write transaction history immediately after this
            # method returns, so self.balance must represent the post-deposit
            # balance rather than the state loaded before minting.
            await self.add_proofs_obj(proof_objs, verify=True)
            self.proofs = self._deduplicate_proofs([*self.proofs, *proof_objs])
            self.balance = sum(each.amount for each in self.proofs)
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as e:
            error_detail = str(e)
            if isinstance(e, httpx.HTTPStatusError):
                response_detail = e.response.text.strip()
                if response_detail:
                    error_detail = f"{error_detail}; mint response: {response_detail}"
            self.logger.error(
                "op=mint_proofs status=failed amount=%s mint=%s error=%s",
                amount,
                mint,
                error_detail,
            )
            raise RuntimeError(
                f"Error in mint_proofs ({type(e).__name__}): {error_detail}"
            ) from e
        
        finally:
            if lock_acquired:
                await self.release_lock()

        return True

    async def get_quote_state(self, quote: str, mint: str = None) -> mintQuote:
        """Read a Lightning mint quote without issuing or writing proofs."""

        mint_base_url = normalize_mint_url(mint or self.home_mint)
        url = f"{mint_base_url}/v1/mint/quote/bolt11/{quote}"
        headers = {"Content-Type": "application/json"}
        timeout = httpx.Timeout(10.0, connect=5.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            return mintQuote(**response.json())

    async def check_quote(self, quote:str, amount:int, mint:str = None):
        self.logger.debug("op=check_quote status=start amount=%s mint=%s", amount, mint)

        success_mint = True
        lninvoice = None
        mint_base_url = normalize_mint_url(mint or self.home_mint)

        self.logger.debug("op=check_quote status=request mint=%s", mint or self.home_mint)

        try:
            mint_quote = await self.get_quote_state(quote, mint_base_url)
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
            self.logger.warning(
                "op=check_quote status=failed amount=%s mint=%s error=%s",
                amount,
                mint,
                exc,
            )
            return False, None

        if mint_quote.paid == True or mint_quote.state.upper() == "PAID":
            self.logger.debug("op=check_quote status=paid amount=%s", amount)
            try:
                success_mint = await self._mint_proofs(mint_quote.quote, amount, mint_base_url)
            except (RuntimeError, httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
                # Treat minting failures as transient so polling can continue and/or timeout cleanly.
                self.logger.warning(
                    "op=check_quote status=mint_failed amount=%s mint=%s error=%s",
                    amount,
                    mint,
                    exc,
                )
                return False, None
            lninvoice = mint_quote.request
        else:
            success_mint = False
      

        return success_mint, lninvoice

    @staticmethod
    def _normalize_pending_deposit(entry: dict) -> dict:
        """Validate one encrypted relay-backed Lightning deposit intent."""

        if not isinstance(entry, dict):
            raise ValueError("Pending deposit entry must be an object")
        quote = str(entry.get("quote") or "").strip()
        invoice = str(entry.get("invoice") or "").strip()
        mint = normalize_mint_url(str(entry.get("mint") or ""))
        amount = int(entry.get("amount") or 0)
        status = str(entry.get("status") or "pending").strip().lower()
        created_at = int(entry.get("created_at") or 0)
        if not quote or len(quote) > 512:
            raise ValueError("Pending deposit quote is invalid")
        if not invoice or len(invoice) > 4096:
            raise ValueError("Pending deposit invoice is invalid")
        if amount <= 0:
            raise ValueError("Pending deposit amount must be positive")
        if status not in {"pending", "proofs_persisted"}:
            raise ValueError("Pending deposit status is invalid")
        return {
            "version": 1,
            "quote": quote,
            "amount": amount,
            "invoice": invoice,
            "mint": mint,
            "status": status,
            "created_at": created_at,
        }

    async def get_pending_deposits(self) -> List[dict]:
        """Return outstanding Lightning mint quotes from encrypted relay state."""

        raw = await self.get_wallet_info(label=PENDING_DEPOSITS_LABEL)
        if not raw:
            return []
        try:
            loaded = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise RuntimeError("Pending deposit state is unreadable") from exc
        if not isinstance(loaded, list):
            raise RuntimeError("Pending deposit state has an invalid format")
        try:
            entries = [self._normalize_pending_deposit(entry) for entry in loaded]
        except (TypeError, ValueError) as exc:
            raise RuntimeError("Pending deposit state has an invalid entry") from exc
        entries.sort(key=lambda entry: (entry["created_at"], entry["quote"]))
        return entries

    async def _save_pending_deposits(self, entries: List[dict]) -> None:
        normalized = [self._normalize_pending_deposit(entry) for entry in entries]
        normalized.sort(key=lambda entry: (entry["created_at"], entry["quote"]))
        payload = json.dumps(normalized, separators=(",", ":"), sort_keys=True)
        await self.set_wallet_info(
            label=PENDING_DEPOSITS_LABEL,
            label_info=payload,
            verify=True,
        )
        for attempt in range(1, 6):
            try:
                observed = await self.get_pending_deposits()
                if observed == normalized:
                    return
            except RuntimeError:
                pass
            await asyncio.sleep(0.4 * attempt)
        raise RuntimeError(
            "Pending deposit state could not be verified on the home relay"
        )

    async def register_pending_deposit(
        self,
        *,
        quote: str,
        amount: int,
        invoice: str,
        mint: str | None = None,
    ) -> dict:
        """Persist a mint quote before exposing its invoice to a payer."""

        await self.acquire_lock()
        try:
            entry = self._normalize_pending_deposit(
                {
                    "version": 1,
                    "quote": quote,
                    "amount": amount,
                    "invoice": invoice,
                    "mint": mint or self.home_mint,
                    "status": "pending",
                    "created_at": int(time()),
                }
            )
            pending = await self.get_pending_deposits()
            pending = [
                existing
                for existing in pending
                if str(existing.get("quote")) != entry["quote"]
            ]
            pending.append(entry)
            await self._save_pending_deposits(pending)
            return entry
        finally:
            await self.release_lock()

    async def _update_pending_deposit(self, quote: str, **changes: Any) -> dict:
        await self.acquire_lock()
        try:
            pending = await self.get_pending_deposits()
            updated = None
            for index, entry in enumerate(pending):
                if str(entry.get("quote")) != str(quote):
                    continue
                updated = self._normalize_pending_deposit({**entry, **changes})
                pending[index] = updated
                break
            if updated is None:
                raise ValueError("Pending deposit quote was not found")
            await self._save_pending_deposits(pending)
            return updated
        finally:
            await self.release_lock()

    async def _remove_pending_deposit(self, quote: str) -> None:
        await self.acquire_lock()
        try:
            pending = await self.get_pending_deposits()
            remaining = [
                entry for entry in pending if str(entry.get("quote")) != str(quote)
            ]
            if remaining != pending:
                await self._save_pending_deposits(remaining)
        finally:
            await self.release_lock()

    async def finalize_pending_deposit(self, quote: str) -> dict:
        """Try once to claim a persisted quote; safe to call repeatedly."""

        pending = await self.get_pending_deposits()
        entry = next(
            (item for item in pending if str(item.get("quote")) == str(quote)),
            None,
        )
        if entry is None:
            return {"status": "NOT_FOUND", "quote": str(quote)}

        history_marker = f"cashu-mint:{entry['mint']}:{entry['quote']}"
        history = await self.get_tx_history()
        history_exists = any(
            str(item.get("description_hash") or "") == history_marker
            for item in history
        )
        if entry["status"] == "pending" and not history_exists:
            paid, _invoice = await self.check_quote(
                entry["quote"],
                entry["amount"],
                entry["mint"],
            )
            if not paid:
                return {**entry, "status": "PENDING"}
            entry = await self._update_pending_deposit(
                entry["quote"],
                status="proofs_persisted",
            )

        if not history_exists:
            await self.add_tx_history(
                tx_type="C",
                amount=entry["amount"],
                comment="acorn lightning invoice received",
                invoice=entry["invoice"],
                description_hash=history_marker,
            )
        await self._remove_pending_deposit(entry["quote"])
        return {**entry, "status": "COMPLETE"}
        
       
        # return await self._check_quote(quote, amount,mint)
    
    async def async_deposit(self, amount:int, mint:str = None)->cliQuote:
        mint_base_url = normalize_mint_url(mint or self.home_mint)
        url = f"{mint_base_url}/v1/mint/quote/bolt11"
       
        headers = { "Content-Type": "application/json"}
        mint_request = mintRequest(amount=amount)
        payload_json = mint_request.model_dump_json()
        timeout = httpx.Timeout(10.0, connect=5.0)

        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(url, data=payload_json, headers=headers)
                response.raise_for_status()
                response_json = response.json()
        except (httpx.HTTPError, ValueError, TypeError) as exc:
            self.logger.error(
                "op=async_deposit amount=%s mint=%s url=%s error=%s",
                amount,
                mint,
                url,
                exc,
            )
            raise RuntimeError(f"Deposit quote request failed: {exc}") from exc

        mint_quote = mintQuote(**response_json)
        invoice = response_json['request']
        quote = response_json['quote']
        self.logger.debug("op=async_deposit quote_received amount=%s mint_url=%s", amount, url)
        # print(self.powers_of_2_sum(int(amount)))
        # add quote as a replaceable event

        wallet_quote_list =[]
        
        success, lninvoice = await self.poll_for_payment(
            quote=quote,
            amount=amount,
            mint=mint_base_url,
        )

        return success, lninvoice 
        
       
    
    def deposit(self, amount:int, mint:str = None)->cliQuote:
        mint_base_url = normalize_mint_url(mint or self.home_mint)
        url = f"{mint_base_url}/v1/mint/quote/bolt11"
        try:
            headers = { "Content-Type": "application/json"}
            mint_request = mintRequest(amount=amount)
            mint_request_dump = mint_request.model_dump()
            payload_json = mint_request.model_dump_json()
            # Retry transient DNS/connect/read failures common on high-latency links.
            attempts = 4
            connect_timeout = 4.0
            read_timeout = 8.0
            last_error = None
            response = None
            for attempt in range(1, attempts + 1):
                try:
                    response = requests.post(
                        url,
                        data=payload_json,
                        headers=headers,
                        timeout=(connect_timeout, read_timeout),
                    )
                    status_code = getattr(response, "status_code", 200)
                    if 400 <= status_code < 500 and status_code not in (408, 429):
                        raise RuntimeError(
                            f"Mint quote request was rejected with HTTP {status_code} at {url}"
                        )
                    response.raise_for_status()
                    break
                except requests.exceptions.RequestException as exc:
                    last_error = exc
                    self.logger.warning(
                        "op=deposit status=quote_retry_failed attempt=%s/%s url=%s error=%s",
                        attempt,
                        attempts,
                        url,
                        exc,
                    )
                    if attempt < attempts:
                        sleep(0.4 * attempt)
                        continue
                    status_code = getattr(getattr(exc, "response", None), "status_code", None)
                    if status_code is not None:
                        raise RuntimeError(
                            f"Mint quote request failed after {attempts} attempts with HTTP "
                            f"{status_code} at {url}"
                        ) from exc
                    raise RuntimeError(
                        f"Mint quote endpoint was unreachable or timed out after {attempts} "
                        f"attempts at {url}"
                    ) from exc

            if response is None:
                raise RuntimeError(f"Mint quote endpoint unavailable at {url}: {last_error}")

            mint_quote = mintQuote(**response.json())
            # print(mint_quote)
            invoice = response.json()['request']
            quote = response.json()['quote']
            self.logger.debug("op=deposit status=invoice_received")
            # print(self.powers_of_2_sum(int(amount)))
            # add quote as a replaceable event

            wallet_quote_list =[]
            

        except RuntimeError:
            raise
        except (
            ValueError,
            TypeError,
            KeyError,
            IndexError,
            json.JSONDecodeError,
            httpx.HTTPError,
            requests.exceptions.RequestException,
        ) as e:
            raise RuntimeError(f"Deposit failed for mint {mint_base_url}: {e}") from e
         
        return cliQuote(invoice=invoice, quote=quote, mint_url=url)
        # return f"Please pay invoice \n{invoice} \nfor quote: \n{quote}."
    
    async def poll_for_payment(self, quote:str, amount: int, mint:str=None):
        start_time = time()  # Record the start time
        end_time = start_time + 120  # Set the loop to run for 120 seconds
        success = False
        lninvoice = None
        mint_base_url = normalize_mint_url(mint or self.home_mint)

        while time() < end_time:
            self.logger.debug("op=poll_for_payment status=checking amount=%s mint=%s", amount, mint_base_url)
            success, lninvoice = await self.check_quote(
                quote=quote,
                amount=amount,
                mint=mint_base_url,
            )
            if success:
                self.logger.info("op=poll_for_payment status=paid amount=%s", amount)
                break
            elapsed = time() - start_time
            # Faster polling in the early window for better UX, then taper.
            if elapsed < 20:
                await asyncio.sleep(1)
            elif elapsed < 60:
                await asyncio.sleep(2)
            else:
                await asyncio.sleep(3)

        self.logger.debug("op=poll_for_payment status=done amount=%s", amount)
        if not success:
            self.logger.warning("op=poll_for_payment status=timeout amount=%s", amount)
            raise TimeoutError("Polling has timed out.")
        return success, lninvoice
        
    
    async def _request_melt_quote_for_invoice(
        self,
        mint: str,
        invoice: str,
        *,
        timeout: httpx.Timeout | None = None,
    ) -> PostMeltQuoteResponse:
        mint_base_url = normalize_mint_url(mint)
        melt_quote_url = f"{mint_base_url}/v1/melt/quote/bolt11"
        headers = {"Content-Type": "application/json"}
        data_to_send = {"request": invoice, "unit": "sat"}
        async with httpx.AsyncClient(
            timeout=timeout or httpx.Timeout(30.0, connect=5.0)
        ) as client:
            response = await client.post(
                url=melt_quote_url,
                json=data_to_send,
                headers=headers,
            )
            response.raise_for_status()
            return PostMeltQuoteResponse(**response.json())

    @staticmethod
    def _input_fee_sats(input_fee_ppk: int, input_count: int) -> int:
        if input_fee_ppk <= 0 or input_count <= 0:
            return 0
        return math.ceil((int(input_fee_ppk) * int(input_count)) / 1000)

    def _melt_amount_with_input_fee(
        self,
        base_amount: int,
        input_fee_ppk: int,
    ) -> tuple[int, int]:
        """Return the smallest proof total that covers a melt and its input fee.

        Melt inputs are freshly swapped into binary denominations. Because the
        mint charges ``input_fee_ppk`` for each proof submitted to ``/melt``,
        the fee depends on the number of proofs needed to represent the total.
        Search upward for the first amount whose net value covers the invoice
        plus the Lightning fee reserve.
        """

        required_net = int(base_amount)
        if required_net < 0:
            raise ValueError("melt amount must not be negative")
        input_fee_ppk = max(0, int(input_fee_ppk))
        candidate = required_net
        while True:
            proof_count = len(self.powers_of_2_sum(candidate))
            input_fee = self._input_fee_sats(input_fee_ppk, proof_count)
            if candidate - input_fee >= required_net:
                return candidate, input_fee
            candidate += 1

    @staticmethod
    def _format_lightning_fee_breakdown(
        *,
        mint_fees: int,
        lightning_fee_reserve: int,
        lightning_fee: int | None = None,
        lightning_fee_return: int = 0,
    ) -> str:
        actual_lightning_fee = int(
            lightning_fee_reserve
            if lightning_fee is None
            else lightning_fee
        )
        lines = [
            "Fee breakdown:",
            f"- Mint fees: {int(mint_fees)} sats",
            f"- Lightning fee: {actual_lightning_fee} sats",
        ]
        if int(lightning_fee_reserve) or int(lightning_fee_return):
            lines.extend(
                [
                    (
                        "- Lightning fee reserve: "
                        f"{int(lightning_fee_reserve)} sats"
                    ),
                    (
                        "- Lightning fee returned: "
                        f"{int(lightning_fee_return)} sats"
                    ),
                ]
            )
        return "\n".join(lines)

    @staticmethod
    def _melt_blank_output_count(fee_reserve: int) -> int:
        """Return the number of NUT-08 outputs needed for a fee reserve."""

        reserve = int(fee_reserve)
        if reserve < 0:
            raise ValueError("Lightning fee reserve cannot be negative")
        if reserve == 0:
            return 0
        return max(math.ceil(math.log2(reserve)), 1)

    @classmethod
    def _prepare_melt_change_outputs(
        cls,
        *,
        keyset: str,
        fee_reserve: int,
    ) -> tuple[List[dict], List[dict]]:
        """Create NUT-08 blank outputs and durable unblinding material."""

        outputs: List[dict] = []
        recovery: List[dict] = []
        for _ in range(cls._melt_blank_output_count(fee_reserve)):
            secret = secrets.token_hex(32)
            blinded_point, blinding_factor, y_point = step1_alice(secret)
            outputs.append(
                BlindedMessage(
                    amount=1,
                    id=str(keyset),
                    B_=blinded_point.serialize().hex(),
                ).model_dump(exclude={"Y"})
            )
            recovery.append(
                {
                    "id": str(keyset),
                    "secret": secret,
                    "r": blinding_factor.private_key.hex(),
                    "Y": y_point.serialize().hex(),
                }
            )
        return outputs, recovery

    async def _mint_supports_nut08(
        self,
        mint: str,
        *,
        timeout: httpx.Timeout | None = None,
    ) -> bool:
        """Return whether the mint explicitly advertises NUT-08 support."""

        info_url = f"{normalize_mint_url(mint)}/v1/info"
        try:
            async with httpx.AsyncClient(
                timeout=timeout or httpx.Timeout(10.0, connect=5.0)
            ) as client:
                response = await client.get(info_url)
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError, TypeError, json.JSONDecodeError) as exc:
            self.logger.warning(
                "op=nut08 status=info_unavailable mint=%s error=%s",
                normalize_mint_url(mint),
                _exception_detail(exc),
            )
            return False
        nuts = payload.get("nuts") if isinstance(payload, dict) else None
        setting = nuts.get("8") if isinstance(nuts, dict) else None
        return isinstance(setting, dict) and setting.get("supported") is True

    async def _unblind_melt_change(
        self,
        entry: dict,
        payload: dict,
    ) -> List[Proof]:
        """Recover NUT-08 change proofs from a terminal melt response."""

        raw_change = payload.get("change") if isinstance(payload, dict) else None
        if not raw_change:
            return []
        if not isinstance(raw_change, list):
            raise PaymentFinalizationError(
                "Mint returned malformed Lightning fee change. Do not retry; "
                "restart Acorn to resume finalization."
            )
        recovery = entry.get("change_outputs")
        if not isinstance(recovery, list) or len(raw_change) > len(recovery):
            raise PaymentFinalizationError(
                "Mint returned Lightning fee change without sufficient recovery "
                "material. Do not retry the payment."
            )

        mint = normalize_mint_url(str(entry["mint"]))
        keys_by_keyset: dict[str, dict] = {}
        proofs: List[Proof] = []
        timeout = httpx.Timeout(20.0, connect=5.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                for index, signature in enumerate(raw_change):
                    if not isinstance(signature, dict):
                        raise TypeError("change signature was not a JSON object")
                    material = recovery[index]
                    keyset = str(signature.get("id") or material.get("id") or "")
                    if not keyset or keyset != str(material.get("id") or ""):
                        raise ValueError("change signature keyset did not match its output")
                    amount = int(signature["amount"])
                    if amount <= 0:
                        raise ValueError("change signature amount must be positive")

                    if keyset not in keys_by_keyset:
                        response = await client.get(f"{mint}/v1/keys/{keyset}")
                        response.raise_for_status()
                        keysets = response.json().get("keysets") or []
                        selected = next(
                            (
                                candidate
                                for candidate in keysets
                                if str(candidate.get("id") or "") == keyset
                            ),
                            keysets[0] if len(keysets) == 1 else None,
                        )
                        if not isinstance(selected, dict):
                            raise ValueError("mint did not return the change keyset")
                        keys_by_keyset[keyset] = selected.get("keys") or {}

                    serialized_key = keys_by_keyset[keyset].get(str(amount))
                    if not serialized_key:
                        raise ValueError(
                            f"mint did not return a key for change amount {amount}"
                        )
                    blinded_signature = PublicKey()
                    blinded_signature.deserialize(unhexlify(signature["C_"]))
                    mint_key = PublicKey()
                    mint_key.deserialize(unhexlify(serialized_key))
                    blinding_factor = PrivateKey(
                        privkey=bytes.fromhex(str(material["r"])),
                        raw=True,
                    )
                    secret = str(material["secret"])
                    y_point = hash_to_curve(secret.encode("utf-8"))
                    if y_point.serialize().hex() != str(material.get("Y") or ""):
                        raise ValueError("change recovery secret does not match its Y")
                    signature_point = step3_alice(
                        blinded_signature,
                        blinding_factor,
                        mint_key,
                    )
                    proofs.append(
                        Proof(
                            amount=amount,
                            id=keyset,
                            secret=secret,
                            C=signature_point.serialize().hex(),
                            Y=y_point.serialize().hex(),
                        )
                    )
        except PaymentFinalizationError:
            raise
        except Exception as exc:
            raise PaymentFinalizationError(
                "Mint confirmed the Lightning payment, but fee change could not "
                "be recovered. Do not retry; restart Acorn to resume "
                f"finalization. Error: {_exception_detail(exc)}"
            ) from exc

        reserve = int(entry.get("lightning_fee_reserve") or 0)
        returned = sum(proof.amount for proof in proofs)
        if returned > reserve:
            raise PaymentFinalizationError(
                "Mint returned more Lightning fee change than was reserved. "
                "Do not retry the payment."
            )
        return proofs

    def _select_proofs_for_net_amount(
        self,
        proofs: Sequence[Proof],
        net_amount: int,
        input_fee_ppk: int,
    ) -> tuple[List[Proof], List[Proof], int]:
        """Select proofs whose value after their swap input fee covers an amount."""

        available = list(proofs)
        selected: List[Proof] = []
        selected_amount = 0
        while True:
            input_fee = self._input_fee_sats(input_fee_ppk, len(selected))
            if selected_amount - input_fee >= int(net_amount):
                return selected, available, input_fee
            if not available:
                raise ValueError(
                    f"proofs cannot cover {net_amount} sats after mint input fees"
                )
            proof = available.pop()
            selected.append(proof)
            selected_amount += int(proof.amount)

    async def _keyset_input_fee_ppk(self, keyset_id: str) -> int:
        """Return the mint-advertised input fee for a wallet keyset."""

        mint = self.known_mints.get(keyset_id)
        if not mint:
            raise RuntimeError(f"Missing mint mapping for keyset {keyset_id}")
        mint_base_url = normalize_mint_url(mint)
        timeout = httpx.Timeout(30.0, connect=5.0)
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.get(f"{mint_base_url}/v1/keysets")
                response.raise_for_status()
                payload = response.json()
        except httpx.TransportError as exc:
            detail = str(exc).strip() or type(exc).__name__
            raise RetryablePreSwapError(
                f"Unable to read keyset fees from {mint_base_url}: {detail}"
            ) from exc
        except (httpx.HTTPError, json.JSONDecodeError, TypeError, ValueError) as exc:
            detail = str(exc).strip() or type(exc).__name__
            raise RuntimeError(
                f"Unable to read keyset fees from {mint_base_url}: {detail}"
            ) from exc

        keysets = payload.get("keysets", []) if isinstance(payload, dict) else []
        keyset_info = next(
            (item for item in keysets if str(item.get("id") or "") == str(keyset_id)),
            None,
        )
        if keyset_info is None:
            raise RuntimeError(
                f"Mint {mint_base_url} does not advertise keyset {keyset_id}"
            )
        try:
            return max(0, int(keyset_info.get("input_fee_ppk") or 0))
        except (TypeError, ValueError) as exc:
            raise RuntimeError(
                f"Mint {mint_base_url} advertised an invalid input fee for keyset {keyset_id}"
            ) from exc

    async def _select_melt_candidate(self, invoice, amount, keyset_proofs, keyset_amounts, *, timeout, headers):
        """Try quote/fee checks only; never swap or submit a melt here."""
        last_error = None
        for key in sorted(keyset_amounts, key=lambda k: keyset_amounts[k]):
            if keyset_amounts[key] < amount:
                continue
            try:
                fee_ppk = await self._keyset_input_fee_ppk(key)
                mint = normalize_mint_url(self.known_mints[key])
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(
                        url=f"{mint}/v1/melt/quote/bolt11",
                        json={"request": invoice, "unit": "sat"}, headers=headers,
                    )
                    response.raise_for_status()
                quote = PostMeltQuoteResponse(**response.json())
                needed, input_fee = self._melt_amount_with_input_fee(
                    amount + int(quote.fee_reserve), fee_ppk,
                )
                selected, remaining, swap_fee = self._select_proofs_for_net_amount(
                    keyset_proofs[key], needed, fee_ppk,
                )
            except (RuntimeError, ValueError, TypeError, httpx.HTTPError) as exc:
                last_error = exc
                self.logger.warning(
                    "op=select_melt_candidate status=skipped keyset=%s error_type=%s",
                    key, type(exc).__name__,
                )
                continue
            return key, quote, needed, input_fee, selected, remaining, swap_fee, f"{mint}/v1/melt/bolt11"
        if last_error is not None:
            raise last_error
        raise ValueError("No single keyset can fund this Lightning payment")

    def _source_mint_keysets(self, source_mint: str) -> list[dict]:
        source_mint = normalize_mint_url(source_mint)
        all_proofs, keyset_amounts = self._proofs_by_keyset()
        rows = []
        for keyset, amount in keyset_amounts.items():
            mint = self.known_mints.get(keyset)
            if not mint:
                continue
            if normalize_mint_url(mint) != source_mint:
                continue
            rows.append(
                {
                    "keyset": keyset,
                    "mint": source_mint,
                    "amount": int(amount),
                    "proofs": list(all_proofs.get(keyset, [])),
                }
            )
        return sorted(rows, key=lambda row: (-row["amount"], row["keyset"]))

    async def _prepare_mint_transfer_quotes(
        self,
        *,
        source_mint: str,
        destination_mint: str,
        receive_amount: int,
        source_available: int,
        full_amount: bool,
        input_fee_ppk: int = 0,
        source_proofs: Sequence[Proof] | None = None,
    ) -> dict:
        candidate = int(receive_amount)
        if candidate <= 0:
            raise ValueError("transfer amount must be positive")

        while candidate > 0:
            destination_quote = self.deposit(candidate, destination_mint)
            source_melt_quote = await self._request_melt_quote_for_invoice(
                source_mint,
                destination_quote.invoice,
            )
            source_fee = int(source_melt_quote.fee_reserve)
            source_melt_total, melt_input_fee = self._melt_amount_with_input_fee(
                candidate + source_fee,
                input_fee_ppk,
            )
            source_debit = source_melt_total
            source_swap_input_fee = 0
            if source_proofs is not None:
                try:
                    _selected, _remaining, source_swap_input_fee = (
                        self._select_proofs_for_net_amount(
                            source_proofs,
                            source_melt_total,
                            input_fee_ppk,
                        )
                    )
                except ValueError:
                    source_debit = source_available + 1
                else:
                    source_debit += source_swap_input_fee
            if source_debit <= source_available:
                return {
                    "receive_amount": candidate,
                    "source_fee_reserve": source_fee,
                    "source_melt_input_fee": melt_input_fee,
                    "source_swap_input_fee": source_swap_input_fee,
                    "source_melt_total": source_melt_total,
                    "source_debit": source_debit,
                    "destination_quote": destination_quote,
                    "source_melt_quote": source_melt_quote,
                }
            if not full_amount:
                raise ValueError(
                    f"source mint keyset has {source_available} sats, but "
                    f"{source_debit} sats are required to transfer {candidate} "
                    f"sats with fee reserve {source_fee}"
                )
            deficit = max(1, source_debit - source_available)
            candidate -= deficit

        raise ValueError("source mint balance is too small to cover Lightning fees")

    async def mint_transfer(
        self,
        source_mint: str,
        destination_mint: str,
        amount: int | None = None,
        *,
        full_amount: bool = False,
        comment: str = "mint transfer",
    ) -> dict:
        """Move value from one mint to another by paying a destination invoice."""

        source_mint = normalize_mint_url(source_mint)
        destination_mint = normalize_mint_url(destination_mint)
        if source_mint == destination_mint:
            raise ValueError("source and destination mints must be different")
        if full_amount:
            amount = None
        elif amount is None or int(amount) <= 0:
            raise ValueError("amount is required unless full_amount is true")

        await self.acquire_lock()
        try:
            await self._reconcile_spent_proofs_locked()
            await self._require_resolved_pending_melts()

            source_keysets = self._source_mint_keysets(source_mint)
            if not source_keysets:
                raise ValueError(f"no spendable proofs found for source mint {source_mint}")

            source_keyset = source_keysets[0]
            source_available = int(source_keyset["amount"])
            receive_amount = source_available if full_amount else int(amount)
            input_fee_ppk = await self._keyset_input_fee_ppk(
                source_keyset["keyset"]
            )
            prepared = await self._prepare_mint_transfer_quotes(
                source_mint=source_mint,
                destination_mint=destination_mint,
                receive_amount=receive_amount,
                source_available=source_available,
                full_amount=full_amount,
                input_fee_ppk=input_fee_ppk,
                source_proofs=source_keyset["proofs"],
            )

            amount_needed = int(prepared["source_melt_total"])
            keyset_proofs, _keyset_amounts = self._proofs_by_keyset()
            proofs_to_use, proofs_from_keyset, source_swap_input_fee = (
                self._select_proofs_for_net_amount(
                    keyset_proofs[source_keyset["keyset"]],
                    amount_needed,
                    input_fee_ppk,
                )
            )

            proofs_remaining = await self.swap_for_payment_multi(
                source_keyset["keyset"],
                proofs_to_use,
                amount_needed,
            )
            sum_proofs = 0
            spend_proofs = []
            keep_proofs = []
            for proof in proofs_remaining:
                sum_proofs += int(proof.amount)
                if sum_proofs <= amount_needed:
                    spend_proofs.append(proof)
                else:
                    keep_proofs.append(proof)

            source_melt_quote = prepared["source_melt_quote"]
            destination_quote = prepared["destination_quote"]
            melt_url = f"{source_mint}/v1/melt/bolt11"
            melt_payload = {
                "quote": source_melt_quote.quote,
                "inputs": [proof.to_dict() for proof in spend_proofs],
            }

            keyset_proofs[source_keyset["keyset"]] = (
                proofs_from_keyset + spend_proofs + keep_proofs
            )
            checkpoint_proofs: List[Proof] = []
            for key in keyset_proofs:
                checkpoint_proofs.extend(keyset_proofs[key])
            self.proofs = checkpoint_proofs
            self.balance = sum(each.amount for each in checkpoint_proofs)
            await self.write_proofs()

            payment_hash = None
            description_hash = None
            try:
                decoded_invoice = bolt11.decode(destination_quote.invoice)
                payment_hash = decoded_invoice.payment_hash
                description_hash = decoded_invoice.description_hash
            except Exception:
                pass

            pending_entry = {
                "quote": source_melt_quote.quote,
                "mint": source_mint,
                "keyset": source_keyset["keyset"],
                "spend_ys": [self._canonical_proof_y(each) for each in spend_proofs],
                "amount": int(prepared["receive_amount"]),
                "fee_reserve": int(
                    prepared["source_debit"] - prepared["receive_amount"]
                ),
                "mint_input_fee": int(prepared["source_melt_input_fee"]),
                "swap_input_fee": int(source_swap_input_fee),
                "comment": comment,
                "tendered_amount": None,
                "tendered_currency": "SAT",
                "invoice": destination_quote.invoice,
                "payment_hash": payment_hash,
                "invoice_description_hash": description_hash,
                "created_at": int(datetime.now().timestamp()),
                "operation": "mint_transfer",
                "destination_mint": destination_mint,
                "destination_quote": destination_quote.quote,
            }
            await self._upsert_pending_melt(pending_entry)

            try:
                outcome = await self._resolve_melt_submission(
                    melt_url=melt_url,
                    mint=source_mint,
                    quote=source_melt_quote.quote,
                    request_payload=melt_payload,
                    headers={"Content-Type": "application/json"},
                    timeout=httpx.Timeout(30.0, connect=5.0),
                )
            except PaymentFailedError:
                await self._remove_pending_melt(source_melt_quote.quote)
                raise
            if outcome["state"] == "UNPAID":
                await self._remove_pending_melt(source_melt_quote.quote)
                raise PaymentFailedError(
                    "mint transfer Lightning payment was not paid; "
                    "post-swap proofs remain in the wallet"
                )

            await self._finalize_paid_melt(pending_entry, outcome["payload"])
            await self._mint_proofs(
                destination_quote.quote,
                int(prepared["receive_amount"]),
                destination_mint,
            )
            await self.add_tx_history(
                tx_type="C",
                amount=int(prepared["receive_amount"]),
                comment=f"{comment} from {source_mint}",
            )
            await self.load_data()
            remaining_source = sum(
                row["amount"] for row in self._source_mint_keysets(source_mint)
            )
            return {
                "status": "OK",
                "source_mint": source_mint,
                "destination_mint": destination_mint,
                "source_keyset": source_keyset["keyset"],
                "source_balance_before": source_available,
                "source_balance_after": remaining_source,
                "receive_amount": int(prepared["receive_amount"]),
                "source_fee_reserve": int(prepared["source_fee_reserve"]),
                "source_debit": int(prepared["source_debit"]),
                "destination_quote": destination_quote.quote,
                "source_melt_quote": source_melt_quote.quote,
                "payment_hash": payment_hash,
                "melt_source": outcome["source"],
                "wallet_balance": self.get_balance(),
                "proof_count": len(self.proofs),
            }
        finally:
            await self.release_lock()


    def withdraw(self, lninvoice:str):

        msg_out = asyncio.run(self.pay_multi_invoice(lninvoice=lninvoice))
        
        return msg_out

    async def _confirm_withdrawal_owner(self, token):
        state = await measure("preflight_owner", self._read_wallet_lock())
        if (not state.get("active") or state.get("token") != token
                or (getattr(self, "_lease_event_id", None)
                    and state.get("event_id") != self._lease_event_id)):
            raise RuntimeError("Clear withdrawal lease lost before swap")

    async def _withdrawal_preflight(self):
        """Reuse one fresh, verified lease write on the same live relay socket."""
        connection = current_connection(self)
        if connection is None or not connection.verified_lease:
            if connection and getattr(self, "_lock_token", None):
                await self._confirm_withdrawal_owner(self._lock_token)
            return await self._preflight_proof_persistence()
        token, socket, write_started, event_id = connection.verified_lease
        connection.verified_lease = None
        if self._lock_owner != self._lock_actor() or self._lock_token != token:
            raise RuntimeError("Clear withdrawal lease changed before swap")
        await self._confirm_withdrawal_owner(token)
        if (connection.socket is not socket or socket.closed
                or monotonic() - write_started > 5):
            return await self._preflight_proof_persistence()
        return {"status": "OK", "relay_event_id": event_id}

    async def _preflight_proof_persistence(self) -> dict:
        """Require relay read-after-write before an irreversible mint operation."""

        marker = json.dumps(
            {
                "version": 1,
                "nonce": secrets.token_hex(16),
                "checked_at": int(time()),
            },
            separators=(",", ":"),
        )
        try:
            result = await self.set_wallet_info(
                label=PROOF_PERSISTENCE_PREFLIGHT_LABEL,
                label_info=marker,
                verify=True,
            )
        except Exception as exc:
            raise ProofRecoveryError(
                "Home relay failed the proof-persistence write/read preflight; "
                "no mint proofs were consumed. Retry later or migrate to a "
                "reliable home relay."
            ) from exc
        return {
            "status": "OK",
            "relay_event_id": result.get("event_id") if isinstance(result, dict) else None,
        }

    async def add_proofs_obj(
        self,
        proofs_arg: List[Proof],
        replicate_relays: List[str] = None,
        verify: bool = False,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
        prepare_only: bool = False,
        prepared_events: list[dict] | None = None,
    ):
        if prepare_only or prepared_events is not None:
            from .incoming import proofs_event, validate_proofs
            if not proofs_arg:
                raise ValueError('Proof delivery cannot be empty')
            if len({self.known_mints[p.id] for p in proofs_arg}) != 1:
                raise ValueError('A proof delivery must use one mint')
            if replicate_relays and replicate_relays != [self.home_relay]:
                raise ValueError('Prepared proof delivery currently uses the home relay only')
            if prepared_events is not None:
                events = prepared_events
            else:
                batches = batch_proofs_by_size(
                    NIP60Proofs(mint=self.known_mints[proofs_arg[0].id], proofs=proofs_arg),
                    self.max_proof_event_size,
                )
                events = [proofs_event(self, batch.proofs) for batch in batches]
            validate_proofs(self, events, proofs_arg)
            if prepare_only:
                return events
            for raw in events:
                if not await self._publish_incoming_event(self.home_relay, raw, private=True):
                    raise RuntimeError('Acorn proof delivery not confirmed')
            return {'status': 'OK', 'event_ids': [e['id'] for e in events], 'verified': True}

        records_to_write = []
        # my_enc = NIP44Encrypt(self.k)
        my_enc = ExtendedNIP44Encrypt(self.k)

        if not proofs_arg:
            self.logger.info("op=add_proofs_obj status=skip_empty_batch")
            return

        if replicate_relays:
            write_relays = replicate_relays
            
        else:
            write_relays = [self.home_relay]

        # Create the format for NIP 60 proofs
        #FIXME This is where the swap error handling needs to be fixed
        # proofs_arg[0].id - is null sometimes
        published_events: List[Event] = []
        try:
            nip60_proofs = NIP60Proofs(mint=self.known_mints[proofs_arg[0].id])
            for each in proofs_arg:
                nip60_proofs.proofs.append(each)
    
            batches = batch_proofs_by_size(nip60_proofs, self.max_proof_event_size)
            records_to_write = [batch.model_dump_json() for batch in batches]
            self.logger.info(
                "op=add_proofs_obj status=batched proofs=%s batches=%s max_payload_bytes=%s limit_bytes=%s",
                len(proofs_arg), len(batches),
                max(len(record.encode('utf-8')) for record in records_to_write),
                self.max_proof_event_size,
            )
            

            for each in records_to_write:
                if len(each.encode('utf-8')) > self.max_proof_event_size:
                    raise ValueError('Proof batch exceeds payload byte limit')
                payload_encrypt = my_enc.encrypt(each,to_pub_k=self.pubkey_hex)
                n_msg = Event(kind=7375,
                            content=payload_encrypt,
                            pub_key=self.pubkey_hex)
                n_msg.sign(self.privkey_hex)
                published_events.append(n_msg)

            async with self._client_pool(write_relays) as c:
                for n_msg, payload in zip(published_events, records_to_write):
                    self.logger.debug(
                        "op=add_proofs_obj status=published event_id=%s kind=%s payload_bytes=%s encrypted_content_bytes=%s",
                        n_msg.id,
                        n_msg.kind,
                        len(payload.encode('utf-8')),
                        len(n_msg.content.encode('utf-8')),
                    )
                    c.publish(n_msg)
                await asyncio.sleep(0.2)
        except (ValueError, TypeError, json.JSONDecodeError) as e:
            self.logger.error("op=add_proofs_obj status=failed proofs=%s error=%s", len(proofs_arg), e)
            raise RuntimeError(f"Error writing proofs: {e}") from e
        
        event_ids = [str(event.id) for event in published_events]
        verification = {
            relay: {"readable": False, "missing_event_ids": list(event_ids)}
            for relay in write_relays
        }
        if verify:
            deadline = monotonic() + max(0.5, float(verify_timeout))
            verify_filter = [{
                "limit": max(1, len(event_ids)),
                "authors": [self.pubkey_hex],
                "kinds": [7375],
                "ids": event_ids,
            }]
            while monotonic() < deadline:
                for relay in write_relays:
                    if verification[relay]["readable"]:
                        continue
                    try:
                        async with self._client_pool([relay]) as c:
                            observed = await c.query(verify_filter)
                        observed_ids = {str(event.id) for event in observed}
                        missing = [
                            event_id for event_id in event_ids
                            if event_id not in observed_ids
                        ]
                        verification[relay]["missing_event_ids"] = missing
                        verification[relay]["readable"] = not missing
                        verification[relay].pop("error", None)
                    except Exception as exc:
                        verification[relay]["error"] = str(exc)

                if all(state["readable"] for state in verification.values()):
                    break

                # Re-publishing the same signed event is idempotent and helps
                # when a relay connection closed before its first write was
                # durably accepted.
                for relay, state in verification.items():
                    if state["readable"]:
                        continue
                    try:
                        async with self._client_pool([relay]) as c:
                            for event in published_events:
                                if str(event.id) in state["missing_event_ids"]:
                                    c.publish(event)
                    except Exception as exc:
                        state["error"] = str(exc)
                await asyncio.sleep(0.4)

            failed = [
                relay for relay, state in verification.items()
                if not state["readable"]
            ]
            if failed:
                raise RuntimeError(
                    "Proof publish could not be verified on: "
                    + ", ".join(failed)
                    + ". Replacement event IDs: "
                    + ", ".join(event_ids)
                    + ". Do not retry the mint operation; wait and run "
                    "'acorn check-proofs' to determine whether these events "
                    "became visible."
                )

        return {
            "status": "OK",
            "event_ids": event_ids,
            "relays": write_relays,
            "verified": bool(verify),
            "verification": verification,
        }



    async def write_proofs(self, replicate_relays: List[str]=None):
        # make sure have latest kind
        #TODO Need to add some error checking


        self.logger.debug("op=write_proofs status=start proofs=%s", len(self.proofs))
        try:
            expected_proofs = list(self.proofs)
            expected_balance = sum(each.amount for each in expected_proofs)
            expected_count = len(expected_proofs)
            expected_identities = self._proof_identity_set(expected_proofs)
            old_filter = [{
                'limit': RECORD_LIMIT,
                'authors': [self.pubkey_hex],
                'kinds': [7375]
            }]
            old_proof_event_ids: List[str] = []
            async with self._client_pool([self.home_relay]) as c:
                existing_events = await c.query(old_filter)
                old_proof_event_ids = [event.id for event in existing_events]

            # get proofs by keyset
            all_proofs, _amount = self._proofs_by_keyset()
            
            for key, value in all_proofs.items():
                await self.add_proofs_obj(value, verify=True)

            if old_proof_event_ids:
                await self._async_delete_events_by_ids(old_proof_event_ids, record_kind=7375)

            # Confirm relay state after old-proof deletion. High-latency relays can briefly
            # surface an empty/partial view; retry before accepting the write as successful.
            loaded_ok = False
            loaded_balance = 0
            loaded_count = 0
            verify_attempts = 5
            for attempt in range(1, verify_attempts + 1):
                await self._load_proofs()
                loaded_balance = sum(each.amount for each in self.proofs)
                loaded_count = len(self.proofs)
                loaded_identities = self._proof_identity_set(self.proofs)
                if loaded_identities == expected_identities:
                    loaded_ok = True
                    break
                await asyncio.sleep(0.4 * attempt)

            if not loaded_ok:
                self.logger.critical(
                    "op=write_proofs status=verify_failed expected_balance=%s expected_count=%s loaded_balance=%s loaded_count=%s",
                    expected_balance,
                    expected_count,
                    loaded_balance,
                    loaded_count,
                )
                loaded_identities = self._proof_identity_set(self.proofs)
                missing_identities = expected_identities - loaded_identities
                unexpected_identities = loaded_identities - expected_identities
                # Republish only when expected proofs are missing. Unexpected
                # proofs must never be accepted by a balance/count comparison.
                if unexpected_identities:
                    self.proofs = expected_proofs
                    self.balance = expected_balance
                    raise RuntimeError(
                        "Proof persistence verification found unexpected relay proofs"
                    )
                if expected_proofs and missing_identities:
                    restore_by_keyset = {}
                    for each in expected_proofs:
                        if (str(each.id), str(each.secret)) not in missing_identities:
                            continue
                        restore_by_keyset.setdefault(each.id, []).append(each)
                    for _, proof_group in restore_by_keyset.items():
                        await self.add_proofs_obj(proof_group)
                    await asyncio.sleep(1)
                    await self._load_proofs()
                    loaded_balance = sum(each.amount for each in self.proofs)
                    loaded_count = len(self.proofs)
                    if self._proof_identity_set(self.proofs) != expected_identities:
                        # Keep local state conservative for caller-side recovery decisions.
                        self.proofs = expected_proofs
                        self.balance = expected_balance
                        raise RuntimeError(
                            "Proof persistence verification failed after restore attempt"
                        )
        except (ValueError, TypeError, RuntimeError, httpx.HTTPError) as e:
            self.logger.error("op=write_proofs status=failed error=%s", e)
            raise RuntimeError(f"error writing proofs: {e}") from e

        
        return

    async def _async_add_proofs_obj(self,proofs_arg: List[Proofs], replicate_relays: List[str]=None):
        # make sure have latest kind
        #TODO this is a workaround



        proofs_to_store = json.dump
        for each in proofs_arg:
            pass
            proof_to_store = [each.model_dump()]
            text = json.dumps(proof_to_store)
            await self._async_add_proofs(text, replicate_relays)
        
        return

    
    async def _async_add_proofs(self, text:str, replicate_relays: List[str]=None):
        """
            Example showing how to post a text note (Kind 1) to relay
        """
        self.logger.debug("op=add_proofs status=text_length length=%s", len(text))
        my_enc = NIP44Encrypt(self.k)
        payload_encrypt = my_enc.encrypt(text,to_pub_k=self.pubkey_hex)
        
        if replicate_relays:
            write_relays = replicate_relays
            
        else:
            write_relays = [self.home_relay]


        async with self._client_pool(write_relays) as c:
            
            #FIXME kind
            n_msg = Event(kind=7375,
                        content=payload_encrypt,
                        pub_key=self.pubkey_hex)
            n_msg.sign(self.privkey_hex)
            self.logger.debug(
                "op=add_proofs status=published event_id=%s kind=%s payload_bytes=%s",
                n_msg.id,
                n_msg.kind,
                len(text),
            )
            c.publish(n_msg)
            await asyncio.sleep(0.2)



    async def add_proof_event(self, proofs:List[Proof]):
        await self._async_add_proof_event(proofs)  
    
    async def _async_add_proof_event(self, proofs: List[Proof]):
        """
            Example showing how to post a text note (Kind 1) to relay
        """
        proofs_for_event = []
        
        for proof in proofs:
            proofs_for_event.append(proof.model_dump())
        
        text = json.dumps(proofs_for_event)

        my_enc = NIP44Encrypt(self.k)
        payload_encrypt = my_enc.encrypt(text,to_pub_k=self.pubkey_hex)
        
        async with self._client_pool([self.home_relay]) as c:
        # async with Client(relay) as c:
        #FIXME KIND
            n_msg = Event(kind=7375,
                        content=payload_encrypt,
                        pub_key=self.pubkey_hex)
            n_msg.sign(self.privkey_hex)
            c.publish(n_msg)
            # await asyncio.sleep(1) 
    
    def _load_record_events(self):
        exists = False
        FILTER = [{
            'limit': RECORD_LIMIT,
            'authors': [self.pubkey_hex],
            'kinds': [37375]
        }]
        exists =asyncio.run(self._async_load_record_events(FILTER))
        self.profile_found_on_home_relay = exists
        return exists
    
    async def _async_load_record_events(self, filter: List[dict]):
    # does a query for record events, does not decrypt
        exists = False
       
        async with self._client_pool([self.home_relay]) as c:
            record_events =[]
            my_enc = NIP44Encrypt(self.k)
            # get reserved records  
            reverse_hash = {}        
            record_events = await c.query(filter)
            if len(record_events) == 0:
                # raise ValueError(f"There is no profile on home relay: {self.home_relay}")
                return False
            
            self.logger.debug(f"Load record events: {len(record_events)}")
            for each in self.RESERVED_RECORDS:
                m = hashlib.sha256()
                m.update(self.privkey_hex.encode())
                m.update(each.encode())
                label_hash = m.digest().hex()
                # print(each, label_hash)
                reverse_hash[label_hash]=each

                for each_record in record_events:                
                    for each_tag in each_record.tags:            
                        if each_tag[0] == 'd':
                            
                            try:
                                decrypt_content = my_enc.decrypt(each_record.content, self.pubkey_hex)
                            except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
                                decrypt_content = "could not decrpyt"
                                                        
                            reserved_record_label = reverse_hash.get(each_tag[1])
                            
                            if reverse_hash.get(each_tag[1]):
                                self.wallet_reserved_records[reserved_record_label]=decrypt_content
                                
                
                    
        self.logger.debug(f"Finished loading reserved records of {len(record_events)} events")   
        return True
    
    async def _load_proofs(self):
        
        
        FILTER = [{
            'limit': RECORD_LIMIT,
            'authors': [self.pubkey_hex],
            'kinds': [7375]
        }]
       
        content = await self._async_load_proofs(FILTER)
        self._cash_deferred = False

        
        
        return content
    


    async def _async_load_proofs(self, filter: List[dict]):
    # does a one off query to relay prints the events and exits
        my_enc = NIP44Encrypt(self.k)
        proofs = ""
        self.proofs = []
        self.proof_event_ids = []
        client = self._bounded_pool([self.home_relay])
        try:
            async with client as c:
            # async with Client(relay) as c:
                events = await _bounded_client_query(c, filter)
                deletion_filter = [{
                    'limit': RECORD_LIMIT,
                    'authors': [self.pubkey_hex],
                    'kinds': [Event.KIND_DELETE],
                }]
                deletion_events = await _bounded_client_query(c, deletion_filter)
        finally:
            _end_client_pool(client)

        deleted_event_ids = {
                str(tag[1])
                for deletion_event in deletion_events
                for tag in (deletion_event.tags or [])
                if len(tag) >= 2 and tag[0] == "e"
            }
        events = [
            event for event in events
            if str(event.id) not in deleted_event_ids
        ]
        self.events = len(events)
        if deleted_event_ids:
            self.logger.debug(
                "op=load_proofs status=deletion_filter "
                "deletion_events=%s deleted_ids=%s current_events=%s",
                len(deletion_events),
                len(deleted_event_ids),
                len(events),
            )
            
        for each_event in events:
            # print(type(each_event.id), each_event.id)
            self.proof_event_ids.append(each_event.id)
            proof_event = proofEvent(id=each_event.id)
            try:
                content = my_enc.decrypt(each_event.content, self.pubkey_hex)
                content_json = json.loads(content)
                    # print("event_id:", each_event.id)
                    
                    
                        
                    # proof = Proof(**each_content)
                nip60_proofs = NIP60Proofs(**content_json)
                    # self.logger.debug(f"load nip60 proofs")
                self.known_mints[nip60_proofs.proofs[0]['id']]= nip60_proofs.mint
                for each in nip60_proofs.proofs:
                    self.proofs.append(each)
                    proof_event.proofs.append(each)
                        # print(proof.amount, proof.secret)
                    # self.proof_events.proof_events.append(proof_event)          
            except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
                content = each_event.content

                
            proofs += str(content) +"\n\n"

            
        balance = 0
        for each in self.proofs:
            # print(each.amount, each.secret)
            balance += each.amount
        self.balance = balance
        # self.logger.debug(f"balance from loaded proofs: {balance}")
        # print("proofs:", len(self.proofs))

                
        # Relay queries can return the same proof event more than once.
        # Pydantic Proof objects are mutable and therefore unhashable, so
        # deduplicate on the Cashu proof identity instead of using set().
        self.proofs = self._deduplicate_proofs(self.proofs)
        self.balance = sum(each.amount for each in self.proofs)
           
            
        return proofs
    


    async def delete_proof_events(self):
        await self._async_delete_proof_events()

    @staticmethod
    def _deduplicate_proofs(proofs: List[Proof]) -> List[Proof]:
        unique: dict[tuple[str, str], Proof] = {}
        for proof in proofs:
            proof_key = (str(proof.id), str(proof.secret))
            unique.setdefault(proof_key, proof)
        return list(unique.values())

    @staticmethod
    def _proof_identity_set(proofs: List[Proof]) -> set[tuple[str, str]]:
        return {
            (str(proof.id), str(proof.secret))
            for proof in proofs
        }

    @staticmethod
    def _canonical_proof_y(proof: Proof) -> str:
        """Derive Cashu Y from the secret; never trust a cached relay field."""
        secret = str(proof.secret)
        if not secret:
            raise ValueError("Proof secret is required to derive Cashu Y")
        return hash_to_curve(secret.encode("utf-8")).serialize().hex()

    @staticmethod
    def _proof_hash_to_curve_profile(proof: Proof) -> str:
        """Classify cached Y without using it as cryptographic authority."""
        secret = str(proof.secret)
        if not secret:
            return "invalid"
        cached_y = str(proof.Y or "").lower()
        if not cached_y:
            return "missing"
        standard_y = hash_to_curve(secret.encode("utf-8")).serialize().hex()
        if cached_y == standard_y:
            return "nut00"
        legacy_y = legacy_hash_to_curve(secret.encode("utf-8")).serialize().hex()
        if cached_y == legacy_y:
            return "legacy_acorn"
        return "mismatch"

    async def _reconcile_spent_proofs_locked(self) -> dict:
        """Remove only mint-confirmed spent proofs while the wallet lock is held."""
        await self._load_proofs()
        report = await self.check_proofs()
        if report.get('mint_rate_limited'):
            raise MintRateLimitedError(
                'Mint rate-limited (HTTP 429); proof verification is inconclusive; no proofs were removed'
            )
        if report["status"] in {"inconclusive", "incompatible"}:
            raise RuntimeError(
                f"Mint proof state is {report['status']}; no proofs were removed. "
                f"{report['recommendation']}"
            )

        spent_ys: set[str] = set()
        for keyset_report in report.get("keysets", []):
            if keyset_report.get("states", {}).get("SPENT", {}).get("proof_count", 0):
                keyset = str(keyset_report["keyset"])
                mint_url = self.known_mints.get(keyset)
                keyset_proofs = [proof for proof in self.proofs if str(proof.id) == keyset]
                ys = [self._canonical_proof_y(proof) for proof in keyset_proofs]
                async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=5.0)) as client:
                    response = await checkstate(client,
                        url=f"{mint_url.rstrip('/')}/v1/checkstate",
                        json={"Ys": ys},
                        headers={"Content-Type": "application/json"},
                    )
                    response.raise_for_status()
                    states = response.json().get("states", [])
                if len(states) != len(keyset_proofs):
                    raise RuntimeError("Mint proof-state response changed during reconciliation")
                for proof, state_obj in zip(keyset_proofs, states):
                    state = str(state_obj.get("state", "")).upper() if isinstance(state_obj, dict) else ""
                    if state in {"PENDING", "UNKNOWN", ""}:
                        raise RuntimeError(
                            "Mint proof state became inconclusive; no proofs were removed"
                        )
                    if state == "SPENT":
                        spent_ys.add(self._canonical_proof_y(proof))

        if not spent_ys:
            return {"removed": 0, "amount": 0, "balance": self.balance}

        retained: list[Proof] = []
        removed_amount = 0
        for proof in self.proofs:
            proof_y = self._canonical_proof_y(proof)
            if proof_y in spent_ys:
                removed_amount += int(proof.amount)
            else:
                retained.append(proof)

        self.proofs = retained
        self.balance = sum(int(proof.amount) for proof in retained)
        await self.write_proofs()
        self.logger.warning(
            "op=reconcile_spent_proofs status=removed proofs=%s amount=%s balance=%s",
            len(spent_ys),
            removed_amount,
            self.balance,
        )
        return {
            "removed": len(spent_ys),
            "amount": removed_amount,
            "balance": self.balance,
        }

    async def reconcile_stale_proofs(self) -> dict:
        """Remove only proofs conclusively reported as spent by their mint.

        This is the narrow recovery operation for a pending receipt blocked by
        stale wallet state. It does not swap or refresh usable proofs and it
        refuses to mutate the wallet when a mint reports PENDING/UNKNOWN state,
        cannot be reached, or a Lightning melt remains unresolved.
        """

        lock_acquired = False
        try:
            await self.acquire_lock()
            lock_acquired = True
            await self._require_resolved_pending_melts()
            result = await self._reconcile_spent_proofs_locked()
            return {
                "status": "OK",
                "operation": "reconcile-stale-proofs",
                **result,
            }
        finally:
            if lock_acquired:
                await self.release_lock()

    async def discard_incompatible_proofs(
        self,
        *,
        expected_amount: int,
        reason: str = "NUT-00 development reset",
    ) -> dict:
        """Discard only proof state that cannot be established as NUT-00.

        This is a development recovery operation, not a mint repair. It keeps
        the Acorn key, configuration, records, and any NUT-00 proof state. The
        caller must acknowledge the exact incompatible amount before relay
        events are rewritten.
        """
        lock_acquired = False
        try:
            await self.acquire_lock()
            lock_acquired = True
            await self._preflight_proof_persistence()
            await self._load_proofs()

            source_event_ids = list(self.proof_event_ids)
            retained: list[Proof] = []
            discarded: list[Proof] = []
            profile_counts: dict[str, dict[str, int]] = {}
            for proof in self.proofs:
                profile = self._proof_hash_to_curve_profile(proof)
                totals = profile_counts.setdefault(
                    profile,
                    {"proof_count": 0, "amount": 0},
                )
                totals["proof_count"] += 1
                totals["amount"] += int(proof.amount)
                if profile == "nut00":
                    retained.append(proof)
                else:
                    discarded.append(proof)

            discarded_amount = sum(int(proof.amount) for proof in discarded)
            if not discarded:
                raise RuntimeError(
                    "No incompatible proofs were found; proof state was not changed"
                )
            if int(expected_amount) != discarded_amount:
                raise RuntimeError(
                    "Discard amount acknowledgement does not match incompatible "
                    f"proof state: expected {discarded_amount} sats"
                )

            # Republish compatible proofs before deleting source events because
            # one historical event can contain both compatible and incompatible
            # proofs.
            retained_by_keyset: dict[str, list[Proof]] = {}
            for proof in retained:
                retained_by_keyset.setdefault(str(proof.id), []).append(proof)
            for proof_group in retained_by_keyset.values():
                await self.add_proofs_obj(proof_group, verify=True)

            if source_event_ids:
                await self._async_delete_events_by_ids(
                    source_event_ids,
                    record_kind=7375,
                    verify=True,
                )

            self.proofs = list(retained)
            self.balance = sum(int(proof.amount) for proof in retained)
            expected_identities = self._proof_identity_set(retained)
            await self._load_proofs()
            if self._proof_identity_set(self.proofs) != expected_identities:
                raise RuntimeError(
                    "Relay readback did not match retained NUT-00 proof state"
                )

            history_error = None
            try:
                await self.add_tx_history(
                    tx_type="X",
                    amount=discarded_amount,
                    comment=(
                        "Incompatible proof state discarded: "
                        f"{reason}"
                    ),
                    tendered_amount=discarded_amount,
                    tendered_currency="SAT",
                )
            except Exception as exc:
                # The proof reset is already complete and verified. Do not
                # report the destructive operation as failed merely because
                # its advisory audit entry could not be published.
                history_error = str(exc)
                self.logger.error(
                    "op=discard_incompatible_proofs "
                    "status=history_write_failed error=%s",
                    exc,
                )
            return {
                "status": "OK",
                "operation": "discard-incompatible-proofs",
                "discarded": {
                    "proof_count": len(discarded),
                    "amount": discarded_amount,
                    "profiles": {
                        profile: totals
                        for profile, totals in profile_counts.items()
                        if profile != "nut00"
                    },
                },
                "retained": {
                    "proof_count": len(retained),
                    "amount": self.balance,
                },
                "source_event_count": len(source_event_ids),
                "reason": reason,
                "history_recorded": history_error is None,
                "history_error": history_error,
            }
        finally:
            if lock_acquired:
                await self.release_lock()

    def _proofs_by_keyset(self):
        all_proofs = {}
        keyset_amounts = {}
        for each in self.proofs:
            # print(each.id)
            if each.id not in all_proofs:                
                all_proofs[each.id] = [each]
            else:
                all_proofs[each.id].append(each)  
        
        # calculate amounts for each keyset
        for key in all_proofs: 
            amount=0
            for each in all_proofs[key]:
                amount +=each.amount        
            keyset_amounts[key]=amount
        # print(keyset_amounts)
        return all_proofs, keyset_amounts

    async def proof_safety_audit(self, check_relay: bool = False) -> dict:
        """
        Preflight integrity checks before destructive proof operations.
        Returns a structured report and never mutates wallet state permanently.
        """
        report: dict = {
            "safe_to_swap": True,
            "reason": "ok",
            "proof_count": 0,
            "proof_amount": 0,
            "keyset_count": 0,
            "unknown_keysets": [],
            "invalid_proofs": 0,
            "duplicate_proofs": 0,
            "hash_to_curve_profiles": {
                "nut00": {"proof_count": 0, "amount": 0},
                "legacy_acorn": {"proof_count": 0, "amount": 0},
                "missing": {"proof_count": 0, "amount": 0},
                "mismatch": {"proof_count": 0, "amount": 0},
                "invalid": {"proof_count": 0, "amount": 0},
            },
            "relay_check": None,
        }

        invalid = 0
        unknown_keysets: set[str] = set()
        seen: set[tuple[str, str]] = set()
        duplicate_count = 0
        amount_sum = 0

        for each in self.proofs:
            try:
                pid = str(each.id)
                psecret = str(each.secret)
                pamount = int(each.amount)
                if pamount <= 0:
                    invalid += 1
                    continue
                amount_sum += pamount
                profile = self._proof_hash_to_curve_profile(each)
                profile_totals = report["hash_to_curve_profiles"][profile]
                profile_totals["proof_count"] += 1
                profile_totals["amount"] += pamount
                if pid not in self.known_mints:
                    unknown_keysets.add(pid)
                key = (pid, psecret)
                if key in seen:
                    duplicate_count += 1
                else:
                    seen.add(key)
            except Exception:
                invalid += 1

        keyset_proofs, _ = self._proofs_by_keyset() if self.proofs else ({}, {})
        report["proof_count"] = len(self.proofs)
        report["proof_amount"] = amount_sum
        report["keyset_count"] = len(keyset_proofs)
        report["unknown_keysets"] = sorted(unknown_keysets)
        report["invalid_proofs"] = invalid
        report["duplicate_proofs"] = duplicate_count

        if invalid > 0:
            report["safe_to_swap"] = False
            report["reason"] = "invalid_proofs"
        elif duplicate_count > 0:
            report["safe_to_swap"] = False
            report["reason"] = "duplicate_proofs"
        elif amount_sum <= 0 and len(self.proofs) > 0:
            report["safe_to_swap"] = False
            report["reason"] = "non_positive_total"
        elif unknown_keysets:
            report["safe_to_swap"] = False
            report["reason"] = "unknown_keyset_mapping"
        elif report["hash_to_curve_profiles"]["legacy_acorn"]["proof_count"]:
            report["safe_to_swap"] = False
            report["reason"] = "legacy_hash_to_curve"
        elif report["hash_to_curve_profiles"]["mismatch"]["proof_count"]:
            report["safe_to_swap"] = False
            report["reason"] = "proof_y_mismatch"
        elif report["hash_to_curve_profiles"]["missing"]["proof_count"]:
            report["safe_to_swap"] = False
            report["reason"] = "proof_y_missing"
        elif len(self.proofs) == 0:
            report["safe_to_swap"] = False
            report["reason"] = "no_proofs"

        if check_relay:
            snapshot_proofs = list(self.proofs)
            snapshot_balance = self.balance
            snapshot_events = self.events
            snapshot_event_ids = list(self.proof_event_ids)
            snapshot_known_mints = dict(self.known_mints)
            relay_result = {
                "ok": True,
                "proof_count": None,
                "proof_amount": None,
                "error": None,
            }
            try:
                await self._load_proofs()
                relay_result["proof_count"] = len(self.proofs)
                relay_result["proof_amount"] = sum(each.amount for each in self.proofs)
            except Exception as exc:
                relay_result["ok"] = False
                relay_result["error"] = str(exc)
            finally:
                self.proofs = snapshot_proofs
                self.balance = snapshot_balance
                self.events = snapshot_events
                self.proof_event_ids = snapshot_event_ids
                self.known_mints = snapshot_known_mints

            report["relay_check"] = relay_result

        return report

    async def check_proofs(self) -> dict:
        """
        Inspect the wallet's currently loaded proofs against their mints.

        This is a read-only preflight. It does not acquire the wallet lock,
        reload relay state, swap proofs, write proof events, or update wallet
        attributes. Duplicate proof copies are checked only once so the
        mint-confirmed amount is not overstated.
        """
        state_names = ("UNSPENT", "SPENT", "PENDING", "UNKNOWN")

        def empty_state_totals() -> dict:
            return {
                state: {"proof_count": 0, "amount": 0}
                for state in state_names
            }

        structural = await self.proof_safety_audit(check_relay=False)
        report: dict = {
            "read_only": True,
            "status": "clean",
            "requires_repair": False,
            "wallet": {
                "proof_count": len(self.proofs),
                "amount": sum(
                    int(each.amount)
                    for each in self.proofs
                    if isinstance(getattr(each, "amount", None), int)
                ),
            },
            "checked": {"proof_count": 0, "amount": 0},
            "mint_reported_unspent": {"proof_count": 0, "amount": 0},
            "mint_confirmed_unspent": {"proof_count": 0, "amount": 0},
            "legacy_identifier_check": {
                "proof_count": 0,
                "amount": 0,
                "states": empty_state_totals(),
                "keysets": [],
                "errors": [],
            },
            "states": empty_state_totals(),
            "keysets": [],
            "structural": structural,
            "errors": [],
            "recommendation": "No repair indicated.",
        }

        unique_by_keyset: dict[str, list[tuple[Proof, str, str]]] = {}
        seen: set[tuple[str, str]] = set()

        for proof in self.proofs:
            try:
                keyset = str(proof.id)
                secret = str(proof.secret)
                amount = int(proof.amount)
                if not keyset or not secret or amount <= 0:
                    continue
                proof_key = (keyset, secret)
                if proof_key in seen:
                    continue
                seen.add(proof_key)
                proof_y = self._canonical_proof_y(proof)
                profile = self._proof_hash_to_curve_profile(proof)
                unique_by_keyset.setdefault(keyset, []).append((proof, proof_y, profile))
            except Exception:
                # The structural audit reports malformed proofs. Do not mutate
                # or attempt to manufacture a state for one here.
                continue

        headers = {"Content-Type": "application/json"}
        timeout = httpx.Timeout(30.0, connect=5.0)

        async with httpx.AsyncClient(timeout=timeout) as client:
            for keyset, proof_rows in unique_by_keyset.items():
                mint_url = self.known_mints.get(keyset)
                keyset_states = empty_state_totals()
                keyset_amount = sum(int(proof.amount) for proof, _, _ in proof_rows)
                keyset_report = {
                    "keyset": keyset,
                    "mint": mint_url,
                    "proof_count": len(proof_rows),
                    "amount": keyset_amount,
                    "states": keyset_states,
                    "error": None,
                }
                report["keysets"].append(keyset_report)

                if not mint_url:
                    error = f"No mint mapping for keyset {keyset}"
                    keyset_report["error"] = error
                    report["errors"].append(error)
                    keyset_states["UNKNOWN"]["proof_count"] = len(proof_rows)
                    keyset_states["UNKNOWN"]["amount"] = keyset_amount
                    report["states"]["UNKNOWN"]["proof_count"] += len(proof_rows)
                    report["states"]["UNKNOWN"]["amount"] += keyset_amount
                    continue

                try:
                    response = await checkstate(client,
                        url=f"{mint_url.rstrip('/')}/v1/checkstate",
                        json={"Ys": [proof_y for _, proof_y, _ in proof_rows]},
                        headers=headers,
                    )
                    response.raise_for_status()
                    response_body = response.json()
                    states = (
                        response_body.get("states", [])
                        if isinstance(response_body, dict)
                        else []
                    )
                    if len(states) != len(proof_rows):
                        raise RuntimeError(
                            f"checkstate returned {len(states)} states for "
                            f"{len(proof_rows)} proofs"
                        )
                except Exception as exc:
                    error = f"Unable to check keyset {keyset} at {mint_url}: {exc}"
                    if isinstance(exc, MintRateLimitedError):
                        keyset_report['rate_limited'] = True
                        report['mint_rate_limited'] = True
                    keyset_report["error"] = error
                    report["errors"].append(error)
                    keyset_states["UNKNOWN"]["proof_count"] = len(proof_rows)
                    keyset_states["UNKNOWN"]["amount"] = keyset_amount
                    report["states"]["UNKNOWN"]["proof_count"] += len(proof_rows)
                    report["states"]["UNKNOWN"]["amount"] += keyset_amount
                    continue

                for (proof, _proof_y, profile), state_obj in zip(proof_rows, states):
                    state = (
                        str(state_obj.get("state", "")).upper()
                        if isinstance(state_obj, dict)
                        else ""
                    )
                    if state not in state_names:
                        state = "UNKNOWN"
                    amount = int(proof.amount)
                    keyset_states[state]["proof_count"] += 1
                    keyset_states[state]["amount"] += amount
                    report["states"][state]["proof_count"] += 1
                    report["states"][state]["amount"] += amount
                    report["checked"]["proof_count"] += 1
                    report["checked"]["amount"] += amount
                    if state == "UNSPENT" and profile == "nut00":
                        report["mint_confirmed_unspent"]["proof_count"] += 1
                        report["mint_confirmed_unspent"]["amount"] += amount

                legacy_rows = [
                    (proof, str(proof.Y))
                    for proof, _proof_y, profile in proof_rows
                    if profile == "legacy_acorn"
                ]
                if legacy_rows:
                    legacy_totals = empty_state_totals()
                    legacy_amount = sum(int(proof.amount) for proof, _ in legacy_rows)
                    legacy_keyset_report = {
                        "keyset": keyset,
                        "mint": mint_url,
                        "proof_count": len(legacy_rows),
                        "amount": legacy_amount,
                        "states": legacy_totals,
                        "error": None,
                    }
                    report["legacy_identifier_check"]["keysets"].append(
                        legacy_keyset_report
                    )
                    try:
                        legacy_response = await checkstate(client,
                            url=f"{mint_url.rstrip('/')}/v1/checkstate",
                            json={"Ys": [cached_y for _, cached_y in legacy_rows]},
                            headers=headers,
                        )
                        legacy_response.raise_for_status()
                        legacy_body = legacy_response.json()
                        legacy_states = (
                            legacy_body.get("states", [])
                            if isinstance(legacy_body, dict)
                            else []
                        )
                        if len(legacy_states) != len(legacy_rows):
                            raise RuntimeError(
                                f"legacy checkstate returned {len(legacy_states)} "
                                f"states for {len(legacy_rows)} proofs"
                            )
                    except Exception as exc:
                        error = (
                            f"Unable to check legacy identifiers for keyset "
                            f"{keyset} at {mint_url}: {exc}"
                        )
                        legacy_keyset_report["error"] = error
                        report["legacy_identifier_check"]["errors"].append(error)
                        legacy_states = [
                            {"state": "UNKNOWN"} for _proof, _cached_y in legacy_rows
                        ]

                    for (proof, _cached_y), state_obj in zip(
                        legacy_rows, legacy_states
                    ):
                        state = (
                            str(state_obj.get("state", "")).upper()
                            if isinstance(state_obj, dict)
                            else ""
                        )
                        if state not in state_names:
                            state = "UNKNOWN"
                        amount = int(proof.amount)
                        legacy_totals[state]["proof_count"] += 1
                        legacy_totals[state]["amount"] += amount
                        aggregate = report["legacy_identifier_check"]["states"][state]
                        aggregate["proof_count"] += 1
                        aggregate["amount"] += amount
                        report["legacy_identifier_check"]["proof_count"] += 1
                        report["legacy_identifier_check"]["amount"] += amount

        unspent = report["states"]["UNSPENT"]
        report["mint_reported_unspent"] = dict(unspent)

        structural_problem = not structural["safe_to_swap"] and structural["reason"] != "no_proofs"
        compatibility_problem = structural["reason"] in {
            "legacy_hash_to_curve",
            "proof_y_mismatch",
            "proof_y_missing",
        }
        spent_found = report["states"]["SPENT"]["proof_count"] > 0
        inconclusive = bool(
            report["errors"]
            or report["states"]["PENDING"]["proof_count"]
            or report["states"]["UNKNOWN"]["proof_count"]
        )
        report["requires_repair"] = bool(
            not compatibility_problem and (structural_problem or spent_found)
        )

        if compatibility_problem:
            report["status"] = "incompatible"
            report["recommendation"] = (
                "Do not spend, swap, refresh, or prune these proofs. They use "
                "a legacy or inconsistent hash-to-curve identifier that NUT-07 "
                "cannot validate. Preserve relay state and contact the mint "
                "operator for recovery or migration."
            )
        elif inconclusive:
            report["status"] = "inconclusive"
            report["recommendation"] = (
                "Recheck before repairing; pending, unknown, or unreachable "
                "proof state requires investigation."
            )
        elif report["requires_repair"]:
            report["status"] = "repair-recommended"
            report["recommendation"] = (
                "Review this report, then run 'acorn repair-proofs' if the "
                "spent or structurally invalid state is expected."
            )
        elif not self.proofs:
            report["status"] = "empty"
            report["recommendation"] = "No proofs are present."

        return report

    async def repair_proofs(self, force_prune_stale: bool = False) -> str:
        """
        Reconcile local/relay-backed proof state against mint state and
        rewrite the wallet to contain only currently usable proofs.

        Strategy:
        - drop local duplicates first
        - consult checkstate
        - for proofs still reported UNSPENT, perform an individual swap into a fresh proof
        - if the mint rejects an individual proof as already spent, drop it
        """
        headers = {"Content-Type": "application/json"}
        timeout = httpx.Timeout(30.0, connect=5.0)
        lock_acquired = False
        rebuilt_proofs: list[Proof] = []
        dropped_counts: dict[str, int] = {}
        duplicate_dropped = 0

        try:
            await self.acquire_lock()
            lock_acquired = True
            await self._preflight_proof_persistence()
            await self._load_proofs()
            audit = await self.proof_safety_audit(check_relay=False)
            if audit["reason"] in {
                "legacy_hash_to_curve",
                "proof_y_mismatch",
                "proof_y_missing",
            }:
                raise RuntimeError(
                    "Proof refresh refused: the wallet contains legacy or "
                    "inconsistent hash-to-curve identifiers. Preserve relay "
                    "state and contact the mint operator for recovery."
                )
            source_event_ids = list(self.proof_event_ids)
            await self._require_resolved_pending_melts()

            keyset_proofs, _keyset_amounts = self._proofs_by_keyset()
            if not keyset_proofs:
                return "repair-proofs skipped (no proofs)"

            original_count = len(self.proofs)
            original_balance = sum(each.amount for each in self.proofs)

            for each_keyset, proofs in keyset_proofs.items():
                mint_url = self.known_mints.get(each_keyset)
                if not mint_url:
                    raise RuntimeError(f"Cannot repair proofs for unknown keyset mapping: {each_keyset}")

                unique_proofs: list[Proof] = []
                seen_proofs: set[tuple[str, str]] = set()
                for proof in proofs:
                    proof_key = (str(proof.id), str(proof.secret))
                    if proof_key in seen_proofs:
                        duplicate_dropped += 1
                        continue
                    seen_proofs.add(proof_key)
                    unique_proofs.append(proof)

                checkstate_url = f"{mint_url}/v1/checkstate"
                ys = [self._canonical_proof_y(each) for each in unique_proofs]
                payload = {"Ys": ys}

                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(url=checkstate_url, json=payload, headers=headers)
                    response.raise_for_status()
                    checkstate_response = response.json()

                states = checkstate_response.get("states", []) if isinstance(checkstate_response, dict) else []
                if len(states) != len(unique_proofs):
                    raise RuntimeError(
                        f"Repair checkstate length mismatch for keyset {each_keyset}: "
                        f"{len(states)} states for {len(unique_proofs)} proofs"
                    )

                dropped = 0
                candidate_proofs: list[Proof] = []
                for proof, state_obj in zip(unique_proofs, states):
                    state_value = state_obj.get("state") if isinstance(state_obj, dict) else None
                    if state_value == "UNSPENT":
                        candidate_proofs.append(proof)
                    else:
                        dropped += 1

                if dropped:
                    dropped_counts[each_keyset] = dropped
                    self.logger.warning(
                        "op=repair_proofs status=dropped keyset=%s mint=%s dropped=%s",
                        each_keyset,
                        mint_url,
                        dropped,
                    )

                if not candidate_proofs:
                    continue

                mint_key_url = f"{mint_url}/v1/keys/{each_keyset}"
                swap_url = f"{mint_url}/v1/swap"

                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.get(mint_key_url, headers=headers)
                    response.raise_for_status()
                    keys = response.json()["keysets"][0]["keys"]

                    for each_proof in candidate_proofs:
                        blinded_values = []
                        secret = secrets.token_hex(32)
                        B_, r, Y = step1_alice(secret)
                        blinded_values.append((B_, r, secret, Y))
                        blinded_messages = [
                            BlindedMessage(
                                amount=each_proof.amount,
                                id=each_keyset,
                                B_=B_.serialize().hex(),
                                Y=Y.serialize().hex(),
                            ).model_dump()
                        ]
                        data_to_send = {
                            "inputs": [each_proof.to_dict()],
                            "outputs": blinded_messages,
                        }

                        response = await client.post(url=swap_url, json=data_to_send, headers=headers)
                        if response.is_error:
                            response_text = response.text.strip()
                            stale_proof_error = False
                            try:
                                response_json = response.json()
                                stale_proof_error = (
                                    response_json.get("code") == 11001
                                    or "Token already spent" in str(response_json.get("detail", ""))
                                )
                            except Exception:
                                stale_proof_error = "Token already spent" in response_text

                            if stale_proof_error:
                                dropped_counts[each_keyset] = dropped_counts.get(each_keyset, 0) + 1
                                self.logger.warning(
                                    "op=repair_proofs status=drop_on_swap keyset=%s mint=%s amount=%s reason=already_spent",
                                    each_keyset,
                                    mint_url,
                                    each_proof.amount,
                                )
                                continue

                            raise RuntimeError(
                                f"repair-proofs swap probe failed for keyset {each_keyset} at mint {mint_url} "
                                f"with status {response.status_code}: {response_text or '<empty body>'}"
                            )

                        promises = response.json()["signatures"]
                        if len(promises) != 1:
                            raise RuntimeError(
                                f"repair-proofs expected exactly one replacement proof for keyset {each_keyset}, "
                                f"got {len(promises)}"
                            )

                        each = promises[0]
                        pub_key_c = PublicKey()
                        pub_key_c.deserialize(unhexlify(each["C_"]))
                        promise_amount = each["amount"]
                        A = keys[str(int(promise_amount))]
                        pub_key_a = PublicKey()
                        pub_key_a.deserialize(unhexlify(A))
                        r = blinded_values[0][1]
                        Y = blinded_values[0][3]
                        C = step3_alice(pub_key_c, r, pub_key_a)
                        replacement = Proof(
                            amount=promise_amount,
                            id=each_keyset,
                            secret=blinded_values[0][2],
                            C=C.serialize().hex(),
                            Y=Y.serialize().hex(),
                        )
                        # The input was consumed by the successful swap. Keep
                        # its replacement durable even if a later repair step
                        # fails before the final compact rewrite.
                        await self.add_proofs_obj([replacement], verify=True)
                        rebuilt_proofs.append(replacement)

            repaired_balance = sum(each.amount for each in rebuilt_proofs)
            repaired_count = len(rebuilt_proofs)
            total_spent_dropped = sum(dropped_counts.values())

            if repaired_count == 0 and original_count > 0:
                if not force_prune_stale:
                    raise RuntimeError(
                        "repair-proofs found zero usable replacement proofs and refused to overwrite the wallet. "
                        "If you want to discard all stale proofs, rerun with force enabled."
                    )
                self.logger.warning(
                    "op=repair_proofs status=force_prune_empty_wallet original_count=%s original_balance=%s",
                    original_count,
                    original_balance,
                )

            if source_event_ids:
                await self._async_delete_events_by_ids(
                    source_event_ids,
                    record_kind=7375,
                )
            await self._load_proofs()

            if repaired_count == original_count and duplicate_dropped == 0 and total_spent_dropped == 0:
                return (
                    "repair-proofs refreshed all proofs successfully "
                    f"({repaired_balance} sats across {repaired_count} proofs). "
                    "No stale proofs were removed."
                )

            return (
                "repair-proofs completed: "
                f"dropped {total_spent_dropped} spent proofs, "
                f"dropped {duplicate_dropped} duplicate proofs, "
                f"kept {repaired_count} proofs, "
                f"balance {original_balance} -> {repaired_balance} sats"
            )
        finally:
            if lock_acquired:
                await self.release_lock()

    async def _maybe_maintain_received_proofs(self, reason: str, added_proof_count: int = 0) -> None:
        """
        Best-effort receive-side proof maintenance.

        This keeps long-lived wallets from accumulating large fragmented proof
        sets until the next spend path has to pay the cleanup cost.
        """
        try:
            if not RECEIVE_PROOF_MAINTENANCE_ENABLED:
                self.logger.debug(
                    "op=receive_maintenance status=skip reason=disabled trigger=%s",
                    reason,
                )
                return

            await self._load_proofs()
            proof_count = len(self.proofs)
            keyset_proofs, _keyset_amounts = self._proofs_by_keyset() if self.proofs else ({}, {})
            largest_keyset_count = max((len(value) for value in keyset_proofs.values()), default=0)

            total_triggered = proof_count > RECEIVE_PROOF_MAINTENANCE_TOTAL_LIMIT
            keyset_triggered = largest_keyset_count > RECEIVE_PROOF_MAINTENANCE_KEYSET_LIMIT
            eager_batch_triggered = (
                added_proof_count >= RECEIVE_PROOF_MAINTENANCE_EAGER_BATCH_LIMIT
                and proof_count >= RECEIVE_PROOF_MAINTENANCE_EAGER_TOTAL_LIMIT
            )

            if not total_triggered and not keyset_triggered and not eager_batch_triggered:
                self.logger.debug(
                    "op=receive_maintenance status=skip reason=under_limit trigger=%s proofs=%s total_limit=%s largest_keyset=%s keyset_limit=%s added_proofs=%s eager_total_limit=%s eager_batch_limit=%s",
                    reason,
                    proof_count,
                    RECEIVE_PROOF_MAINTENANCE_TOTAL_LIMIT,
                    largest_keyset_count,
                    RECEIVE_PROOF_MAINTENANCE_KEYSET_LIMIT,
                    added_proof_count,
                    RECEIVE_PROOF_MAINTENANCE_EAGER_TOTAL_LIMIT,
                    RECEIVE_PROOF_MAINTENANCE_EAGER_BATCH_LIMIT,
                )
                return

            self.logger.info(
                "op=receive_maintenance status=start trigger=%s proofs=%s total_limit=%s largest_keyset=%s keyset_limit=%s added_proofs=%s eager_total_limit=%s eager_batch_limit=%s total_triggered=%s keyset_triggered=%s eager_batch_triggered=%s",
                reason,
                proof_count,
                RECEIVE_PROOF_MAINTENANCE_TOTAL_LIMIT,
                largest_keyset_count,
                RECEIVE_PROOF_MAINTENANCE_KEYSET_LIMIT,
                added_proof_count,
                RECEIVE_PROOF_MAINTENANCE_EAGER_TOTAL_LIMIT,
                RECEIVE_PROOF_MAINTENANCE_EAGER_BATCH_LIMIT,
                total_triggered,
                keyset_triggered,
                eager_batch_triggered,
            )
            await self.swap_multi_each()
            await self.swap_multi_consolidate()
            self.logger.info(
                "op=receive_maintenance status=done trigger=%s proofs=%s",
                reason,
                len(self.proofs),
            )
        except Exception as exc:
            self.logger.warning(
                "op=receive_maintenance status=failed trigger=%s error=%s",
                reason,
                exc,
            )



    @staticmethod
    def _melt_state(payload: dict | None) -> str:
        if not isinstance(payload, dict):
            return "UNKNOWN"
        state = str(payload.get("state") or "").upper()
        if state in {"PAID", "UNPAID", "PENDING"}:
            return state
        if payload.get("paid") is True:
            return "PAID"
        return "UNKNOWN"

    async def _load_pending_melts(self) -> List[dict]:
        raw = await self.get_wallet_info(label=PENDING_MELTS_LABEL)
        if not raw:
            return []
        try:
            loaded = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise PaymentFinalizationError(
                "Pending Lightning payment journal is unreadable; refusing to spend."
            ) from exc
        if not isinstance(loaded, list) or not all(isinstance(each, dict) for each in loaded):
            raise PaymentFinalizationError(
                "Pending Lightning payment journal has an invalid format; refusing to spend."
            )
        return loaded

    async def _save_pending_melts(self, entries: List[dict]) -> None:
        await self.set_wallet_info(
            label=PENDING_MELTS_LABEL,
            label_info=json.dumps(entries, sort_keys=True),
        )
        # A recovery journal is useful only if it is readable after a process
        # exit. Verify relay readback before allowing a melt submission.
        for attempt in range(1, 6):
            try:
                observed = await self._load_pending_melts()
                if observed == entries:
                    return
            except PaymentFinalizationError:
                pass
            await asyncio.sleep(0.4 * attempt)
        raise PaymentFinalizationError(
            "Pending Lightning payment journal could not be read back from "
            "the home relay. No new melt should be submitted."
        )

    async def _upsert_pending_melt(self, entry: dict) -> None:
        pending = await self._load_pending_melts()
        pending = [
            each for each in pending
            if str(each.get("quote")) != str(entry.get("quote"))
        ]
        pending.append(entry)
        await self._save_pending_melts(pending)

    async def _remove_pending_melt(self, quote: str) -> None:
        pending = await self._load_pending_melts()
        remaining = [
            each for each in pending
            if str(each.get("quote")) != str(quote)
        ]
        await self._save_pending_melts(remaining)

    async def _query_melt_quote(
        self,
        mint: str,
        quote: str,
        timeout: httpx.Timeout | None = None,
    ) -> dict:
        quote_url = f"{mint.rstrip('/')}/v1/melt/quote/bolt11/{quote}"
        async with httpx.AsyncClient(
            timeout=timeout or httpx.Timeout(30.0, connect=5.0)
        ) as client:
            response = await client.get(quote_url)
            response.raise_for_status()
            payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("mint returned a non-object melt quote response")
        return payload

    async def _resolve_melt_submission(
        self,
        *,
        melt_url: str,
        mint: str,
        quote: str,
        request_payload: dict,
        headers: dict,
        timeout: httpx.Timeout,
        attempts: int = MELT_RECOVERY_ATTEMPTS,
    ) -> dict:
        """
        Submit a melt once, then resolve ambiguous responses by quote lookup.

        The melt POST is never repeated. A timeout, disconnect, HTTP error, or
        non-terminal response is followed only by idempotent quote queries.
        """
        post_error: Exception | None = None
        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                response = await client.post(
                    url=melt_url,
                    json=request_payload,
                    headers=headers,
                )
                response.raise_for_status()
                payload = response.json()
            state = self._melt_state(payload)
            if state in {"PAID", "UNPAID"}:
                return {"state": state, "payload": payload, "source": "melt-response"}
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            if 400 <= status_code < 500:
                response_text = exc.response.text.strip()
                try:
                    response_text = json.dumps(exc.response.json())
                except Exception:
                    pass
                raise PaymentFailedError(
                    "Melt rejected before Lightning submission: "
                    f"HTTP {status_code}: {response_text or '<empty body>'}"
                ) from exc
            post_error = exc
        except (httpx.HTTPError, ValueError, TypeError, json.JSONDecodeError) as exc:
            post_error = exc

        last_payload: dict | None = None
        last_error: Exception | None = post_error
        for attempt in range(max(1, int(attempts))):
            if attempt:
                await asyncio.sleep(0.5 * attempt)
            try:
                last_payload = await self._query_melt_quote(
                    mint=mint,
                    quote=quote,
                    timeout=timeout,
                )
                state = self._melt_state(last_payload)
                if state in {"PAID", "UNPAID"}:
                    return {
                        "state": state,
                        "payload": last_payload,
                        "source": "quote-query",
                    }
            except (httpx.HTTPError, RuntimeError, ValueError, TypeError) as exc:
                last_error = exc

        detail = str(last_error) if last_error else self._melt_state(last_payload)
        raise PaymentOutcomeUnknownError(
            f"Lightning payment outcome is unresolved for quote {quote}. "
            "Do not retry the payment. Acorn retained a pending recovery "
            f"record and will query the mint again. Last result: {detail}"
        )

    async def _finalize_paid_melt(self, entry: dict, payload: dict) -> dict:
        quote = str(entry["quote"])
        spend_ys = {str(each) for each in entry.get("spend_ys", [])}
        retained: List[Proof] = []
        for proof in self.proofs:
            canonical_y = self._canonical_proof_y(proof)
            # Accept the historical cached-Y form for pending melts created by
            # older Acorn versions, while all new state uses canonical Y.
            cached_y = str(proof.Y or "")
            if canonical_y not in spend_ys and cached_y not in spend_ys:
                retained.append(proof)

        change_proofs = await self._unblind_melt_change(entry, payload)
        retained_keys = {(str(each.id), str(each.secret)) for each in retained}
        for proof in change_proofs:
            proof_key = (str(proof.id), str(proof.secret))
            if proof_key not in retained_keys:
                retained.append(proof)
                retained_keys.add(proof_key)

        mint_fees = int(entry.get("mint_input_fee") or 0) + int(
            entry.get("swap_input_fee") or 0
        )
        if "lightning_fee_reserve" in entry:
            lightning_fee_reserve = int(entry.get("lightning_fee_reserve") or 0)
            reserved_total_fees = mint_fees + lightning_fee_reserve
        else:
            # Pending records written before NUT-08 stored the combined fee
            # reserve under this historical field.
            reserved_total_fees = int(entry.get("fee_reserve") or 0)
            lightning_fee_reserve = max(0, reserved_total_fees - mint_fees)
        lightning_fee_return = sum(each.amount for each in change_proofs)
        lightning_fee = max(0, lightning_fee_reserve - lightning_fee_return)
        actual_total_fees = max(
            0,
            reserved_total_fees - lightning_fee_return,
        )

        self.proofs = retained
        self.balance = sum(each.amount for each in retained)
        try:
            await self.write_proofs()
        except Exception as exc:
            raise PaymentFinalizationError(
                f"Mint confirmed Lightning payment for quote {quote}, but "
                "the remaining proofs could not be persisted. Do not retry; "
                "restart Acorn to resume finalization."
            ) from exc

        history_marker = f"cashu-melt:{quote}"
        try:
            history = await self.get_tx_history()
        except Exception as exc:
            raise PaymentFinalizationError(
                f"Mint confirmed Lightning payment for quote {quote}, but "
                "transaction-history reconciliation could not be completed. "
                "Do not retry; restart Acorn to resume finalization."
            ) from exc

        if not any(each.get("description_hash") == history_marker for each in history):
            try:
                await self.add_tx_history(
                    tx_type="D",
                    amount=int(entry["amount"]),
                    comment=str(entry.get("comment") or ""),
                    tendered_amount=entry.get("tendered_amount"),
                    tendered_currency=str(entry.get("tendered_currency") or "SAT"),
                    fees=actual_total_fees,
                    invoice=entry.get("invoice"),
                    payment_preimage=payload.get("payment_preimage"),
                    payment_hash=entry.get("payment_hash"),
                    description_hash=history_marker,
                )
            except Exception as exc:
                raise PaymentFinalizationError(
                    f"Mint confirmed Lightning payment for quote {quote}, but "
                    "transaction history could not be persisted. Do not retry; "
                    "restart Acorn to resume finalization."
                ) from exc

        await self._remove_pending_melt(quote)
        return {
            "total_fees": actual_total_fees,
            "mint_fees": mint_fees,
            "lightning_fee_reserve": lightning_fee_reserve,
            "lightning_fee_return": lightning_fee_return,
            "lightning_fee": lightning_fee,
            "change_amount": lightning_fee_return,
        }

    @staticmethod
    def _failed_melt_fees(entry: dict) -> PaymentFees:
        """Return only fees known to survive a definitively unpaid melt."""

        mint_fees = max(0, int(entry.get("swap_input_fee") or 0))
        lightning_fee_reserve = max(
            0,
            int(entry.get("lightning_fee_reserve") or 0),
        )
        return PaymentFees(
            mint_fees,
            mint_fees=mint_fees,
            lightning_fee_reserve=lightning_fee_reserve,
            lightning_fee=0,
            lightning_fee_return=lightning_fee_reserve,
        )

    async def _finalize_unpaid_melt(self, entry: dict, reason: str) -> PaymentFees:
        """Record a terminal failure and release its pending-melt journal row."""

        quote = str(entry["quote"])
        fees = self._failed_melt_fees(entry)
        history_marker = f"cashu-melt-failed:{quote}"
        try:
            history = await self.get_tx_history()
        except Exception as exc:
            raise PaymentFinalizationError(
                f"Mint confirmed that Lightning payment quote {quote} was not "
                "paid, but transaction history could not be read back. Do not "
                "retry until reconciliation completes.",
                fees=fees,
            ) from exc
        if not any(each.get("description_hash") == history_marker for each in history):
            original_comment = str(entry.get("comment") or "").strip()
            try:
                await self.add_tx_history(
                    tx_type="X",
                    amount=int(entry.get("amount") or 0),
                    comment=original_comment,
                    tendered_amount=entry.get("tendered_amount"),
                    tendered_currency=str(entry.get("tendered_currency") or "SAT"),
                    fees=int(fees),
                    payment_hash=entry.get("payment_hash"),
                    description_hash=history_marker,
                    error_code="payment_failed",
                )
            except Exception as exc:
                raise PaymentFinalizationError(
                    f"Mint confirmed that Lightning payment quote {quote} was "
                    "not paid, but the failure could not be written to transaction "
                    "history. Do not retry until reconciliation completes.",
                    fees=fees,
                ) from exc

        await self._remove_pending_melt(quote)
        return fees

    async def reconcile_pending_melts(self) -> dict:
        """
        Resume pending Lightning melts after a timeout or process restart.

        PAID entries are finalized, UNPAID entries are released, and
        PENDING/UNKNOWN entries remain journaled and block another payment.
        """
        pending = await self._load_pending_melts()
        result = {"paid": 0, "unpaid": 0, "unresolved": 0, "quotes": []}
        timeout = httpx.Timeout(30.0, connect=5.0)

        for entry in list(pending):
            quote = str(entry.get("quote") or "")
            mint = str(entry.get("mint") or "")
            if not quote or not mint:
                result["unresolved"] += 1
                result["quotes"].append(
                    {"quote": quote or None, "state": "UNKNOWN", "error": "invalid journal entry"}
                )
                continue
            try:
                payload = await self._query_melt_quote(mint, quote, timeout)
                state = self._melt_state(payload)
            except Exception as exc:
                state = "UNKNOWN"
                payload = {}
                error = str(exc)
            else:
                error = None

            result["quotes"].append(
                {"quote": quote, "state": state, "error": error}
            )
            if state == "PAID":
                await self._finalize_paid_melt(entry, payload)
                result["paid"] += 1
            elif state == "UNPAID":
                await self._finalize_unpaid_melt(
                    entry,
                    "The mint confirmed that the Lightning payment was unpaid.",
                )
                result["unpaid"] += 1
            else:
                result["unresolved"] += 1

        return result

    async def _require_resolved_pending_melts(self) -> dict:
        result = await self.reconcile_pending_melts()
        if result["unresolved"]:
            unresolved_quotes = [
                str(each.get("quote"))
                for each in result["quotes"]
                if each.get("state") not in {"PAID", "UNPAID"}
            ]
            raise PaymentOutcomeUnknownError(
                "A previous Lightning payment is still unresolved "
                f"(quotes: {', '.join(unresolved_quotes)}). Do not spend or "
                "submit another payment until the mint reports a terminal state."
            )
        return result


    async def pay_multi(  self, 
                    amount:int, 
                    lnaddress: str, 
                    comment: str = "Paid!",
                    tendered_amount: float = None,
                    tendered_currency: str = "SAT"
                    ): 
        # print("pay from multiple mints")
        available_amount = 0
        chosen_keyset = None
        chosen_keysets = [] # This is for multipath payments
        multi_path = False
        keyset_proofs,keyset_amounts = self._proofs_by_keyset()
        headers = { "Content-Type": "application/json"}
        msg_out = "Paid"
        final_fees = 0
        melt_attempted = False

        try:
            timeout = httpx.Timeout(30.0, connect=5.0)
            await self.acquire_lock()
            await self._reconcile_spent_proofs_locked()
            await self._require_resolved_pending_melts()
            keyset_proofs, keyset_amounts = self._proofs_by_keyset()
            callback, safebox, nonce = lightning_address_pay(amount, lnaddress,comment=comment)         
            pr = callback['pr'] 
            self.logger.debug("op=pay_multi status=lookup has_safebox=%s", bool(safebox))

            if safebox:
                self.logger.info("op=pay_multi status=direct_safebox nonce=%s", nonce)
                ln_parts = lnaddress.split('@')
                local_part = ln_parts[0]
                safebox_to_call = f"https://{ln_parts[1]}/.well-known/safebox.json/{ln_parts[0].lower()}"
                self.logger.debug("op=pay_multi status=resolve_safebox url=%s", safebox_to_call)
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.get(safebox_to_call)
                    response.raise_for_status()
                    response = response.json()
                pubkey = response.get("pubkey",None)
                nrecipient = hex_to_bech32(pubkey)
                relays = response.get("relays", None)
                ecash_relays = response.get("ecash_relays", relays)
                self.logger.debug("op=pay_multi status=transmit_ecash relays=%s", ecash_relays)
                cashu_token = await self.issue_token(amount=amount, comment=comment)
                pay_obj =   {"token": cashu_token,
                             "amount": amount, 
                             "comment": comment,
                             "tendered_amount": tendered_amount,
                             "tendered_currency": tendered_currency,
                             "nonce": nonce}
                nembed_to_send = create_nembed_compressed(pay_obj)
                self.logger.debug("op=pay_multi status=nembed_created")
                
                

                await self.secure_transmittal(nrecipient=nrecipient,message=nembed_to_send,dm_relays=ecash_relays,kind=21401)
                # await self.add_tx_history(tx_type='D', amount=amount, comment=comment,
                # tendered_amount=tendered_amount, tendered_currency=tendered_currency, fees=final_fees)
            else: #     return f"Payment in ecash of {amount} sats", 0


                for each in keyset_amounts:
                    available_amount += keyset_amounts[each]
                
                
                # print("available amount:", available_amount)
                if available_amount < amount:
                    msg_out = f"Insufficient balance to pay {amount} sats. You need more funds!"
                    raise RuntimeError(msg_out)
                
                
                for key in sorted(keyset_amounts, key=lambda k: keyset_amounts[k]):
                    # print(key, keyset_amounts[key])
                    if keyset_amounts[key] >= amount:
                        chosen_keyset = key
                        break
                if not chosen_keyset:
                    # print("insufficient balance in any one keyset, you need to swap or do mpp!") 
                    multi_path = True
                    
                
                if multi_path:
                    raise RuntimeError("Multipath payments are not implemented yet!")
                    #TODO the remaining code is for multipath
                    amount_multi =0
                    keysets_to_use_for_multi = []
                    for key in sorted(keyset_amounts, key=lambda k: keyset_amounts[k],reverse=True):
                        
                        # print(key, keyset_amounts[key])
                        amount_multi += keyset_amounts[key]
                        chosen_keysets.append(key)
                        # just do all the keysets for now
                        # if amount_multi >= amount:
                        #     print(f"got enough!")
                        #     break
                    
                    self.logger.debug("op=pay_multi status=mpp_choose amount=%s keysets=%s", amount, chosen_keysets)
                    amount_remaining = amount
                    total_fees = 0
                    total_melt_amount = 0
                    for each_keyset in chosen_keysets:
                        self.logger.debug("op=pay_multi status=mpp_remaining amount_remaining=%s", amount_remaining)
                        # There are three possible use cases
                        if amount_remaining <= 0:
                            self.logger.debug("op=pay_multi status=mpp_done")
                            break
                        elif amount_remaining > keyset_amounts[each_keyset]:
                            self.logger.debug("op=pay_multi status=mpp_use_full_keyset keyset=%s", each_keyset)
                            amount_to_use = keyset_amounts[each_keyset]
                        else:
                            amount_to_use = amount_remaining
                        
                        
                        melt_quote_url = f"{self.known_mints[each_keyset]}/v1/melt/quote/bolt11"
                        melt_url = f"{self.known_mints[each_keyset]}/v1/melt/bolt11"
                        
                        data_to_send = {    "request": pr,
                                            "unit": "sat",
                                            "options": {"mpp": {"amount": amount_to_use}}
                                    }
                        # print(f"{melt_quote_url, melt_url} {data_to_send}")
                        async with httpx.AsyncClient(timeout=timeout) as client:
                            response = await client.post(url=melt_quote_url, json=data_to_send, headers=headers)
                            response.raise_for_status()
                            post_melt_response = PostMeltQuoteResponse(**response.json())
                        self.logger.debug("op=pay_multi status=mpp_melt_quote keyset=%s", each_keyset)

                        # Now need to figure out how much can be paid based on case
                        if amount_remaining > keyset_amounts[each_keyset]:
                            pass
                            amount_to_pay = amount_to_use - post_melt_response.fee_reserve
                            melt_amount = amount_to_use
                        else:
                            pass
                            amount_to_pay = amount_to_use
                            melt_amount = amount_to_use + post_melt_response.fee_reserve
                            if melt_amount >= keyset_amounts[each_keyset]:
                                self.logger.warning("op=pay_multi status=mpp_melt_warning keyset=%s", each_keyset)
                            else:
                                self.logger.debug("op=pay_multi status=mpp_melt_amount_ok keyset=%s", each_keyset)

                        total_melt_amount += melt_amount
                        total_fees += post_melt_response.fee_reserve
                        # amount_paid_by_keyset = amount_to_use - post_melt_response.fee_reserve
                        self.logger.debug(
                            "op=pay_multi status=mpp_amount_calc keyset=%s amount_to_pay=%s keyset_total=%s fee_reserve=%s melt_amount=%s",
                            each_keyset,
                            amount_to_pay,
                            keyset_amounts[each_keyset],
                            post_melt_response.fee_reserve,
                            melt_amount,
                        )
                        # Redo the melt request
                        data_to_send = {    "request": pr,
                                        "unit": "sat",
                                        "options": {"mpp": {"amount": amount_to_pay}}
                                }
                        async with httpx.AsyncClient(timeout=timeout) as client:
                            response = await client.post(url=melt_quote_url, json=data_to_send, headers=headers)
                            response.raise_for_status()
                            post_melt_response = PostMeltQuoteResponse(**response.json())
                        self.logger.debug("op=pay_multi status=mpp_adjusted_quote keyset=%s", each_keyset)
                        amount_remaining = amount_remaining - amount_to_pay   
                        self.logger.debug("op=pay_multi status=mpp_adjusted_remaining amount_remaining=%s", amount_remaining)
                        keysets_to_use_for_multi.append((each_keyset,melt_amount,amount_to_pay,post_melt_response))

                    if amount_remaining > 0:
                        raise ValueError(f"There are not sufficient mints to support multipath payments. Try smaller amounts?")

                    # Now we have the meltquotes
                    self.logger.debug(
                        "op=pay_multi status=mpp_requests count=%s keysets=%s",
                        len(keysets_to_use_for_multi),
                        [each[0] for each in keysets_to_use_for_multi],
                    )
                    self.logger.info("op=pay_multi status=mpp_summary amount=%s fees=%s melt_amount=%s", amount, total_fees, total_melt_amount)
                    
                    self._multi_melt(keysets_to_use_for_multi) 
                    
                    # self.write_proofs()

                    msg_out = f"pay amount with mpp {amount} total fees: {total_fees}, total melt amount {total_melt_amount}"
                    return msg_out, total_fees
                    # raise ValueError(f"Need to implement multipath payment for {amount} with {available_amount} available")

                else: # Can pay with a single keyset
                    
                    self.logger.debug(f"chosen keyset for payment {chosen_keyset}")
                
                    (chosen_keyset, post_melt_response, amount_needed, melt_input_fee,
                     proofs_to_use, proofs_from_keyset, swap_input_fee, melt_url) = (
                        await self._select_melt_candidate(
                            pr, amount, keyset_proofs, keyset_amounts,
                            timeout=timeout, headers=headers,
                        )
                    )
                        

                    
                    #FIXME this is the critical error!!!
                    try: 
                        proofs_remaining = await self.swap_for_payment_multi(chosen_keyset,proofs_to_use, amount_needed)
                    except (ValueError, RuntimeError) as e:
                        error_text = str(e)
                        if (
                            "Token already spent" in error_text
                            or "11001" in error_text
                            or "Local wallet proof state is stale" in error_text
                        ):
                            raise RuntimeError(
                                "Payment could not proceed because the wallet contains stale proofs. "
                                "Run 'acorn reconcile-proofs', verify with "
                                "'acorn balance --verify', then retry once."
                            ) from e
                        raise RuntimeError(f"ERROR Swap for Payment: {e}. You may need to try the payment again.") from e
                        

                    # print("proofs remaining:", proofs_remaining)
                    # print(f"amount needed: {amount_needed}")
                    # Implement from line 824
                    sum_proofs =0
                    spend_proofs = []
                    keep_proofs = []
                    
                    for each in proofs_remaining:
                        
                        sum_proofs += each.amount
                        if sum_proofs <= amount_needed:
                            spend_proofs.append(each)
                            self.logger.debug("op=pay_multi status=select_proof amount=%s", each.amount)
                        else:
                            keep_proofs.append(each)
                            self.logger.debug("op=pay_multi status=retain_proof amount=%s", each.amount)
                    
                    self.logger.debug(
                        "op=pay_multi status=proof_selection spend_count=%s spend_amount=%s keep_count=%s keep_amount=%s",
                        len(spend_proofs),
                        sum(each.amount for each in spend_proofs),
                        len(keep_proofs),
                        sum(each.amount for each in keep_proofs),
                    )
                    melt_proofs = []
                    for each_proof in spend_proofs:
                            melt_proofs.append(each_proof.to_dict())

                    data_to_send = {"quote": post_melt_response.quote,
                                "inputs": melt_proofs }
                    change_outputs: List[dict] = []
                    change_recovery: List[dict] = []
                    if await self._mint_supports_nut08(
                        self.known_mints[chosen_keyset],
                        timeout=timeout,
                    ):
                        change_outputs, change_recovery = (
                            self._prepare_melt_change_outputs(
                                keyset=chosen_keyset,
                                fee_reserve=int(post_melt_response.fee_reserve),
                            )
                        )
                        if change_outputs:
                            data_to_send["outputs"] = change_outputs
                    self.logger.debug("op=pay_multi status=checkpoint_before_melt amount=%s", amount)

                    # Persist all post-swap proofs before submitting the melt.
                    # If the process exits after submission, the journal and
                    # these proof Ys are sufficient to resume safely.
                    keyset_proofs[chosen_keyset] = (
                        proofs_from_keyset + spend_proofs + keep_proofs
                    )
                    checkpoint_proofs: List[Proof] = []
                    for key in keyset_proofs:
                        checkpoint_proofs.extend(keyset_proofs[key])
                    self.proofs = checkpoint_proofs
                    self.balance = sum(each.amount for each in checkpoint_proofs)
                    await self.write_proofs()

                    pending_entry = {
                        "quote": post_melt_response.quote,
                        "mint": self.known_mints[chosen_keyset],
                        "keyset": chosen_keyset,
                        "spend_ys": [
                            self._canonical_proof_y(each)
                            for each in spend_proofs
                        ],
                        "amount": int(amount),
                        "fee_reserve": int(
                            amount_needed - amount + swap_input_fee
                        ),
                        "lightning_fee_reserve": int(
                            post_melt_response.fee_reserve
                        ),
                        "mint_input_fee": int(melt_input_fee),
                        "swap_input_fee": int(swap_input_fee),
                        "change_outputs": change_recovery,
                        "lnaddress": lnaddress,
                        "comment": comment,
                        "tendered_amount": tendered_amount,
                        "tendered_currency": tendered_currency,
                        "invoice": pr,
                        "created_at": int(datetime.now().timestamp()),
                    }
                    await self._upsert_pending_melt(pending_entry)

                    melt_attempted = True
                    try:
                        outcome = await self._resolve_melt_submission(
                            melt_url=melt_url,
                            mint=self.known_mints[chosen_keyset],
                            quote=post_melt_response.quote,
                            request_payload=data_to_send,
                            headers=headers,
                            timeout=timeout,
                        )
                    except PaymentFailedError as exc:
                        failure_fees = await self._finalize_unpaid_melt(
                            pending_entry,
                            "The mint rejected the melt before submitting a Lightning payment.",
                        )
                        raise PaymentFailedError(
                            str(exc),
                            fees=failure_fees,
                            history_recorded=True,
                        ) from exc
                    except PaymentOutcomeUnknownError as exc:
                        raise PaymentOutcomeUnknownError(
                            str(exc),
                            fees=self._failed_melt_fees(pending_entry),
                        ) from exc
                    if outcome["state"] == "UNPAID":
                        failure_fees = await self._finalize_unpaid_melt(
                            pending_entry,
                            "The mint confirmed that the Lightning payment was unpaid.",
                        )
                        raise PaymentFailedError(
                            f"Lightning payment to {lnaddress} of {amount} sats "
                            "was not paid. The mint reports UNPAID; the "
                            "post-swap proofs remain in the wallet.",
                            fees=failure_fees,
                            history_recorded=True,
                        )

                    fee_result = await self._finalize_paid_melt(
                        pending_entry,
                        outcome["payload"],
                    )
                    final_fees = PaymentFees(
                        fee_result["total_fees"],
                        mint_fees=fee_result["mint_fees"],
                        lightning_fee_reserve=fee_result["lightning_fee_reserve"],
                        lightning_fee=fee_result["lightning_fee"],
                        lightning_fee_return=fee_result["lightning_fee_return"],
                    )
                    msg_out = (
                        f"Payment of {amount} sats with fee {final_fees} sats "
                        f"to {lnaddress} successful!\n"
                        + self._format_lightning_fee_breakdown(
                            mint_fees=fee_result["mint_fees"],
                            lightning_fee_reserve=fee_result["lightning_fee_reserve"],
                            lightning_fee=fee_result["lightning_fee"],
                            lightning_fee_return=fee_result["lightning_fee_return"],
                        )
                    )
                    self.logger.info(
                        "op=pay_multi status=complete amount=%s source=%s",
                        amount,
                        outcome["source"],
                    )
                    return msg_out, final_fees
                
                
                
                final_fees = amount_needed - amount + swap_input_fee
                msg_out = f"Payment of {amount} sats with fee {final_fees} sats to {lnaddress} successful!"
                self.logger.info("op=pay_multi status=complete amount=%s fees=%s", amount, final_fees)
                await self.write_proofs()
                self.logger.debug("op=pay_multi status=complete amount=%s", amount)
                self.logger.debug(
                    "op=pay_multi status=tx_history amount=%s tendered_amount=%s tendered_currency=%s",
                    amount,
                    tendered_amount,
                    tendered_currency,
                )
                await self.add_tx_history(tx_type='D', amount=amount, comment=comment, tendered_amount=tendered_amount, tendered_currency=tendered_currency, fees=final_fees)
        except (PaymentOutcomeUnknownError, PaymentFinalizationError, PaymentFailedError):
            raise
        except InvalidLightningAddressError as e:
            msg_out = "Not a valid Lightning address. Check the address and try again."
            self.logger.warning(
                "op=pay_multi status=invalid_lightning_address address=%s",
                lnaddress,
            )
            raise RuntimeError(msg_out) from e
        except (ValueError, RuntimeError, httpx.HTTPError) as e:
            final_fees = 0
            if (
                "Token already spent" in str(e)
                or "11001" in str(e)
                or "stale proofs" in str(e).lower()
            ):
                msg_out = (
                    "Payment could not proceed because the wallet contains stale proofs. "
                    "Run 'acorn reconcile-proofs', verify with "
                    "'acorn balance --verify', then retry once."
                )
            elif melt_attempted:
                msg_out = (
                    "Lightning payment outcome may be unresolved. Do not retry "
                    "until 'acorn reconcile-payments' reports PAID or UNPAID."
                )
            else:
                msg_out = f"Payment was not submitted to the mint: {e}"
            self.logger.error("%s original_error=%s", msg_out, e)
            raise RuntimeError(msg_out) from e
        finally:
            await self.release_lock()
    
        
        return msg_out, final_fees

    async def _multi_melt(self, keysets_to_use):

        
        headers = { "Content-Type": "application/json"}
        
        mpp_mint_melt_request = []
        
        for each in keysets_to_use:
            keyset_proofs,keyset_amounts = self._proofs_by_keyset()
            chosen_keyset = each[0]
            proofs_to_use = []
            proof_amount = 0
            proofs_from_keyset = keyset_proofs[each[0]]
            amount_needed = each[1]
            amount_to_pay = each[2]
            post_melt_response = each[3]
            melt_url = f"{self.known_mints[chosen_keyset]}/v1/melt/bolt11"
            self.logger.debug("op=multi_melt status=request amount_needed=%s keyset=%s", amount_needed, chosen_keyset)
            while proof_amount < amount_needed:
                pay_proof = proofs_from_keyset.pop()
                proofs_to_use.append(pay_proof)
                proof_amount += pay_proof.amount
            
            proofs_remaining = await self.swap_for_payment_multi(chosen_keyset,proofs_to_use, amount_needed)
            # proofs_remaining = proofs_to_use
            sum_proofs =0
            spend_proofs = []
            keep_proofs = []
            for each_proof in proofs_remaining:
                
                sum_proofs += each_proof.amount
                if sum_proofs <= amount_needed:
                    spend_proofs.append(each_proof)
                    self.logger.debug("op=multi_melt status=select_proof amount=%s", each_proof.amount)
                else:
                    keep_proofs.append(each_proof)
                    self.logger.debug("op=multi_melt status=retain_proof amount=%s", each_proof.amount)
            
            self.logger.debug(
                "op=multi_melt status=proof_selection spend_count=%s spend_amount=%s keep_count=%s keep_amount=%s",
                len(spend_proofs),
                sum(each.amount for each in spend_proofs),
                len(keep_proofs),
                sum(each.amount for each in keep_proofs),
            )
            melt_proofs = []
            for each_spend_proof in spend_proofs:
                    melt_proofs.append(each_spend_proof.to_dict())

            data_to_send = {"quote": post_melt_response.quote,
                        "inputs": melt_proofs }
            change_outputs: List[dict] = []
            change_recovery: List[dict] = []
            if await self._mint_supports_nut08(
                self.known_mints[chosen_keyset],
                timeout=timeout,
            ):
                change_outputs, change_recovery = (
                    self._prepare_melt_change_outputs(
                        keyset=chosen_keyset,
                        fee_reserve=int(post_melt_response.fee_reserve),
                    )
                )
                if change_outputs:
                    data_to_send["outputs"] = change_outputs
            
        
            
            self.logger.debug(
                "op=multi_melt status=request_prepared amount=%s proofs=%s",
                amount_to_pay,
                len(melt_proofs),
            )
            mpp_mint_melt_request.append((melt_url,data_to_send))
            
        # print(mpp_mint_melt_request)
        await self._do_mpp_requests(mpp_mint_melt_request)
        self.logger.debug("op=multi_melt status=requests_complete")




            
        return 
           
    async def _do_mpp_requests(self, mpp_requests):
        tasks = []
        for each_request in mpp_requests:
            self.logger.debug("op=multi_melt status=queue_request request=%s", each_request[0])
            tasks.append(asyncio.create_task(self._post_request(each_request)))
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        
        self.logger.debug("op=multi_melt status=tasks_completed")
    
    async def _post_request(self,request_item):
        timeout = httpx.Timeout(30.0, connect=5.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            self.logger.debug("op=multi_melt status=post_request url=%s", request_item[0])
            response = await client.post(url=request_item[0], json=request_item[1])
            response.raise_for_status()
        return

            

    async def pay_multi_invoice(  self, 
                     
                    lninvoice: str, 
                    comment: str = "Paid!",
                    tendered_amount: float=None,
                    tendered_currency: str = "SAT",
                    fees: int =0,                             
                    payment_preimage: str = None,
                    payment_hash: str = None,
                    description_hash: str = None): 
        # decode amount from invoice
        melt_attempted = False
        try:
            await self.acquire_lock()
            await self._reconcile_spent_proofs_locked()
            await self._require_resolved_pending_melts()
            timeout = httpx.Timeout(30.0, connect=5.0)
            decoded_invoice = bolt11.decode(lninvoice)
            if decoded_invoice.amount_msat is None:
                raise ValueError("Amountless invoices are not supported.")
            ln_amount = int(decoded_invoice.amount_msat // 1e3)
            payment_hash = decoded_invoice.payment_hash
            description_hash = decoded_invoice.description_hash

            self.logger.debug("pay from multiple mints")
            available_amount = 0
            chosen_keyset = None
            keyset_proofs,keyset_amounts = self._proofs_by_keyset()
            for each in keyset_amounts:
                available_amount += keyset_amounts[each]
            
            
            self.logger.debug(f"available amount: {available_amount}")
            if available_amount < ln_amount:
                msg_out ="insufficient balance. you need more funds!"
                raise ValueError(msg_out)
                
            
            for key in sorted(keyset_amounts, key=lambda k: keyset_amounts[k]):
                self.logger.debug(f"{key}, {keyset_amounts[key]}")
                if keyset_amounts[key] >= ln_amount:
                    chosen_keyset = key
                    break
            if not chosen_keyset:
                self.logger.error("insufficient balance in any one keyset, you need to swap!") 
                raise ValueError("insufficient balance in any one keyset")
               
        
            headers = {"Content-Type": "application/json"}
            pr = lninvoice
            (chosen_keyset, post_melt_response, amount_needed, melt_input_fee,
             proofs_to_use, proofs_from_keyset, swap_input_fee, melt_url) = (
                await self._select_melt_candidate(
                    pr, ln_amount, keyset_proofs, keyset_amounts,
                    timeout=timeout, headers=headers,
                )
            )
                
            self.logger.debug(
                "op=pay_multi_invoice status=input_selection selected=%s selected_amount=%s remaining=%s",
                len(proofs_to_use),
                sum(each.amount for each in proofs_to_use),
                len(proofs_from_keyset),
            )
            # Continue implementing from line 818 swap_for_payment may need a parameter
            # Now need to do the melt
            proofs_remaining = await self.swap_for_payment_multi(chosen_keyset,proofs_to_use, amount_needed)
            

            self.logger.debug("op=pay_multi_invoice status=swap_complete proofs=%s", len(proofs_remaining))
            self.logger.debug(f"amount needed: {amount_needed}")
            # Implement from line 824
            sum_proofs =0
            spend_proofs = []
            keep_proofs = []
            for each in proofs_remaining:
                
                sum_proofs += each.amount
                if sum_proofs <= amount_needed:
                    spend_proofs.append(each)
                    self.logger.debug("op=pay_multi_invoice status=select_proof amount=%s", each.amount)
                else:
                    keep_proofs.append(each)
                    self.logger.debug("op=pay_multi_invoice status=retain_proof amount=%s", each.amount)
            self.logger.debug(
                "op=pay_multi_invoice status=proof_selection spend_count=%s spend_amount=%s keep_count=%s keep_amount=%s",
                len(spend_proofs),
                sum(each.amount for each in spend_proofs),
                len(keep_proofs),
                sum(each.amount for each in keep_proofs),
            )
            melt_proofs = []
            for each_proof in spend_proofs:
                    melt_proofs.append(each_proof.to_dict())

            data_to_send = {"quote": post_melt_response.quote,
                        "inputs": melt_proofs }
            change_outputs: List[dict] = []
            change_recovery: List[dict] = []
            if await self._mint_supports_nut08(
                self.known_mints[chosen_keyset],
                timeout=timeout,
            ):
                change_outputs, change_recovery = (
                    self._prepare_melt_change_outputs(
                        keyset=chosen_keyset,
                        fee_reserve=int(post_melt_response.fee_reserve),
                    )
                )
                if change_outputs:
                    data_to_send["outputs"] = change_outputs

            keyset_proofs[chosen_keyset] = (
                proofs_from_keyset + spend_proofs + keep_proofs
            )
            checkpoint_proofs: List[Proof] = []
            for key in keyset_proofs:
                checkpoint_proofs.extend(keyset_proofs[key])
            self.proofs = checkpoint_proofs
            self.balance = sum(each.amount for each in checkpoint_proofs)
            await self.write_proofs()

            pending_entry = {
                "quote": post_melt_response.quote,
                "mint": self.known_mints[chosen_keyset],
                "keyset": chosen_keyset,
                "spend_ys": [
                    self._canonical_proof_y(each)
                    for each in spend_proofs
                ],
                "amount": int(ln_amount),
                "fee_reserve": int(
                    amount_needed - ln_amount + swap_input_fee
                ),
                "lightning_fee_reserve": int(post_melt_response.fee_reserve),
                "mint_input_fee": int(melt_input_fee),
                "swap_input_fee": int(swap_input_fee),
                "change_outputs": change_recovery,
                "comment": comment,
                "tendered_amount": tendered_amount,
                "tendered_currency": tendered_currency,
                "invoice": lninvoice,
                "payment_hash": payment_hash,
                "invoice_description_hash": description_hash,
                "created_at": int(datetime.now().timestamp()),
            }
            await self._upsert_pending_melt(pending_entry)

            melt_attempted = True
            try:
                outcome = await self._resolve_melt_submission(
                    melt_url=melt_url,
                    mint=self.known_mints[chosen_keyset],
                    quote=post_melt_response.quote,
                    request_payload=data_to_send,
                    headers=headers,
                    timeout=timeout,
                )
            except PaymentFailedError as exc:
                failure_fees = await self._finalize_unpaid_melt(
                    pending_entry,
                    "The mint rejected the melt before submitting a Lightning payment.",
                )
                raise PaymentFailedError(
                    str(exc),
                    fees=failure_fees,
                    history_recorded=True,
                ) from exc
            except PaymentOutcomeUnknownError as exc:
                raise PaymentOutcomeUnknownError(
                    str(exc),
                    fees=self._failed_melt_fees(pending_entry),
                ) from exc
            if outcome["state"] == "UNPAID":
                failure_fees = await self._finalize_unpaid_melt(
                    pending_entry,
                    "The mint confirmed that the Lightning payment was unpaid.",
                )
                raise PaymentFailedError(
                    f"Lightning invoice payment of {ln_amount} sats was not "
                    "paid. The mint reports UNPAID; the post-swap proofs "
                    "remain in the wallet.",
                    fees=failure_fees,
                    history_recorded=True,
                )

            fee_result = await self._finalize_paid_melt(
                pending_entry,
                outcome["payload"],
            )
            payment_preimage = outcome["payload"].get("payment_preimage")
            final_fees = PaymentFees(
                fee_result["total_fees"],
                mint_fees=fee_result["mint_fees"],
                lightning_fee_reserve=fee_result["lightning_fee_reserve"],
                lightning_fee=fee_result["lightning_fee"],
                lightning_fee_return=fee_result["lightning_fee_return"],
            )
            msg_out = (
                f"Paid {ln_amount} sats with fees {final_fees} sats successful!\n"
                + self._format_lightning_fee_breakdown(
                    mint_fees=fee_result["mint_fees"],
                    lightning_fee_reserve=fee_result["lightning_fee_reserve"],
                    lightning_fee=fee_result["lightning_fee"],
                    lightning_fee_return=fee_result["lightning_fee_return"],
                )
            )
            self.logger.info(
                    "op=pay_multi_invoice status=complete source=%s",
                    outcome["source"],
            )
            return msg_out, final_fees, payment_hash, payment_preimage, description_hash
        except (PaymentOutcomeUnknownError, PaymentFinalizationError, PaymentFailedError):
            raise
        except (ValueError, RuntimeError, httpx.HTTPError) as e:
            self.logger.error("Error in pay_multi_invoice: %s", e)
            if melt_attempted:
                msg_out = (
                    "Lightning invoice outcome may be unresolved. Do not retry "
                    "until 'acorn reconcile-payments' reports PAID or UNPAID."
                )
            else:
                msg_out = f"Invoice payment was not submitted to the mint: {e}"
            raise RuntimeError(msg_out) from e
        finally:
            await self.release_lock()
            self.logger.debug("op=pay_multi_invoice status=complete")

    async def delete_kind_events(self, record_kind:int):
        """
            Delete kind events
        """
        # first, get all of the events for the kind

        FILTER = [{
                'limit': RECORD_LIMIT, 
                '#p'  :  [self.pubkey_hex],              
                'kinds': [record_kind]
                
                }]
  

        async with self._client_pool([self.home_relay]) as c:
            events = await c.query(FILTER) 
        
        self.logger.debug("op=delete_kind_events status=events_found count=%s kind=%s", len(events), record_kind)
        for each in events:
            self.logger.debug("op=delete_kind_events status=event_id event_id=%s", each.id)
        
        tags = []
        for each_event in events:
            tags.append(["e",each_event.id])
            
        tags.append(["k",str(record_kind)])
        self.logger.debug("op=delete_kind_events status=tags count=%s", len(tags))
        
        
        try:

            async with self._client_pool([self.home_relay]) as c:
            
                n_msg = Event(kind=Event.KIND_DELETE,
                            content="",
                            pub_key=self.pubkey_hex,
                            tags=tags)
                n_msg.sign(self.privkey_hex)
                c.publish(n_msg)
                # added a delay here so the delete event get published
                await asyncio.sleep(1)
                self.logger.debug("op=delete_kind_events status=published")
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            raise RuntimeError("error deleting proof events")  
        
        return f"events of kind {record_kind} deleted on {self.home_relay}" 


    async def _async_delete_proof_events(self):
        """
            Delete proof events
        """
        #FIXME I don't this code does anything
        backup_proof_events = self.proof_events
        try:
            tags = []
            for each_event in self.proof_events.proof_events:
                tags.append(["e",each_event.id])
                self.logger.debug(f"proof to delete: {each_event.id}")
                # print(each_event.id)
                for each_proof in each_event.proofs:
                    # self.logger.debug(f"{each_proof.id}, {each_proof.amount}")
                    pass
            #FIXME end of fix me
            for each in self.proof_event_ids:
                tags.append(["e",each])
            tags.append(["k","7375"])
            self.logger.debug("op=delete_proof_events status=prepared tags=%s", len(tags))
            # print(f"tags for proof events to delete {tags}")
            
            async with self._client_pool([self.home_relay]) as c:
            
                n_msg = Event(kind=Event.KIND_DELETE,
                            content="",
                            pub_key=self.pubkey_hex,
                            tags=tags)
                n_msg.sign(self.privkey_hex)
                c.publish(n_msg)
                # added a delay here so the delete event get published
                await asyncio.sleep(1)
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            raise RuntimeError("error deleting proof events")    

    async def _async_delete_events_by_ids(
        self,
        event_ids: List[str],
        record_kind: int,
        verify: bool = True,
        verify_timeout: float = RELAY_VERIFY_TIMEOUT_SECONDS,
    ):
        if not event_ids:
            return {"status": "OK", "event_id": None, "verified": True}

        tags = []
        for event_id in event_ids:
            tags.append(["e", event_id])
        tags.append(["k", str(record_kind)])
        self.logger.debug(f"deleting {len(event_ids)} events for kind {record_kind}")

        async with self._client_pool([self.home_relay]) as c:
            n_msg = Event(
                kind=Event.KIND_DELETE,
                content="",
                pub_key=self.pubkey_hex,
                tags=tags,
            )
            n_msg.sign(self.privkey_hex)
            c.publish(n_msg)
            if record_kind != CLEAR_PROOF_KIND:
                await asyncio.sleep(1)

        if verify:
            verify_filter = [{
                "limit": 1,
                "authors": [self.pubkey_hex],
                "kinds": [Event.KIND_DELETE],
                "ids": [str(n_msg.id)],
            }]
            deadline = monotonic() + max(0.5, float(verify_timeout))
            observed = False
            while monotonic() < deadline:
                async with self._client_pool([self.home_relay]) as c:
                    readback = await c.query(verify_filter)
                    observed = any(str(event.id) == str(n_msg.id) for event in readback)
                    if not observed:
                        c.publish(n_msg)
                if observed:
                    break
                await asyncio.sleep(0.4)
            if not observed:
                raise RuntimeError(
                    "Proof deletion request could not be verified on "
                    f"{self.home_relay}"
                )

        return {
            "status": "OK",
            "event_id": str(n_msg.id),
            "verified": bool(verify),
        }

    @staticmethod
    def _swap_input_fingerprint(
        proofs: Sequence[Proof],
        *,
        mint: str,
        unit: str,
    ) -> str:
        """Return a stable, non-secret identifier for one set of swap inputs."""

        identities = sorted(
            (
                str(proof.id or ""),
                hashlib.sha256(str(proof.secret).encode()).hexdigest(),
            )
            for proof in proofs
        )
        payload = json.dumps(
            {
                "mint": normalize_mint_url(mint),
                "unit": str(unit or "sat").strip().lower(),
                "inputs": identities,
            },
            separators=(",", ":"),
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode()).hexdigest()

    def _clear_journal_read(self):
        """Capture ordering metadata only inside an owned CLI lease."""
        if (current_connection(self) and getattr(self, "_lock_token", None)
                and self._lock_owner == self._lock_actor()):
            return {"_metadata": {}}
        return {}

    async def _write_clear_journal(self, label, value, read):
        """Verify a journal update against its immediately preceding read."""
        prior = read.get("_metadata", {})
        if "created_at" not in prior:
            if label == CLEAR_RECEIPTS_LABEL:
                await self.set_wallet_info(label, value, verify=True)
            else:
                await self.set_wallet_info(label=label, label_info=value, verify=True)
            return False
        stamp = prior["created_at"]
        if not self._clear_journal_read():
            raise RuntimeError("Clear journal requires an owned lease")
        if stamp is not None and stamp >= int(time()):
            stage = "pending" if label == PENDING_SWAPS_LABEL else "receipt"
            with stage_time(stage + "_tiebreak"):
                event = self._same_second_replacement(prior, label, value)
            if event is not None:
                try:
                    with stage_time(stage + "_publish"):
                        async with self._client_pool([self.home_relay]) as client:
                            client.publish(event)
                except RelayRejectedError:
                    pass
                else:
                    observed = {}
                    decoded = await measure(stage + "_verify", self.get_wallet_info(
                        label=label, _metadata=observed,
                    ))
                    if observed.get("event_id") == event.id and decoded == value:
                        prior.update(observed)
                        return True
                    if observed.get("event_id") != prior["event_id"]:
                        raise RuntimeError("Clear journal changed during replacement")
            await measure(stage + "_timestamp_wait", self._record_timestamp_after(
                stamp, monotonic() + RELAY_VERIFY_TIMEOUT_SECONDS,
            ))
            observed = {}
            decoded = await self.get_wallet_info(label=label, _metadata=observed)
            if event is not None and observed.get("event_id") == event.id and decoded == value:
                prior.update(observed)
                return True
            if observed.get("event_id") != prior["event_id"]:
                raise RuntimeError("Clear journal changed before retry")
            await self._confirm_withdrawal_owner(self._lock_token)
        result = await self.set_wallet_info(
            label=label, label_info=value, verify=True,
            preflight_existing=False, previous_created_at=stamp,
        )
        if result and "confirmed_at" in result:
            prior.update(created_at=result["confirmed_at"], event_id=result["event_id"])
            return True
        return False

    async def _load_pending_swaps(self, **read) -> List[dict]:
        raw = await self.get_wallet_info(label=PENDING_SWAPS_LABEL, **read)
        if not raw:
            return []
        try:
            loaded = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise AmbiguousSwapError(
                "Pending mint swap recovery state is unreadable; refusing to swap."
            ) from exc
        if not isinstance(loaded, list) or not all(
            isinstance(entry, dict) for entry in loaded
        ):
            raise AmbiguousSwapError(
                "Pending mint swap recovery state has an invalid format; refusing to swap."
            )
        return loaded

    async def _save_pending_swaps(
        self, entries: List[dict], *, before_submission: bool = True, read=None,
    ) -> None:
        error_type = RetryablePreSwapError if before_submission else AmbiguousSwapError
        phase_message = (
            "before submission. The swap was not submitted."
            if before_submission else
            "after swap submission. Recovery journal cleanup remains unresolved; do not resubmit inputs."
        )
        try:
            if await self._write_clear_journal(
                PENDING_SWAPS_LABEL, json.dumps(entries, separators=(",", ":"), sort_keys=True),
                read or {},
            ):
                return  # Canonical event and decrypted contents already verified.
        except Exception as exc:
            raise error_type(
                "Pending mint swap recovery state could not be published and "
                "verified " + phase_message
            ) from exc
        # Recovery state protects bearer value only if it survives a process
        # exit. Verify decrypted relay readback before inputs reach the mint.
        readback_error = None
        for attempt in range(1, 6):
            try:
                observed = await self._load_pending_swaps()
                if observed == entries:
                    return
            except Exception as exc:
                readback_error = exc
            await asyncio.sleep(0.4 * attempt)
        raise error_type(
            "Pending mint swap recovery state could not be read back from the "
            "home relay " + phase_message
        ) from readback_error

    async def _upsert_pending_swap(self, entry: dict) -> None:
        read = self._clear_journal_read()
        try:
            pending = await self._load_pending_swaps(**read)
        except AmbiguousSwapError:
            raise
        except Exception as exc:
            raise RetryablePreSwapError(
                "Pending mint swap recovery state could not be checked before "
                "submission. The swap was not submitted."
            ) from exc
        pending = [
            existing
            for existing in pending
            if str(existing.get("id") or "") != str(entry.get("id") or "")
        ]
        pending.append(entry)
        await self._save_pending_swaps(pending, read=read)

    async def _remove_pending_swap(self, intent_id: str) -> None:
        read = self._clear_journal_read()
        pending = await self._load_pending_swaps(**read)
        remaining = [
            entry
            for entry in pending
            if str(entry.get("id") or "") != str(intent_id)
        ]
        if remaining != pending:
            await self._save_pending_swaps(remaining, before_submission=False, read=read)

    async def _retire_rejected_swap(self, intent: dict, rejection: str) -> None:
        """Persist the definitive rejection before removing its recovery intent."""
        try:
            if intent.get("status") != "rejected":
                pending = await self._load_pending_swaps()
                rejected = {**intent, "status": "rejected", "rejection": rejection}
                pending = [entry for entry in pending if entry.get("id") != intent.get("id")]
                pending.append(rejected)
                await self._save_pending_swaps(pending, before_submission=False)
            await self._remove_pending_swap(str(intent["id"]))
        except Exception as exc:
            self.logger.warning(
                "op=swap_recovery status=rejection_cleanup_pending intent=%s error_type=%s",
                intent.get("id"), type(exc).__name__,
            )
            raise SwapRejectedCleanupError(
                f"{rejection}. The mint rejected the submitted swap, but recovery "
                "journal cleanup could not be verified. Receipts remain pending; "
                "resolve recovery state before trying other inputs."
            ) from exc

    async def _complete_pending_swap(self) -> None:
        """Retire the most recently returned swap after proof persistence."""

        intent_id = str(getattr(self, "_active_swap_intent_id", "") or "")
        if not intent_id:
            return
        try:
            await self._remove_pending_swap(intent_id)
        except Exception as exc:
            # Replacement proofs are already durable. A stale recovery intent
            # is safe and can be retired by a later retry.
            self.logger.warning(
                "op=swap_recovery status=cleanup_deferred intent=%s error=%s",
                intent_id,
                _exception_detail(exc),
            )
        else:
            self._active_swap_intent_id = None

    async def _swap_output_keys(
        self,
        *,
        mint: str,
        keyset_ids: Sequence[str],
        timeout: httpx.Timeout,
    ) -> dict[str, dict[str, str]]:
        keys_by_keyset: dict[str, dict[str, str]] = {}
        async with httpx.AsyncClient(timeout=timeout) as client:
            for keyset_id in dict.fromkeys(str(each) for each in keyset_ids):
                response = await client.get(f"{mint}/v1/keys/{keyset_id}")
                response.raise_for_status()
                keys_by_keyset[keyset_id] = self._validated_swap_keys(response.json(), keyset_id)
        return keys_by_keyset

    @staticmethod
    def _validated_swap_keys(payload, keyset_id, *, unit=None):
        keysets = payload.get("keysets") if isinstance(payload, dict) else None
        if not isinstance(keysets, list):
            raise RuntimeError("Mint key response keysets was not a list")
        matching = next(
            (
                candidate
                for candidate in keysets
                if isinstance(candidate, dict)
                and str(candidate.get("id") or "") == keyset_id
            ),
            keysets[0] if unit is None and len(keysets) == 1 else None,
        )
        if not isinstance(matching, dict) or not isinstance(
            matching.get("keys"), dict
        ):
            raise RuntimeError(
                f"Mint key response did not contain keyset {keyset_id}"
            )
        if unit is not None and matching.get("unit", unit) != unit:
            raise RuntimeError("Mint returned keys for another Clear unit")
        keys = matching["keys"]
        for denomination, serialized_key in keys.items():
            try:
                public_key = PublicKey()
                public_key.deserialize(unhexlify(serialized_key))
            except (RuntimeError, ValueError, TypeError) as exc:
                raise RuntimeError(
                    "Mint keyset contains an invalid public key for "
                    f"denomination {denomination}"
                ) from exc
        return keys

    async def _unblind_swap_recovery(
        self,
        *,
        intent: dict,
        returned_outputs: Sequence[dict],
        signatures: Sequence[dict],
        timeout: httpx.Timeout,
        prepared_keys: dict | None = None,
    ) -> List[Proof]:
        if len(returned_outputs) != len(signatures):
            raise AmbiguousSwapError(
                "Mint restore returned mismatched output and signature counts."
            )
        recovery = intent.get("recovery")
        if not isinstance(recovery, list):
            raise AmbiguousSwapError("Pending mint swap recovery material is missing.")
        material_by_blinded = {
            str(item.get("B_") or ""): item
            for item in recovery
            if isinstance(item, dict) and item.get("B_")
        }
        if len(returned_outputs) != len(recovery):
            raise AmbiguousSwapError(
                "Mint restore returned only part of the interrupted swap. "
                "Keep the recovery state and retry later."
            )
        keyset_ids = [str(signature.get("id") or "") for signature in signatures]
        keys_by_keyset = prepared_keys or await self._swap_output_keys(
            mint=normalize_mint_url(str(intent["mint"])),
            keyset_ids=keyset_ids,
            timeout=timeout,
        )
        proofs: List[Proof] = []
        for output, signature in zip(returned_outputs, signatures):
            if not isinstance(output, dict) or not isinstance(signature, dict):
                raise AmbiguousSwapError("Mint restore returned malformed data.")
            material = material_by_blinded.get(str(output.get("B_") or ""))
            if not material:
                raise AmbiguousSwapError(
                    "Mint restore returned an output not present in the recovery state."
                )
            amount = int(signature["amount"])
            keyset_id = str(signature.get("id") or material.get("id") or "")
            if amount != int(material["amount"]) or keyset_id != str(material["id"]):
                raise AmbiguousSwapError(
                    "Mint restore signature did not match its prepared output."
                )
            serialized_key = keys_by_keyset[keyset_id].get(str(amount))
            if not serialized_key:
                raise AmbiguousSwapError(
                    f"Mint keyset {keyset_id} has no key for denomination {amount}."
                )
            blinded_signature = PublicKey()
            blinded_signature.deserialize(unhexlify(signature["C_"]))
            mint_key = PublicKey()
            mint_key.deserialize(unhexlify(serialized_key))
            blinding_factor = PrivateKey(
                privkey=bytes.fromhex(str(material["r"])),
                raw=True,
            )
            secret = str(material["secret"])
            y_point = hash_to_curve(secret.encode("utf-8"))
            if y_point.serialize().hex() != str(material["Y"]):
                raise AmbiguousSwapError(
                    "Pending mint swap recovery secret does not match its Y."
                )
            signature_point = step3_alice(
                blinded_signature,
                blinding_factor,
                mint_key,
            )
            proofs.append(
                Proof(
                    amount=amount,
                    id=keyset_id,
                    secret=secret,
                    C=signature_point.serialize().hex(),
                    Y=y_point.serialize().hex(),
                )
            )
        return proofs

    async def _restore_pending_swap(
        self,
        intent: dict,
        *,
        timeout: httpx.Timeout,
        attempts: int = 4,
    ) -> List[Proof] | None:
        """Recover an interrupted swap through NUT-09 without resubmitting inputs."""

        outputs = intent.get("outputs")
        if not isinstance(outputs, list) or not outputs:
            raise AmbiguousSwapError("Pending mint swap outputs are missing.")
        mint = normalize_mint_url(str(intent.get("mint") or ""))
        last_error: Exception | None = None
        for attempt in range(max(1, int(attempts))):
            if attempt:
                await asyncio.sleep(0.5 * attempt)
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(
                        f"{mint}/v1/restore",
                        json={"outputs": outputs},
                    )
                    response.raise_for_status()
                    payload = response.json()
                returned_outputs = payload.get("outputs") if isinstance(payload, dict) else None
                signatures = payload.get("signatures") if isinstance(payload, dict) else None
                if not isinstance(returned_outputs, list) or not isinstance(
                    signatures, list
                ):
                    raise ValueError("mint restore response was malformed")
                if not returned_outputs and not signatures:
                    continue
                proofs = await self._unblind_swap_recovery(
                    intent=intent,
                    returned_outputs=returned_outputs,
                    signatures=signatures,
                    timeout=timeout,
                )
                self.logger.info(
                    "op=swap_recovery status=restored intent=%s outputs=%s amount=%s",
                    intent.get("id"),
                    len(proofs),
                    sum(int(proof.amount) for proof in proofs),
                )
                return proofs
            except AmbiguousSwapError:
                raise
            except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
                last_error = exc
        self.logger.warning(
            "op=swap_recovery status=pending intent=%s mint=%s error=%s",
            intent.get("id"),
            mint,
            _exception_detail(last_error) if last_error else "signatures not found",
        )
        return None

    async def swap_proofs(
        self,
        incoming_swap_proofs: List[Proof],
        *,
        mint_base: str | None = None,
        unit: str | None = None,
    ):
        """Refresh proofs with durable recovery for interrupted NUT-03 swaps."""
        self.logger.debug("Swap proofs")
        if not incoming_swap_proofs:
            raise RuntimeError("No proofs supplied for swap")

        self._active_swap_intent_id = None

        headers = {"Content-Type": "application/json"}
        timeout = httpx.Timeout(30.0, connect=5.0)
        proof_keyset = incoming_swap_proofs[0].id
        mint_base = mint_base or self.known_mints.get(proof_keyset)
        if not mint_base:
            raise RuntimeError(f"Unknown mint for keyset id: {proof_keyset}")
        mint_base = normalize_mint_url(mint_base)

        keyset_url = f"{mint_base}/v1/keysets"
        try:
            lookup = await withdrawal_mint.take_lookup(self, mint_base, unit)
            if lookup is None:
                await measure("relay_preflight", self._preflight_proof_persistence())
            session = (contextlib.nullcontext(lookup.client) if lookup is not None
                       else httpx.AsyncClient(timeout=timeout))
            async with session as client:
                response = await withdrawal_mint.keysets(lookup, client, keyset_url, headers)
                response.raise_for_status()
                payload = response.json()
        except httpx.TransportError as exc:
            raise RetryablePreSwapError(
                "Mint keyset lookup failed before swap submission: "
                f"{_exception_detail(exc)}"
            ) from exc
        keysets = payload.get("keysets") if isinstance(payload, dict) else None
        if not isinstance(keysets, list):
            raise RuntimeError("Mint keyset response was not a list")

        input_keysets: List[dict] = []
        for proof in incoming_swap_proofs:
            input_keyset = next(
                (
                    candidate
                    for candidate in keysets
                    if isinstance(candidate, dict)
                    and str(candidate.get("id") or "") == str(proof.id or "")
                ),
                None,
            )
            if input_keyset is None:
                raise RuntimeError(f"Mint does not advertise input keyset {proof.id}")
            input_keysets.append(input_keyset)

        advertised_input_units = {
            str(candidate.get("unit") or "").strip().lower()
            for candidate in input_keysets
            if str(candidate.get("unit") or "").strip()
        }
        if len(advertised_input_units) > 1:
            raise RuntimeError("Incoming proofs use keysets with different units")
        requested_unit = str(
            unit
            or (next(iter(advertised_input_units)) if advertised_input_units else "sat")
        ).strip().lower()
        normalized_unit = (
            "sat"
            if requested_unit == "sat"
            else self._normalize_clear_unit(requested_unit)
        )
        if advertised_input_units and normalized_unit not in advertised_input_units:
            raise RuntimeError(
                "Incoming proofs are denominated in "
                f"{next(iter(advertised_input_units))}, not {normalized_unit}"
            )

        input_fingerprint = self._swap_input_fingerprint(
            incoming_swap_proofs,
            mint=mint_base,
            unit=normalized_unit,
        )
        try:
            pending_read = self._clear_journal_read() if lookup is not None else {}
            pending = await measure("pending_read", self._load_pending_swaps(**pending_read))
        except AmbiguousSwapError:
            raise
        except Exception as exc:
            raise RetryablePreSwapError(
                "Pending mint swap recovery state could not be checked before "
                "submission. The swap was not submitted."
            ) from exc
        checked_lease = False
        if lookup is not None and pending:
            await measure("relay_preflight", self._withdrawal_preflight())
            checked_lease = True
        if pending:
            pending_read = {}  # Rejection cleanup may rewrite this journal.
        rejected_match = None
        for entry in pending:
            if entry.get("status") == "rejected":
                rejection = str(entry.get("rejection") or "Mint swap was rejected")
                await self._retire_rejected_swap(entry, rejection)
                if entry.get("input_fingerprint") == input_fingerprint:
                    rejected_match = rejection
        pending = [entry for entry in pending if entry.get("status") != "rejected"]
        if rejected_match is not None:
            # Report the earlier rejection without re-submitting this batch.
            # Its now-retired journal permits the caller to isolate receipts.
            raise RuntimeError(rejected_match)
        if pending:
            matching = next(
                (
                    entry
                    for entry in pending
                    if str(entry.get("input_fingerprint") or "") == input_fingerprint
                ),
                None,
            )
            if matching is None:
                raise AmbiguousSwapError(
                    "Another mint swap has unresolved relay-backed recovery state. "
                    "Resolve it before submitting different bearer inputs."
                )
            restored = await self._restore_pending_swap(matching, timeout=timeout)
            if restored:
                self._active_swap_intent_id = str(matching.get("id") or "")
                return restored
            raise AmbiguousSwapError(
                "The earlier mint swap outcome remains unresolved. Acorn retained "
                "its encrypted recovery state and did not resubmit the inputs."
            )

        output_keysets = [
            candidate
            for candidate in keysets
            if isinstance(candidate, dict)
            and candidate.get("active", True)
            and str(candidate.get("unit") or normalized_unit).strip().lower()
            == normalized_unit
        ]
        if not output_keysets:
            raise RuntimeError(f"Mint has no active keyset for unit {normalized_unit}")
        keyset = str(output_keysets[0]["id"])
        input_fee_ppk_total = sum(
            int(candidate.get("input_fee_ppk") or 0) for candidate in input_keysets
        )
        swap_amount = sum(int(proof.amount) for proof in incoming_swap_proofs)
        swap_fee = math.ceil(input_fee_ppk_total / 1000)
        output_amount = swap_amount - swap_fee
        if output_amount <= 0:
            if normalized_unit == "sat" and all(int(proof.amount) > 0 for proof in incoming_swap_proofs):
                raise _FeeConsumesValue(swap_amount, swap_fee)
            raise RuntimeError(
                f"Incoming proofs total {swap_amount} sats cannot cover "
                f"the mint's {swap_fee} sat input fee"
            )
        powers_of_2 = self.powers_of_2_sum(output_amount)
        self.logger.debug(
            "op=swap_proofs status=decompose input_amount=%s input_fee=%s "
            "output_amount=%s proofs=%s",
            swap_amount,
            swap_fee,
            output_amount,
            len(incoming_swap_proofs),
        )
        blinded_messages: List[dict] = []
        recovery: List[dict] = []
        for amount in powers_of_2:
            secret = secrets.token_hex(32)
            blinded_point, blinding_factor, y_point = step1_alice(secret)
            blinded_hex = blinded_point.serialize().hex()
            blinded_messages.append(
                BlindedMessage(
                    amount=amount,
                    id=keyset,
                    B_=blinded_hex,
                    Y=y_point.serialize().hex(),
                ).model_dump()
            )
            recovery.append(
                {
                    "amount": int(amount),
                    "id": keyset,
                    "B_": blinded_hex,
                    "secret": secret,
                    "r": blinding_factor.private_key.hex(),
                    "Y": y_point.serialize().hex(),
                }
            )

        try:
            if lookup is not None and lookup.keys is not None:
                keys_by_keyset = {keyset: self._validated_swap_keys(
                    lookup.keys.json(), keyset, unit=normalized_unit,
                )}
            else:
                keys_by_keyset = await measure("mint_keys", self._swap_output_keys(
                    mint=mint_base,
                    keyset_ids=[keyset],
                    timeout=timeout,
                ))
            for amount in powers_of_2:
                if not keys_by_keyset[keyset].get(str(int(amount))):
                    raise RuntimeError(
                        f"Mint keyset does not support output denomination {amount}"
                    )
        except httpx.TransportError as exc:
            raise RetryablePreSwapError(
                "Mint key lookup failed before swap submission: "
                f"{_exception_detail(exc)}"
            ) from exc

        restore_outputs = [
            {
                "amount": int(message["amount"]),
                "id": str(message["id"]),
                "B_": str(message["B_"]),
            }
            for message in blinded_messages
        ]
        intent_id = secrets.token_hex(16)
        intent = {
            "version": 1,
            "id": intent_id,
            "created_at": int(datetime.now().timestamp()),
            "mint": mint_base,
            "unit": normalized_unit,
            "input_fingerprint": input_fingerprint,
            "input_amount": swap_amount,
            "output_amount": output_amount,
            "outputs": restore_outputs,
            "recovery": recovery,
        }
        if lookup is not None and not checked_lease:
            # Refresh ownership after any slow public key lookup. If a marker
            # was needed, the earlier journal read may belong to another socket.
            preflight = await measure("relay_preflight", self._withdrawal_preflight())
            if not preflight or preflight.get("relay_event_id") != getattr(self, "_lease_event_id", None):
                pending_read = {}
        if pending_read:
            await measure("pending_save", self._save_pending_swaps([intent], read=pending_read))
        else:
            await measure("pending_save", self._upsert_pending_swap(intent))
        self.logger.info(
            "op=swap_recovery status=prepared intent=%s mint=%s outputs=%s amount=%s",
            intent_id,
            mint_base,
            len(restore_outputs),
            output_amount,
        )

        swap_url = f"{mint_base}/v1/swap"
        request_payload = {
            "inputs": [proof.to_dict() for proof in incoming_swap_proofs],
            "outputs": blinded_messages,
        }
        try:
            session = (contextlib.nullcontext(lookup.client) if lookup is not None
                       else httpx.AsyncClient(timeout=timeout))
            async with session as client:
                response = await measure("mint_swap", client.post(
                    swap_url,
                    json=request_payload,
                    headers=headers,
                ))
                if response.status_code >= 400:
                    self.logger.error(
                        "op=swap_proofs status=swap_http_error mint=%s keyset=%s "
                        "code=%s",
                        mint_base,
                        proof_keyset,
                        response.status_code,
                    )
                response.raise_for_status()
                swap_payload = response.json()
            signatures = (
                swap_payload.get("signatures")
                if isinstance(swap_payload, dict)
                else None
            )
            if not isinstance(signatures, list):
                raise ValueError("mint swap response signatures was not a list")
            refreshed = await measure("unblind", self._unblind_swap_recovery(
                intent=intent,
                returned_outputs=restore_outputs,
                signatures=signatures,
                timeout=timeout,
                prepared_keys=keys_by_keyset if lookup is not None else None,
            ))
        except httpx.HTTPStatusError as exc:
            if 400 <= exc.response.status_code < 500:
                # Client rejection is definitive: the atomic swap was not
                # accepted, so the prepared outputs can be retired.
                rejection = (
                    f"Problem with swap HTTP {exc.response.status_code} on "
                    f"{swap_url}: {(exc.response.text or '')[:500]}"
                )
                await self._retire_rejected_swap(intent, rejection)
                raise RuntimeError(rejection) from exc
            restored = await self._restore_pending_swap(intent, timeout=timeout)
            if not restored:
                raise AmbiguousSwapError(
                    "Mint swap response was interrupted. Acorn retained encrypted "
                    "relay-backed recovery state and will restore the replacement "
                    "proofs without resubmitting the inputs."
                ) from exc
            refreshed = restored
        except (httpx.TransportError, ValueError, TypeError, KeyError) as exc:
            restored = await self._restore_pending_swap(intent, timeout=timeout)
            if not restored:
                raise AmbiguousSwapError(
                    "Mint swap response was interrupted. Acorn retained encrypted "
                    "relay-backed recovery state and will restore the replacement "
                    "proofs without resubmitting the inputs."
                ) from exc
            refreshed = restored
        except AmbiguousSwapError:
            raise
        except Exception as exc:
            raise AmbiguousSwapError(
                "Mint swap may have completed, but replacement proofs could not "
                "be finalized. Encrypted recovery state remains on the relay."
            ) from exc

        else:
            if lookup is not None:
                lookup.fresh_swap = True
        self._active_swap_intent_id = intent_id
        return refreshed
    
    async def swap_multi_consolidate(self):
        #TODO run swap_multi_each first to get rid of any potential doublespends
        #TODO figure out how to catch doublespends in this routine
        headers = { "Content-Type": "application/json"}
        timeout = httpx.Timeout(30.0, connect=5.0)
        lock_acquired = False
        combined_proofs = []
        combined_proof_objs =[]
        proof_objs = []
        
        # Let's check all the proofs before we do anything
        try:
            await self.acquire_lock()
            lock_acquired = True
            await self._preflight_proof_persistence()
            await self._load_proofs()
            source_event_ids = list(self.proof_event_ids)
            await self._require_resolved_pending_melts()
            keyset_proofs,keyset_amounts = self._proofs_by_keyset()
            if not keyset_proofs:
                self.logger.info("op=swap_multi_consolidate status=skip reason=no_proofs")
                return "multi swap skipped (no proofs)"
            audit_report = await self.proof_safety_audit(check_relay=False)
            if not audit_report.get("safe_to_swap", False):
                raise RuntimeError(
                    f"Proof safety audit failed before consolidate: {audit_report.get('reason')}"
                )

            for each_keyset in keyset_proofs:
                check = []
                mint_verify_url = f"{self.known_mints[each_keyset]}/v1/checkstate"
                for each_proof in keyset_proofs[each_keyset]:
                    check.append(self._canonical_proof_y(each_proof))

                # print(mint_verify_url, check)
                Ys = {"Ys": check}
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(url=mint_verify_url, headers=headers, json=Ys)
                    response.raise_for_status()
                    check_response = response.json()
                proofs_to_check = check_response['states']
                for each_proof in proofs_to_check:
                    assert each_proof['state'] == "UNSPENT"
                    # print(each_proof['state'])
                
                    
            # return
            # All the proofs are verified, we are good to go for the swap    

 
            for each_keyset in keyset_proofs:
                
                each_keyset_url = self.known_mints[each_keyset]
                # print(each_keyset,each_keyset_url)
                swap_url = f"{self.known_mints[each_keyset]}/v1/swap"
                # print(swap_url)
                swap_proofs = []
                blinded_swap_proofs = []
                blinded_values =[]
                blinded_messages = []
                swap_amount =0
                count = 0
                for each_proof in keyset_proofs[each_keyset]:
                    # print(each_proof.amount)
                    swap_amount+=each_proof.amount
                    swap_proofs.append(each_proof.to_dict())                    
                    count +=1
                    # print("swap proofs:", swap_proofs)
                r = PrivateKey()

                # print("create blinded swap proofs")
                powers_of_2 = self.powers_of_2_sum(swap_amount)
                # print("total:", swap_amount,count, powers_of_2)
                for each in powers_of_2:
                    secret = secrets.token_hex(32)
                    B_, r, Y = step1_alice(secret)
                    blinded_values.append((B_,r, secret,Y))
                    
                    blinded_messages.append(    BlindedMessage( amount=each,
                                                                id=each_keyset,
                                                                B_=B_.serialize().hex(),
                                                                Y = Y.serialize().hex(),
                                                                ).model_dump()
                                            )
                data_to_send = {
                                "inputs":   swap_proofs,
                                "outputs": blinded_messages
                                
                }
            
                # print(data_to_send)
                try:
                    async with httpx.AsyncClient(timeout=timeout) as client:
                        response = await client.post(url=swap_url, json=data_to_send, headers=headers)
                        if response.is_error:
                            response_text = response.text.strip()
                            raise RuntimeError(
                                "Mint rejected consolidation swap for keyset "
                                f"{each_keyset} at mint {self.known_mints.get(each_keyset)} "
                                f"with status {response.status_code}: {response_text or '<empty body>'}"
                            )
                        promises = response.json()['signatures']

                        mint_key_url = f"{self.known_mints[each_keyset]}/v1/keys/{each_keyset}"
                        response = await client.get(mint_key_url, headers=headers)
                        response.raise_for_status()
                        keys = response.json()["keysets"][0]["keys"]
                    # print(keys)
                    proofs = []
                    proof_objs = []
                    i = 0
                
                    for each in promises:
                        pub_key_c = PublicKey()
                        # print("each:", each['C_'])
                        pub_key_c.deserialize(unhexlify(each['C_']))
                        promise_amount = each['amount']
                        A = keys[str(int(promise_amount))]
                        # A = keys[str(j)]
                        pub_key_a = PublicKey()
                        pub_key_a.deserialize(unhexlify(A))
                        r = blinded_values[i][1]
                        Y = blinded_values[i][3]
                        # print(pub_key_c, promise_amount,A, r)
                        C = step3_alice(pub_key_c,r,pub_key_a)
                        proof = {   "amount": promise_amount,
                                "id": each_keyset,
                                "secret": blinded_values[i][2],
                                "C":    C.serialize().hex(),
                                "Y":    Y.serialize().hex()
                                }
                        proofs.append(proof)
                        proof_obj = Proof(amount=promise_amount,
                                            id=each_keyset,
                                            secret=blinded_values[i][2],
                                            C=C.serialize().hex(),
                                            Y = Y.serialize().hex()
                                            )
                        proof_objs.append(proof_obj)

                        # print(proofs)
                        i+=1

                    # A successful keyset consolidation has consumed all of
                    # that keyset's inputs. Make its replacements durable
                    # before processing another keyset.
                    await self.add_proofs_obj(proof_objs, verify=True)
                except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
                    raise RuntimeError(
                        f"Consolidation failed for keyset {each_keyset} at mint {self.known_mints.get(each_keyset)}: {exc}"
                    ) from exc

                combined_proofs = combined_proofs + proofs
                combined_proof_objs = combined_proof_objs + proof_objs
            # print(request_body) 
            # refresh balance
            
            swap_balance = 0
            for each in self.proofs:
                swap_balance += each.amount
            # print(len(self.proofs))
            if not combined_proof_objs:
                raise RuntimeError("Consolidation produced zero proofs; refusing to overwrite existing proofs")

            if source_event_ids:
                await self._async_delete_events_by_ids(
                    source_event_ids,
                    record_kind=7375,
                )
            await self._load_proofs()
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError):
            raise
        
        finally:
            if lock_acquired:
                await self.release_lock()
    
        
        return f"multi swap ok  {len(self.proofs)} proofs in {self.events} proof events"

    async def swap_multi_each(self):
        #FIXME this is used before consolidate to throw out any dups or doublespend. Fix events
        headers = { "Content-Type": "application/json"}
        timeout = httpx.Timeout(30.0, connect=5.0)
        combined_proofs = []
        combined_proof_objs =[]
        lock_acquired = False
        duplicate_dropped = 0
        stale_dropped = 0
        
        # Let's check all the proofs before we do anything
        try:
            await self.acquire_lock()
            lock_acquired = True
            await self._preflight_proof_persistence()
            await self._load_proofs()
            source_event_ids = list(self.proof_event_ids)
            await self._require_resolved_pending_melts()
            keyset_proofs,_keyset_amounts = self._proofs_by_keyset()
            if not keyset_proofs:
                self.logger.info("op=swap_multi_each status=skip reason=no_proofs")
                return "multi swap skipped (no proofs)"
            audit_report = await self.proof_safety_audit(check_relay=False)
            if not audit_report.get("safe_to_swap", False):
                raise RuntimeError(
                    f"Proof safety audit failed before swap_each: {audit_report.get('reason')}"
                )

            candidate_keyset_proofs = {}

            for each_keyset, proofs_for_keyset in keyset_proofs.items():
                unique_proofs = []
                seen_proofs = set()
                for each_proof in proofs_for_keyset:
                    proof_key = (str(each_proof.id), str(each_proof.secret))
                    if proof_key in seen_proofs:
                        duplicate_dropped += 1
                        continue
                    seen_proofs.add(proof_key)
                    unique_proofs.append(each_proof)

                if not unique_proofs:
                    continue

                check = [
                    self._canonical_proof_y(each_proof)
                    for each_proof in unique_proofs
                ]
                mint_verify_url = f"{self.known_mints[each_keyset]}/v1/checkstate"
                Ys = {"Ys": check}
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(url=mint_verify_url, headers=headers, json=Ys)
                    response.raise_for_status()
                    check_response = response.json()
                proofs_to_check = check_response.get("states", []) if isinstance(check_response, dict) else []
                if len(proofs_to_check) != len(unique_proofs):
                    raise RuntimeError(
                        f"Swap-each checkstate length mismatch for keyset {each_keyset}: "
                        f"{len(proofs_to_check)} states for {len(unique_proofs)} proofs"
                    )

                surviving_proofs = []
                invalid_states = []
                for each_proof, state_obj in zip(unique_proofs, proofs_to_check):
                    state_value = state_obj.get("state") if isinstance(state_obj, dict) else None
                    if state_value == "UNSPENT":
                        surviving_proofs.append(each_proof)
                    else:
                        stale_dropped += 1
                        invalid_states.append(state_value or "<missing>")

                if invalid_states:
                    self.logger.warning(
                        "op=swap_multi_each status=drop_invalid_checkstate keyset=%s mint=%s dropped=%s states=%s",
                        each_keyset,
                        self.known_mints.get(each_keyset),
                        len(invalid_states),
                        ",".join(invalid_states),
                    )

                if surviving_proofs:
                    candidate_keyset_proofs[each_keyset] = surviving_proofs
                
            # return
            # All the proofs are verified, we are good to go for the swap   
            # In multi_each we are going to swap for each proof 
            

            for each_keyset, proofs_for_keyset in candidate_keyset_proofs.items():
                mint_key_url = f"{self.known_mints[each_keyset]}/v1/keys/{each_keyset}"
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.get(mint_key_url, headers=headers)
                    response.raise_for_status()
                    keys = response.json()["keysets"][0]["keys"]
                # print(each_keyset,each_keyset_url)
                swap_url = f"{self.known_mints[each_keyset]}/v1/swap"
                
                for each_proof in proofs_for_keyset:
                    # print(each_proof.amount)
                    blinded_values =[]
                    blinded_messages = []
                    secret = secrets.token_hex(32)
                    B_, r, Y = step1_alice(secret)
                    blinded_values.append((B_,r, secret,Y))
                    
                    blinded_messages.append(    BlindedMessage( amount=each_proof.amount,
                                                                id=each_keyset,
                                                                B_=B_.serialize().hex(),
                                                                Y = Y.serialize().hex(),
                                                                ).model_dump()
                                            )
                    data_to_send = {
                                "inputs":   [each_proof.to_dict()],
                                "outputs": blinded_messages
                                
                    }
                    proofs = []
                    proof_objs = []
                    
                    try:
                        async with httpx.AsyncClient(timeout=timeout) as client:
                            response = await client.post(url=swap_url, json=data_to_send, headers=headers)
                            if response.is_error:
                                response_text = response.text.strip()
                                stale_proof_error = False
                                try:
                                    response_json = response.json()
                                    stale_proof_error = (
                                        response_json.get("code") == 11001
                                        or "Token already spent" in str(response_json.get("detail", ""))
                                    )
                                except Exception:
                                    stale_proof_error = "Token already spent" in response_text

                                if stale_proof_error:
                                    stale_dropped += 1
                                    self.logger.warning(
                                        "op=swap_multi_each status=drop_on_swap keyset=%s mint=%s amount=%s reason=already_spent",
                                        each_keyset,
                                        self.known_mints.get(each_keyset),
                                        each_proof.amount,
                                    )
                                    continue
                                raise RuntimeError(
                                    "Mint rejected swap-each for keyset "
                                    f"{each_keyset} at mint {self.known_mints.get(each_keyset)} "
                                    f"with status {response.status_code}: {response_text or '<empty body>'}"
                                )
                            promises = response.json()['signatures']
                        # print("promises:", promises)
                        
                        i = 0
                
                        for each in promises:
                            pub_key_c = PublicKey()
                            # print("each:", each['C_'])
                            pub_key_c.deserialize(unhexlify(each['C_']))
                            promise_amount = each['amount']
                            A = keys[str(int(promise_amount))]
                            # A = keys[str(j)]
                            pub_key_a = PublicKey()
                            pub_key_a.deserialize(unhexlify(A))
                            r = blinded_values[i][1]
                            Y = blinded_values[i][3]
                            # print(pub_key_c, promise_amount,A, r)
                            C = step3_alice(pub_key_c,r,pub_key_a)
                            proof = {   "amount": promise_amount,
                                "id": each_keyset,
                                "secret": blinded_values[i][2],
                                "C":    C.serialize().hex(),
                                "Y":    Y.serialize().hex()
                                }
                            proofs.append(proof)
                            # print(proofs)
                            proof_obj = Proof(amount=promise_amount,
                                            id=each_keyset,
                                            secret=blinded_values[i][2],
                                            C=C.serialize().hex(),
                                            Y = Y.serialize().hex()
                                            )
                            proof_objs.append(proof_obj)
                            i+=1

                        # Each successful mint swap has already consumed its
                        # input. Persist and verify the replacements before
                        # another input can be touched so a later failure
                        # cannot strand bearer proofs in process memory.
                        await self.add_proofs_obj(proof_objs, verify=True)
                    except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
                        raise RuntimeError(
                            f"Swap-each failed for keyset {each_keyset} at mint {self.known_mints.get(each_keyset)}: {exc}"
                        ) from exc

                    combined_proofs = combined_proofs + proofs
                    combined_proof_objs = combined_proof_objs + proof_objs

            if not combined_proof_objs:
                raise RuntimeError(
                    "swap-each found zero usable replacement proofs and refused to overwrite the wallet. "
                    "Run repair-proofs only after confirming the mint state is stable."
                )

            if source_event_ids:
                await self._async_delete_events_by_ids(
                    source_event_ids,
                    record_kind=7375,
                )
            await self._load_proofs()

        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError):
            raise
        
        finally:
            if lock_acquired:
                await self.release_lock()
                   
        
        return (
            "multi swap ok"
            if duplicate_dropped == 0 and stale_dropped == 0
            else f"multi swap ok (dropped {stale_dropped} stale proofs, {duplicate_dropped} duplicates)"
        )
    async def _async_swap(self):
        # This is the async version of swap
        headers = { "Content-Type": "application/json"}
        timeout = httpx.Timeout(30.0, connect=5.0)
        keyset_proofs,keyset_amounts = self._proofs_by_keyset()
        combined_proofs = []
        combined_proof_objs =[]
        
        # Let's check all the proofs before we do anything

        async with httpx.AsyncClient(timeout=timeout) as client:
            for each_keyset in keyset_proofs:
                check = []
                mint_verify_url = f"{self.known_mints[each_keyset]}/v1/checkstate"
                for each_proof in keyset_proofs[each_keyset]:
                    check.append(self._canonical_proof_y(each_proof))

                Ys = {"Ys": check}
                try:
                    response = await client.post(url=mint_verify_url, headers=headers, json=Ys)
                    response.raise_for_status()
                    check_response = response.json()
                    proofs_to_check = check_response["states"]
                    for each_proof in proofs_to_check:
                        if each_proof.get("state") != "UNSPENT":
                            raise ValueError(f"Proof state not spendable: {each_proof.get('state')}")
                except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
                    self.logger.warning(
                        "op=async_swap status=checkstate_failed mint=%s keyset=%s error=%s",
                        self.known_mints.get(each_keyset),
                        each_keyset,
                        exc,
                    )
                    return f"there is a problem with the mint {self.known_mints[each_keyset]}"
                
            # return
            # All the proofs are verified, we are good to go for the swap
            # In multi_each we are going to swap for each proof
            for each_keyset in keyset_proofs:
                mint_key_url = f"{self.known_mints[each_keyset]}/v1/keys/{each_keyset}"
                try:
                    response = await client.get(mint_key_url, headers=headers)
                    response.raise_for_status()
                    keys = response.json()["keysets"][0]["keys"]
                except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
                    self.logger.error(
                        "op=async_swap status=key_fetch_failed keyset=%s mint=%s error=%s",
                        each_keyset,
                        self.known_mints.get(each_keyset),
                        exc,
                    )
                    raise RuntimeError(f"Unable to fetch keys for keyset {each_keyset}") from exc

                swap_url = f"{self.known_mints[each_keyset]}/v1/swap"
                
                for each_proof in keyset_proofs[each_keyset]:
                    blinded_values =[]
                    blinded_messages = []
                    secret = secrets.token_hex(32)
                    B_, r, Y = step1_alice(secret)
                    blinded_values.append((B_,r, secret,Y))
                    
                    blinded_messages.append(    BlindedMessage( amount=each_proof.amount,
                                                                id=each_keyset,
                                                                B_=B_.serialize().hex(),
                                                                Y = Y.serialize().hex(),
                                                                ).model_dump()
                                            )
                    data_to_send = {
                                "inputs":   [each_proof.to_dict()],
                                "outputs": blinded_messages
                                
                    }
                    proofs = []
                    proof_objs = []
                    try:
                        response = await client.post(url=swap_url, json=data_to_send, headers=headers)
                        response.raise_for_status()
                        promises = response.json()['signatures']
                        
                        i = 0
                
                        for each in promises:
                            pub_key_c = PublicKey()
                            pub_key_c.deserialize(unhexlify(each['C_']))
                            promise_amount = each['amount']
                            A = keys[str(int(promise_amount))]
                            pub_key_a = PublicKey()
                            pub_key_a.deserialize(unhexlify(A))
                            r = blinded_values[i][1]
                            Y = blinded_values[i][3]
                            C = step3_alice(pub_key_c,r,pub_key_a)
                            proof = {   "amount": promise_amount,
                                "id": each_keyset,
                                "secret": blinded_values[i][2],
                                "C":    C.serialize().hex(),
                                "Y":    Y.serialize().hex()
                                }
                            proofs.append(proof)
                            proof_obj = Proof(amount=promise_amount,
                                          id=each_keyset,
                                          secret=blinded_values[i][2],
                                          C=C.serialize().hex(),
                                          Y = Y.serialize().hex()
                                          )
                            proof_objs.append(proof_obj)
                            i+=1
                    except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
                        self.logger.warning(
                            "op=async_swap status=swap_step_failed keyset=%s mint=%s error=%s",
                            each_keyset,
                            self.known_mints.get(each_keyset),
                            exc,
                        )
                        continue

                    combined_proofs = combined_proofs + proofs
                    combined_proof_objs = combined_proof_objs + proof_objs

        if not combined_proof_objs:
            raise RuntimeError("Async swap produced zero proofs; refusing destructive proof replacement")

        self.logger.debug("op=async_swap status=write_proofs proofs=%s", len(combined_proof_objs))
        self.proofs = combined_proof_objs
        await self.write_proofs()
        
        # self._load_proofs()
        FILTER = [{
            'limit': RECORD_LIMIT,
            'authors': [self.pubkey_hex],
            'kinds': [7375]
        }]
        await self._async_load_proofs(FILTER)

        return     
    def swap_for_payment(self, proofs_to_use: List[Proof], payment_amount: int)->List[Proof]:
        # create proofs to melt, and proofs_remaining

        swap_amount =0
        count = 0
        
        headers = { "Content-Type": "application/json"}
        keyset_url = f"{self.mints[0]}/v1/keysets"
        response = requests.get(keyset_url, headers=headers)
        keyset = response.json()['keysets'][0]['id']

        swap_url = f"{self.mints[0]}/v1/swap"

        swap_proofs = []
        blinded_values =[]
        blinded_messages = []
        proofs = []
        proofs_to_melt = []
        proofs_remaing = []
        # Figure out proofs_to_use_amount
        proofs_to_use_amount = 0
        for each in proofs_to_use:
            proofs_to_use_amount += each.amount
       
        powers_of_2_payment = self.powers_of_2_sum(payment_amount)
        

        for each in powers_of_2_payment:
            secret = secrets.token_hex(32)
            B_, r, Y = step1_alice(secret)
            blinded_values.append((B_,r, secret))
            
            blinded_messages.append(    BlindedMessage( amount=each,
                                                        id=keyset,
                                                        B_=B_.serialize().hex(),
                                                        Y = Y.serialize().hex(),
                                                        ).model_dump()
                                    )
        if proofs_to_use_amount > payment_amount:
            powers_of_2_leftover = self.powers_of_2_sum(proofs_to_use_amount- payment_amount)
            for each in powers_of_2_leftover:
                secret = secrets.token_hex(32)
                B_, r, Y = step1_alice(secret)
                blinded_values.append((B_,r, secret))
            
                blinded_messages.append(    BlindedMessage( amount=each,
                                                        id=keyset,
                                                        B_=B_.serialize().hex(),
                                                        Y = Y.serialize().hex(),
                                                        ).model_dump()
                                    )

        proofs_to_send =[]
        for each in proofs_to_use:
            proofs_to_send.append(each.to_dict())

        data_to_send = {
                        "inputs":  proofs_to_send,
                        "outputs": blinded_messages
                        
        }

        # print(powers_of_2_payment, powers_of_2_leftover)
        # print(proofs_to_use)
        # print(blinded_messages)
        # print(data_to_send)

        try:
            # print("are we here?")
            response = requests.post(url=swap_url, json=data_to_send, headers=headers)
            
            self.logger.debug("op=swap_for_payment status=response_received")
            promises = response.json()['signatures']
            self.logger.debug("op=swap_for_payment status=promises count=%s", len(promises))

        
            mint_key_url = f"{self.mints[0]}/v1/keys/{keyset}"
            response = requests.get(mint_key_url, headers=headers)
            keys = response.json()["keysets"][0]["keys"]
            # print(keys)
            
            i = 0
        
            for each in promises:
                pub_key_c = PublicKey()
                self.logger.debug("op=swap_for_payment status=promise amount=%s", each.get("amount"))
                pub_key_c.deserialize(unhexlify(each['C_']))
                promise_amount = each['amount']
                A = keys[str(int(promise_amount))]
                # A = keys[str(j)]
                pub_key_a = PublicKey()
                pub_key_a.deserialize(unhexlify(A))
                r = blinded_values[i][1]
                self.logger.debug("op=swap_for_payment status=unblind amount=%s", promise_amount)
                C = step3_alice(pub_key_c,r,pub_key_a)
                
                proof = Proof(  amount=promise_amount,
                                id=keyset,
                                secret=blinded_values[i][2],
                                C=C.serialize().hex() )
                
                proofs.append(proof)
                # print(proofs)
                i+=1
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            raise RuntimeError(f"swap_for_payment failed: {exc}") from exc
        
        for each in proofs:
            self.logger.debug("op=swap_for_payment status=proof amount=%s", each.amount)
        # now need break out proofs for payment and proofs remaining

        return proofs

    async def swap_for_payment_multi(
        self,
        keyset_to_use: str,
        proofs_to_use: List[Proof],
        payment_amount: int,
        *,
        unit: str = "sat",
        persist_cash: bool = True,
        fee_quote: Dict[str, Any] | None = None,
        _checkpoint=None,
    ) -> List[Proof]:
        # create proofs to melt, and proofs_remaining

        lookup = None
        if not persist_cash and fee_quote is None and _checkpoint is None:
            try:
                lookup = await withdrawal_mint.take_lookup(self, self.known_mints[keyset_to_use], unit)
            except httpx.TransportError as exc:
                raise RetryablePreSwapError("Mint metadata unavailable before swap") from exc

        try:
            preflight = (self._withdrawal_preflight if not persist_cash and unit.startswith("cmu-")
                         else self._preflight_proof_persistence)
            await measure("relay_preflight", preflight())
        except (RuntimeError, httpx.TransportError) as exc:
            detail = str(exc).strip() or type(exc).__name__
            raise RetryablePreSwapError(
                f"Proof persistence preflight failed before mint swap: {detail}"
            ) from exc

        timeout = httpx.Timeout(30.0, connect=5.0)
        session = (contextlib.nullcontext(lookup.client) if lookup is not None
                   else httpx.AsyncClient(timeout=timeout))
        async with session as client:
            proofs = await self._swap_with_mint(
                client, keyset_to_use, proofs_to_use, payment_amount,
                unit=unit, fee_quote=fee_quote, _checkpoint=_checkpoint, lookup=lookup,
            )

        # A successful swap has consumed its inputs at the mint. Persist every
        # replacement before callers compact the wallet so an interrupted
        # follow-up remains recoverable from relay state.
        if persist_cash:
            try:
                await self.add_proofs_obj(proofs, verify=True)
            except (RuntimeError, ValueError, TypeError, httpx.HTTPError) as exc:
                detail = str(exc).strip() or type(exc).__name__
                raise AmbiguousSwapError(
                    "Mint swap completed but replacement proof persistence "
                    f"could not be verified: {detail}"
                ) from exc

        return proofs

    async def _swap_with_mint(
        self,
        client: httpx.AsyncClient,
        keyset_to_use: str,
        proofs_to_use: List[Proof],
        payment_amount: int,
        *,
        unit: str,
        fee_quote: Dict[str, Any] | None,
        _checkpoint,
        lookup=None,
    ) -> List[Proof]:
        """Use one operation-scoped connection pool for all four mint requests."""
        headers = {"Content-Type": "application/json"}
        keyset_url = f"{self.known_mints[keyset_to_use]}/v1/keysets"
        try:
            response = await withdrawal_mint.keysets(lookup, client, keyset_url, headers)
            response.raise_for_status()
            keyset_response = response.json()
        except httpx.TransportError as exc:
            detail = str(exc).strip() or type(exc).__name__
            raise RetryablePreSwapError(
                f"Mint keyset lookup failed before swap: {detail}"
            ) from exc
        else:
            keysets = keyset_response['keysets']
            normalized_unit = str(unit or "sat").strip().lower()
            keyset_info = next(
                (
                    item
                    for item in keysets
                    if item.get("active") is True
                    and str(item.get("unit") or normalized_unit).strip().lower()
                    == normalized_unit
                ),
                None,
            )
            # Older NUT-02 responses sometimes omit both ``active`` and
            # ``unit``. In that legacy shape the input keyset remains the
            # only safe output-keyset candidate.
            if keyset_info is None:
                keyset_info = next(
                    (
                        item
                        for item in keysets
                        if item.get("id") == keyset_to_use
                        and "active" not in item
                        and str(item.get("unit") or normalized_unit)
                        .strip()
                        .lower()
                        == normalized_unit
                    ),
                    None,
                )
            if keyset_info is None:
                raise RuntimeError(
                    f"mint does not advertise an active {unit} keyset"
                )
            input_keyset_info = next(
                (item for item in keysets if item.get("id") == keyset_to_use),
                None,
            )
            if input_keyset_info is None:
                raise RuntimeError(
                    f"mint does not advertise input keyset {keyset_to_use}"
                )
            input_unit = str(input_keyset_info.get("unit") or "").strip().lower()
            if input_unit and input_unit != normalized_unit:
                raise RuntimeError(
                    f"input keyset {keyset_to_use} is denominated in "
                    f"{input_keyset_info.get('unit')}, not {unit}"
                )
            keyset = keyset_info['id']
            input_fee_ppk = int(input_keyset_info.get("input_fee_ppk") or 0)
            self.known_mints[str(keyset)] = self.known_mints[keyset_to_use]

        if fee_quote is not None:
            if (keyset_to_use != fee_quote['input_keyset'] or keyset != fee_quote['output_keyset']
                    or input_fee_ppk != fee_quote['input_fee_ppk']
                    or int(keyset_info.get('input_fee_ppk') or 0) != fee_quote['output_fee_ppk']
                    or payment_amount != fee_quote['token_amount']
                    or self._input_fee_sats(input_fee_ppk, len(proofs_to_use)) != fee_quote['sender_fee']):
                raise ValueError("Mint fees changed; payment was not attempted")

        prefetched_keys = None
        if lookup is not None:
            if lookup.keys is None:
                # The metadata expired while waiting. Refresh the exact keys too.
                if not re.fullmatch(r"(?:[0-9a-f]{16}|[0-9a-f]{66})", str(keyset)):
                    raise RuntimeError("Invalid Clear output keyset ID")
                lookup.keys = await measure("mint_keys", client.get(
                    f"{lookup.mint}/v1/keys/{keyset}", headers=headers,
                ))
                lookup.keys.raise_for_status()
            # Bind the exact ID to the selected route before consuming proofs.
            prefetched_keys = next((
                row["keys"] for row in lookup.keys.json()["keysets"]
                if row.get("id") == keyset and row.get("unit", unit) == unit
            ), None)
            if not isinstance(prefetched_keys, dict) or not prefetched_keys:
                raise RuntimeError("Mint returned no matching Clear output keys")

        swap_url = f"{self.known_mints[keyset_to_use]}/v1/swap"
        checkstate_url = f"{self.known_mints[keyset_to_use]}/v1/checkstate"

        swap_proofs = []
        blinded_values =[]
        blinded_messages = []
        proofs = []
        checkstate_ys = []

        self.logger.debug("op=swap_for_payment_multi status=checkstate_start")
        for each in proofs_to_use:
            self.logger.debug("op=swap_for_payment_multi status=checkstate_y")
            checkstate_ys.append(self._canonical_proof_y(each))

        data_to_send = {"Ys": checkstate_ys}  
        self.logger.debug("op=swap_for_payment_multi status=checkstate_payload")
        try:
            response = await measure("mint_checkstate", client.post(url=checkstate_url, json=data_to_send, headers=headers))
            response.raise_for_status()
            checkstate_response = response.json()
            self.logger.debug("op=swap_for_payment_multi status=checkstate_response")
        except httpx.TransportError as exc:
            detail = str(exc).strip() or type(exc).__name__
            raise RetryablePreSwapError(
                f"Mint proof-state check failed before swap: {detail}"
            ) from exc

        states = checkstate_response.get("states", []) if isinstance(checkstate_response, dict) else []
        if len(states) != len(proofs_to_use):
            raise RuntimeError(
                "mint returned an incomplete proof-state response before swap; "
                "payment was not attempted"
            )
        invalid_states = []
        for idx, state_obj in enumerate(states):
            state_value = None
            if isinstance(state_obj, dict):
                state_value = state_obj.get("state")
            # Only UNSPENT proofs are safe to pass into /swap.
            if state_value not in ("UNSPENT",):
                invalid_states.append((idx, state_value))

        if invalid_states:
            invalid_summary = ", ".join([f"{idx}:{state}" for idx, state in invalid_states])
            self.logger.warning(
                "op=swap_for_payment_multi status=invalid_checkstate keyset=%s details=%s",
                keyset_to_use,
                invalid_summary,
            )
            raise RuntimeError(
                f"mint rejected one or more proofs before swap (states: {invalid_summary}). "
                "Retry payment after wallet state refresh."
            )

        # Figure out proofs_to_use_amount
        proofs_to_use_amount = 0
        for each in proofs_to_use:
            proofs_to_use_amount += each.amount

        swap_fee = self._input_fee_sats(input_fee_ppk, len(proofs_to_use))
        output_amount = proofs_to_use_amount - swap_fee
        if output_amount < payment_amount:
            raise RuntimeError(
                f"selected proofs total {proofs_to_use_amount} sats cannot cover "
                f"{payment_amount} sats after {swap_fee} sats swap input fee"
            )

        powers_of_2_payment = fee_quote['denominations'] if fee_quote is not None else self.powers_of_2_sum(payment_amount)
        

        for each in powers_of_2_payment:
            secret = secrets.token_hex(32)
            B_, r, Y = step1_alice(secret)
            blinded_values.append((B_,r, secret))
            
            blinded_messages.append(    BlindedMessage( amount=each,
                                                        id=keyset,
                                                        B_=B_.serialize().hex(),
                                                        Y = Y.serialize().hex(),
                                                        ).model_dump()
                                    )
        if output_amount > payment_amount:
            powers_of_2_leftover = self.powers_of_2_sum(output_amount - payment_amount)
            for each in powers_of_2_leftover:
                secret = secrets.token_hex(32)
                B_, r, Y = step1_alice(secret)
                blinded_values.append((B_,r, secret))
            
                blinded_messages.append(    BlindedMessage( amount=each,
                                                        id=keyset,
                                                        B_=B_.serialize().hex(),
                                                        Y = Y.serialize().hex(),
                                                        ).model_dump()
                                    )

        if prefetched_keys is not None:
            for amount in {str(output["amount"]) for output in blinded_messages}:
                try:
                    PublicKey().deserialize(unhexlify(prefetched_keys[amount]))
                except (KeyError, TypeError, ValueError, RuntimeError) as exc:
                    raise RuntimeError("Missing or invalid Clear denomination key") from exc

        proofs_to_send =[]
        for each in proofs_to_use:
            proofs_to_send.append(each.to_dict())

        data_to_send = {
                        "inputs":  proofs_to_send,
                        "outputs": blinded_messages
                        
        }

        # print(powers_of_2_payment, powers_of_2_leftover)
        # print(proofs_to_use)
        # print(blinded_messages)
        # print(data_to_send)

        if _checkpoint is not None:
            # Send only the exact blinded outputs recorded for NUT-09.
            data_to_send["outputs"] = _checkpoint(proofs_to_use, blinded_messages, blinded_values)
        swap_accepted = False
        try:
            try:
                response = await measure("mint_swap", client.post(url=swap_url, json=data_to_send, headers=headers))
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                detail = str(exc).strip() or type(exc).__name__
                raise RetryablePreSwapError(
                    f"Mint connection failed before swap submission: {detail}"
                ) from exc
            except httpx.TransportError as exc:
                detail = str(exc).strip() or type(exc).__name__
                raise AmbiguousSwapError(
                    f"Mint swap transport outcome is unknown: {detail}"
                ) from exc
            if response.status_code >= 400:
                response_text = response.text
                stale_proof_error = False
                try:
                    response_json = response.json()
                    stale_proof_error = (
                        response_json.get("code") == 11001
                        or "Token already spent" in str(response_json.get("detail", ""))
                    )
                except Exception:
                    stale_proof_error = "Token already spent" in response_text
                self.logger.warning(
                    "op=swap_for_payment_multi status=swap_http_error keyset=%s code=%s body=%s",
                    keyset_to_use,
                    response.status_code,
                    response_text,
                )
                if stale_proof_error:
                    raise RuntimeError(
                        "swap rejected because one or more selected proofs were already spent "
                        f"(keyset {keyset_to_use}, mint {self.known_mints.get(keyset_to_use)}). "
                        "Local wallet proof state is stale. Refresh/reconcile proofs before retrying payment."
                    )
                raise RuntimeError(
                    f"swap failed with HTTP {response.status_code}: {response_text}"
                )
            swap_accepted = True
            promises = response.json()['signatures']

            if prefetched_keys is not None:
                keys = prefetched_keys
            else:
                mint_key_url = f"{self.known_mints[keyset_to_use]}/v1/keys/{keyset}"
                response = await measure("mint_keys", client.get(mint_key_url, headers=headers))
                response.raise_for_status()
                response_keysets = response.json()["keysets"]
                response_keyset = next(
                    (
                        candidate
                        for candidate in response_keysets
                        if str(candidate.get("id") or "") == str(keyset)
                    ),
                    None,
                )
                if response_keyset is None and len(response_keysets) == 1:
                    # Some mints omit the keyset id from an exact
                    # /v1/keys/<id> response. The endpoint itself already
                    # scopes this single result to the requested keyset.
                    response_keyset = response_keysets[0]
                if response_keyset is None:
                    raise RuntimeError(
                        f"mint did not return keys for output keyset {keyset}"
                    )
                keys = response_keyset["keys"]
            # print(keys)
            
            i = 0
        
            for each in promises:
                pub_key_c = PublicKey()
                # print("each:", each['C_'])
                pub_key_c.deserialize(unhexlify(each['C_']))
                promise_amount = each['amount']
                A = keys[str(int(promise_amount))]
                # A = keys[str(j)]
                pub_key_a = PublicKey()
                pub_key_a.deserialize(unhexlify(A))
                r = blinded_values[i][1]
                secret_msg = blinded_values[i][2]
                Y: PublicKey = hash_to_curve(secret_msg.encode("utf-8"))
                self.logger.debug(
                    "op=swap_for_payment_multi status=unblind amount=%s",
                    promise_amount,
                )
                C = step3_alice(pub_key_c,r,pub_key_a)
                
                proof = Proof(  amount=promise_amount,
                                id=keyset,
                                secret=secret_msg,
                                C=C.serialize().hex(),
                                Y = Y.serialize().hex()
                              
                                 
                                )
                
                proofs.append(proof)
                # print(proofs)
                i+=1
        except (RetryablePreSwapError, AmbiguousSwapError):
            raise
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as e:
            detail = str(e).strip() or type(e).__name__
            if swap_accepted:
                raise AmbiguousSwapError(
                    f"Mint swap completed but replacement proofs could not be finalized: {detail}"
                ) from e
            self.logger.warning(
                "op=swap_for_payment_multi status=failed error_type=%s error=%r",
                type(e).__name__,
                e,
            )
            raise RuntimeError(f"ERROR {detail}") from e

        return proofs

    def swap_for_payment_inputs(self, keyset_to_use:str, proofs_to_use: List[Proof], payment_amount: int)->List[Proof]:
        # create proofs to melt, and proofs_remaining

        swap_amount =0
        count = 0
        
        headers = { "Content-Type": "application/json"}
        keyset_url = f"{self.known_mints[keyset_to_use]}/v1/keysets"
        response = requests.get(keyset_url, headers=headers)
        keyset = response.json()['keysets'][0]['id']

        swap_url = f"{self.known_mints[keyset_to_use]}/v1/swap"

        swap_proofs = []
        blinded_values =[]
        blinded_messages = []
        proofs = []
        
        # Figure out proofs_to_use_amount
        proofs_to_use_amount = 0
        for each in proofs_to_use:
            proofs_to_use_amount += each.amount
       
        powers_of_2_payment = self.powers_of_2_sum(payment_amount)
        

        for each in powers_of_2_payment:
            secret = secrets.token_hex(32)
            B_, r, Y = step1_alice(secret)
            blinded_values.append((B_,r, secret))
            
            blinded_messages.append(    BlindedMessage( amount=each,
                                                        id=keyset,
                                                        B_=B_.serialize().hex(),
                                                        Y = Y.serialize().hex(),
                                                        ).model_dump()
                                    )
        if proofs_to_use_amount > payment_amount:
            powers_of_2_leftover = self.powers_of_2_sum(proofs_to_use_amount- payment_amount)
            for each in powers_of_2_leftover:
                secret = secrets.token_hex(32)
                B_, r, Y = step1_alice(secret)
                blinded_values.append((B_,r, secret))
            
                blinded_messages.append(    BlindedMessage( amount=each,
                                                        id=keyset,
                                                        B_=B_.serialize().hex(),
                                                        Y = Y.serialize().hex(),
                                                        ).model_dump()
                                    )

        proofs_to_send =[]
        for each in proofs_to_use:
            proofs_to_send.append(each.to_dict())

        data_to_send = {
                        "inputs":  proofs_to_send,
                        "outputs": blinded_messages
                        
        }



        try:
            self.logger.debug("are we here?")
            response = requests.post(url=swap_url, json=data_to_send, headers=headers)
            
            # print(response.json())
            promises = response.json()['signatures']
            # print("promises:", promises)

        
            mint_key_url = f"{self.known_mints[keyset_to_use]}/v1/keys/{keyset}"
            response = requests.get(mint_key_url, headers=headers)
            keys = response.json()["keysets"][0]["keys"]
            # print(keys)
            
            i = 0
        
            for each in promises:
                pub_key_c = PublicKey()
                # print("each:", each['C_'])
                pub_key_c.deserialize(unhexlify(each['C_']))
                promise_amount = each['amount']
                A = keys[str(int(promise_amount))]
                # A = keys[str(j)]
                pub_key_a = PublicKey()
                pub_key_a.deserialize(unhexlify(A))
                r = blinded_values[i][1]
                secret_msg = blinded_values[i][2]
                Y: PublicKey = hash_to_curve(secret_msg.encode("utf-8"))
                self.logger.debug(
                    "op=swap_for_payment_inputs status=unblind amount=%s",
                    promise_amount,
                )
                C = step3_alice(pub_key_c,r,pub_key_a)
                
                proof = Proof(  amount=promise_amount,
                                id=keyset,
                                secret=secret_msg,
                                C=C.serialize().hex(),
                                Y = Y.serialize().hex()
                              
                                 
                                )
                
                proofs.append(proof)
                # print(proofs)
                i+=1
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as e:
            self.logger.warning("op=swap_for_payment_inputs status=failed error=%s", e)
        
        for each in proofs:
            pass
            # print(each.amount)
        # now need break out proofs for payment and proofs remaining

        return proofs
            
    async def accept_token(
        self,
        cashu_token: str,
        comment: str = "ecash deposit",
        tendered_amount: float | None = None,
        tendered_currency: str = "SAT",
    ):
        cashu_token = normalize_cashu_token(cashu_token)
        self.logger.debug("op=accept_token status=start token_bytes=%s", len(cashu_token))
        # asyncio.run(self.nip17_accept(cashu_token))
        # msg_out, token_accepted_amount = await self._async_token_accept(cashu_token)
        # self.set_wallet_info(label="trusted_mints", label_info=json.dumps(self.trusted_mints))

        
        
        # return f'Not implemented', 0
        
        lock_acquired = False
        try:

            
            token_amount =0

            token_mints: set[str] = set()
            token_unit = "sat"

            if cashu_token[:6] == "cashuA":

                
                token_obj = TokenV3.deserialize(cashu_token)
                token_unit = str(getattr(token_obj, "unit", None) or "sat").lower()
                
                
                        # need to inspect if a new mint

                proofs=[]
                proof_obj_list: List[Proof] = []
                for each in token_obj.token: 
                    # print(each.mint)
                    for each_proof in each.proofs:
                        
                        proofs.append(each_proof.model_dump())
                        proof_obj_list.append(each_proof)
                        id = each_proof.id
                        self.known_mints[id]=each.mint
                        if each.mint:
                            token_mints.add(each.mint)
                        token_amount += each_proof.amount
                        # print(id, each.mint)

            


            elif cashu_token[:6] == "cashuB":
                    token_obj = TokenV4.deserialize(cashu_token)
                    token_unit = str(getattr(token_obj, "unit", None) or "sat").lower()
                    # print(token_obj)
                    proofs=[]
                    proof_obj_list: List[Proof] = []
                    for each_proof in token_obj.proofs:
                        proofs.append(each_proof.model_dump())
                        proof_obj_list.append(each_proof)
                        id = each_proof.id
                        self.known_mints[id] = token_obj.mint
                        token_amount += each_proof.amount
                    if token_obj.mint:
                        token_mints.add(token_obj.mint)
            else:
                raise ValueError("Not a valid cashu token format")

            if len(token_mints) != 1:
                raise ValueError(
                    "Cashu token must identify exactly one issuing mint"
                )
            token_mint = next(iter(token_mints))

            await self.acquire_lock()
            lock_acquired = True
            await self._reconcile_spent_proofs_locked()
            swap_proofs = await self.swap_proofs(
                proof_obj_list,
                mint_base=token_mint,
                unit=token_unit,
            )
            if not swap_proofs:
                raise RuntimeError("Mint swap returned no refreshed proofs")
            accepted_amount = sum(int(proof.amount) for proof in swap_proofs)
            mint_fee = token_amount - accepted_amount
            if mint_fee < 0:
                raise RuntimeError(
                    "Mint swap returned more value than the incoming token"
                )
            for proof in swap_proofs:
                # A mint may rotate its active keyset. The received token can
                # therefore use one keyset while /swap returns another.
                self.known_mints[proof.id] = token_mint
            self.logger.debug(
                "op=accept_token status=swapped token_amount=%s accepted_amount=%s "
                "mint_fee=%s input_proofs=%s output_proofs=%s",
                token_amount,
                accepted_amount,
                mint_fee,
                len(proof_obj_list),
                len(swap_proofs),
            )
            
            await self.add_proofs_obj(swap_proofs, verify=True)
            await self._complete_pending_swap()

            self.proofs = self._deduplicate_proofs([*self.proofs, *swap_proofs])
            self.balance = sum(proof.amount for proof in self.proofs)

        
            
            self.logger.info(
                "op=accept_token status=success token_amount=%s "
                "accepted_amount=%s mint_fee=%s",
                token_amount,
                accepted_amount,
                mint_fee,
            )
        except _FeeConsumesValue:
            raise
        except (ValueError, TypeError, RuntimeError, httpx.HTTPError) as e:
            self.logger.error("op=accept_token status=failed error=%s", e)
            raise RuntimeError(f"Unable to accept token safely: {e}") from e
            
        
        finally:
            if lock_acquired:
                await self.release_lock()
        try:
            await self.add_tx_history(
                tx_type='C',
                amount=accepted_amount,
                comment=comment,
                tendered_amount=(
                    token_amount if tendered_amount is None else tendered_amount
                ),
                tendered_currency=tendered_currency,
                fees=mint_fee,
            )
        except Exception as exc:
            self.logger.error(
                "op=accept_token status=tx_history_failed amount=%s error=%s",
                accepted_amount,
                exc,
            )
            raise RuntimeError(
                "Token proofs were accepted, but transaction history could not "
                "be persisted. Review wallet balance and transaction history "
                "before retrying."
            ) from exc
        return f'Successfully accepted {accepted_amount} sats!', accepted_amount


       

        


    @staticmethod
    def _exact_proof_subset(proofs: List[Proof], amount: int) -> List[Proof] | None:
        """Return a deterministic proof subset whose value is exactly amount."""

        target = int(amount)
        candidates = sorted(
            proofs,
            key=lambda proof: (
                int(proof.amount),
                str(proof.id or ""),
                str(proof.secret),
            ),
            reverse=True,
        )
        reachable: Dict[int, List[Proof]] = {0: []}
        for proof in candidates:
            proof_amount = int(proof.amount)
            if proof_amount <= 0 or proof_amount > target:
                continue
            for subtotal, selected in sorted(reachable.items(), reverse=True):
                candidate_total = subtotal + proof_amount
                if candidate_total > target or candidate_total in reachable:
                    continue
                reachable[candidate_total] = selected + [proof]
            if target in reachable:
                return reachable[target]
        return None

    @staticmethod
    def _nearest_proof_amounts(
        proofs: List[Proof],
        amount: int,
    ) -> tuple[int | None, int | None]:
        """Return the nearest attainable positive totals below and above amount."""

        target = int(amount)
        reachable = {0}
        nearest_higher: int | None = None
        for proof in proofs:
            proof_amount = int(proof.amount)
            if proof_amount <= 0:
                continue
            additions = {subtotal + proof_amount for subtotal in reachable}
            higher_candidates = [total for total in additions if total > target]
            if higher_candidates:
                candidate = min(higher_candidates)
                nearest_higher = (
                    candidate
                    if nearest_higher is None
                    else min(nearest_higher, candidate)
                )
            reachable.update(
                total
                for total in additions
                if total <= target
                or nearest_higher is None
                or total <= nearest_higher
            )

        nearest_lower = max(
            (total for total in reachable if 0 < total < target),
            default=None,
        )
        return nearest_lower, nearest_higher

    async def issue_continuity_token(
        self,
        amount: int,
        comment: str = "provisional continuity payment",
        tendered_amount: float | None = None,
        tendered_currency: str = "SAT",
    ) -> str:
        """Issue an exact in-kind token without contacting a Cashu mint."""

        amount = int(amount)
        if amount <= 0:
            raise ValueError("amount must be positive")

        lock_acquired = False
        selected: List[Proof] | None = None
        selected_mint: str | None = None
        try:
            await self.acquire_lock()
            lock_acquired = True
            await self._load_proofs()

            proofs_by_mint: Dict[str, List[Proof]] = {}
            for proof in self.proofs:
                mint = self.known_mints.get(str(proof.id or ""))
                if mint:
                    proofs_by_mint.setdefault(normalize_mint_url(mint), []).append(proof)

            for mint in sorted(proofs_by_mint):
                exact = self._exact_proof_subset(proofs_by_mint[mint], amount)
                if exact is not None:
                    selected = exact
                    selected_mint = mint
                    break

            if not selected or not selected_mint:
                lower_options: List[int] = []
                higher_options: List[int] = []
                for mint_proofs in proofs_by_mint.values():
                    lower, higher = self._nearest_proof_amounts(mint_proofs, amount)
                    if lower is not None:
                        lower_options.append(lower)
                    if higher is not None:
                        higher_options.append(higher)
                nearest_lower = max(lower_options, default=None)
                nearest_higher = min(higher_options, default=None)
                alternatives = []
                if nearest_lower is not None:
                    alternatives.append(f"nearest lower amount: {nearest_lower} sats")
                if nearest_higher is not None:
                    alternatives.append(f"nearest higher amount: {nearest_higher} sats")
                advice = (
                    " Available alternatives are " + "; ".join(alternatives) + "."
                    if alternatives
                    else " No positive alternative amount is available."
                )
                raise ValueError(
                    "No exact set of locally held proofs is available for this "
                    f"Continuity Payment.{advice} No funds were changed."
                )

            token_v3 = TokenV3(
                token=[TokenV3Token(mint=selected_mint, proofs=selected)],
                memo=comment,
                unit="sat",
            )
            token_serialized = encode_cashu_token(token_v3)

            selected_secrets = {proof.secret for proof in selected}
            self.proofs = [
                proof for proof in self.proofs if proof.secret not in selected_secrets
            ]
            self.balance = sum(int(proof.amount) for proof in self.proofs)
            await self.write_proofs()
        except (ValueError, TypeError, RuntimeError) as exc:
            self.logger.error(
                "op=issue_continuity_token status=failed amount=%s error=%s",
                amount,
                exc,
            )
            raise RuntimeError(f"Error issuing Continuity Payment: {exc}") from exc
        finally:
            if lock_acquired:
                await self.release_lock()

        try:
            await self.add_tx_history(
                tx_type="D",
                amount=amount,
                comment=f"provisional continuity payment: {comment}",
                tendered_amount=(
                    amount if tendered_amount is None else tendered_amount
                ),
                tendered_currency=tendered_currency,
            )
        except Exception as exc:
            self.logger.warning(
                "op=issue_continuity_token status=tx_history_failed amount=%s error=%s",
                amount,
                exc,
            )
        return token_serialized

    async def issue_token(
        self,
        amount: int,
        comment: str = "ecash withdrawal",
        tendered_amount: float | None = None,
        tendered_currency: str = "SAT",
        *,
        fee_quote: Dict[str, Any] | None = None,
        _sweep: sweep.SweepLeg | None = None,
        _checkpoint=None,
    ):

        recipient_amount = int(amount)
        lock_acquired = False
        token_serialized = None
        mint_input_fee = 0
        try:
            await self.acquire_lock()
            lock_acquired = True
            await self._reconcile_spent_proofs_locked()
            await self._require_resolved_pending_melts()
            if _sweep is not None:
                key = _sweep.input_keyset
                inputs = [proof for proof in self.proofs if proof.id == key]
                verified = await sweep.verify(
                    self, _sweep, self.known_mints.get(key, ""), "sat", key, inputs, recipient_amount,
                )
                if verified != fee_quote:
                    raise ValueError("Sweep quote changed")
                fee_quote = verified
                amount = verified["token_amount"]
            elif fee_quote is not None:
                fresh_quote = await self.quote_ecash_transfer(recipient_amount)
                if fresh_quote != fee_quote:
                    raise ValueError("Transfer fees or wallet funding changed; review a new quote")
                amount = fresh_quote['token_amount']
            # print("issue token")
            available_amount = 0
            chosen_keyset = None
            keyset_proofs,keyset_amounts = self._proofs_by_keyset()
            for each in keyset_amounts:
                available_amount += keyset_amounts[each]
            
            
            
            self.logger.debug("op=issue_token status=balance amount=%s available=%s", amount, available_amount)
            if available_amount < amount:                
                raise ValueError("Insufficient balance.")
                # msg_out = "insufficient balance. you need more funds!"
                # return msg_out
            
            proofs_to_use = []
            proofs_from_keyset = []
            candidate_error = None
            for key in sorted(keyset_amounts, key=lambda k: keyset_amounts[k]):
                if fee_quote is not None and key != fee_quote['input_keyset']:
                    continue
                self.logger.debug(
                    "op=issue_token status=consider_keyset keyset=%s amount=%s",
                    key,
                    keyset_amounts[key],
                )
                if keyset_amounts[key] < amount:
                    continue

                try:
                    input_fee_ppk = await self._keyset_input_fee_ppk(key)
                except (RuntimeError, ValueError, TypeError, httpx.HTTPError) as exc:
                    # A reviewed quote binds the funding keyset; never silently
                    # substitute another mint after the caller approved its fees.
                    if fee_quote is not None:
                        raise
                    candidate_error = exc
                    self.logger.warning(
                        "op=issue_token status=candidate_skipped keyset=%s error_type=%s",
                        key, type(exc).__name__,
                    )
                    continue
                if _sweep is not None and input_fee_ppk != _sweep.input_fee_ppk:
                    raise ValueError("Sweep input fee changed")
                candidate_proofs = sorted(
                    keyset_proofs[key],
                    key=lambda proof: int(proof.amount),
                    reverse=True,
                )
                candidate_selected = []
                candidate_amount = 0
                for proof in candidate_proofs:
                    candidate_selected.append(proof)
                    candidate_amount += int(proof.amount)
                    candidate_fee = self._input_fee_sats(
                        input_fee_ppk,
                        len(candidate_selected),
                    )
                    # A sweep must consume even a last input whose value equals its fee.
                    if _sweep is not None and len(candidate_selected) < len(candidate_proofs):
                        continue
                    if candidate_amount - candidate_fee >= amount:
                        chosen_keyset = key
                        proofs_to_use = candidate_selected
                        mint_input_fee = candidate_fee
                        selected_secrets = {proof.secret for proof in proofs_to_use}
                        proofs_from_keyset = [
                            proof
                            for proof in keyset_proofs[key]
                            if proof.secret not in selected_secrets
                        ]
                        break
                if chosen_keyset:
                    break
            if not chosen_keyset:
               
                self.logger.error("op=issue_token status=no_fee_eligible_keyset amount=%s", amount)
                if candidate_error is not None:
                    raise RuntimeError(
                        "No usable keyset could fund the token; candidate fee lookup failed: "
                        f"{candidate_error}"
                    ) from candidate_error
                raise ValueError(
                    "Insufficient balance in a single keyset after mint input fees; "
                    "swap or add funds before retrying."
                )

            mint_for_keyset = self.known_mints.get(chosen_keyset)
            if not mint_for_keyset:
                raise RuntimeError(f"Missing mint mapping for keyset {chosen_keyset}")
            
            for pay_proof in proofs_to_use:
                self.logger.debug(
                    "op=issue_token selecting_proof keyset=%s amount=%s",
                    chosen_keyset,
                    pay_proof.amount,
                )
                
            self.logger.debug(
                "op=issue_token status=prepared keyset=%s proofs_to_use=%s",
                chosen_keyset,
                len(proofs_to_use),
            )
            
            options = {'fee_quote': fee_quote} if fee_quote is not None else {}
            if _checkpoint is not None:
                # Outbound proofs belong only in the encrypted outbox. Never
                # publish them as spendable change in the sending wallet.
                options.update(_checkpoint=_checkpoint, persist_cash=False)
            proofs_remaining = await self.swap_for_payment_multi(
                chosen_keyset, proofs_to_use, amount, **options)
            

            self.logger.debug("op=issue_token status=swap_complete amount=%s proofs_remaining=%s", amount, len(proofs_remaining))
            # Implement from line 824
            sum_proofs =0
            spend_proofs = []
            keep_proofs = []
            for each in proofs_remaining:
                
                sum_proofs += each.amount
                if sum_proofs <= amount:
                    spend_proofs.append(each)
                    self.logger.debug("op=issue_token status=select_proof amount=%s", each.amount)
                else:
                    keep_proofs.append(each)
                    self.logger.debug("op=issue_token status=retain_proof amount=%s", each.amount)
            self.logger.debug(
                "op=issue_token status=proof_selection spend_count=%s spend_amount=%s keep_count=%s keep_amount=%s",
                len(spend_proofs),
                sum(each.amount for each in spend_proofs),
                len(keep_proofs),
                sum(each.amount for each in keep_proofs),
            )

            for each in keep_proofs:
                proofs_from_keyset.append(each)
            # print("self proofs", self.proofs)
            # need to reassign back into 
            keyset_proofs[chosen_keyset]= proofs_from_keyset
            # OK - now need to put proofs back into a flat lish
            post_payment_proofs = []
            for key in keyset_proofs:
                each_proofs = keyset_proofs[key]
                for each_proof in each_proofs:
                    post_payment_proofs.append(each_proof)
            self.proofs = post_payment_proofs
            
            #TODO change this to write_proof
            await self.write_proofs()
            # await self.add_proofs_obj(post_payment_proofs)
            
            # await self._load_proofs()


            
            tokens = TokenV3Token(mint=mint_for_keyset,
                                            proofs=spend_proofs)
            
            v3_token = TokenV3(token=[tokens], memo=comment, unit="sat")
            token_serialized = encode_cashu_token(v3_token)
            # print("proofs remaining:", proofs_remaining)
        except (RetryablePreSwapError, AmbiguousSwapError) as e:
            self.logger.error(
                "op=issue_token status=failed amount=%s error_type=%s error=%r",
                amount,
                type(e).__name__,
                e,
            )
            raise
        except (ValueError, TypeError, RuntimeError, httpx.HTTPError) as e:
            detail = str(e).strip() or type(e).__name__
            self.logger.error(
                "op=issue_token status=failed amount=%s error_type=%s error=%r",
                amount,
                type(e).__name__,
                e,
            )
            raise RuntimeError(f"Error issuing token: {detail}") from e
        finally:
            if lock_acquired:
                await self.release_lock()

        if token_serialized is None:
            raise RuntimeError("Error issuing token: token serialization failed")

        # write_proofs() reloads the authoritative relay-backed proof set and
        # recomputes self.balance. Derive the balance from the retained proofs
        # instead of subtracting again, which produced negative balances when
        # the issued token emptied the wallet.
        self.balance = sum(each.amount for each in self.proofs)
        try:
            await self.add_tx_history(
                tx_type='D',
                amount=recipient_amount,
                comment=comment,
                tendered_amount=(
                    recipient_amount if tendered_amount is None else tendered_amount
                ),
                tendered_currency=tendered_currency,
                fees=mint_input_fee + (fee_quote['receiver_fee'] if fee_quote else 0),
            )
        except Exception as exc:
            # Issuance is already committed once proofs are persisted.
            self.logger.warning("op=issue_token status=tx_history_failed amount=%s error=%s", amount, exc)
        
        return token_serialized   

    async def zap(self, amount:int, event_id, comment, relays: List[str] | None = None): 
        out_msg = ""
        prs = []
        skipped_invoice_requests = 0
        last_invoice_error: str | None = None
        orig_address = event_id

        try:
            if '.' in event_id:
                if '@' in event_id:
                    pass
                else:
                    event_id = "_@" + event_id
            
                npub_hex, relays = nip05_to_npub(event_id)
                npub = hex_to_bech32(npub_hex)
                self.logger.debug(f"npub: {npub}")
                event_id = npub
            
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            raise ValueError(f"could not resolve nip05")
            

        if isinstance(event_id, str) and len(event_id) == 64 and all(ch in string.hexdigits for ch in event_id):
            event_id = event_id.lower()

        if event_id.startswith("note"):
            try:
                event_id = bech32_to_hex(event_id)
            except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
                return "Note id format is invalid. Please check and try again."
            zap_filter = [{  
            'ids'  :  [event_id]          
            
            }]
            prs = await self._async_query_zap(amount, comment,zap_filter, relays=relays)
             

        elif event_id.startswith("npub"):  
            pub_hex = bech32_to_hex(event_id)
            profile_filter =  [{
                'limit': 1,
                'authors': [pub_hex],
                'kinds': [0]
            }]
            prs = await self._async_query_npub(amount, comment, profile_filter)
            self.logger.debug(f"Filter: {profile_filter}")
            # raise ValueError(f"You are zapping to a npub {event_id}") 
            out_msg = f"You are zapping {amount} to {orig_address} with {prs}"
        elif len(event_id) == 64 and all(ch in string.hexdigits for ch in event_id):
            zap_filter = [{
                'ids': [event_id.lower()]
            }]
            prs = await self._async_query_zap(amount, comment, zap_filter, relays=relays)
        else:
            raise ValueError(f"need a note or npub") 

        try:
            for each_pr in prs:
                await self.pay_multi_invoice(each_pr)
                out_msg+=f"\nZapped {amount} to destination: {orig_address}."
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as e:
            out_msg = f"Error {e}"
        
        return out_msg   
    
    async def _async_query_zap(self, amount:int, comment:str, filter: List[dict], relays: List[str] | None = None): 
    # does a one off query to relay prints the events and exits
        zaps_to_send = []
        event = None
        skipped_profiles = 0
        skipped_invoice_requests = 0
        last_invoice_error: str | None = None
        query_relays = relays if relays else (await self.get_public_relays()) or self._build_discovery_relays()
        # print("are we here today", self.relays)
        async with self._client_pool(query_relays) as c:
            events = await c.query(filter)
        try:
            event = events[0]  
            self.logger.debug(
                "op=zap status=target_event event_id=%s kind=%s tags=%s",
                event.id,
                event.kind,
                len(event.tags),
            )
            # json_obj = json.loads(json_str)
            # json_obj = json.loads(json_str)
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            {"status": "could not access profile"}
            pass
       
        if event == None:
            raise RuntimeError(f"no event; searched relays: {', '.join(query_relays)}")
        
        for each in event.tags:
            if not each or each[0] != "zap":
                continue
            if len(each) < 2 or not each[1]:
                self.logger.warning("op=zap status=skip_invalid_zap_tag")
                continue
            relay_hint = each[2] if len(each) > 2 else None
            weight_str = each[3] if len(each) > 3 else "1"
            zaps_to_send.append((each[1], relay_hint, weight_str))
        if zaps_to_send == []:
            zaps_to_send =[(event.pub_key,None,1)]

        normalized_targets: List[tuple[str, str | None, float]] = []
        total_weight = 0.0
        for target_pubkey, relay_hint, weight_value in zaps_to_send:
            try:
                parsed_weight = float(weight_value)
            except (TypeError, ValueError):
                self.logger.warning("op=zap status=invalid_split default=1 value=%s", weight_value)
                parsed_weight = 1.0
            if parsed_weight <= 0:
                self.logger.warning("op=zap status=nonpositive_split default=1 value=%s", weight_value)
                parsed_weight = 1.0
            normalized_targets.append((target_pubkey, relay_hint, parsed_weight))
            total_weight += parsed_weight
        if total_weight <= 0:
            raise RuntimeError("Invalid zap split weights")

        allocated_sats: List[int] = []
        remainders: List[tuple[float, int]] = []
        used_sats = 0
        for idx, (_, _, target_weight) in enumerate(normalized_targets):
            raw_allocation = (amount * target_weight) / total_weight
            sat_allocation = int(raw_allocation)
            allocated_sats.append(sat_allocation)
            used_sats += sat_allocation
            remainders.append((raw_allocation - sat_allocation, idx))
        remaining_sats = int(amount) - used_sats
        if remaining_sats > 0:
            remainders.sort(reverse=True)
            for _, target_idx in remainders[:remaining_sats]:
                allocated_sats[target_idx] += 1
        
        self.logger.debug("zaps to send normalized=%s allocated_sats=%s", normalized_targets, allocated_sats)

        prs = []
        for idx, each_zap in enumerate(normalized_targets):
            zap_amount = allocated_sats[idx]
            if zap_amount <= 0:
                self.logger.debug("op=zap status=skip_zero_split target=%s", each_zap[0])
                continue
            profile_filter =  [{
                'limit': 1,
                'authors': [each_zap[0]],
                'kinds': [0]
            }]

            profile_relays = list(query_relays)
            relay_hint = str(each_zap[1] or "").strip()
            if relay_hint:
                normalized_hint = relay_hint if relay_hint.startswith("wss://") else f"wss://{relay_hint}"
                if normalized_hint not in profile_relays:
                    profile_relays = [normalized_hint] + profile_relays

            async with self._client_pool(profile_relays) as c:
                events_profile = await c.query(profile_filter)
            lnaddress = None
            try:
                self.logger.debug("getting profile")
                event_profile = events_profile[0]  
                profile_str =   event_profile.content
                profile_obj = json.loads(profile_str)
                lnaddress = profile_obj.get("lud16")
                if not lnaddress:
                    raise ValueError("profile missing lud16")
                self.logger.debug("op=zap status=profile_payment_address_found")

                
            except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
                skipped_profiles += 1
                self.logger.error("op=zap status=skip_profile author=%s error=%s", each_zap[0], exc)
                continue
            
            # Now we can create zap request
            self.logger.debug("create zap request")
            zap_request_relays = self._build_zap_request_relays()
            if not zap_request_relays:
                raise RuntimeError("No relays configured for zap request publish")
            tags = [
                ["lnurl", lnaddress_to_lnurl(lnaddress)],
                ["relays"] + zap_request_relays,
                ["amount", str(zap_amount * 1000)],
                ["p", each_zap[0]],
            ]
            event_ids = filter[0].get("ids") if filter and isinstance(filter[0], dict) else None
            if event_ids:
                tags.append(["e", event_ids[0]])
            zap_request = Zevent(
                                kind=9734,
                                content=comment,
                                tags = tags,
                                pub_key=self.pubkey_hex                            
                                )
            zap_request.sign(self.privkey_hex)
            zap_dict= zap_request.to_dict()
            self.logger.debug(
                "op=zap status=request_ready event_id=%s valid=%s tags=%s amount=%s",
                zap_request.id,
                zap_request.is_valid(),
                len(zap_request.tags),
                zap_amount,
            )
            
            zap_test = Event().load(zap_dict)
            self.logger.debug(f"zap_test.id: {zap_test.id}")
            self.logger.debug("op=zap status=request_roundtrip valid=%s", zap_test.is_valid())
            try:
                pr, _, _ = await asyncio.to_thread(zap_address_pay, zap_amount, lnaddress, zap_dict)
            except Exception as exc:
                skipped_invoice_requests += 1
                last_invoice_error = str(exc)
                self.logger.error(
                    "op=zap status=skip_invoice_request amount=%s error=%s",
                    zap_amount,
                    exc,
                )
                continue
            if not isinstance(pr, str) or not pr:
                skipped_invoice_requests += 1
                last_invoice_error = "zap callback returned invalid invoice"
                self.logger.error(
                    "op=zap status=skip_invoice_request amount=%s error=%s",
                    zap_amount,
                    last_invoice_error,
                )
                continue
            self.logger.debug("op=zap status=invoice_received amount=%s", zap_amount)
            prs.append(pr)

        if not prs:
            if skipped_invoice_requests > 0:
                raise RuntimeError(
                    f"No payable zap invoices generated (invoice request failures: {skipped_invoice_requests}; last_error={last_invoice_error})"
                )
            if skipped_profiles > 0:
                raise RuntimeError(
                    "No payable zap invoices generated (target profile missing lud16 or not found on relays)"
                )
            raise RuntimeError("No payable zap invoices generated")
        return prs
    async def _async_query_npub(self, amount:int, comment:str, filter: List[dict]):
        prs = []
        skipped_invoice_requests = 0
        last_invoice_error: str | None = None
        query_relays = self._build_discovery_relays()
        async with self._client_pool(query_relays) as c:
            events_profile = await c.query(filter)
            lnaddress = None
            try:
                self.logger.debug("getting profile")
                event_profile = events_profile[0]  
                profile_str =   event_profile.content
                profile_obj = json.loads(profile_str)
                lnaddress = profile_obj.get("lud16")
                if not lnaddress:
                    raise ValueError("profile missing lud16")
                self.logger.debug("op=zap status=profile_payment_address_found")

                # Now we can create zap request
                self.logger.debug("create zap request for profile")
                zap_request_relays = self._build_zap_request_relays()
                if not zap_request_relays:
                    raise RuntimeError("No relays configured for zap request publish")
                tags =  [   ["lnurl",lnaddress_to_lnurl(lnaddress)],
                            ["relays"] + zap_request_relays,
                            ["amount",str(amount*1000)],
                            ["p",event_profile.pub_key]
                            
                        ]
                zap_request = Zevent(
                                    kind=9734,
                                    content=comment,
                                    tags = tags,
                                    pub_key=self.pubkey_hex                            
                                    )
                zap_request.sign(self.privkey_hex)
                zap_dict= zap_request.to_dict()
                self.logger.debug(
                    "op=zap status=request_ready event_id=%s valid=%s tags=%s amount=%s",
                    zap_request.id,
                    zap_request.is_valid(),
                    len(zap_request.tags),
                    amount,
                )
                
                zap_test = Event().load(zap_dict)
                self.logger.debug(f"zap_test.id: {zap_test.id}")
                self.logger.debug("op=zap status=request_roundtrip valid=%s", zap_test.is_valid())

                #### End of Zap stuff

                # ln_return = lightning_address_pay(amount=amount,lnaddress=lnaddress,comment=comment)
                # pr = ln_return['pr']

                pr = None
                invoice_request_failed = False
                try:
                    pr, _, _ = await asyncio.to_thread(zap_address_pay, amount, lnaddress, zap_dict)
                except Exception as exc:
                    invoice_request_failed = True
                    skipped_invoice_requests += 1
                    last_invoice_error = str(exc)
                    self.logger.error(
                        "op=zap status=skip_profile_invoice_request amount=%s error=%s",
                        amount,
                        exc,
                    )
                if (not invoice_request_failed) and (not isinstance(pr, str) or not pr):
                    skipped_invoice_requests += 1
                    last_invoice_error = "zap callback returned invalid invoice"
                    self.logger.error(
                        "op=zap status=skip_profile_invoice_request amount=%s error=%s",
                        amount,
                        last_invoice_error,
                    )
                    raise RuntimeError(last_invoice_error)

                self.logger.debug("op=zap status=invoice_received amount=%s", amount)
                prs.append(pr)
               
                
            except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
                self.logger.error("op=zap status=profile_error error=%s", exc)
                pass
        if not prs:
            if skipped_invoice_requests > 0:
                raise RuntimeError(
                    f"No payable zap invoices generated (invoice request failures: {skipped_invoice_requests}; last_error={last_invoice_error})"
                )
            raise RuntimeError("No payable zap invoices generated")
       
        return prs
    
    def monitor(self, nrecipient: str, relays: List[str]=None):
        self.logger.debug("op=monitor status=start recipient=%s", nrecipient)
        try:
            if '@' in nrecipient:
                npub_hex, relays = nip05_to_npub(nrecipient)
                npub = hex_to_bech32(npub_hex)
                self.logger.debug("op=monitor status=resolved_npub npub=%s", npub)
                
            else:
                npub = nrecipient
                npub_hex = bech32_to_hex(nrecipient)
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            return "error"
        
        self.logger.debug("op=monitor status=resolved recipient=%s", npub)
        # url = ['wss://relay.damus.io']
        url = relays
        asyncio.run(self.listen_notes(url, npub))
        while True:
            
            pass
        return 
    



    async def listen_notes(self, url, npub):


        AS_K = self.privkey_bech32
        # print("privkey", self.privkey_bech32)
        TO_K = npub
        tail = util_funcs.str_tails
        since = datetime.now().timestamp()
        # nip59 gift wrapper
        my_k = Keys(AS_K)
        my_gift = KindOtherGiftWrap(BasicKeySigner(my_k), kind_gift_wrap=1059)
        send_k = Keys(pub_k=TO_K)

        self.logger.info("op=listen_notes status=running")

        # q before printing events
        print_q = asyncio.Queue()

        # as we're using a pool we'll see the same events multiple times
        # DeduplicateAcceptor is used to ignore them
        # my_dd = DeduplicateAcceptor()


        # used for both eose and adhoc
        def my_handler(the_client: Client, sub_id: str, evt: Event):
            print_q.put_nowait(evt)

        def on_connect(the_client: Client):
            # oxchat seems to use a large date jitter... think 8 days is enough
            since = util_funcs.date_as_ticks(datetime.now() - timedelta(hours=24*8))

            the_client.subscribe(handlers=my_handler,
                                filters=[
                                    # can only get events for us from relays, we need to store are own posts
                                    {
                                        'kinds': [Event.KIND_GIFT_WRAP],
                                        '#p': [my_k.public_key_hex()]
                                    }
                                ]
                                )


        def on_auth(the_client: Client, challenge):
            self.logger.debug("op=listen_notes status=auth_requested")


        # create the client and start it running
        c = self._client_pool(url,
                    on_connect=on_connect,
                    on_auth=on_auth,
                    on_eose=my_handler)
        asyncio.create_task(c.run())

        def sigint_handler(signal, frame):
            self.logger.debug("op=listen_notes status=stopping_listener")
            c.end()
            sys.exit(0)

        signal.signal(signal.SIGINT, sigint_handler)

        async def output(since):
            while True:
                events: List[Event] = await print_q.get()
                # because we use from both eose and adhoc, when adhoc it'll just be single event
                # make [] to simplify code
                if isinstance(events, Event):
                    events = [events]

                events = [await my_gift.unwrap(evt) for evt in events]
                # can't be sorted till unwrapped
                events.sort(reverse=True)

                for c_event in events:
                    if c_event.created_at.timestamp() > since:
                        self.logger.debug("op=listen_notes status=event event_id=%s", c_event.id)
                        content = c_event.content
                        array_token = content.splitlines()
                    
                        
                        for each in array_token:
                            if self._is_cashu_token(each):
                                
                                
                                # print(f"found token! {each}")
                                msg_out = await self._async_token_accept(each)
                                self.logger.info("op=listen_notes status=token_processed")
                                    
                                
                            elif each.startswith("creqA"):
                                self.logger.debug(
                                    "op=listen_notes status=request_found token_bytes=%s",
                                    len(each),
                                )
                    


        asyncio.create_task(output(since))

        msg_n = ''
        while msg_n != 'exit':
            msg_n = await aioconsole.ainput('')
            # msg_n = msg.lower().replace(' ', '')


            send_evt = Event(content=msg_n,
                            tags=[
                                ['p', send_k.public_key_hex()]
                            ])

            wrapped_evt, trans_k = await my_gift.wrap(send_evt,
                                                    to_pub_k=send_k.public_key_hex())
            c.publish(wrapped_evt)
            # print("published")
            self.logger.debug(f"send dm to {send_k.public_key_hex()}")

            # this version is for us.. this seems to be the way oxchat does it I think but you could
            # just store locally though it'd be a pain getting your events on different instance
            await asyncio.sleep(0.2)
            # wrapped_evt, trans_k = await my_gift.wrap(send_evt,
            #                                       to_pub_k=my_k.public_key_hex())
            # c.publish(wrapped_evt)


            # if msg_n != '' and msg_n != 'exit':
            #     tags = []
            #     if to_user:
            #         tags = [['p', to_user.public_key_hex()]]
            #
            #     n_event = Event(kind=Event.KIND_TEXT_NOTE,
            #                     content=msg,
            #                     pub_key=as_user.public_key_hex(),
            #                     tags=tags)
            #     n_event.sign(as_user.private_key_hex())
            #     client.publish(n_event)

        self.logger.debug("op=listen_notes status=stopped")
        c.end()

    async def listen_nip17(self, url):


        AS_K = self.privkey_bech32

        tail = util_funcs.str_tails
        since = datetime.now().timestamp()
        since_ticks = util_funcs.date_as_ticks(datetime.now() - timedelta(minutes=1))
        # since_ticks = util_funcs.date_as_ticks(datetime.now())

        # nip59 gift wrapper
        my_k = Keys(AS_K)
        my_gift = KindOtherGiftWrap(BasicKeySigner(my_k), kind_gift_wrap=1059)


  

        # print(f'running as npub{tail(my_k.public_key_bech32()[4:])}, messaging npub{tail(send_k.public_key_bech32()[4:])}')
        self.logger.info("op=listen_nip17 status=running")

        # q before printing events
        print_q = asyncio.Queue()

        # as we're using a pool we'll see the same events multiple times
        # DeduplicateAcceptor is used to ignore them
        # my_dd = DeduplicateAcceptor()


        # used for both eose and adhoc
        def my_handler(the_client: Client, sub_id: str, evt: Event):
            print_q.put_nowait(evt)

        def on_connect(the_client: Client):
            # oxchat seems to use a large date jitter... think 8 days is enough
            since = util_funcs.date_as_ticks(datetime.now() - timedelta(hours=24*8))

            the_client.subscribe(handlers=my_handler,
                                filters=[
                                    # can only get events for us from relays, we need to store are own posts
                                    {
                                        'kinds': [Event.KIND_GIFT_WRAP],
                                        '#p': [my_k.public_key_hex()]
                                    }
                                ]
                                )


        def on_auth(the_client: Client, challenge):
            self.logger.debug("op=listen_nip17 status=auth_requested")


        # create the client and start it running
        c = self._client_pool(url,
                    on_connect=on_connect,
                    on_auth=on_auth,
                    on_eose=my_handler)
        asyncio.create_task(c.run())

        def sigint_handler(signal, frame):
            self.logger.debug("op=listen_nip17 status=stopping_listener")
            c.end()
            sys.exit(0)

        signal.signal(signal.SIGINT, sigint_handler)

        async def output(since):
            # print("output")
            home_directory = os.path.expanduser('~')
            log_directory = '.safebox'
            log_file = 'log.txt'
            log_directory = os.path.join(home_directory, log_directory)
            file_path = os.path.join(home_directory, log_directory, log_file)

            while True:
                events: List[Event] = await print_q.get()
                # because we use from both eose and adhoc, when adhoc it'll just be single event
                # make [] to simplify code
                if isinstance(events, Event):
                    events = [events]

                events = [await my_gift.unwrap(evt) for evt in events]
                # can't be sorted till unwrapped
                events.sort(reverse=True)

                for c_event in events:
                    if c_event.created_at.timestamp() > since:
                        msg_out =''
                        self.logger.debug("op=listen_nip17 status=event event_id=%s", c_event.id)
                        content = c_event.content                           

                        array_token = content.splitlines()                        
                            
                        for each in array_token:
                            if self._is_cashu_token(each):                                   
                                    
                                # print(f"found token! {each}")
                                msg_out = await self.nip17_accept(each)
                                # print(self.trusted_mints)
                                # await self._async_set_wallet_info(label="trusted_mints", label_info=json.dumps(self.trusted_mints))
                                # print(msg_out)
                                        
                                    
                            elif each.startswith("creqA"):
                                msg_out = "creqA"
                            
                        TO_K = c_event.pub_key
                        send_k = Keys(pub_k=TO_K)
                        # print(send_k, c_event.content)
                        msg_n = c_event.content
                        send_evt = Event(content=msg_n,
                            tags=[
                                ['p', send_k.public_key_hex()]
                            ])

                        wrapped_evt, trans_k = await my_gift.wrap(send_evt,
                                                    to_pub_k=send_k.public_key_hex())
                        c.publish(wrapped_evt)

                        with open(file_path, "a+") as f:   
                            pass    
                            f.write(f"{c_event.created_at} {c_event.pub_key} {content} {msg_out}\n")
                            f.flush()  # Ensure the log is written to disk


        asyncio.create_task(output(since_ticks))
        msg_n = ''
        while msg_n != 'exit':
            msg_n = await aioconsole.ainput('')
                  
            
            await asyncio.sleep(0.2)
            

           

        self.logger.debug("op=listen_nip17 status=stopped")
        c.end()

       

    def run(self, listen_relay: List[str]= None):
        # print(f"\n listening for ecash for: {self.pubkey_bech32}")
        
        # asyncio.run(self._async_run())
        # npub = 'npub19xlhmu806lf7yh62kmr6gg4qus9uyss4sr9jeylqqvtud36cuxls2h9s37'
        
        if listen_relay:
            url = listen_relay
        else:
            url = [self.home_relay]
        
        asyncio.run(self.listen_nip17(url))
      
        

    async def _async_run(self):
       
        task1 = asyncio.create_task(self._async_task())
       
        await asyncio.sleep(10)
        self.logger.debug("op=async_run status=start")
        await task1

    async def _async_task(self):
       
     
        await asyncio.sleep(1)
        self.logger.debug("op=async_task status=start")

    async def get_payment_request_relays(self) -> List[str]:
        """Advertise this wallet's public inbox, never its Docker route."""
        resolved = await self.resolve_inbox_relays(
            self.pubkey_hex, lookup_relays=self._build_discovery_relays()
        )
        candidates = resolved.get("relays") or [self.home_relay]
        relays = [r for r in self._normalize_relays(candidates) if is_public_relay_url(r)]
        if not relays:
            raise ValueError(
                "No public inbox relay is configured for this wallet. "
                "Configure a public NIP-17 inbox before creating a Clear request."
            )
        return relays

    def create_payment_request(
        self,
        amount: int,
        unit: str = "sat",
        single_use: bool = True,
        description: str = "Payment",
        mint: str | None = None,
        relays: List[str] | None = None,
        allow_internal_relays: bool = False,
        encoding: str = "A",
    ) -> str:
        """Create a NUT-18 request; internal relays require operator opt-in."""

        requested_amount = int(amount)
        if requested_amount <= 0:
            raise ValueError("Payment request amount must be greater than zero")
        requested_unit = str(unit or "").strip()
        if not requested_unit:
            raise ValueError("Payment request unit is required")
        request_description = str(description or "Payment").strip()
        if not request_description or len(request_description) > 512:
            raise ValueError("Payment request description must be 1 to 512 characters")

        if mint is not None:
            request_mints = (normalize_mint_url(mint),)
        else:
            request_mints = tuple(
                dict.fromkeys(normalize_mint_url(each) for each in self.mints)
            )

        request_relays = self._normalize_relays(relays if relays is not None else [self.home_relay])
        if not request_relays or (
            not allow_internal_relays
            and not all(is_public_relay_url(r) for r in request_relays)
        ):
            raise ValueError("Clear payment requests require public inbox relay URLs")
        nprofile = Entities.encode(
            "nprofile",
            {"pubkey": self.pubkey_hex, "relay": request_relays},
        )
        request = PaymentRequest(
            payment_id=secrets.token_hex(4),
            amount=requested_amount,
            unit=requested_unit,
            single_use=bool(single_use),
            mints=request_mints,
            mint_list_preferred=False if request_mints else None,
            description=request_description,
            transports=(nostr_nip17_transport(nprofile),),
        )
        self.logger.debug("op=create_payment_request status=payload_ready")
        return encode_payment_request(request, encoding=encoding)

    async def _async_token_accept(self, token:str):
        return

    async def issue_private_record(self, content:str, holder:str=None, kind:int =34002, origsha256:str = None)->Event:
        """Issue private record"""
        holder_pubhex = ""
        if holder:
            try:
                holder_key = Keys(pub_k=holder)
                holder_pubhex = holder_key.public_key_hex()
            except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
                self.logger.warning("Invalid holder key supplied for private record: %s", exc)
            
        
        tags = [["safebox", self.pubkey_hex], ["safebox_owner", npub_to_hex(self.owner)],["safebox_holder", holder_pubhex]]
        if origsha256:
            tags.append(["origsha25",origsha256])

        issued_record = Event(  pub_key=self.pubkey_hex,
                                kind=kind,
                                tags = tags,
                                content=content)
        issued_record.sign(self.privkey_hex)

        return issued_record
    
    async def create_grant_from_offer(self, offer_kind:int, offer_name:str, holder: str, grant_kind:int=None,shared_secret_hex: str=None, relays: List[str]=None, blossom_xfer_server:str=None):
        """This function creates a corresponding grant for an offer and if an orginal record (blob) exists for the record, it will create the transfer blob"""
        blob_data: bytes = None
        blob_type: str = None
        original_record: OriginalRecordTransfer = None
        h_pubhex = Keys(pub_k=holder).public_key_hex()

        blossom_server = self._default_blossom_home_server()
        default_xfer_server = self._default_blossom_xfer_server()
        if not blossom_xfer_server:
            blossom_xfer_server = default_xfer_server
        
        mime_type_guess = None
        origsha256 = None
        encrypt_parms = None

        if not (30000 <= offer_kind < 40000 and offer_kind % 2 == 1):
            """Create a grant from an offer"""
            raise ValueError("offer_kind must be an odd integer in the range 30000–39999")
        
        # If grant kind is not supplied, the convention is that the grant kind is an increment of 1
        if not grant_kind:
            grant_kind = offer_kind +1
        
        # Get the offer

        
        safebox_record: SafeboxRecord = await self.get_record_safebox(record_name=offer_name,record_kind=offer_kind)
        
        self.logger.debug("op=create_grant_from_offer status=payload_loaded")
        blob_type,blob_data = await self.get_record_blobdata(record_name=offer_name,record_kind=offer_kind)
        
        issued_private_record: Event = await self.issue_private_record(content=safebox_record.payload,holder=h_pubhex,kind=grant_kind)
        # Need to create original_transfer to tell where to pick up

        if blob_data:
            
            self.logger.debug("op=create_grant_from_offer status=blob_found type=%s size=%s", blob_type, len(blob_data))


            self.logger.debug("op=create_grant_from_offer status=encrypt_blob")
            origsha256 = hashlib.sha256(blob_data).hexdigest()
            self.logger.debug("op=create_grant_from_offer status=origsha256")
            origmime_type_guess = _normalize_mime_type(blob_type) or _effective_blob_mime(blob_data)[0]
            self.logger.debug("op=create_grant_from_offer status=mime mime=%s", origmime_type_guess)
            if shared_secret_hex:
                blob_key = bytes.fromhex(shared_secret_hex)
                self.logger.debug("op=create_grant_from_offer status=shared_secret_from_kem")
            else:
                blob_key = os.urandom(32)  # 256-bit key
            try:    
                self.logger.debug("op=create_grant_from_offer status=encrypting")
                encrypt_result:EncryptionResult = encrypt_bytes(blob_data, blob_key)
                encrypt_parms = EncryptionParms(alg=encrypt_result.alg,key=blob_key.hex(),iv=encrypt_result.iv.hex())
            except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as e:
                self.logger.exception("Encryption error while creating grant from offer")
                raise RuntimeError(f"encryption error while creating grant: {e}") from e

            # final_blob_data = blob_data
            final_blob_data = encrypt_result.cipherbytes
            self.logger.debug("op=create_grant_from_offer status=upload_blob")
            blob_nsec = Keys().private_key_bech32()
            client_xfer = BlossomClient(nsec=blob_nsec, default_servers=[blossom_xfer_server])
            upload_result = client_xfer.upload_blob(blossom_xfer_server, data=final_blob_data,
                            mime_type=DEFAULT_BLOB_MIME,
                            description='Blob to server')
            sha256 = upload_result['sha256']
            blob_ref = upload_result.get('url', f"{blossom_xfer_server}/{sha256}")
            # blob_ref = upload_result['sha256']
            blob_type = upload_result['type']
            self.logger.debug("op=create_grant_from_offer status=blob_uploaded")
            # await asyncio.sleep(5)

            # Create what is necessary for original record trasfer
            original_record = OriginalRecordTransfer(   origsha256=origsha256,
                                                        origmimetype=origmime_type_guess,
                                                        encryptparms=encrypt_parms,
                                                        blobserver= blossom_xfer_server,
                                                        blobsha256=sha256,
                                                        blobmimetype=blob_type,
                                                        blobref=blob_ref,
                                                        blobnsec=blob_nsec
                                                    )


            #TODO Eliminate the delete function once the receiving party can clean it up
            # delete_result = client_xfer.delete_blob(server=blossom_xfer_server,sha256=sha256)
            # print(f"Delete result: {delete_result}")
        else:
            self.logger.debug("op=create_grant_from_offer status=no_blob kind=%s", offer_kind)


        issued_private_record: Event = await self.issue_private_record(content=safebox_record.payload,holder=h_pubhex,kind=grant_kind, origsha256=origsha256)
        self.logger.debug("op=create_grant_from_offer status=issued")
        return issued_private_record, original_record
    
    async def create_request_from_grant(self, grant_name:str, grant_kind:int=34102, shared_secret_hex: str=None, relays: List[str]=None, blossom_xfer_server:str=None):
        """This function creates a request that can be sent for verififcation and if an orginal record (blob) exists for the record, it will create the transfer blob"""
        blob_data: bytes = None
        blob_type: str = None
        original_record: OriginalRecordTransfer = None
        

        blossom_server = self._default_blossom_home_server()
        default_xfer_server = self._default_blossom_xfer_server()
        if not blossom_xfer_server:
            blossom_xfer_server = default_xfer_server
        
        mime_type_guess = None
        origsha256 = None
        encrypt_parms = None

        self.logger.debug("op=create_request_from_grant status=grant_kind kind=%s", grant_kind)

        if not (30000 <= grant_kind < 40000 and grant_kind % 2 == 0):
            """Create a grant from an offer"""
            raise ValueError("offer_kind must be an odd integer in the range 30000–39999")
        

        
        # Get the grant record to send

        self.logger.debug("op=create_request_from_grant status=load_record kind=%s", grant_kind)
        safebox_record: SafeboxRecord = await self.get_record_safebox(record_name=grant_name,record_kind=grant_kind)
        
        self.logger.debug("op=create_request_from_grant status=payload_loaded")
        blob_type,blob_data = await self.get_record_blobdata(record_name=grant_name,record_kind=grant_kind)
        
        # issued_private_record: Event = await self.issue_private_record(content=safebox_record.payload,# holder=h_pubhex,kind=grant_kind)
        # The grant record is a signed event that stored as a serialized payload in the safebox record
        try:
            payload_json = json.loads(safebox_record.payload)
            self.logger.debug("op=create_request_from_grant status=payload_json_loaded")
            payload_json['pub_key'] = payload_json['pubkey'] 
            del payload_json['pubkey']
            issued_grant_record = Event(**payload_json)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
            self.logger.exception("Error retrieving grant record")
            raise ValueError(f"error retrieving grant record {e}") from e
        # Need to create original_transfer to tell where to pick up

        if blob_data:
            
            self.logger.debug("op=create_request_from_grant status=blob_found type=%s size=%s", blob_type, len(blob_data))


            self.logger.debug("op=create_request_from_grant status=encrypt_blob")
            origsha256 = hashlib.sha256(blob_data).hexdigest()
            self.logger.debug("op=create_request_from_grant status=origsha256")
            origmime_type_guess = _normalize_mime_type(blob_type) or _effective_blob_mime(blob_data)[0]
            self.logger.debug("op=create_request_from_grant status=mime mime=%s", origmime_type_guess)
            if shared_secret_hex:
                blob_key = bytes.fromhex(shared_secret_hex)
                self.logger.debug("op=create_request_from_grant status=shared_secret_from_kem")
            else:
                blob_key = os.urandom(32)  # 256-bit key
            try:    
                self.logger.debug("op=create_request_from_grant status=encrypting")
                encrypt_result:EncryptionResult = encrypt_bytes(blob_data, blob_key)
                encrypt_parms = EncryptionParms(alg=encrypt_result.alg,key=blob_key.hex(),iv=encrypt_result.iv.hex())
            except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as e:
                self.logger.exception("Encryption error while creating request from grant")
                raise RuntimeError(f"encryption error while creating request: {e}") from e

            # final_blob_data = blob_data
            final_blob_data = encrypt_result.cipherbytes
            self.logger.debug("op=create_request_from_grant status=upload_blob")
            blob_nsec = Keys().private_key_bech32()
            client_xfer = BlossomClient(nsec=blob_nsec, default_servers=[blossom_xfer_server])
            upload_result = client_xfer.upload_blob(blossom_xfer_server, data=final_blob_data,
                            mime_type=DEFAULT_BLOB_MIME,
                            description='Blob to server')
            sha256 = upload_result['sha256']
            blob_ref = upload_result.get('url', f"{blossom_xfer_server}/{sha256}")
            # blob_ref = upload_result['sha256']
            blob_type = upload_result['type']
            self.logger.debug("op=create_request_from_grant status=blob_uploaded")
            # await asyncio.sleep(5)

            # Create what is necessary for original record trasfer
            original_record = OriginalRecordTransfer(   origsha256=origsha256,
                                                        origmimetype=origmime_type_guess,
                                                        encryptparms=encrypt_parms,
                                                        blobserver= blossom_xfer_server,
                                                        blobsha256=sha256,
                                                        blobmimetype=blob_type,
                                                        blobref=blob_ref,
                                                        blobnsec=blob_nsec
                                                    )


            #TODO Eliminate the delete function once the receiving party can clean it up
            # delete_result = client_xfer.delete_blob(server=blossom_xfer_server,sha256=sha256)
            # print(f"Delete result: {delete_result}")
        else:
            self.logger.debug("op=create_request_from_grant status=no_blob kind=%s", grant_kind)


        # print(f"issued grant: {issued_grant_record.data()}")
        return issued_grant_record, original_record
    
    async def get_trusted_entities(self,kind:int=37376, relays: List[str]=None):

        pubhex_list_out = []
        try:
            record_out = await self.get_wallet_info(label="trusted entities", record_kind=kind)
            if record_out is None:
                return []
            record_out_json = json.loads(record_out)
            pubs_to_process = [
                each.strip()
                for each in str(record_out_json.get("payload", "")).split()
                if each.strip()
            ]
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            self.logger.debug("No trusted entities configured: %s", exc)
            return []
       
        for each in pubs_to_process:
            try:
                k_to_add = Keys(pub_k=each)
                # Now we are going to get the followers
                
                pubhex_list_out.append(k_to_add.public_key_hex())
            except Exception as exc:
                self.logger.debug("Skipping invalid root entity=%s error=%s", each, exc)

        if not pubhex_list_out:
            return []
        
        self.logger.debug("op=get_trusted_entities status=expanded_roots count=%s relays=%s", len(pubhex_list_out), self.relays)
        FILTER = [{
            'limit': RECORD_LIMIT,
            'authors': pubhex_list_out,
            'kinds': [3]
        }]
        async with self._client_pool(relays) as c:
            events = await c.query(FILTER)
            if events:
                for each in events:
                    self.logger.debug("op=get_trusted_entities status=follow_tags event=%s count=%s", each.id, len(each.tags))
                    for each_tag in each.tags:
                        if each_tag[0] == "p":
                            pubhex_list_out.append(each_tag[1])
        pubhex_list_out = list(set(pubhex_list_out))
        return pubhex_list_out

    async def get_trusted_entity_sources(self, kind: int = 37376, relays: List[str] = None):
        root_to_trusted: dict[str, set[str]] = {}
        relays = relays or self.relays

        try:
            record_out = await self.get_wallet_info(label="trusted entities", record_kind=kind)
            if record_out is None:
                return {}
            record_out_json = json.loads(record_out)
            pubs_to_process = [
                each.strip()
                for each in str(record_out_json.get("payload", "")).split()
                if each.strip()
            ]
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            self.logger.debug("No trusted entity sources configured: %s", exc)
            return {}

        root_hexes: list[str] = []
        for each in pubs_to_process:
            try:
                root_hex = Keys(pub_k=each).public_key_hex()
                root_hexes.append(root_hex)
                root_to_trusted[root_hex] = {root_hex}
            except Exception as exc:
                self.logger.debug("Skipping invalid root entity=%s error=%s", each, exc)

        if not root_hexes:
            return {}

        filter_obj = [{
            'limit': RECORD_LIMIT,
            'authors': root_hexes,
            'kinds': [3]
        }]
        async with self._client_pool(relays) as c:
            events = await c.query(filter_obj)
            if events:
                for each in events:
                    root_hex = each.pub_key
                    root_to_trusted.setdefault(root_hex, {root_hex})
                    for each_tag in each.tags:
                        if each_tag[0] == "p" and len(each_tag) > 1:
                            root_to_trusted[root_hex].add(each_tag[1])

        return {root_hex: sorted(list(trusted_hexes)) for root_hex, trusted_hexes in root_to_trusted.items()}

    async def get_root_entities(self,kind:int=37376, relays: List[str]=None):

        try:
            record_out = await self.get_wallet_info(label="trusted entities",record_kind=kind)
            if record_out is None:
                return ""
            record_out_json = json.loads(record_out)
            final_out = record_out_json.get('payload', "")
            if not isinstance(final_out, str):
                final_out = str(final_out)
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            self.logger.debug("No root entities payload found: %s", exc)
            final_out = ""
        return final_out

    async def set_trusted_entities(self,kind:int=37376, pub_list_str: str=None):

        pubs_to_validate = pub_list_str.split()
        pubs_to_store = ''
        for each in pubs_to_validate:
            try:
                k_to_validate = Keys(pub_k=each)
                pubs_to_store += k_to_validate.public_key_bech32() + ' '
            except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
                self.logger.debug("Skipping invalid trusted entity npub=%s error=%s", each, exc)

        
        
        await self.put_record(record_name="trusted entities", record_value=pubs_to_store, record_kind=kind, record_type="internal")
        
        
        return True
        
    async def set_wot_entities(self,kind:int=37376, pub_list_str: str=None):

        pubs_to_validate = pub_list_str.split()
        self.logger.debug("op=set_wot_entities status=validate_input count=%s", len(pubs_to_validate))
        pubs_to_store = ''
        for each in pubs_to_validate:
            each_component = each.split(":")
            self.logger.debug("op=set_wot_entities status=parse_component component=%s", each_component)
            each_npub = each_component[0]
            part_2 = ':'+ each_component[1] if len(each_component)>=2 else ''
            part_3 = ':'+ each_component[2] if len(each_component)>=3 else ''
           

            try:
                k_to_validate = Keys(pub_k=each_npub)
                pubs_to_store += f"{k_to_validate.public_key_bech32()}{part_2}{part_3}" + ' '
            except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
                self.logger.debug("Skipping invalid wot entity npub=%s error=%s", each_npub, exc)

        
        
        await self.put_record(record_name="wot entities", record_value=pubs_to_store, record_kind=kind, record_type="internal")
        
        
        return True
    
    async def get_wot_entities(self,kind:int=37376, relays: List[str]=None):

        pubhex_list_out = []    
        try:
            record_out = await self.get_wallet_info(label="wot entities",record_kind=kind)
            if not record_out:
                return []
            record_out_json = json.loads(record_out)
            pubs_to_process = [
                each.strip()
                for each in str(record_out_json.get('payload', '')).split()
                if each.strip()
            ]
            self.logger.debug("op=get_wot_entities status=processing count=%s", len(pubs_to_process))
        
            for each in pubs_to_process:
                each_component = each.split(":")   
                self.logger.debug("op=get_wot_entities status=parse_component component=%s", each_component)
                each_npub = each_component[0]
                if len(each_component)>=2:
                    part_2 = ':'+each_component[1] 
                else: 
                    part_2 = ''
                if len(each_component)>=3:
                    part_3 = ':'+each_component[2] 
                else: 
                    part_3 = ''


                    
                
                try:
                    k_to_add = Keys(pub_k=each_npub)
                    final_entry = f"{k_to_add.public_key_bech32()}{part_2}{part_3}"
                    self.logger.debug("op=get_wot_entities status=valid_entry entry=%s", final_entry)
                    
                    pubhex_list_out.append(final_entry)
                   
                except Exception as exc:
                    self.logger.debug("Skipping malformed wot score entity=%s error=%s", each, exc)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            self.logger.debug("Could not load wot entities: %s", exc)
            return []
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            self.logger.warning("Could not load wot entities: %s", exc)
            return []
        
       

        return pubhex_list_out
    
    async def get_wot_scores(self, pub_key_to_score: str, relays: List[str]=None):
        scores_out = []
        try:
            k_to_use = Keys(pub_k=pub_key_to_score)
            pubhex = k_to_use.public_key_hex()
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            return "invalid npub"
        

        
        wot_entities = await self.get_wot_entities()
        for each_wot in wot_entities:
            each_wot_npub, each_wot_tag, each_wot_relay = (each_wot.split(':') + [None, None, None])[:3]
            each_wot_relay = each_wot_relay if not each_wot_relay or each_wot_relay.startswith("wss://") else f"wss://{each_wot_relay}"
            found_score = False
            self.logger.debug("op=get_wot_scores status=processing_entity npub=%s", each_wot_npub)
            FILTER = [{
            'limit': RECORD_LIMIT,
             '#d': [pubhex],                       
            'authors': [Keys(pub_k=each_wot_npub).public_key_hex()],
            'kinds': [30382]
            }]
            self.logger.debug("op=get_wot_scores status=query_filter")
            each_event: Event
            try:
                async with self._client_pool([each_wot_relay],timeout=3) as c:
                    events = await c.query(FILTER)
                    if events:
                        self.logger.debug("op=get_wot_scores status=events count=%s", len(events))
                        for each_event  in events:
                            self.logger.debug("op=get_wot_scores status=event_tags pubkey=%s", each_event.pub_key)
                            for each_tag in each_event.tags:
                                if each_tag[0] == each_wot_tag:
                                    score = each_tag[1]
                                    scores_out.append([each_wot_tag, score])
                                    found_score = True
                                    break
                            if found_score:
                                break
            except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
                self.logger.warning("Failed querying wot score relay=%s error=%s", each_wot_relay, exc)
            if each_wot_tag and not found_score:
                scores_out.append([each_wot_tag, "na"])
        

        return scores_out

        try:
            k_to_use = Keys(pub_k=pub_key_to_score)
            pubhex = k_to_use.public_key_hex()
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            pubhex = None

        FILTER = [{
            'limit': RECORD_LIMIT,
             '#d': [pubhex],                       
            'authors': wot_entities,
            'kinds': [30382]
        }]

        # print(f"FILTER {FILTER} with relays: {relays}")
        each: Event
        async with self._client_pool(relays) as c:
            events = await c.query(FILTER)
            if events:
                # print(f"total events: {len(events)}")
                for each  in events:
                    # print(f"tags from {each.pub_key} {each.tags}")
                    for each_tag in each.tags:
                        if each_tag[0] == 'rank':
                            rank = each_tag[1]

                        
        


        return rank
       
    async def get_social_profile(self,npub: str, relays: List[str]=None):
        try:
            pubhex = Keys(pub_k=npub).public_key_hex()
        except (RuntimeError, ValueError, TypeError, KeyError, IndexError, json.JSONDecodeError, httpx.HTTPError) as exc:
            raise ValueError("Invalid public key")
        social_profile: Dict[str, Any] = {}
        
        FILTER = [{
                'limit': 1,                                
                'authors': [pubhex],
                'kinds': [0]
                }]
        
        async with self._client_pool(relays) as c:
                    event: Event
                    events = await c.query(FILTER)
                    if events:
                        event = events[0]
                        try:
                            social_profile = json.loads(event.content)
                        except (json.JSONDecodeError, TypeError) as exc:
                            social_profile = {}

        return social_profile       

    def _resolve_pubkey_identifier(self, identifier: str) -> str:
        pubhex, _ = self._resolve_pubkey_and_relays(identifier)
        return pubhex

    def _resolve_pubkey_and_relays(self, identifier: str) -> tuple[str, List[str]]:
        value = (identifier or "").strip()
        if not value:
            raise ValueError("Missing identifier")
        if "@" in value:
            pubhex, relays = nip05_to_npub(value)
            if not pubhex:
                raise ValueError(f"Unable to resolve NIP-05 identifier: {value}")
            return str(pubhex).lower(), self._normalize_relays(relays)
        if value.startswith("npub"):
            return bech32_to_hex(value).lower(), []
        if len(value) == 64 and all(ch in string.hexdigits for ch in value):
            return value.lower(), []
        raise ValueError("Identifier must be nip05, npub, or 64-char pubhex")

    async def _resolve_transfer_destination(
        self,
        identifier: str,
        relay_hints: List[str] | None = None,
    ) -> Dict[str, Any]:
        """Resolve stable recipient identity separately from mutable inbox routes."""

        pubkey, nip05_relays = self._resolve_pubkey_and_relays(identifier)
        provided_relays = self._normalize_relays(relay_hints or [])
        lookup_relays = self._normalize_relays(
            provided_relays + list(nip05_relays) + self._build_discovery_relays()
        )
        try:
            inbox_resolution = await asyncio.wait_for(
                self.resolve_inbox_relays(
                    pubkey,
                    lookup_relays=lookup_relays,
                ),
                timeout=TRANSFER_RELAY_TIMEOUT_SECONDS,
            )
        except Exception as exc:
            self.logger.warning(
                "op=resolve_transfer_destination status=inbox_lookup_failed "
                "recipient=%s error=%s",
                pubkey,
                exc,
            )
            inbox_resolution = {
                "recipient_pubkey": pubkey,
                "lookup_relays": lookup_relays,
                "relays": [],
                "found": False,
                "reason": f"kind10050_lookup_failed: {type(exc).__name__}",
            }

        if inbox_resolution.get("relays"):
            relays = self._normalize_relays(inbox_resolution["relays"])
            relay_source = "nip17-inbox"
        elif provided_relays:
            relays = provided_relays
            relay_source = "recipient-hint"
        elif nip05_relays:
            relays = self._normalize_relays(nip05_relays)
            relay_source = "nip05-hint"
        else:
            # Compatibility fallback while existing wallets publish kind 10050.
            relays = self._normalize_relays([self.home_relay])
            relay_source = "sender-home-fallback"
        return {
            "recipient_pubkey": pubkey,
            "relays": relays,
            "relay_source": relay_source,
            "provided_relay_hints": provided_relays,
            "nip05_relays": self._normalize_relays(nip05_relays),
            "inbox_resolution": inbox_resolution,
        }

    async def _require_reachable_transfer_relays(
        self,
        relays: List[str],
    ) -> List[str]:
        """Return connectable transfer relays before bearer value is exported."""

        candidates = self._normalize_relays(relays)

        async def probe(relay: str) -> str | None:
            client = self._client_pool([relay])
            try:
                async with asyncio.timeout(TRANSFER_RELAY_TIMEOUT_SECONDS):
                    async with client:
                        wait_connect = getattr(client, "wait_connect", None)
                        if callable(wait_connect):
                            await wait_connect(
                                timeout=TRANSFER_RELAY_TIMEOUT_SECONDS,
                                min_connect=1,
                                error_min_con_fail=True,
                            )
                        return relay
            except TimeoutError:
                self.logger.warning(
                    "op=transfer_relay_preflight status=timeout relay=%s timeout=%s",
                    relay,
                    TRANSFER_RELAY_TIMEOUT_SECONDS,
                )
                return None
            except Exception as exc:
                self.logger.warning(
                    "op=transfer_relay_preflight status=failed relay=%s error_type=%s",
                    relay,
                    type(exc).__name__,
                )
                return None
            finally:
                end = getattr(client, "end", None)
                if callable(end):
                    end()

        reachable = [
            relay
            for relay in await asyncio.gather(*(probe(relay) for relay in candidates))
            if relay is not None
        ]
        if reachable:
            return reachable
        rendered_relays = ", ".join(candidates) or "none"
        raise TransferRelayUnavailable(
            "Recipient relay unavailable: no selected relay connected within "
            f"{TRANSFER_RELAY_TIMEOUT_SECONDS:g} seconds ({rendered_relays}). "
            "No value was sent."
        )

    async def _get_latest_contacts_event(self, relays: List[str] | None = None) -> Event | None:
        relay_pool = relays if relays else self._build_discovery_relays()
        if not relay_pool:
            return None
        query_filter = [{
            "limit": 1,
            "authors": [self.pubkey_hex],
            "kinds": [3],
        }]
        async with self._client_pool(relay_pool) as c:
            events: List[Event] = await c.query(query_filter)
        if not events:
            return None
        events_sorted = sorted(
            events,
            key=lambda each_event: int(each_event.created_at.timestamp()),
            reverse=True,
        )
        return events_sorted[0]

    async def _publish_contact_list(self, tags: List[List[str]], relays: List[str] | None = None) -> Dict[str, Any]:
        publish_relays = self._build_kind1_publish_relays(relays=relays)
        if not publish_relays:
            raise RuntimeError("No relays configured for contact list publish")

        async with self._client_pool(publish_relays) as c:
            n_msg = Event(
                kind=3,
                content="",
                tags=tags,
                pub_key=self.pubkey_hex,
            )
            n_msg.sign(self.privkey_hex)
            c.publish(n_msg)
            self.logger.debug("op=contact_list status=published event_id=%s relays=%s", n_msg.id, publish_relays)

        return {
            "status": "OK",
            "event_id": str(n_msg.id),
            "count": len([t for t in tags if t and t[0] == "p"]),
            "tags": tags,
            "relays": publish_relays,
        }

    async def add_follower(
        self,
        identifier: str,
        relay_hint: str | None = None,
        relays: List[str] | None = None,
    ) -> Dict[str, Any]:
        pubhex = self._resolve_pubkey_identifier(identifier)
        latest_event = await self._get_latest_contacts_event(relays=relays)
        tags: List[List[str]] = list(latest_event.tags) if latest_event else []

        found = False
        for each_tag in tags:
            if each_tag and each_tag[0] == "p" and len(each_tag) > 1 and each_tag[1].lower() == pubhex:
                found = True
                if relay_hint:
                    if len(each_tag) > 2:
                        each_tag[2] = relay_hint
                    else:
                        each_tag.append(relay_hint)
                break

        if not found:
            new_tag = ["p", pubhex]
            if relay_hint:
                new_tag.append(relay_hint)
            tags.append(new_tag)

        result = await self._publish_contact_list(tags=tags, relays=relays)
        result["action"] = "add"
        result["pubkey"] = pubhex
        return result

    async def follow(
        self,
        identifier: str,
        relay_hint: str | None = None,
        relays: List[str] | None = None,
    ) -> Dict[str, Any]:
        """
        Follow a user by nip05, npub, or pubhex by updating kind-3 contact list.
        """
        return await self.add_follower(
            identifier=identifier,
            relay_hint=relay_hint,
            relays=relays,
        )

    async def delete_follower(
        self,
        identifier: str,
        relays: List[str] | None = None,
    ) -> Dict[str, Any]:
        pubhex = self._resolve_pubkey_identifier(identifier)
        latest_event = await self._get_latest_contacts_event(relays=relays)
        tags: List[List[str]] = list(latest_event.tags) if latest_event else []
        filtered_tags: List[List[str]] = []
        removed = 0
        for each_tag in tags:
            if each_tag and each_tag[0] == "p" and len(each_tag) > 1 and each_tag[1].lower() == pubhex:
                removed += 1
                continue
            filtered_tags.append(each_tag)

        result = await self._publish_contact_list(tags=filtered_tags, relays=relays)
        result["action"] = "delete"
        result["pubkey"] = pubhex
        result["removed"] = removed
        return result

    async def unfollow(
        self,
        identifier: str,
        relays: List[str] | None = None,
    ) -> Dict[str, Any]:
        """
        Unfollow a user by nip05, npub, or pubhex by updating kind-3 contact list.
        """
        return await self.delete_follower(
            identifier=identifier,
            relays=relays,
        )

    async def get_followers_for_identifier(
        self,
        identifier: str | None = None,
        limit: int = 100,
        relays: List[str] | None = None,
        strict: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Return followers for a target identifier by inspecting kind-3 contact lists.

        - If identifier is None/blank, target defaults to this wallet pubkey.
        - In strict mode, each candidate author is validated against their latest
          known kind-3 event to reduce stale follower false positives.
        """

        target_identifier = (identifier or "").strip()
        target_pubhex = (
            self._resolve_pubkey_identifier(target_identifier)
            if target_identifier
            else str(self.pubkey_hex).lower()
        )
        safe_limit = max(1, min(int(limit), 500))
        relay_pool = relays if relays else self._build_discovery_relays()
        if not relay_pool:
            raise ValueError("No relays available for query")

        # First pass: candidate contacts events that mention target in `p` tags.
        candidate_fetch_limit = max(safe_limit * 5, 200)
        candidate_filter = [{
            "limit": candidate_fetch_limit,
            "kinds": [3],
            "#p": [target_pubhex],
        }]
        async with self._client_pool(relay_pool) as c:
            candidate_events: List[Event] = await c.query(candidate_filter)

        if not candidate_events:
            return []

        candidates_by_author: Dict[str, Event] = {}
        for each_event in sorted(
            candidate_events,
            key=lambda each: int(each.created_at.timestamp()),
            reverse=True,
        ):
            author = str(each_event.pub_key or "").lower()
            if len(author) != 64 or not all(ch in string.hexdigits for ch in author):
                continue
            if author not in candidates_by_author:
                candidates_by_author[author] = each_event
            if len(candidates_by_author) >= candidate_fetch_limit:
                break

        if not strict:
            out: List[Dict[str, Any]] = []
            for author, event in list(candidates_by_author.items())[:safe_limit]:
                relay_hint = None
                for each_tag in list(event.tags or []):
                    if each_tag and each_tag[0] == "p" and len(each_tag) >= 2 and str(each_tag[1]).lower() == target_pubhex:
                        relay_hint = each_tag[2] if len(each_tag) >= 3 else None
                        break
                out.append({
                    "follower_pubkey": author,
                    "follower_npub": hex_to_bech32(author),
                    "event_id": str(event.id),
                    "created_at": int(event.created_at.timestamp()),
                    "relay_hint": relay_hint,
                    "verified_latest_contacts": False,
                })
            return out

        # Second pass: fetch latest kind-3 events for candidate authors and verify
        # that target still exists in each author's current contact list.
        candidate_authors = list(candidates_by_author.keys())
        latest_filter = [{
            "limit": max(len(candidate_authors) * 3, 200),
            "kinds": [3],
            "authors": candidate_authors,
        }]
        async with self._client_pool(relay_pool) as c:
            latest_events: List[Event] = await c.query(latest_filter)

        latest_by_author: Dict[str, Event] = {}
        for each_event in sorted(
            latest_events,
            key=lambda each: int(each.created_at.timestamp()),
            reverse=True,
        ):
            author = str(each_event.pub_key or "").lower()
            if not author or author in latest_by_author:
                continue
            latest_by_author[author] = each_event

        out: List[Dict[str, Any]] = []
        for author in candidate_authors:
            latest_event = latest_by_author.get(author)
            if not latest_event:
                continue
            relay_hint = None
            still_follows = False
            for each_tag in list(latest_event.tags or []):
                if not each_tag or each_tag[0] != "p" or len(each_tag) < 2:
                    continue
                if str(each_tag[1]).lower() == target_pubhex:
                    still_follows = True
                    relay_hint = each_tag[2] if len(each_tag) >= 3 else None
                    break
            if not still_follows:
                continue
            out.append({
                "follower_pubkey": author,
                "follower_npub": hex_to_bech32(author),
                "event_id": str(latest_event.id),
                "created_at": int(latest_event.created_at.timestamp()),
                "relay_hint": relay_hint,
                "verified_latest_contacts": True,
            })
            if len(out) >= safe_limit:
                break

        return out

    async def get_latest_kind1_posts_from_follow_list(
        self,
        limit: int = 20,
        relays: List[str] | None = None,
    ) -> List[Dict[str, Any]]:
        latest_contacts = await self._get_latest_contacts_event(relays=relays)
        if not latest_contacts:
            return []

        follow_pubkeys: List[str] = []
        for each_tag in list(latest_contacts.tags):
            if not each_tag or each_tag[0] != "p" or len(each_tag) < 2:
                continue
            each_pub = str(each_tag[1]).lower()
            if len(each_pub) == 64 and all(ch in string.hexdigits for ch in each_pub):
                if each_pub not in follow_pubkeys:
                    follow_pubkeys.append(each_pub)

        if not follow_pubkeys:
            return []

        limit_value = max(1, min(int(limit), 200))
        relay_pool = relays if relays else self._build_discovery_relays()
        if not relay_pool:
            raise ValueError("No relays available for query")

        query_filter = [{
            "limit": limit_value,
            "authors": follow_pubkeys,
            "kinds": [1],
        }]

        async with self._client_pool(relay_pool) as c:
            events: List[Event] = await c.query(query_filter)

        if not events:
            return []

        events_sorted = sorted(
            events,
            key=lambda each_event: int(each_event.created_at.timestamp()),
            reverse=True,
        )[:limit_value]

        def _kind1_event_to_dict(each_event: Event) -> Dict[str, Any]:
            event_tags = list(each_event.tags or [])
            reply_event_ids: List[str] = []
            for each_tag in event_tags:
                if each_tag and each_tag[0] == "e" and len(each_tag) > 1:
                    reply_event_ids.append(str(each_tag[1]))
            return {
                "id": str(each_event.id),
                "event_id": str(each_event.id),
                "event_id_hex": str(each_event.id),
                "pubkey": str(each_event.pub_key),
                "created_at": int(each_event.created_at.timestamp()),
                "content": str(each_event.content),
                "is_reply": bool(reply_event_ids),
                "reply_to_event_ids": reply_event_ids,
                "reply_to_primary_event_id": reply_event_ids[0] if reply_event_ids else None,
                "tags": event_tags,
            }

        return [
            _kind1_event_to_dict(each_event)
            for each_event in events_sorted
        ]


    @staticmethod


    async def get_event_by_id(
        self,
        event_id: str,
        relays: List[str] | None = None,
    ) -> Dict[str, Any] | None:
        target_event_id = str(event_id or "").strip()
        if not target_event_id:
            raise ValueError("event_id is required")
        if target_event_id.startswith("note"):
            target_event_id = bech32_to_hex(target_event_id)
        target_event_id = target_event_id.lower()
        if len(target_event_id) != 64 or not all(ch in string.hexdigits for ch in target_event_id):
            raise ValueError("Invalid event_id")

        relay_pool = relays if relays else self._build_discovery_relays()
        if not relay_pool:
            raise ValueError("No relays available for query")

        async with self._client_pool(relay_pool) as c:
            events: List[Event] = await c.query([{"limit": 1, "ids": [target_event_id]}])

        if not events:
            return None

        event = events[0]
        return {
            "id": str(event.id),
            "event_id": str(event.id),
            "pubkey": str(event.pub_key),
            "created_at": int(event.created_at.timestamp()),
            "kind": int(event.kind),
            "content": str(event.content),
            "tags": list(event.tags or []),
        }


    
    async def get_kind0_profile_by_identifier(
        self,
        identifier: str,
        relays: List[str] | None = None,
    ) -> Dict[str, Any]:
        value = (identifier or "").strip()
        if not value:
            raise ValueError("Identifier is required")

        pubhex: str | None = None
        try:
            if "@" in value:
                pubhex, _ = nip05_to_npub(value)
            elif value.startswith("npub"):
                pubhex = Keys(pub_k=value).public_key_hex()
            elif len(value) == 64 and all(ch in string.hexdigits for ch in value):
                pubhex = value.lower()
            else:
                raise ValueError("Identifier must be nip05, npub, or pubhex")
        except Exception as exc:
            raise ValueError(f"Could not resolve identifier: {value}") from exc

        relay_pool = relays if relays else self._build_discovery_relays()
        if not relay_pool:
            raise ValueError("No relays available for query")

        query_filter = [{
            "limit": 1,
            "authors": [pubhex],
            "kinds": [0],
        }]

        async with self._client_pool(relay_pool) as c:
            events: List[Event] = await c.query(query_filter)

        if not events:
            raise RuntimeError("No kind 0 profile found")

        event = sorted(
            events,
            key=lambda each_event: int(each_event.created_at.timestamp()),
            reverse=True,
        )[0]

        try:
            content_json = json.loads(event.content)
        except Exception as exc:
            raise RuntimeError("Kind 0 profile content is not valid JSON") from exc

        return {
            "id": str(event.id),
            "pubkey": str(event.pub_key),
            "created_at": int(event.created_at.timestamp()),
            "content": content_json,
        }

    def format_mention(self, identifier: str, style: str = "nostr_uri") -> Dict[str, Any]:
        pubhex = self._resolve_pubkey_identifier(identifier)
        npub = hex_to_bech32(pubhex)
        normalized_style = (style or "nostr_uri").strip().lower()
        if normalized_style in ["nostr_uri", "nostr", "uri", "default"]:
            mention = f"nostr:{npub}"
            normalized_style = "nostr_uri"
        elif normalized_style in ["at", "@", "at_npub"]:
            mention = f"@{npub}"
            normalized_style = "at_npub"
        elif normalized_style in ["both", "dual", "test"]:
            mention = f"nostr:{npub} @{npub}"
            normalized_style = "both"
        else:
            raise ValueError("style must be one of: nostr_uri, at_npub, both")

        return {
            "identifier": identifier,
            "pubkey": pubhex,
            "npub": npub,
            "style": normalized_style,
            "mention": mention,
        }

    def compose_post_with_mentions(
        self,
        base_text: str | None,
        identifiers: List[str],
        style: str = "nostr_uri",
    ) -> Dict[str, Any]:
        if not identifiers:
            raise ValueError("identifiers must include at least one value")
        mention_items: List[Dict[str, Any]] = []
        mention_texts: List[str] = []
        for each in identifiers:
            item = self.format_mention(each, style=style)
            mention_items.append(item)
            mention_texts.append(item["mention"])

        text_prefix = (base_text or "").strip()
        mentions_joined = " ".join(mention_texts)
        if text_prefix:
            final_text = f"{text_prefix} {mentions_joined}"
        else:
            final_text = mentions_joined

        return {
            "style": mention_items[0]["style"],
            "mentions": mention_items,
            "content": final_text,
        }
    
    async def get_latest_kind1_posts_by_nip05(
        self,
        nip05: str,
        limit: int = 10,
        relays: List[str] | None = None,
    ) -> List[Dict[str, Any]]:
        if not nip05 or "@" not in nip05:
            raise ValueError("Invalid nip05 address")

        try:
            pubhex, nip05_relays = nip05_to_npub(nip05)
        except Exception as exc:
            raise ValueError(f"Could not resolve nip05: {nip05}") from exc

        limit_value = max(1, min(int(limit), 100))
        relay_pool: List[str] = []
        relay_candidates = relays if relays else (nip05_relays or [])
        if not relay_candidates:
            relay_candidates = self._build_discovery_relays()

        for each in relay_candidates:
            if each and each not in relay_pool:
                relay_pool.append(each)

        if not relay_pool:
            raise ValueError("No relays available for query")

        query_filter = [{
            "limit": limit_value,
            "authors": [pubhex],
            "kinds": [1],
        }]
        async with self._client_pool(relay_pool) as c:
            events: List[Event] = await c.query(query_filter)

        if not events:
            return []

        events_sorted = sorted(
            events,
            key=lambda each_event: int(each_event.created_at.timestamp()),
            reverse=True,
        )[:limit_value]

        def _kind1_event_to_dict(each_event: Event) -> Dict[str, Any]:
            event_tags = list(each_event.tags or [])
            reply_event_ids: List[str] = []
            for each_tag in event_tags:
                if each_tag and each_tag[0] == "e" and len(each_tag) > 1:
                    reply_event_ids.append(str(each_tag[1]))
            return {
                "id": str(each_event.id),
                "event_id": str(each_event.id),
                "event_id_hex": str(each_event.id),
                "pubkey": str(each_event.pub_key),
                "created_at": int(each_event.created_at.timestamp()),
                "content": str(each_event.content),
                "is_reply": bool(reply_event_ids),
                "reply_to_event_ids": reply_event_ids,
                "reply_to_primary_event_id": reply_event_ids[0] if reply_event_ids else None,
                "tags": event_tags,
            }
        return [
            _kind1_event_to_dict(each_event)
            for each_event in events_sorted
        ]

    async def get_latest_kind1_posts_by_author(
        self,
        pubhex: str | None = None,
        limit: int = 10,
        relays: List[str] | None = None,
    ) -> List[Dict[str, Any]]:
        author_pubhex = (pubhex or self.pubkey_hex or "").strip().lower()
        if not author_pubhex or len(author_pubhex) != 64 or not all(ch in string.hexdigits for ch in author_pubhex):
            raise ValueError("Invalid author pubhex")

        limit_value = max(1, min(int(limit), 100))
        relay_pool = relays if relays else self._build_discovery_relays()
        if not relay_pool:
            raise ValueError("No relays available for query")

        query_filter = [{
            "limit": limit_value,
            "authors": [author_pubhex],
            "kinds": [1],
        }]

        async with self._client_pool(relay_pool) as c:
            events: List[Event] = await c.query(query_filter)

        if not events:
            return []

        events_sorted = sorted(
            events,
            key=lambda each_event: int(each_event.created_at.timestamp()),
            reverse=True,
        )[:limit_value]

        def _kind1_event_to_dict(each_event: Event) -> Dict[str, Any]:
            event_tags = list(each_event.tags or [])
            reply_event_ids: List[str] = []
            for each_tag in event_tags:
                if each_tag and each_tag[0] == "e" and len(each_tag) > 1:
                    reply_event_ids.append(str(each_tag[1]))
            return {
                "id": str(each_event.id),
                "event_id": str(each_event.id),
                "event_id_hex": str(each_event.id),
                "pubkey": str(each_event.pub_key),
                "created_at": int(each_event.created_at.timestamp()),
                "content": str(each_event.content),
                "is_reply": bool(reply_event_ids),
                "reply_to_event_ids": reply_event_ids,
                "reply_to_primary_event_id": reply_event_ids[0] if reply_event_ids else None,
                "tags": event_tags,
            }

        return [
            _kind1_event_to_dict(each_event)
            for each_event in events_sorted
        ]

    async def get_zap_receipts_for_event(
        self,
        event_id: str,
        limit: int = 100,
        relays: List[str] | None = None,
        strict: bool = False,
    ) -> List[Dict[str, Any]]:
        target_event_id = (event_id or "").strip()
        if not target_event_id:
            raise ValueError("event_id is required")

        if target_event_id.startswith("note"):
            target_event_id = bech32_to_hex(target_event_id)
        target_event_id = target_event_id.lower()
        if len(target_event_id) != 64 or not all(ch in string.hexdigits for ch in target_event_id):
            raise ValueError("Invalid event_id")

        limit_value = max(1, min(int(limit), 200))
        relay_pool = relays if relays else self._build_discovery_relays()
        if not relay_pool:
            raise ValueError("No relays available for query")

        query_filter = [{
            "limit": limit_value,
            "kinds": [9735],
            "#e": [target_event_id],
        }]

        async with self._client_pool(relay_pool) as c:
            events: List[Event] = await c.query(query_filter)

        if not events:
            return []

        def _tag_values(tags: List[List[str]], key: str) -> List[str]:
            values: List[str] = []
            for each in tags:
                if each and each[0] == key and len(each) > 1:
                    values.append(str(each[1]))
            return values

        def _first_tag(tags: List[List[str]], key: str) -> str | None:
            vals = _tag_values(tags, key)
            return vals[0] if vals else None

        receipts_sorted = sorted(
            events,
            key=lambda each_event: int(each_event.created_at.timestamp()),
            reverse=True,
        )[:limit_value]

        results: List[Dict[str, Any]] = []
        for receipt in receipts_sorted:
            tags = list(receipt.tags or [])
            description_raw = _first_tag(tags, "description")
            bolt11_invoice = _first_tag(tags, "bolt11")
            lnurl_provider_pubkey = str(receipt.pub_key)
            lnurl_provider_npub: str | None = None
            recipient_pubkey = _first_tag(tags, "p")
            p_sender_tag = _first_tag(tags, "P")
            receipt_event_refs = _tag_values(tags, "e")
            zap_request: Dict[str, Any] | None = None
            zapper_pubkey: str | None = None
            zapper_npub: str | None = None
            zapper_identity_source = "none"
            zap_amount_msat: int | None = None
            zap_comment: str | None = None
            matches_target_event = target_event_id in [each.lower() for each in receipt_event_refs]
            description_hash_matches = None
            amount_from_invoice_msat: int | None = None

            if description_raw:
                try:
                    parsed_description = json.loads(description_raw)
                    if isinstance(parsed_description, dict):
                        zap_request = parsed_description
                        zapper_pubkey = str(zap_request.get("pubkey") or "").lower() or None
                        if zapper_pubkey:
                            zapper_identity_source = "description_pubkey"
                        zap_comment = str(zap_request.get("content") or "")
                        req_tags = list(zap_request.get("tags") or [])
                        for each_tag in req_tags:
                            if each_tag and each_tag[0] == "amount" and len(each_tag) > 1:
                                try:
                                    zap_amount_msat = int(str(each_tag[1]))
                                except Exception:
                                    zap_amount_msat = None
                                break
                except Exception:
                    zap_request = None

            if not zapper_pubkey and p_sender_tag:
                zapper_pubkey = p_sender_tag.lower()
                zapper_identity_source = "P_tag"

            if len(lnurl_provider_pubkey) == 64 and all(ch in string.hexdigits for ch in lnurl_provider_pubkey):
                try:
                    lnurl_provider_npub = hex_to_bech32(lnurl_provider_pubkey)
                except Exception:
                    lnurl_provider_npub = None

            if zapper_pubkey and len(zapper_pubkey) == 64 and all(ch in string.hexdigits for ch in zapper_pubkey):
                try:
                    zapper_npub = hex_to_bech32(zapper_pubkey)
                except Exception:
                    zapper_npub = None

            if bolt11_invoice:
                try:
                    decoded_invoice = bolt11.decode(bolt11_invoice)
                    if getattr(decoded_invoice, "amount_msat", None) is not None:
                        amount_from_invoice_msat = int(decoded_invoice.amount_msat)
                    if description_raw and getattr(decoded_invoice, "description_hash", None):
                        description_hash = hashlib.sha256(description_raw.encode("utf-8")).hexdigest()
                        description_hash_matches = (description_hash == str(decoded_invoice.description_hash))
                except Exception:
                    amount_from_invoice_msat = None

            amount_matches = None
            if zap_amount_msat is not None and amount_from_invoice_msat is not None:
                amount_matches = (zap_amount_msat == amount_from_invoice_msat)

            verified = bool(matches_target_event)
            if description_hash_matches is not None:
                verified = verified and bool(description_hash_matches)
            if amount_matches is not None:
                verified = verified and bool(amount_matches)

            if strict and not verified:
                continue

            results.append({
                "receipt_id": str(receipt.id),
                "created_at": int(receipt.created_at.timestamp()),
                "lnurl_provider_pubkey": lnurl_provider_pubkey,
                "lnurl_provider_npub": lnurl_provider_npub,
                "recipient_pubkey": recipient_pubkey,
                "zapper_pubkey": zapper_pubkey,
                "zapper_npub": zapper_npub,
                "zapper_identity_source": zapper_identity_source,
                "zap_request_raw": description_raw,
                "zap_request": zap_request,
                "zap_comment": zap_comment,
                "zap_amount_msat": zap_amount_msat,
                "invoice_amount_msat": amount_from_invoice_msat,
                "amount_matches": amount_matches,
                "matches_target_event": matches_target_event,
                "description_hash_matches": description_hash_matches,
                "verified": verified,
                "bolt11": bolt11_invoice,
                "raw_tags": tags,
            })

        return results

    async def get_replies_for_event(
        self,
        event_id: str,
        limit: int = 100,
        relays: List[str] | None = None,
    ) -> List[Dict[str, Any]]:
        target_event_id = (event_id or "").strip()
        if not target_event_id:
            raise ValueError("event_id is required")

        if target_event_id.startswith("note"):
            target_event_id = bech32_to_hex(target_event_id)
        target_event_id = target_event_id.lower()
        if len(target_event_id) != 64 or not all(ch in string.hexdigits for ch in target_event_id):
            raise ValueError("Invalid event_id")

        limit_value = max(1, min(int(limit), 200))
        relay_pool = relays if relays else self._build_discovery_relays()
        if not relay_pool:
            raise ValueError("No relays available for query")

        query_filter = [{
            "limit": limit_value,
            "kinds": [1],
            "#e": [target_event_id],
        }]

        async with self._client_pool(relay_pool) as c:
            events: List[Event] = await c.query(query_filter)

        if not events:
            return []

        def _tag_values(tags: List[List[str]], key: str) -> List[str]:
            values: List[str] = []
            for each in tags:
                if each and each[0] == key and len(each) > 1:
                    values.append(str(each[1]))
            return values

        events_sorted = sorted(
            events,
            key=lambda each_event: int(each_event.created_at.timestamp()),
            reverse=True,
        )[:limit_value]

        results: List[Dict[str, Any]] = []
        for each_event in events_sorted:
            tags = list(each_event.tags or [])
            reply_refs = [value.lower() for value in _tag_values(tags, "e")]
            is_direct_reply = bool(reply_refs) and reply_refs[0] == target_event_id

            results.append(
                {
                    "id": str(each_event.id),
                    "event_id": str(each_event.id),
                    "event_id_hex": str(each_event.id),
                    "pubkey": str(each_event.pub_key),
                    "created_at": int(each_event.created_at.timestamp()),
                    "content": str(each_event.content),
                    "reply_to_event_ids": reply_refs,
                    "is_direct_reply": is_direct_reply,
                    "tags": tags,
                }
            )

        return results
        
if __name__ == "__main__":
    
    # url = ['wss://relay.0xchat.com','wss://relay.damus.io']
    # this relay seems to work the best with these kind of anon published events, atleast for now
    # others it seems to be a bit of hit and miss...
    url = ['wss://relay.getsafebox.app']
    # asyncio.run(listen_notes(url))  
