import pytest

from acorn.acorn import Acorn
from acorn.func_utils import batch_proofs_by_size
from acorn.models import NIP60Proofs, Proof
from acorn.incoming import validate_proofs
from tests.unit.test_accept_token import wallet_with_key


def record():
    return NIP60Proofs(mint='https://mint.example', proofs=[
        Proof(id='00aaaaaaaaaaaaaa', amount=1, secret=str(i)+'é'*length, C='02'+'11'*32)
        for i, length in enumerate([5, 200, 20, 400, 1, 100])
    ])


def size(value):
    return len(value.model_dump_json().encode('utf-8'))


def test_uneven_proofs_preserve_every_field_and_order():
    original = record()
    batches = batch_proofs_by_size(original, 1300)
    assert len(batches) > 1
    assert all(batch.proofs and size(batch) <= 1300 for batch in batches)
    assert [p.model_dump() for b in batches for p in b.proofs] == [p.model_dump() for p in original.proofs]
    assert all(b.mint == original.mint for b in batches)


def test_exact_boundary_and_unicode_byte_accounting():
    original = record().model_copy(update={'proofs':record().proofs[:2]})
    assert len(batch_proofs_by_size(original, size(original))) == 1
    assert len(batch_proofs_by_size(original, size(original)-1)) == 2
    assert size(original) > len(original.model_dump_json())


@pytest.mark.parametrize('limit', [0, -1, True, 1.5])
def test_invalid_limit(limit):
    with pytest.raises(ValueError):
        batch_proofs_by_size(record(), limit)


def test_oversized_single_proof_rejected_and_empty_batch_not_emitted():
    with pytest.raises(ValueError, match='single proof'):
        batch_proofs_by_size(record(), 100)
    assert batch_proofs_by_size(record().model_copy(update={'proofs':[]}), 1300) == []


@pytest.mark.asyncio
async def test_prepared_proof_delivery_is_batched_and_verified():
    w = wallet_with_key()
    w.known_mints = {record().proofs[0].id:record().mint}
    w.max_proof_event_size = 1300
    events = await Acorn.add_proofs_obj(w, record().proofs, prepare_only=True)
    assert len(events) > 1
    validate_proofs(w, events, record().proofs)
    w.max_proof_event_size = 100
    with pytest.raises(ValueError, match='byte limit'):
        validate_proofs(w, events, record().proofs)


@pytest.mark.asyncio
async def test_ordinary_publication_batches_before_publishing(monkeypatch):
    from acorn import acorn as module
    from acorn.stroma_compat import ExtendedNIP44Encrypt
    w = wallet_with_key()
    w.known_mints = {record().proofs[0].id:record().mint}
    w.max_proof_event_size = 1300
    published = []
    class Pool:
        def __init__(self, *args): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        def publish(self, event): published.append(event)
    monkeypatch.setattr(module, 'ClientPool', Pool)
    await Acorn.add_proofs_obj(w, record().proofs, verify=False)
    assert len(published) > 1
    plaintext = [ExtendedNIP44Encrypt(w.k).decrypt(e.content, for_pub_k=w.pubkey_hex) for e in published]
    assert all(len(p.encode('utf-8')) <= 1300 for p in plaintext)
    assert [p for text in plaintext for p in NIP60Proofs.model_validate_json(text).proofs] == record().proofs
    published.clear()
    w.max_proof_event_size = 300
    with pytest.raises(RuntimeError, match='single proof'):
        await Acorn.add_proofs_obj(w, record().proofs, verify=False)
    assert not published
