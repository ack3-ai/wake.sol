"""Behaviour of the token builders against LiteSVM's preloaded SPL Token and
Token-2022 (program@v10.0.0), read back through `svm.token_account` /
`svm.token_mint`; plus `svm.deal_token`, `Account.named` and the token
address constants.

Every base-builder test is parametrized over both programs, so code written
against `svm.token` runs unchanged against `svm.token_2022`.
"""

import base64
import hashlib
import json
import struct

import pytest

from wake_sol import (
    Account,
    AccountMeta,
    AccountState,
    AuthorityType,
    ExtensionType as E,
    Instruction,
    LiteSVM,
    MEMO_PROGRAM_ID,
    MetadataPointer,
    NATIVE_MINT,
    NATIVE_MINT_2022,
    Pubkey,
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    TokenAccount,
    TokenError,
    TokenMetadata,
    TokenMint,
    TransferFee,
    TransferFeeConfig,
    must_fail,
    random,
    svm,
)

T22 = svm.token_2022
DEC = 6
BOTH = pytest.mark.parametrize("tok", [svm.token, svm.token_2022], ids=["token", "token_2022"])


def funded():
    acc = Account.new()
    svm.airdrop(acc, 10**10)
    return acc


def make_mint(tok, admin, extensions=(), *setup, decimals=DEC, freeze=True):
    """A mint of `tok`'s program, sized for `extensions`; each of `setup` is
    called with the mint and returns that extension's init instruction."""
    mint = Account.new()
    n = T22.mint_len(extensions) if extensions else 82
    admin.tx(svm.system.create_account(svm.minimum_balance_for_rent_exemption(n), n,
                                       tok.program_id, from_=admin, to=mint),
             *(f(mint) for f in setup),
             tok.initialize_mint2(decimals, admin, admin if freeze else None, mint=mint))
    return mint


def open_ata(tok, admin, owner, mint, amount=0):
    admin.tx(tok.create_ata(admin, owner, mint))
    ata = Account(tok.ata_address(owner, mint))
    if amount:
        admin.tx(tok.mint_to(amount, mint=mint, account=ata, authority=admin))
    return ata


# --------------------------------------------------------------------------- #
# base builders + readers, both programs
# --------------------------------------------------------------------------- #
@BOTH
def test_mint_and_account_readers(tok):
    admin, alice = funded(), funded()
    mint = make_mint(tok, admin)
    m = svm.token_mint(mint)
    assert isinstance(m, TokenMint)
    assert (m.program_id, m.supply, m.decimals, m.is_initialized) == (tok.program_id, 0, DEC, True)
    assert m.mint_authority == admin.pubkey and m.freeze_authority == admin.pubkey
    assert m.extensions == {} and m.transfer_fee_config is None

    a = open_ata(tok, admin, alice, mint, 500)
    acct = svm.token_account(a)
    assert isinstance(acct, TokenAccount)
    assert (acct.mint, acct.owner, acct.amount) == (mint.pubkey, alice.pubkey, 500)
    assert acct.state == AccountState.Initialized and not acct.frozen
    assert acct.delegate is None and acct.is_native is None and acct.close_authority is None
    assert svm.token_mint(mint).supply == 500
    # Token-2022 ATAs carry ImmutableOwner; classic ones have no extensions
    assert acct.immutable_owner == (tok is T22)


@BOTH
def test_mint_to_and_burn(tok):
    admin, alice = funded(), funded()
    mint = make_mint(tok, admin)
    a = open_ata(tok, admin, alice, mint)
    admin.tx(tok.mint_to(70, mint=mint, account=a, authority=admin))
    alice.tx(tok.burn(20, account=a, mint=mint, authority=alice))
    assert svm.token_account(a).amount == 50
    assert svm.token_mint(mint).supply == 50


@BOTH
def test_freeze_and_thaw(tok):
    admin, alice, bob = funded(), funded(), funded()
    mint = make_mint(tok, admin)
    a, b = open_ata(tok, admin, alice, mint, 10), open_ata(tok, admin, bob, mint)
    admin.tx(tok.freeze_account(account=a, mint=mint, authority=admin))
    assert svm.token_account(a).frozen
    with must_fail(tok.AccountFrozen):
        alice.tx(tok.transfer_checked(1, DEC, source=a, mint=mint, destination=b,
                                      authority=alice))
    admin.tx(tok.thaw_account(account=a, mint=mint, authority=admin))
    assert svm.token_account(a).state == AccountState.Initialized


