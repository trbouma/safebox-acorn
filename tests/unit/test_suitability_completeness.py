from types import SimpleNamespace

import pytest

from tests import helpers
from tests.conftest import pytest_runtest_makereport

SCENARIO = {'relay':'wss://relay.example', 'name':'third-party'}


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.setattr(helpers, 'RELAY_SUITABILITY_RESULTS', {})
    monkeypatch.setattr(helpers, 'UNSUITABLE_RELAYS', {})


def complete():
    for cap in helpers.REQUIRED_RELAY_CAPABILITIES:
        helpers.relay_suitable(SCENARIO, cap)


def row():
    return helpers.relay_suitability_summary_rows()[0]


def test_partial_pass_is_not_suitable():
    helpers.relay_suitable(SCENARIO, 'private-record-put-get-list-delete')
    assert row()['status'].startswith('Incomplete')
    assert 'Passed private-record-put-get-list-delete' in row()['observed']
    assert 'Missing required checks:' in row()['observed']


def test_all_required_passes_are_suitable():
    complete()
    assert row()['status'] == 'Suitable'


@pytest.mark.parametrize('phase,outcome', [('setup','failed'), ('call','failed'), ('teardown','failed'), ('call','skipped')])
def test_pytest_hook_tracks_every_incomplete_phase(phase, outcome):
    complete()
    item = SimpleNamespace(callspec=SimpleNamespace(params={'relay_scenario':SCENARIO}),
                           get_closest_marker=lambda name:True, originalname='test_live_example')
    call = SimpleNamespace(excinfo=SimpleNamespace(value=RuntimeError('PRIVATE')))
    hook = pytest_runtest_makereport(item, call)
    next(hook)
    with pytest.raises(StopIteration):
        hook.send(SimpleNamespace(get_result=lambda:SimpleNamespace(when=phase, outcome=outcome)))
    assert row()['status'].startswith('Incomplete')
    assert phase in row()['observed']
    assert 'PRIVATE' not in row()['observed']


@pytest.mark.parametrize('error,category', [
    (RuntimeError('Mint https://secret.example does not advertise keyset PRIVATE'), 'Mint/funding environment'),
    (helpers.TransferFinalizationIncomplete('PRIVATE'), 'Finalization blocked'),
    (TimeoutError('PRIVATE'), 'Environment/unknown'),
])
def test_dependency_failures_do_not_blame_relay(error, category):
    complete()
    helpers.record_suitability_outcome(SCENARIO, 'test_live_example', 'call', 'failed', error)
    assert row()['status'].startswith('Incomplete')
    assert category in row()['observed']
    assert 'PRIVATE' not in row()['observed']
    assert 'secret.example' not in row()['observed']
    assert not helpers.UNSUITABLE_RELAYS


def test_proven_relay_failure_retains_successes():
    complete()
    helpers.relay_unsuitable(SCENARIO['relay'], 'readback', 'unsupported event kind')
    assert row()['status'] == 'Unsuitable as tested'
    assert 'Relay failures:' in row()['observed']
    assert 'Passed ' in row()['observed']


def test_optional_maintenance_skip_does_not_erase_required_pass():
    complete()
    helpers.record_suitability_outcome(SCENARIO,
        'test_live_disposable_wallet_token_and_proof_maintenance_round_trip', 'call', 'skipped',
        pytest.skip.Exception('Token round-trip passed; per-proof swap/repair tests require a zero-input-fee mint'))
    assert row()['status'] == 'Suitable'
    assert 'Optional checks skipped' in row()['observed']


def test_journey_alone_does_not_establish_implementation_suitability():
    helpers.relay_suitable(SCENARIO, 'paced-first-time-user-journey')
    assert row()['status'] == 'User journey passed; implementation suitability not established'
