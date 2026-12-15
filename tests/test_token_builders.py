"""Pure tests for the classic SPL Token builders: wire bytes, account flags,
and that each registered builder decodes back to its arguments. Token-2022's
builders, and behaviour against the real programs, are tested in the
wake-sol-spl extension (extensions/spl/tests).

Expected bytes follow token-2022 program@v10.0.0 (`interface/src/instruction.rs`).
"""

import struct

import pytest

from wake_sol import (
    AuthorityType,
    Pubkey,
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    Token,
    decode_instruction,
    svm,
)

A, B, C, D = Pubkey(1), Pubkey(2), Pubkey(3), Pubkey(4)


def flags(ix):
    return [(m.pubkey, m.is_signer, m.is_writable) for m in ix.accounts]


def decoded(ix):
    d = decode_instruction(ix.program_id, ix.data, len(ix.accounts))
    return d.name, d.args, d.account_names


# svm.token / exports
# --------------------------------------------------------------------------- #
def test_token_targets_classic_token():
    assert svm.token is Token
    assert Token.program_id == TOKEN_PROGRAM_ID
    ix = Token.transfer_checked(5, 6, source=A, mint=B, destination=C, authority=D)
    assert ix.program_id == TOKEN_PROGRAM_ID
    expected, _ = Pubkey.find_program_address(
        [bytes(A), bytes(TOKEN_PROGRAM_ID), bytes(B)],
        Pubkey("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"))
    assert Token.ata_address(A, B) == expected


def test_core_decodes_token_2022_base_instructions():
    # Token-2022 runs the same base set; the core decodes it without the extension.
    ix = Token.transfer_checked(5, 6, source=A, mint=B, destination=C, authority=D)
    d = decode_instruction(TOKEN_2022_PROGRAM_ID, ix.data, len(ix.accounts))
    assert (d.name, d.args) == ("transfer_checked", {"amount": 5, "decimals": 6})


# --------------------------------------------------------------------------- #
# base builders
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tok", [Token])
@pytest.mark.parametrize("build, data, metas, name, args", [
    (lambda t: t.mint_to(7, mint=A, account=B, authority=C),
     b"\x07" + struct.pack("<Q", 7), [(A, 0, 1), (B, 0, 1), (C, 1, 0)],
     "mint_to", {"amount": 7}),
    (lambda t: t.burn(7, account=A, mint=B, authority=C),
     b"\x08" + struct.pack("<Q", 7), [(A, 0, 1), (B, 0, 1), (C, 1, 0)],
     "burn", {"amount": 7}),
    (lambda t: t.freeze_account(account=A, mint=B, authority=C),
     b"\x0a", [(A, 0, 1), (B, 0, 0), (C, 1, 0)], "freeze_account", {}),
    (lambda t: t.thaw_account(account=A, mint=B, authority=C),
     b"\x0b", [(A, 0, 1), (B, 0, 0), (C, 1, 0)], "thaw_account", {}),
    (lambda t: t.approve_checked(9, 6, source=A, mint=B, delegate=C, authority=D),
     b"\x0d" + struct.pack("<QB", 9, 6), [(A, 0, 1), (B, 0, 0), (C, 0, 0), (D, 1, 0)],
     "approve_checked", {"amount": 9, "decimals": 6}),
    (lambda t: t.sync_native(account=A), b"\x11", [(A, 0, 1)], "sync_native", {}),
    (lambda t: t.initialize_immutable_owner(account=A), b"\x16", [(A, 0, 1)],
     "initialize_immutable_owner", {}),
    (lambda t: t.set_authority(AuthorityType.FreezeAccount, D, account=A, authority=B),
     b"\x06\x01\x01" + bytes(D), [(A, 0, 1), (B, 1, 0)],
     "set_authority", {"authority_type": AuthorityType.FreezeAccount, "new_authority": D}),
    (lambda t: t.set_authority(AuthorityType.MintTokens, None, account=A, authority=B),
     b"\x06\x00\x00", [(A, 0, 1), (B, 1, 0)],
     "set_authority", {"authority_type": AuthorityType.MintTokens, "new_authority": None}),
])
def test_base_builder(tok, build, data, metas, name, args):
    ix = build(tok)
    assert ix.program_id == tok.program_id
    assert ix.data == data
    assert flags(ix) == [(pk, bool(s), bool(w)) for pk, s, w in metas]
    got_name, got_args, _ = decoded(ix)
    assert (got_name, got_args) == (name, args)


@pytest.mark.parametrize("tok", [Token])
def test_create_ata_idempotent(tok):
    ix = tok.create_ata_idempotent(A, B, C)
    plain = tok.create_ata(A, B, C)
    assert ix.data == b"\x01" and plain.data == b"\x00"
    assert flags(ix) == flags(plain)
    assert decoded(ix)[0] == "create_idempotent"