@BOTH
def test_errors_match_only_the_raising_program(tok):
    # The same InsufficientFunds (code 1), raised on chain by each program,
    # matches that program's class and TokenError, never the other program's.
    other = T22 if tok is svm.token else svm.token
    admin, alice, bob = funded(), funded(), funded()
    mint = make_mint(tok, admin)
    a, b = open_ata(tok, admin, alice, mint, 5), open_ata(tok, admin, bob, mint)

    def overdraw(n):
        alice.tx(tok.transfer_checked(n, DEC, source=a, mint=mint, destination=b,
                                      authority=alice))

    with must_fail(tok.InsufficientFunds) as e:
        overdraw(6)
    assert e.value is not None
    assert type(e.value) is tok.InsufficientFunds and e.value.code == 1
    with must_fail(tok.Error):
        overdraw(7)
    with must_fail(TokenError):
        overdraw(8)
    # the other program's class does not match: must_fail re-raises the error
    with pytest.raises(tok.InsufficientFunds):
        with must_fail(other.InsufficientFunds):
            overdraw(9)
    with pytest.raises(tok.InsufficientFunds):
        with must_fail(other.Error):
            overdraw(10)
    with must_fail(1):               # a bare code still matches either program
        overdraw(11)


@BOTH
def test_approve_checked_and_delegate_spend(tok):
    admin, alice, bob = funded(), funded(), funded()
    mint = make_mint(tok, admin)
    a, b = open_ata(tok, admin, alice, mint, 100), open_ata(tok, admin, bob, mint)
    alice.tx(tok.approve_checked(30, DEC, source=a, mint=mint, delegate=bob, authority=alice))
    acct = svm.token_account(a)
    assert acct.delegate == bob.pubkey and acct.delegated_amount == 30
    bob.tx(tok.transfer_checked(30, DEC, source=a, mint=mint, destination=b, authority=bob))
    assert svm.token_account(a).delegated_amount == 0
    assert svm.token_account(b).amount == 30


@BOTH
def test_set_authority(tok):
    admin, alice, newbie = funded(), funded(), funded()
    mint = make_mint(tok, admin)
    admin.tx(tok.set_authority(AuthorityType.MintTokens, newbie, account=mint, authority=admin))
    admin.tx(tok.set_authority(AuthorityType.FreezeAccount, None, account=mint, authority=admin))
    m = svm.token_mint(mint)
    assert m.mint_authority == newbie.pubkey and m.freeze_authority is None
    a = open_ata(tok, admin, alice, mint)
    alice.tx(tok.set_authority(AuthorityType.CloseAccount, newbie, account=a, authority=alice))
    assert svm.token_account(a).close_authority == newbie.pubkey


@BOTH
def test_create_ata_idempotent(tok):
    admin, alice = funded(), funded()
    mint = make_mint(tok, admin)
    admin.tx(tok.create_ata_idempotent(admin, alice, mint))
    svm.expire_blockhash()
    admin.tx(tok.create_ata_idempotent(admin, alice, mint))   # exists: no-op
    assert svm.token_account(tok.ata_address(alice, mint)).owner == alice.pubkey


@BOTH
def test_initialize_immutable_owner(tok):
    admin, alice = funded(), funded()
    mint = make_mint(tok, admin)
    acct = Account.new()
    n = T22.account_len([E.ImmutableOwner]) if tok is T22 else 165
    alice.tx(svm.system.create_account(svm.minimum_balance_for_rent_exemption(n), n,
                                       tok.program_id, from_=alice, to=acct),
             tok.initialize_immutable_owner(account=acct),
             tok.initialize_account3(alice, account=acct, mint=mint))
    assert svm.token_account(acct).immutable_owner == (tok is T22)


@pytest.mark.parametrize("tok, native", [(svm.token, NATIVE_MINT),
                                         (svm.token_2022, NATIVE_MINT_2022)],
                         ids=["token", "token_2022"])
