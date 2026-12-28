from unittest.mock import AsyncMock

import pytest

from acorn.acorn import Acorn
from acorn.models import DLEQWallet, Proof, TokenV3, TokenV3Token, TokenV4
from acorn.token_codec import decode_cashu_token, encode_cashu_token


def token(unit="sat", keyset="0011223344556677", dleq=False):
    return TokenV3(
        token=[TokenV3Token(mint="https://mint.example", proofs=[Proof(
            id=keyset, amount=8, secret="test-secret", C="02" + "11" * 32,
            witness='{"signatures":[]}',
            dleq=DLEQWallet(e="22" * 32, s="33" * 32, r="44" * 32) if dleq else None,
        )])], memo="test memo", unit=unit,
    )


@pytest.mark.parametrize("unit", ["sat", "cmu-example"])
@pytest.mark.parametrize("dleq", [False, True])
@pytest.mark.parametrize("encoding", ["auto", "cashuA"])
def test_roundtrip_preserves_proofs_and_metadata(unit, dleq, encoding):
    original = token(unit, dleq=dleq)
    encoded = encode_cashu_token(original, encoding)
    assert encoded.startswith("cashuB" if encoding == "auto" else "cashuA")
    decoded = decode_cashu_token("cashu:" + encoded)
    assert decoded.unit == unit
    assert decoded.memo == original.memo
    assert decoded.get_mints() == original.get_mints()
    assert decoded.get_proofs() == original.get_proofs()


def test_legacy_keyset_falls_back_to_cashua():
    original = token(keyset="legacy/base64=")
    encoded = encode_cashu_token(original)
    assert encoded.startswith("cashuA")
    assert decode_cashu_token(encoded).get_proofs() == original.get_proofs()


def test_multiple_mints_fall_back_to_cashua():
    original = token()
    original.token.append(TokenV3Token(mint="https://second.example", proofs=original.get_proofs()))
    assert encode_cashu_token(original).startswith("cashuA")


def test_invalid_cashub_is_rejected_not_reinterpreted():
    with pytest.raises(ValueError, match="Invalid Cashu token encoding"):
        decode_cashu_token("cashuBinvalid!")


def test_cashub_without_dleq_omits_optional_field():
    encoded = TokenV4.from_tokenv3(token()).serialize_to_dict(include_dleq=True)
    assert "d" not in encoded["t"][0]["p"][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("encoding", ["auto", "cashuA"])
async def test_clear_staging_accepts_both_formats(encoding):
    wallet = Acorn.__new__(Acorn)
    wallet._store_clear_receipt = AsyncMock(return_value={"status": "pending"})
    encoded = encode_cashu_token(token(unit="cmu-example"), encoding)
    await wallet.stage_pasted_clear_token(encoded)
    payload = wallet._store_clear_receipt.await_args.kwargs["payload"]
    assert payload["unit"] == "cmu-example"
    assert payload["amount"] == 8
    assert payload["comment"] == "test memo"


@pytest.mark.parametrize("unit", ["sat", "cmu-example"])
@pytest.mark.parametrize("extra", range(3))
def test_share_preserves_exact_spelling_and_proofs(unit, extra):
    from acorn.token_codec import cashub_to_bech32m, bech32m_to_cashub, normalize_cashu_token

    original = token(unit, dleq=True)
    original.memo += "x" * extra
    standard = encode_cashu_token(original)
    assert standard == encode_cashu_token(original, "cashuB")
    assert encode_cashu_token(original, "bech32m") == cashub_to_bech32m(standard)
    for value in (standard, standard.rstrip("=")):
        shared = cashub_to_bech32m("cashu:" + value)
        assert shared.startswith("cashub1") and shared.isalnum() and shared.islower()
        assert len(shared) > 90
        assert bech32m_to_cashub(shared.upper()) == value
        assert normalize_cashu_token("cashu:" + shared) == value
        assert decode_cashu_token(shared).get_proofs() == original.get_proofs()


def test_invalid_sharing_strings_and_legacy_tokens_fail_closed():
    from acorn.token_bech32m import MAX_SHARED, cashub_to_bech32m, bech32m_to_cashub

    shared = encode_cashu_token(token(), "bech32m")
    for bad in (shared[:-1] + ("q" if shared[-1] != "q" else "p"), shared[:-1],
                shared[:7] + shared[7:].upper(), "creqb1" + shared[7:],
                shared + "!", "cashub1" + "q" * MAX_SHARED):
        with pytest.raises(ValueError, match="^Invalid Cashu Bech32m sharing token$"):
            bech32m_to_cashub(bad)
    for bad in ("cashuBinvalid!", "cashuBoA==", encode_cashu_token(token(), "cashuA")):
        with pytest.raises(ValueError, match="^Invalid cashuB token for sharing$"):
            cashub_to_bech32m(bad)
    with pytest.raises(ValueError):
        encode_cashu_token(token(keyset="legacy/base64="), "bech32m")


@pytest.mark.asyncio
async def test_shared_clear_token_uses_existing_receipt():
    from acorn.token_codec import cashub_to_bech32m

    wallet = Acorn.__new__(Acorn)
    wallet._store_clear_receipt = AsyncMock(return_value={"status": "pending"})
    value = encode_cashu_token(token("cmu-example"))
    await wallet.stage_pasted_clear_token(cashub_to_bech32m(value))
    stored = wallet._store_clear_receipt.await_args.kwargs
    assert stored["token"] == value
    assert stored["event_id"] == wallet._pasted_clear_event_id(value)


def test_private_conversion_cli(monkeypatch, tmp_path):
    from click.testing import CliRunner
    monkeypatch.setenv("HOME", str(tmp_path))
    from acorn.cli_acorn import cli

    runner = CliRunner()
    value = encode_cashu_token(token())
    args = ["token-convert", "--to"]
    shared = runner.invoke(cli, args + ["bech32m"], input=value)
    assert shared.exit_code == 0 and shared.output.strip() == encode_cashu_token(token(), "bech32m")
    back = runner.invoke(cli, args + ["cashuB"], input=shared.output)
    assert back.exit_code == 0 and back.output.strip() == value
    invalid = runner.invoke(cli, args + ["cashuB"], input="cashub1secret")
    assert invalid.exit_code != 0 and "secret" not in invalid.output
