import urllib.parse
import requests, json
import asyncio, base64, io, re
import datetime, hashlib, urllib, uuid
import binascii
import os
from bech32 import bech32_encode, convertbits
from typing import List, Optional
from mnemonic import Mnemonic
from bip_utils import Bip39SeedGenerator, Bip32Slip10Ed25519, Bip32Slip10Secp256k1
import bech32

from acorn.models import NIP60Proofs, EncryptionParms, EncryptionResult

from stroma import Client, ClientPool, Event, Keys

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
import os


Tag = List[str]
Tags = List[Tag]


def normalize_mint_url(mint: str) -> str:
    """Return a canonical HTTP(S) mint base URL without trailing slashes."""
    normalized = str(mint).strip()
    if not normalized:
        raise ValueError("Mint URL is required.")
    if not normalized.startswith(("https://", "http://")):
        normalized = f"https://{normalized}"

    parsed = urllib.parse.urlsplit(normalized)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        raise ValueError(f"Invalid mint URL: {mint}")
    if parsed.query or parsed.fragment:
        raise ValueError("Mint URL must not include a query string or fragment.")

    path = parsed.path.rstrip("/")
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))

def get_tag_value(tags: Tags, key: str) -> Optional[str]:
    """
    Retrieve the value for a given key from a tag list.

    Example tags:
    [["key1", "value1"], ["key2", "value2"]]
    """
    for k, v in tags:
        if k == key:
            return v
    return None

def generate_name_from_hex(hex_string):
    # Ensure the input is a valid 32-byte hex string
    if len(hex_string) != 64:
        raise ValueError("Input must be a 32-byte hex string (64 characters).")

    # Load BIP-0039 word list
    mnemonic = Mnemonic("english")
    word_list = mnemonic.wordlist

    # Extract the first four bytes (8 hex characters)
    first_four_bytes = hex_string[:8]

    # Convert these bytes to a binary string (32 bits)
    binary_string = bin(int(first_four_bytes, 16))[2:].zfill(32)

    # Split the binary string into two 11-bit values and one 10-bit value
    first_11_bit = int(binary_string[:11], 2)
    second_11_bit = int(binary_string[11:22], 2)
    ten_bit = int(binary_string[22:32], 2)

    # Look up the words corresponding to the 11-bit values
    first_word = word_list[first_11_bit]
    second_word = word_list[second_11_bit]

    # Create the hyphen-separated name
    name = f"{first_word}-{second_word}-{ten_bit}"

    return name


def generate_access_key_from_hex(hex_string):
    # Ensure the input is a valid 32-byte hex string
    if len(hex_string) != 64:
        raise ValueError("Input must be a 32-byte hex string (64 characters).")

    # Load BIP-0039 word list
    mnemonic = Mnemonic("english")
    word_list = mnemonic.wordlist

    # Extract the first four bytes (8 hex characters)
    first_four_bytes = hex_string[:8]

    # Convert these bytes to a binary string (32 bits)
    binary_string = bin(int(first_four_bytes, 16))[2:].zfill(32)

    # Split the binary string into two 11-bit values and one 10-bit value
    first_11_bit = int(binary_string[:11], 2)
    second_11_bit = int(binary_string[11:22], 2)
    ten_bit = int(binary_string[22:32], 2)

    # Look up the words corresponding to the 11-bit values
    first_word = word_list[first_11_bit]
    second_word = word_list[second_11_bit]

    # Create the hyphen-separated name
    access_key = f"{ten_bit}-{first_word}-{second_word}"

    return access_key

def name_to_hex(name):
    # Load the BIP-0039 word list
    mnemonic = Mnemonic("english")
    word_list = mnemonic.wordlist

    # Split the name into parts: first_word, second_word, and number
    try:
        first_word, second_word, number_str = name.replace("@","").split("-")
        number = int(number_str)
    except ValueError:
        raise ValueError("The name format is invalid. Expected format: 'word1-word2-number'")

    # Find the indices of the two words in the BIP-0039 word list
    try:
        first_11_bit = word_list.index(first_word)
        second_11_bit = word_list.index(second_word)
    except ValueError:
        raise ValueError("One or both of the words are not in the BIP-0039 word list.")

    # Convert indices to 11-bit binary strings and the number to a 10-bit binary string
    first_11_binary = format(first_11_bit, '011b')
    second_11_binary = format(second_11_bit, '011b')
    ten_bit_binary = format(number, '010b')

    # Concatenate to get the original 32-bit binary string
    binary_string = first_11_binary + second_11_binary + ten_bit_binary

    # Convert the binary string back to a hex string (4 bytes)
    hex_string = f"{int(binary_string, 2):08x}"

    return hex_string