def test_sync_native(tok, native):
    alice = funded()
    # Neither native mint is preloaded. Token-2022 creates its own with
    # CreateNativeMint (tag 31); classic Token's is written directly.
    if tok is T22:
        alice.tx(Instruction(T22.program_id, [AccountMeta(alice, True, True),
                                              AccountMeta(native, False, True),
                                              AccountMeta(Pubkey(0), False, False)],
                             bytes([31])))
    else:
        mint = bytearray(82)
        mint[44], mint[45] = 9, 1   # decimals, is_initialized; no authorities, no supply
        svm.set_account(native, lamports=10**9, data=bytes(mint), owner=tok.program_id)
    alice.tx(tok.create_ata(alice, alice, native))
    wsol = Account(tok.ata_address(alice, native))
    assert svm.token_account(wsol).amount == 0
    rent = svm.token_account(wsol).is_native
    assert rent == wsol.lamports
    wsol.lamports = wsol.lamports + 5_000
    alice.tx(tok.sync_native(account=wsol))
    assert svm.token_account(wsol).amount == 5_000


# --------------------------------------------------------------------------- #
# Token-2022 extensions, read back
# --------------------------------------------------------------------------- #
def fee_mint(admin, bps=250, max_fee=5_000):
    return make_mint(T22, admin, [E.TransferFeeConfig],
                     lambda m: T22.initialize_transfer_fee_config(admin, admin, bps, max_fee,
                                                                  mint=m))


def test_transfer_fee_withheld_harvest_and_withdraw():
    admin, alice, bob = funded(), funded(), funded()
    mint = fee_mint(admin, bps=250, max_fee=5_000)
    cfg = svm.token_mint(mint).transfer_fee_config
    assert cfg.newer_transfer_fee == TransferFee(0, 5_000, 250)
    assert cfg.transfer_fee_config_authority == admin.pubkey
    a, b = open_ata(T22, admin, alice, mint, 10**6), open_ata(T22, admin, bob, mint)
    assert svm.token_account(b).withheld_amount == 0
    assert E.TransferFeeAmount in svm.token_account(b).extensions

    total_fee = 0
    for amount in (1, 39, 40, 41, 12_345, 400_000):   # ceil, then capped at 5_000
        fee = cfg.fee(amount)
        alice.tx(T22.transfer_checked_with_fee(amount, DEC, fee, source=a, mint=mint,
                                               destination=b, authority=alice))
        total_fee += fee
    assert [cfg.fee(x) for x in (1, 39, 40, 41, 400_000)] == [1, 1, 1, 2, 5_000]
    acct = svm.token_account(b)
    assert acct.withheld_amount == total_fee
    assert acct.amount == 1 + 39 + 40 + 41 + 12_345 + 400_000 - total_fee

    alice.tx(T22.harvest_withheld_tokens_to_mint(mint=mint, sources=[b]))
    assert svm.token_account(b).withheld_amount == 0
    assert svm.token_mint(mint).transfer_fee_config.withheld_amount == total_fee
    treasury = open_ata(T22, admin, admin, mint)
    admin.tx(T22.withdraw_withheld_tokens_from_mint(mint=mint, destination=treasury,
                                                    authority=admin))
    assert svm.token_account(treasury).amount == total_fee
    assert svm.token_mint(mint).transfer_fee_config.withheld_amount == 0


def test_withdraw_withheld_from_accounts():
    admin, alice, bob = funded(), funded(), funded()
    mint = fee_mint(admin, bps=100)
    a, b = open_ata(T22, admin, alice, mint, 10_000), open_ata(T22, admin, bob, mint)
    alice.tx(T22.transfer_checked(10_000, DEC, source=a, mint=mint, destination=b,
                                  authority=alice))
    treasury = open_ata(T22, admin, admin, mint)
    admin.tx(T22.withdraw_withheld_tokens_from_accounts(mint=mint, destination=treasury,
                                                        authority=admin, sources=[b]))
    assert svm.token_account(treasury).amount == 100
    assert svm.token_account(b).withheld_amount == 0


