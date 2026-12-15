"""Pure tests for the Token-2022 builders: wire bytes, account flags, and that
each registered builder decodes back to its arguments. Classic Token's builders
are tested in the core (`tests/test_token_builders.py`).

Expected bytes follow token-2022 program@v10.0.0 (`interface/src/instruction.rs`
and `interface/src/extension/*/instruction.rs`). Behaviour against the real
programs is in `test_spl_state.py`.
"""

import struct

import pytest

from wake_sol import (
    AccountState,
    AuthorityType,
    Pubkey,
    SYSTEM_PROGRAM_ID,
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    Token,
    decode_instruction,
)
from wake_sol_spl import ExtensionType, Token2022

E = ExtensionType
A, B, C, D = Pubkey(1), Pubkey(2), Pubkey(3), Pubkey(4)


def flags(ix):
    return [(m.pubkey, m.is_signer, m.is_writable) for m in ix.accounts]


def decoded(ix):
    d = decode_instruction(ix.program_id, ix.data, len(ix.accounts))
    return d.name, d.args, d.account_names


# --------------------------------------------------------------------------- #
# Token2022 / exports
# --------------------------------------------------------------------------- #
def test_token_2022_is_a_token_subclass_with_its_own_program_id():
    assert issubclass(Token2022, Token)
    assert Token.program_id == TOKEN_PROGRAM_ID
    assert Token2022.program_id == TOKEN_2022_PROGRAM_ID


@pytest.mark.parametrize("tok", [Token, Token2022])
def test_inherited_builders_target_their_program(tok):
    ix = tok.transfer_checked(5, 6, source=A, mint=B, destination=C, authority=D)
    assert ix.program_id == tok.program_id
    ata = tok.ata_address(A, B)
    expected, _ = Pubkey.find_program_address(
        [bytes(A), bytes(tok.program_id), bytes(B)],
        Pubkey("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL"))
    assert ata == expected
    create = tok.create_ata(A, B, C)
    assert create.accounts[1].pubkey == tok.ata_address(B, C)
    assert create.accounts[5].pubkey == tok.program_id


# --------------------------------------------------------------------------- #
# base builders, sent to Token-2022 (classic Token's are tested in the core)
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tok", [Token2022])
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


@pytest.mark.parametrize("tok", [Token2022])
def test_create_ata_idempotent(tok):
    ix = tok.create_ata_idempotent(A, B, C)
    plain = tok.create_ata(A, B, C)
    assert ix.data == b"\x01" and plain.data == b"\x00"
    assert flags(ix) == flags(plain)
    assert decoded(ix)[0] == "create_idempotent"


# --------------------------------------------------------------------------- #
# Token-2022 extension builders
# --------------------------------------------------------------------------- #
T = Token2022
EXT_CASES = [
    (T.initialize_transfer_fee_config(A, None, 250, 5_000, mint=B),
     b"\x1a\x00\x01" + bytes(A) + b"\x00" + struct.pack("<HQ", 250, 5_000), [(B, 0, 1)],
     "initialize_transfer_fee_config",
     {"transfer_fee_config_authority": A, "withdraw_withheld_authority": None,
      "transfer_fee_basis_points": 250, "maximum_fee": 5_000}),
    (T.transfer_checked_with_fee(100, 6, 3, source=A, mint=B, destination=C, authority=D),
     b"\x1a\x01" + struct.pack("<QBQ", 100, 6, 3),
     [(A, 0, 1), (B, 0, 0), (C, 0, 1), (D, 1, 0)],
     "transfer_checked_with_fee", {"amount": 100, "decimals": 6, "fee": 3}),
    (T.withdraw_withheld_tokens_from_mint(mint=A, destination=B, authority=C),
     b"\x1a\x02", [(A, 0, 1), (B, 0, 1), (C, 1, 0)],
     "withdraw_withheld_tokens_from_mint", {}),
    (T.withdraw_withheld_tokens_from_accounts(mint=A, destination=B, authority=C,
                                              sources=[D, Pubkey(5)]),
     b"\x1a\x03\x02", [(A, 0, 0), (B, 0, 1), (C, 1, 0), (D, 0, 1), (Pubkey(5), 0, 1)],
     "withdraw_withheld_tokens_from_accounts", {"num_token_accounts": 2}),
    (T.harvest_withheld_tokens_to_mint(mint=A, sources=[B, C]),
     b"\x1a\x04", [(A, 0, 1), (B, 0, 1), (C, 0, 1)], "harvest_withheld_tokens_to_mint", {}),
    (T.set_transfer_fee(10, 99, mint=A, authority=B),
     b"\x1a\x05" + struct.pack("<HQ", 10, 99), [(A, 0, 1), (B, 1, 0)],
     "set_transfer_fee", {"transfer_fee_basis_points": 10, "maximum_fee": 99}),
    (T.initialize_default_account_state(AccountState.Frozen, mint=A),
     b"\x1c\x00\x02", [(A, 0, 1)], "initialize_default_account_state",
     {"state": AccountState.Frozen}),
    (T.update_default_account_state(AccountState.Initialized, mint=A, freeze_authority=B),
     b"\x1c\x01\x01", [(A, 0, 1), (B, 1, 0)], "update_default_account_state",
     {"state": AccountState.Initialized}),
    (T.reallocate([E.CpiGuard, E.MemoTransfer], account=A, payer=B, owner=C),
     b"\x1d\x0b\x00\x08\x00", [(A, 0, 1), (B, 1, 1), (SYSTEM_PROGRAM_ID, 0, 0), (C, 1, 0)],
     "reallocate", {"extension_types": [E.CpiGuard, E.MemoTransfer]}),
    # memo transfer and CPI guard: Enable = 0, Disable = 1 on the wire
    (T.enable_required_memo_transfers(account=A, owner=B), b"\x1e\x00",
     [(A, 0, 1), (B, 1, 0)], "enable_required_memo_transfers", {}),
    (T.disable_required_memo_transfers(account=A, owner=B), b"\x1e\x01",
     [(A, 0, 1), (B, 1, 0)], "disable_required_memo_transfers", {}),
    (T.enable_cpi_guard(account=A, owner=B), b"\x22\x00",
     [(A, 0, 1), (B, 1, 0)], "enable_cpi_guard", {}),
    (T.disable_cpi_guard(account=A, owner=B), b"\x22\x01",
     [(A, 0, 1), (B, 1, 0)], "disable_cpi_guard", {}),
    (T.initialize_pausable_config(B, mint=A), b"\x2c\x00" + bytes(B), [(A, 0, 1)],
     "initialize_pausable_config", {"authority": B}),
    (T.pause(mint=A, authority=B), b"\x2c\x01", [(A, 0, 1), (B, 1, 0)], "pause", {}),
    (T.resume(mint=A, authority=B), b"\x2c\x02", [(A, 0, 1), (B, 1, 0)], "resume", {}),
    (T.initialize_mint_close_authority(B, mint=A), b"\x19\x01" + bytes(B), [(A, 0, 1)],
     "initialize_mint_close_authority", {"close_authority": B}),
    (T.initialize_mint_close_authority(None, mint=A), b"\x19\x00", [(A, 0, 1)],
     "initialize_mint_close_authority", {"close_authority": None}),
    (T.initialize_non_transferable_mint(mint=A), b"\x20", [(A, 0, 1)],
     "initialize_non_transferable_mint", {}),
    (T.initialize_permanent_delegate(B, mint=A), b"\x23" + bytes(B), [(A, 0, 1)],
     "initialize_permanent_delegate", {"delegate": B}),
    (T.initialize_metadata_pointer(B, A, mint=A), b"\x27\x00" + bytes(B) + bytes(A),
     [(A, 0, 1)], "initialize_metadata_pointer", {"authority": B, "metadata_address": A}),
    (T.initialize_metadata_pointer(None, A, mint=A), b"\x27\x00" + bytes(32) + bytes(A),
     [(A, 0, 1)], "initialize_metadata_pointer", {"authority": None, "metadata_address": A}),
]