def recover_nsec_from_seed(seed_phrase: str, legacy: bool = False):
    seed = Bip39SeedGenerator(seed_phrase).Generate()
    if legacy:
        bip32_ctx = Bip32Slip10Ed25519.FromSeed(seed)
    else:
        bip32_ctx = Bip32Slip10Secp256k1.FromSeed(seed)
    
    seed_private_key_hex = bip32_ctx.PrivateKey().Raw().ToBytes().hex()
   

    data_bytes = bytes.fromhex(seed_private_key_hex)
    data_5bit = convertbits(data_bytes, 8, 5)
    bech32_address = bech32_encode("nsec", data_5bit)

    return bech32_address


def generate_seed_phrase_and_nsec(strength: int = 128) -> tuple[str, str]:
    """Generate a BIP39 phrase and the Acorn nsec deterministically derived from it."""

    seed_phrase = Mnemonic("english").generate(strength=strength)
    return seed_phrase, recover_nsec_from_seed(seed_phrase)


def seed_phrase_and_nsec_from_entropy(entropy_hex: str) -> tuple[str, str]:
    """Derive a BIP39 phrase and Acorn nsec from 256 bits of external entropy.

    ``entropy_hex`` is interpreted directly as 32 bytes of entropy. It is not
    hashed, stretched, or otherwise transformed before BIP39 encoding.
    """

    normalized = str(entropy_hex).strip()
    if len(normalized) != 64:
        raise ValueError("entropy must contain exactly 64 hexadecimal characters (32 bytes)")
    try:
        entropy = bytes.fromhex(normalized)
    except ValueError as exc:
        raise ValueError("entropy must contain only hexadecimal characters") from exc

    seed_phrase = Mnemonic("english").to_mnemonic(entropy)
    return seed_phrase, recover_nsec_from_seed(seed_phrase)


def seed_phrase_matches_nsec(seed_phrase: str | None, nsec: str) -> bool:
    """Return whether a stored recovery phrase reproduces the active private key."""

    if not seed_phrase:
        return False
    try:
        expected_nsec = Keys(priv_k=nsec).private_key_bech32()
        return any(
            recover_nsec_from_seed(seed_phrase, legacy=legacy) == expected_nsec
            for legacy in (False, True)
        )
    except (TypeError, ValueError, IndexError, binascii.Error):
        return False



def batch_proofs_by_size(original: NIP60Proofs, max_bytes: int) -> List[NIP60Proofs]:
    """Keep complete proofs in order, bounding each serialized UTF-8 payload."""
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError("Proof payload byte limit must be a positive integer")
    batches = []
    current = []
    for proof in original.proofs:
        candidate = original.model_copy(update={"proofs": current + [proof]})
        if len(candidate.model_dump_json().encode('utf-8')) <= max_bytes:
            current.append(proof)
            continue
        if current:
            batches.append(original.model_copy(update={"proofs": current}))
        current = [proof]
        single = original.model_copy(update={"proofs": current})
        if len(single.model_dump_json().encode('utf-8')) > max_bytes:
            raise ValueError("A single proof plus record metadata exceeds the proof payload byte limit")
    if current:
        batches.append(original.model_copy(update={"proofs": current}))
    return batches


def split_proofs_instance(original: NIP60Proofs, num_splits: int = 2) -> List[NIP60Proofs]:
    if num_splits <= 0:
        raise ValueError("num_splits must be greater than zero")

    
    total = len(original.proofs)
    k, r = divmod(total, num_splits)

    result = []
    start = 0
    for i in range(num_splits):
        end = start + k + (1 if i < r else 0)
        split = original.proofs[start:end]
        result.append(NIP60Proofs(mint=original.mint, proofs=split))
        start = end

    return result