def test_transfer_fee_changes_across_epochs():
    admin, alice, bob = funded(), funded(), funded()
    mint = fee_mint(admin, bps=100, max_fee=10**9)
    a, b = open_ata(T22, admin, alice, mint, 10**6), open_ata(T22, admin, bob, mint)
    admin.tx(T22.set_transfer_fee(500, 10**9, mint=mint, authority=admin))
    cfg = svm.token_mint(mint).transfer_fee_config
    epoch = svm.clock.epoch
    assert cfg.older_transfer_fee.basis_points == 100
    assert cfg.newer_transfer_fee == TransferFee(epoch + 2, 10**9, 500)
    assert cfg.fee(10_000) == 100                       # still the older fee now
    assert cfg.fee(10_000, epoch=epoch + 2) == 500

    alice.tx(T22.transfer_checked(10_000, DEC, source=a, mint=mint, destination=b,
                                  authority=alice))
    assert svm.token_account(b).withheld_amount == 100

    svm.set_clock(epoch=epoch + 2)
    assert cfg.fee(20_000) == 1_000                     # default epoch follows the clock
    alice.tx(T22.transfer_checked(20_000, DEC, source=a, mint=mint, destination=b,
                                  authority=alice))
    assert svm.token_account(b).withheld_amount == 100 + 1_000


def test_default_account_state():
    admin, alice = funded(), funded()
    mint = make_mint(T22, admin, [E.DefaultAccountState],
                     lambda m: T22.initialize_default_account_state(AccountState.Frozen, mint=m))
    assert svm.token_mint(mint).default_account_state == AccountState.Frozen
    assert svm.token_account(open_ata(T22, admin, alice, mint)).frozen
    admin.tx(T22.update_default_account_state(AccountState.Initialized, mint=mint,
                                              freeze_authority=admin))
    assert svm.token_mint(mint).default_account_state == AccountState.Initialized
    assert not svm.token_account(open_ata(T22, admin, funded(), mint)).frozen


def test_cpi_guard_and_memo_transfer_toggle():
    admin, alice, bob = funded(), funded(), funded()
    mint = make_mint(T22, admin)
    a, b = open_ata(T22, admin, alice, mint, 100), open_ata(T22, admin, bob, mint)
    bob.tx(T22.reallocate([E.CpiGuard, E.MemoTransfer], account=b, payer=bob, owner=bob))
    assert len(b.data) == T22.account_len([E.ImmutableOwner, E.CpiGuard, E.MemoTransfer])
    acct = svm.token_account(b)
    assert not acct.cpi_guard and not acct.memo_required

    bob.tx(T22.enable_cpi_guard(account=b, owner=bob),
           T22.enable_required_memo_transfers(account=b, owner=bob))
    acct = svm.token_account(b)
    assert acct.cpi_guard and acct.memo_required

    with must_fail(T22.NoMemo):
        alice.tx(T22.transfer_checked(1, DEC, source=a, mint=mint, destination=b,
                                      authority=alice))
    memo = Instruction(MEMO_PROGRAM_ID, [AccountMeta(alice, True, False)], b"hi")
    alice.tx(memo, T22.transfer_checked(2, DEC, source=a, mint=mint, destination=b,
                                        authority=alice))
    assert svm.token_account(b).amount == 2

    bob.tx(T22.disable_cpi_guard(account=b, owner=bob),
           T22.disable_required_memo_transfers(account=b, owner=bob))
    acct = svm.token_account(b)
    assert not acct.cpi_guard and not acct.memo_required


def test_pausable():
    admin, alice, bob = funded(), funded(), funded()
    mint = make_mint(T22, admin, [E.Pausable],
                     lambda m: T22.initialize_pausable_config(admin, mint=m))
    m = svm.token_mint(mint)
    assert m.paused is False and m.pause_authority == admin.pubkey
    admin.tx(T22.pause(mint=mint, authority=admin))
    assert svm.token_mint(mint).paused is True
    admin.tx(T22.resume(mint=mint, authority=admin))
    assert svm.token_mint(mint).paused is False
    assert svm.token_mint(make_mint(T22, admin)).paused is None   # no extension


