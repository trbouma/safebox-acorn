from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner

from acorn import personal_record_test as subject


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [None, 'policy', 'preflight', 'write', 'edit', 'isolation', 'cleanup'])
async def test_remote_lifecycle_and_cleanup(monkeypatch, failure):
    state = {'label': None, 'payload': None, 'catalog': None, 'writes': 0}
    wallets, clients, deletes, output = [], [], [], []
    advertised = {'policy':'unknown' if failure == 'policy' else 'enforced',
                  'protected_kinds':[{'kind':37375},{'kind':37376}]}
    monkeypatch.setattr(subject,'discover_relay_policy',AsyncMock(return_value=advertised))
    monkeypatch.setattr(subject,'expect_auth_required',AsyncMock())

    class Wallet:
        def __init__(self, **kwargs):
            assert kwargs['relay_auth_relays'] == [] and kwargs['auto_home_relay_auth'] is True
            wallets.append(self)
        async def put_record(self,label,payload,**kwargs):
            state.update(label=label,payload=payload)
            state['writes'] += 1
            if failure == 'write' or failure == 'edit' and state['writes'] == 2: raise TimeoutError()
        async def get_record_safebox(self,label): return SimpleNamespace(payload=state['payload'])
        async def get_user_record_labels(self,**kwargs): return [state['label']] if state['payload'] else []
        async def rebuild_record_catalog(self):
            state['catalog'] = {'records':[{'label':state['label']}] if state['payload'] else []}
        async def get_record_catalog(self): return state['catalog']
        async def delete_record(self,label,record_kind=37375):
            deletes.append((label,record_kind))
            if failure == 'cleanup': raise TimeoutError()
            state['payload' if record_kind == 37375 else 'catalog'] = None

    class Client:
        def __init__(self,*args,**kwargs):
            self.index = len(clients)
            clients.append(self)
        async def query(self,filters):
            assert not set(filters.get('kinds',[])) & {7375,7380}
            if failure == 'preflight': raise TimeoutError()
            if self.index != 0:
                return [SimpleNamespace(id='a'*64)] if failure == 'isolation' and state['writes'] else []
            return [SimpleNamespace(id='a'*64)] if state['payload'] or state['catalog'] is not None else []

    monkeypatch.setattr(subject,'Acorn',Wallet)
    monkeypatch.setattr(subject,'RelayClient',Client)
    if failure:
        with pytest.raises(RuntimeError):
            await subject.run_personal_records('wss://test.example',report=output.append)
        assert not any('smoke test passed' in line for line in output)
    else:
        await subject.run_personal_records('wss://test.example',report=output.append)
        assert len(wallets) == 2
        assert 'smoke test passed' in output[-1]
    if failure in ('policy','preflight'):
        assert not wallets and not deletes and state['writes'] == 0
    else:
        assert any(kind == 37375 for _,kind in deletes)
        assert any(kind == 37376 for _,kind in deletes)


def test_remote_cli_confirmation_without_wallet(monkeypatch):
    from acorn import cli_acorn as cli
    monkeypatch.setattr(cli,'CONFIG_LOAD_ERROR',RuntimeError('unused'))
    monkeypatch.setattr(cli,'NSEC',None)
    run = AsyncMock()
    monkeypatch.setattr(subject,'run_personal_records',run)
    args = ['test-personal-records','--relay','wss://test.example']
    assert CliRunner().invoke(cli.cli,args,input='n\n').exit_code != 0
    run.assert_not_awaited()
    result = CliRunner().invoke(cli.cli,args+['--yes'])
    assert result.exit_code == 0, result.output
    run.assert_awaited_once()
    run.side_effect = RuntimeError('INCOMPLETE: preflight')
    assert CliRunner().invoke(cli.cli,args+['--yes']).exit_code != 0