def npub_to_hex(npub: str) -> str:
    """
    Converts a Nostr npub public key to its corresponding hex representation.
    
    :param npub: A Nostr public key in Bech32 format (starting with 'npub')
    :return: The corresponding hex public key.
    """
    if not npub.startswith("npub"):
        raise ValueError("Invalid npub format. It should start with 'npub'.")

    # Decode Bech32 npub format
    hrp, data = bech32.bech32_decode(npub)
    
    if hrp != "npub" or data is None:
        raise ValueError("Invalid npub Bech32 encoding.")

    # Convert 5-bit chunks to 8-bit bytes
    decoded_bytes = bech32.convertbits(data, 5, 8, False)
    
    if decoded_bytes is None:
        raise ValueError("Error in converting Bech32 data.")

    # Convert bytes to hex string
    return bytes(decoded_bytes).hex()

async def get_profile_for_pub_hex(pub_hex:str, relays:List=None):
   
    owner = 'No Owner Profle Found'
    events = None
    picture = None

    FILTER = [{
                'limit': 1,
                'authors': [pub_hex],
                'kinds': [0] }]
    
    async with ClientPool(relays) as c:  
            events = await c.query(FILTER)   

    if events:
        profile_event: Event = events[0]
        if profile_event.is_valid():
            print(f"kind 0{events[0].content}")
            json_obj = json.loads(events[0].content)
            owner = f"{json_obj.get('name', '')} {json_obj.get('nip05', '')}"
            picture = json_obj.get('picture', None)
        else:
            pass
    else:
        pass
    return owner,picture

async def get_attestation(owner_npub:str, safebox_npub:str, relays:List=None):
   
    owner = 'No Owner Found'
    try:
        owner_k     = Keys(pub_k=owner_npub)
        safebox_k   = Keys(pub_k=safebox_npub)
    except:
        return False
    events = None
    picture = None

    d_tag = f"{safebox_k.public_key_bech32()}:safebox-under-control"

    FILTER = [{
                'limit': 1,
                'authors': [owner_k.public_key_hex()],
                '#d': [d_tag],
                'kinds': [31871] }]
    
    async with ClientPool(relays) as c:  
            events = await c.query(FILTER)   

    if events:
        pass
        att_event: Event = events[0]
        safebox_npub = get_tag_value(att_event.tags, "p")
        print(f"attestation event: {safebox_npub} safebox pub hex {safebox_k.public_key_hex()}" )

        if att_event.is_valid() and safebox_npub == safebox_k.public_key_hex() :
            print("attestation is true!")
            return True
        
        return False
    else:
        return False
    

def encrypt_bytes(plaintext: bytes, key: bytes, aad: bytes | None = None):
    """
    Encrypt bytes using AES-256-GCM.

    Returns:
        ciphertext: encrypted bytes (includes auth tag)
        iv: nonce used for encryption
    """
    ALGORITHM = "AES-256-GCM"
    if len(key) != 32:
        raise ValueError("Key must be 32 bytes (AES-256)")

    iv = os.urandom(12)  # 96-bit nonce (standard for GCM)
    aesgcm = AESGCM(key)
    cipherbytes = aesgcm.encrypt(iv, plaintext, aad)
    return EncryptionResult(alg=ALGORITHM,cipherbytes=cipherbytes,iv=iv,aad=aad)

def decrypt_bytes(
    cipherbytes: bytes,
    key: bytes,
    iv: bytes,
    aad: bytes | None = None
) -> bytes:
    """
    Decrypt bytes encrypted with AES-256-GCM.

    Raises:
        InvalidTag if the key, iv, aad, or ciphertext is incorrect.
    """
    if len(key) != 32:
        raise ValueError("Key must be 32 bytes (AES-256)")

    aesgcm = AESGCM(key)
    plaintext = aesgcm.decrypt(iv, cipherbytes, aad)
    return plaintext


def decrypt_and_verify_record_blob(
    *,
    cipherbytes: bytes,
    encryptparms: EncryptionParms,
    blobsha256: str,
    origsha256: str,
) -> bytes:
    """Verify and decrypt an AES-256-GCM private-record blob."""

    if encryptparms.alg != "AES-256-GCM":
        raise ValueError("unsupported encrypted blob algorithm")
    if hashlib.sha256(cipherbytes).hexdigest() != blobsha256:
        raise ValueError("encrypted blob ciphertext hash mismatch")
    plaintext = decrypt_bytes(
        cipherbytes=cipherbytes,
        key=bytes.fromhex(encryptparms.key),
        iv=bytes.fromhex(encryptparms.iv),
    )
    if hashlib.sha256(plaintext).hexdigest() != origsha256:
        raise ValueError("encrypted blob plaintext hash mismatch")
    return plaintext