def test_mint_close_authority_permanent_delegate_non_transferable():
    admin, alice, bob, boss = funded(), funded(), funded(), funded()
    exts = [E.MintCloseAuthority, E.PermanentDelegate, E.NonTransferable]
    mint = make_mint(T22, admin, exts,
                     lambda m: T22.initialize_mint_close_authority(admin, mint=m),
                     lambda m: T22.initialize_permanent_delegate(boss, mint=m),
                     lambda m: T22.initialize_non_transferable_mint(mint=m))
    m = svm.token_mint(mint)
    assert m.mint_close_authority == admin.pubkey and m.permanent_delegate == boss.pubkey
    assert m.non_transferable
    a = open_ata(T22, admin, alice, mint, 10)
    assert svm.token_account(a).non_transferable
    # the permanent delegate may burn from any account
    boss.tx(T22.burn_checked(10, DEC, account=a, mint=mint, authority=boss))
    admin.tx(T22.close_account(account=mint, destination=admin, owner=admin))
    assert not mint.exists


def test_metadata_pointer_and_token_metadata():
    admin = funded()
    mint = Account.new()
    n = T22.mint_len([E.MetadataPointer])
    name, symbol, uri = "Wake Token", "WAKE", "https://example.com/wake.json"
    meta_len = 4 + 64 + sum(4 + len(s) for s in (name, symbol, uri)) + 4
    lamports = svm.minimum_balance_for_rent_exemption(n + meta_len)
    # spl-token-metadata-interface `Initialize`: sha256 namespace discriminator
    disc = hashlib.sha256(b"spl_token_metadata_interface:initialize_account").digest()[:8]
    borsh = b"".join(struct.pack("<I", len(s)) + s.encode() for s in (name, symbol, uri))
    init_metadata = Instruction(T22.program_id, [
        AccountMeta(mint, False, True), AccountMeta(admin, False, False),
        AccountMeta(mint, False, False), AccountMeta(admin, True, False)], disc + borsh)
    admin.tx(svm.system.create_account(lamports, n, T22.program_id, from_=admin, to=mint),
             T22.initialize_metadata_pointer(admin, mint, mint=mint),
             T22.initialize_mint2(DEC, admin, None, mint=mint),
             init_metadata)
    m = svm.token_mint(mint)
    assert m.metadata_pointer.authority == admin.pubkey
    assert m.metadata_pointer.metadata_address == mint.pubkey
    md = m.metadata
    assert (md.name, md.symbol, md.uri) == (name, symbol, uri)
    assert md.update_authority == admin.pubkey and md.mint == mint.pubkey
    assert md.additional_metadata == ()
    assert set(m.extensions) == {E.MetadataPointer, E.TokenMetadata}


def test_raw_extension_bytes_for_uncommon_extensions():
    admin = funded()
    mint = make_mint(T22, admin, [E.MintCloseAuthority],
                     lambda m: T22.initialize_mint_close_authority(admin, mint=m))
    assert svm.token_mint(mint).extensions[E.MintCloseAuthority] == bytes(admin.pubkey)


def test_mint_len_is_what_token_2022_accepts():
    admin = funded()
    # the 354-byte combination from test_token_builders, accepted by the program
    exts = [E.MintCloseAuthority, E.PermanentDelegate, E.TransferFeeConfig, E.NonTransferable]
    mint = make_mint(T22, admin, exts,
                     lambda m: T22.initialize_mint_close_authority(admin, mint=m),
                     lambda m: T22.initialize_permanent_delegate(admin, mint=m),
                     lambda m: T22.initialize_transfer_fee_config(admin, admin, 1, 1, mint=m),
                     lambda m: T22.initialize_non_transferable_mint(mint=m))
    assert len(mint.data) == T22.mint_len(exts) == 354
    assert set(svm.token_mint(mint).extensions) == set(exts)


# --------------------------------------------------------------------------- #
# every typed field, from hand-built bytes
# --------------------------------------------------------------------------- #
# The readers build their results without the dataclasses' __init__ (it is the
# slow part of a read). Each case writes raw state with every typed field set
# to a non-default value, then compares the result with the object the real
# constructor builds, field by field and as a whole.
def _pk(n):
    return Pubkey(bytes([n]) * 32)


def _coption(pk):
    return (b"\x01\x00\x00\x00" + bytes(pk)) if pk else bytes(36)


def _mint_base(authority, supply, decimals, freeze):
    return _coption(authority) + struct.pack("<QB?", supply, decimals, True) + _coption(freeze)