@pytest.mark.parametrize("ix, data, metas, name, args", EXT_CASES,
                         ids=[c[3] + str(i) for i, c in enumerate(EXT_CASES)])
def test_extension_builder(ix, data, metas, name, args):
    assert ix.program_id == TOKEN_2022_PROGRAM_ID
    assert ix.data == data
    assert flags(ix) == [(pk, bool(s), bool(w)) for pk, s, w in metas]
    got_name, got_args, _ = decoded(ix)
    assert (got_name, got_args) == (name, args)


def test_extension_instructions_decode_only_under_token_2022():
    ix = T.pause(mint=A, authority=B)
    assert decode_instruction(TOKEN_PROGRAM_ID, ix.data, 2).name is None


# --------------------------------------------------------------------------- #
# ExtensionType + sizes
# --------------------------------------------------------------------------- #
def test_extension_type_values():
    # spot checks against interface/src/extension/mod.rs (declaration order)
    assert (E.TransferFeeConfig, E.TransferFeeAmount, E.DefaultAccountState) == (1, 2, 6)
    assert (E.MemoTransfer, E.CpiGuard, E.MetadataPointer, E.TokenMetadata) == (8, 11, 18, 19)
    assert (E.Pausable, E.PausableAccount) == (26, 27)
    assert [int(e) for e in E] == list(range(28))


def test_mint_and_account_len():
    assert T.mint_len() == 82 and T.account_len() == 165
    # base 165 + type byte + TLV(4 + value)
    assert T.mint_len([E.TransferFeeConfig, E.DefaultAccountState]) == 165 + 1 + 112 + 5
    assert T.mint_len([E.MetadataPointer, E.MetadataPointer]) == 165 + 1 + 68   # deduped
    assert T.account_len([E.ImmutableOwner]) == 170
    assert T.account_len([E.TransferFeeAmount, E.ImmutableOwner]) == 182
    assert T.account_len([E.CpiGuard, E.MemoTransfer]) == 176


def test_len_pads_away_from_multisig_size():
    # MintCloseAuthority(36) + PermanentDelegate(36) + TransferFeeConfig(112)
    # + NonTransferable(4) = 188 TLV bytes -> 354, one short of a multisig.
    assert T.mint_len([E.MintCloseAuthority, E.PermanentDelegate, E.TransferFeeConfig,
                       E.NonTransferable]) == 354
    # A total of exactly 355 (a multisig's length) gets 2 bytes of padding
    # (`adjust_len_for_multisig`).
    from wake_sol_spl.token_2022 import _account_len
    assert _account_len(82, [355 - 166]) == 357


def test_len_rejects_wrong_side_and_variable_length():
    with pytest.raises(ValueError, match="not a mint extension"):
        T.mint_len([E.CpiGuard])
    with pytest.raises(ValueError, match="not a token account extension"):
        T.account_len([E.TransferFeeConfig])
    with pytest.raises(ValueError, match="variable-length"):
        T.mint_len([E.TokenMetadata])
