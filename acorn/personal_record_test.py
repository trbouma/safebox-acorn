"""Opt-in remote personal-record smoke test, using record-only disposable Acorns."""
import asyncio
import secrets

from stroma import BasicKeySigner, Keys, RelayClient

from acorn.acorn import Acorn
from acorn.protected_relay_test import expect_auth_required, validate_relay
from acorn.relay_policy import discover_relay_policy

KINDS = (37375, 37376)


async def run_personal_records(relay, *, timeout=20, report=print):
    validate_relay(relay)
    policy = await discover_relay_policy(relay, timeout=min(timeout,30), relay_auth_relays=[])
    advertised = {row['kind'] for row in policy.get('protected_kinds') or []}
    if policy['policy'] != 'enforced' or not set(KINDS) <= advertised:
        raise RuntimeError('INCOMPLETE: relay must advertise enforced owner-only protection for 37375 and 37376. No publication attempted.')
    owner, other = Keys(), Keys()
    label = 'test/personal ' + secrets.token_hex(16)
    own = RelayClient(relay, timeout=timeout, signer=BasicKeySigner(owner), require_auth=True)
    stranger = RelayClient(relay, timeout=timeout, signer=BasicKeySigner(other), require_auth=True)
    anonymous = RelayClient(relay, timeout=timeout)
    async def bounded(awaitable):
        return await asyncio.wait_for(awaitable, timeout)

    # No user configuration, bootstrap, balance or proof loading.
    def wallet():
        return Acorn(nsec=owner.private_key_bech32(), home_relay=relay, relays=[relay],
                     public_relays=[], mints=['https://unused.invalid'], relay_auth_relays=[],
                     auto_home_relay_auth=True, logging_level=50)

    try:
        for kind in KINDS:
            for client, key in ((own, owner), (stranger, other)):
                await client.query({'kinds':[kind], 'authors':[key.public_key_hex()], 'limit':1})
            await expect_auth_required(relay, secrets.token_hex(32), timeout, kind=kind)
    except Exception as exc:
        raise RuntimeError(f'INCOMPLETE: authentication/policy preflight failed ({type(exc).__name__}). No publication attempted; no cleanup needed.') from None
    report('PASS: advertised policy and authenticated/anonymous preflights for both kinds')
    report(f'Disposable owner: {owner.public_key_bech32()}')
    report(f'Synthetic record label: {label}')
    fresh = wallet()
    stage, failure, cleanup_error = 'create', None, None
    try:
        await bounded(fresh.put_record(label, 'Synthetic version one; no personal information', verify_timeout=timeout))
        if (await bounded(fresh.get_record_safebox(label))).payload != 'Synthetic version one; no personal information':
            raise RuntimeError('Readback mismatch')
        if label not in await bounded(fresh.get_user_record_labels(relays=[relay])):
            raise RuntimeError('Record not listed')
        report('PASS: personal record created, listed and decrypted')
        stage = 'edit and fresh owner context'
        await bounded(fresh.put_record(label, 'Synthetic version two', verify_timeout=timeout))
        fresh = wallet()
        if (await bounded(fresh.get_record_safebox(label))).payload != 'Synthetic version two':
            raise RuntimeError('Edit readback mismatch')
        stage = 'catalog rebuild'
        await bounded(fresh.rebuild_record_catalog())
        catalog = await bounded(fresh.get_record_catalog())
        if not catalog or not any(row['label'] == label for row in catalog['records']):
            raise RuntimeError('Catalog readback missing')
        report('PASS: edit, fresh owner retrieval and encrypted catalog rebuild')
        stage = 'reader isolation'
        for kind in KINDS:
            filters = {'kinds':[kind], 'authors':[owner.public_key_hex()], 'limit':100}
            rows = await own.query(filters)
            if not rows: raise RuntimeError('No owner event for isolation test')
            if await stranger.query(filters): raise RuntimeError('Another key can read owner records')
            for event in rows:
                if await anonymous.query({'ids':[event.id]}): raise RuntimeError('Anonymous event disclosure')
                if await stranger.query({'ids':[event.id]}): raise RuntimeError('Other-key exact-ID disclosure')
                await expect_auth_required(relay,event.id,timeout,kind=kind)
            report(f'PASS: kind {kind} owner-only retrieval and expected anonymous rejection')
        stage = 'deletion and catalog refresh'
        await bounded(fresh.delete_record(label))
        if label in await bounded(fresh.get_user_record_labels(relays=[relay])):
            raise RuntimeError('Deleted record remains visible')
        await bounded(fresh.rebuild_record_catalog())
        if (await bounded(fresh.get_record_catalog()))['records']:
            raise RuntimeError('Deleted record remains in catalog')
        report('PASS: personal record deleted and catalog refreshed')
    except Exception as exc:
        failure = f'{stage} failed or incomplete ({type(exc).__name__})'
    finally:
        # A timed-out write may have landed. Delete only the known test labels.
        errors = []
        for name, kind in ((label,37375), ('record_catalog',37376)):
            try:
                await bounded(fresh.delete_record(name, record_kind=kind))
            except Exception:
                errors.append(kind)
        try:
            remaining = await own.query({'kinds':list(KINDS), 'authors':[owner.public_key_hex()], 'limit':100})
            if remaining or errors: raise RuntimeError('Cleanup incomplete')
            report('PASS: disposable record/catalog cleanup verified')
        except Exception:
            cleanup_error = 'Cleanup unverified; synthetic records may remain under the printed disposable owner. Its private key is not saved.'
    if failure or cleanup_error:
        raise RuntimeError('; '.join(x for x in (failure,cleanup_error) if x))
    report('Personal-record smoke test passed. No proof kinds or existing wallets were accessed; attachments were not tested.')