def _account_base(mint, owner, amount, delegate, state, native, delegated, close):
    native_tag = (b"\x01\x00\x00\x00" + struct.pack("<Q", native)) if native is not None \
        else bytes(12)
    return (bytes(mint) + bytes(owner) + struct.pack("<Q", amount) + _coption(delegate)
            + bytes([state]) + native_tag + struct.pack("<Q", delegated) + _coption(close))


def _with_tlv(base, account_type, entries):
    out = base.ljust(165, b"\x00") + bytes([account_type])
    for t, value in entries:
        out += struct.pack("<HH", int(t), len(value)) + value
    return out


def _put(owner, data):
    acc = Account.new()
    svm.set_account(acc, lamports=10**9, data=data, owner=owner)
    return acc


def _borsh(*strings):
    return b"".join(struct.pack("<I", len(s)) + s.encode() for s in strings)


def _check_exact(got, expected):
    """`got` (a reader result) equals the real constructor's object, has exactly
    the declared fields, and so do its nested dataclasses."""
    import dataclasses
    for f in dataclasses.fields(expected):
        assert getattr(got, f.name) == getattr(expected, f.name), f.name
        value = getattr(got, f.name)
        if dataclasses.is_dataclass(value):
            _check_exact(value, getattr(expected, f.name))
    assert set(vars(got)) == {f.name for f in dataclasses.fields(expected)}
    assert type(got) is type(expected)
    assert got == expected and repr(got) == repr(expected)


@pytest.mark.parametrize("program", [TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID],
                         ids=["token", "token_2022"])
def test_reader_base_fields_exact(program):
    mint = _put(program, _mint_base(_pk(1), 123_456, 9, _pk(2)))
    _check_exact(svm.token_mint(mint), TokenMint(
        address=mint.pubkey, program_id=program, mint_authority=_pk(1), supply=123_456,
        decimals=9, is_initialized=True, freeze_authority=_pk(2), extensions={}))
    acct = _put(program, _account_base(_pk(3), _pk(4), 77, _pk(5), 2, 2_039_280, 11, _pk(6)))
    got = svm.token_account(acct)
    _check_exact(got, TokenAccount(
        address=acct.pubkey, program_id=program, mint=_pk(3), owner=_pk(4), amount=77,
        delegate=_pk(5), state=AccountState.Frozen, is_native=2_039_280,
        delegated_amount=11, close_authority=_pk(6), extensions={}))
    assert got.frozen and type(got.state) is AccountState
    # the None side of every optional
    bare = _put(program, _mint_base(None, 0, 0, None))
    assert svm.token_mint(bare).mint_authority is None
    assert svm.token_mint(bare).freeze_authority is None
    plain = _put(program, _account_base(_pk(3), _pk(4), 0, None, 1, None, 0, None))
    got = svm.token_account(plain)
    assert (got.delegate, got.is_native, got.close_authority) == (None, None, None)
    assert got.state is AccountState.Initialized
    with pytest.raises(ValueError):   # an account-state byte no enum value names
        svm.token_account(_put(program, _account_base(_pk(3), _pk(4), 0, None, 3, None, 0,
                                                      None)))


def test_reader_extension_fields_exact():
    fee_cfg = (bytes(_pk(7)) + bytes(32) + struct.pack("<Q", 55)
               + struct.pack("<QQH", 3, 1_000, 25) + struct.pack("<QQH", 9, 5_000, 300))
    metadata = (bytes(_pk(8)) + bytes(_pk(9)) + _borsh("Name", "SYM", "https://u")
                + struct.pack("<I", 2) + _borsh("k1", "v1", "k2", "v2"))
    mint_tlv = [(E.TransferFeeConfig, fee_cfg), (E.MintCloseAuthority, bytes(_pk(10))),
                (E.DefaultAccountState, b"\x02"), (E.NonTransferable, b""),
                (E.PermanentDelegate, bytes(_pk(11))),
                (E.MetadataPointer, bytes(_pk(12)) + bytes(32)),
                (E.TokenMetadata, metadata), (E.Pausable, bytes(_pk(13)) + b"\x01")]
    mint = _put(TOKEN_2022_PROGRAM_ID,
                _with_tlv(_mint_base(_pk(1), 500, 6, None), 1, mint_tlv))
    got = svm.token_mint(mint)
    _check_exact(got, TokenMint(
        address=mint.pubkey, program_id=TOKEN_2022_PROGRAM_ID, mint_authority=_pk(1),
        supply=500, decimals=6, is_initialized=True, freeze_authority=None,
        extensions=dict(mint_tlv),
        transfer_fee_config=TransferFeeConfig(_pk(7), None, 55, TransferFee(3, 1_000, 25),
                                              TransferFee(9, 5_000, 300), svm),
        mint_close_authority=_pk(10), permanent_delegate=_pk(11),
        default_account_state=AccountState.Frozen, paused=True, pause_authority=_pk(13),
        metadata_pointer=MetadataPointer(_pk(12), None),
        metadata=TokenMetadata(_pk(8), _pk(9), "Name", "SYM", "https://u",
                               (("k1", "v1"), ("k2", "v2"))),
        non_transferable=True))
    assert list(got.extensions) == [t for t, _ in mint_tlv]          # account order
    assert all(type(k) is E for k in got.extensions)
    assert type(got.default_account_state) is AccountState
    # the fee config still reads the SVM's epoch
    cfg = got.transfer_fee_config
    assert cfg is not None
    assert cfg.epoch_fee(9).basis_points == 300
    assert cfg.fee(10_000) in (25, 300)

    acct_tlv = [(E.ImmutableOwner, b""), (E.TransferFeeAmount, struct.pack("<Q", 42)),
                (E.MemoTransfer, b"\x01"), (E.CpiGuard, b"\x01"),
                (E.NonTransferableAccount, b""), (200, b"\xaa\xbb")]   # 200: unknown id
    acct = _put(TOKEN_2022_PROGRAM_ID, _with_tlv(
        _account_base(_pk(3), _pk(4), 8, None, 1, None, 0, None), 2, acct_tlv))
    got = svm.token_account(acct)
    _check_exact(got, TokenAccount(
        address=acct.pubkey, program_id=TOKEN_2022_PROGRAM_ID, mint=_pk(3), owner=_pk(4),
        amount=8, delegate=None, state=AccountState.Initialized, is_native=None,
        delegated_amount=0, close_authority=None, extensions=dict(acct_tlv),
        withheld_amount=42, cpi_guard=True, memo_required=True, immutable_owner=True,
        non_transferable=True))
    assert type(list(got.extensions)[-1]) is int   # an unknown id stays a bare int
    # TLV padding (type 0) ends the entries
    padded = _put(TOKEN_2022_PROGRAM_ID, _with_tlv(
        _account_base(_pk(3), _pk(4), 8, None, 1, None, 0, None), 2,
        [(E.ImmutableOwner, b"")]) + bytes(8))
    assert svm.token_account(padded).extensions == {E.ImmutableOwner: b""}


# --------------------------------------------------------------------------- #
# reader errors
# --------------------------------------------------------------------------- #
def test_readers_reject_non_token_accounts():
    alice = funded()
    with pytest.raises(ValueError, match="not by SPL Token or Token-2022"):
        svm.token_account(alice)
    with pytest.raises(ValueError, match="no account"):
        svm.token_mint(Account.new())
    admin = funded()
    mint = make_mint(svm.token, admin)
    with pytest.raises(ValueError, match="not a token account"):
        svm.token_account(mint)
    a = open_ata(T22, admin, alice, make_mint(T22, admin))
    with pytest.raises(ValueError, match="not a mint"):
        svm.token_mint(a)


# --------------------------------------------------------------------------- #
# deal_token
# --------------------------------------------------------------------------- #
@BOTH
def test_deal_token_creates_ata_and_adjusts_supply(tok):
    admin, alice = funded(), Account.new()   # alice has no lamports at all
    mint = make_mint(tok, admin)
    ata = svm.deal_token(alice, mint, 1_000)
    assert ata.pubkey == tok.ata_address(alice, mint)
    acct = svm.token_account(ata)
    assert (acct.owner, acct.amount) == (alice.pubkey, 1_000)
    assert svm.token_mint(mint).supply == 1_000
    assert svm.deal_token(alice, mint, 400) == ata                # exists: rewrite in place
    assert svm.token_account(ata).amount == 400
    assert svm.token_mint(mint).supply == 400
    svm.deal_token(alice, mint, 50, adjust_supply=False)
    assert svm.token_mint(mint).supply == 400                     # left alone
    assert alice.lamports == 0                                    # alice paid nothing


def test_deal_token_keeps_token_2022_extensions():
    admin, alice, bob = funded(), funded(), funded()
    mint = fee_mint(admin, bps=100)
    a = open_ata(T22, admin, alice, mint, 10_000)
    b = svm.deal_token(bob, mint, 0)                    # missing ATA: real instruction
    assert {E.ImmutableOwner, E.TransferFeeAmount} <= set(svm.token_account(b).extensions)
    alice.tx(T22.transfer_checked(10_000, DEC, source=a, mint=mint, destination=b,
                                  authority=alice))
    assert svm.token_account(b).withheld_amount == 100
    supply = svm.token_mint(mint).supply

    svm.deal_token(bob, mint, 77)
    acct = svm.token_account(b)
    assert acct.amount == 77 and acct.withheld_amount == 100      # extension untouched
    assert svm.token_mint(mint).supply == supply - 9_900 + 77
    # still a working account
    bob.tx(T22.transfer_checked(77, DEC, source=b, mint=mint, destination=a, authority=bob))


def test_deal_token_rejects_native_mint():
    with pytest.raises(NotImplementedError, match="native"):
        svm.deal_token(Account.new(), NATIVE_MINT, 1)


def test_deal_token_does_not_draw_from_random():
    admin = funded()
    mint = make_mint(svm.token, admin)
    owner = Account(Pubkey(77))
    state = random.getstate()
    svm.deal_token(owner, mint, 5)
    assert random.getstate() == state


def test_deal_token_on_fork(tmp_path):
    """A mainnet-style classic mint, read from an offline fork snapshot."""
    mint, owner = Pubkey(bytes([7] * 32)), Pubkey(bytes([8] * 32))
    data = bytearray(82)
    data[0:4] = (1).to_bytes(4, "little")
    data[4:36] = bytes([9] * 32)                       # mint authority held elsewhere
    data[36:44] = (5_000).to_bytes(8, "little")        # supply
    data[44], data[45] = DEC, 1
    cache = tmp_path / "fork-cache"
    cache.mkdir()

    def seed(pk, **obj):
        (cache / f"{pk}.json").write_text(json.dumps(obj))

    seed(mint, lamports=10**7, owner=str(TOKEN_PROGRAM_ID), executable=False, rent_epoch=0,
         data=base64.b64encode(bytes(data)).decode())
    for absent in (owner, svm.token.ata_address(owner, mint),
                   Account.named("wake_sol.deal_token.payer").pubkey):
        seed(absent, absent=True)
    forked = LiteSVM()
    forked.fork(cache=str(cache), offline=True)
    ata = forked.deal_token(owner, mint, 1_234)
    assert forked.token_account(ata).amount == 1_234
    assert forked.token_mint(mint).supply == 5_000 + 1_234


# --------------------------------------------------------------------------- #
# Account.named + constants
# --------------------------------------------------------------------------- #
def test_account_named_is_stable_and_leaves_random_alone():
    state = random.getstate()
    a = Account.named("alice")
    assert random.getstate() == state
    assert Account.named("alice").pubkey == a.pubkey
    assert Account.named("bob").pubkey != a.pubkey
    assert a.label == "alice" and a.can_sign
    # derived from the name alone: the same address in every process and run
    assert str(a.pubkey) == str(Account.named("alice", svm=LiteSVM()).pubkey)


def test_account_named_airdrops():
    whale = Account.named("whale", 5 * 10**9)
    assert whale.lamports == 5 * 10**9
    whale.tx(svm.system.transfer(10**6, from_=whale, to=Account.new()))   # can sign


def test_constants():
    assert MEMO_PROGRAM_ID == Pubkey("MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr")
    assert NATIVE_MINT == Pubkey("So11111111111111111111111111111111111111112")
    assert NATIVE_MINT_2022 == Pubkey("9pan9bMn5HatX4EJdBwg9VgCa7Uz5HL8N1m5D3NdXejP")
    assert Account(MEMO_PROGRAM_ID).executable                    # preloaded by LiteSVM
    assert TOKEN_2022_PROGRAM_ID == T22.program_id
