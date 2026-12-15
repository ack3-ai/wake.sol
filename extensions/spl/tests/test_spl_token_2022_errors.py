"""Token-2022's own error codes (20 and up), each triggered against the
Token-2022 program LiteSVM preloads (program@v10.0.0) and matched by type.

The CPI-guard errors need a program that calls Token-2022 through CPI:
`extensions/spl/programs/native-cpi-forwarder` (build it with
`cd extensions/spl/programs/native-cpi-forwarder && cargo build-sbf`; those tests
skip without it). Codes reachable only through confidential transfers, scaled UI
amounts or interest-bearing mints are covered by the catalog tests in
`test_spl_errors.py`.
"""

from pathlib import Path

import pytest

from wake_sol import (
    Account,
    AccountMeta,
    AuthorityType,
    Instruction,
    Pubkey,
    Token,
    TokenError,
    must_fail,
    svm,
)
from wake_sol_spl import ExtensionType as E, Token2022

T = Token2022
DEC = 6

FORWARDER_SO = (Path(__file__).parent.parent
                / "programs/native-cpi-forwarder/target/deploy/native_cpi_forwarder.so")
FORWARDER = Pubkey(bytes([0xF0] * 32))
needs_forwarder = pytest.mark.skipif(
    not FORWARDER_SO.exists(),
    reason="native-cpi-forwarder build missing (run: cd extensions/spl/programs/native-cpi-forwarder "
           "&& cargo build-sbf)")


def funded():
    acc = Account.new()
    svm.airdrop(acc, 10**10)
    return acc


def make_mint(admin, extensions=(), *setup, decimals=DEC):
    """A Token-2022 mint sized for `extensions`; each of `setup` is called with
    the mint and returns the extension's init instruction."""
    mint = Account.new()
    n = T.mint_len(extensions)
    admin.tx(svm.system.create_account(svm.minimum_balance_for_rent_exemption(n), n,
                                       T.program_id, from_=admin, to=mint),
             *(f(mint) for f in setup),
             T.initialize_mint2(decimals, admin, admin, mint=mint))
    return mint


def open_ata(admin, owner, mint, amount=0):
    admin.tx(T.create_ata(admin, owner, mint))
    ata = Account(T.ata_address(owner, mint))
    if amount:
        admin.tx(T.mint_to_checked(amount, DEC, mint=mint, account=ata, authority=admin))
    return ata


def fee_mint(admin, bps=100, max_fee=10**9):
    return make_mint(admin, [E.TransferFeeConfig],
                     lambda m: T.initialize_transfer_fee_config(admin, admin, bps, max_fee,
                                                                mint=m))


def via_cpi(ix: Instruction) -> Instruction:
    """`ix`, re-sent to its program by the forwarder through CPI."""
    metas = [AccountMeta(ix.program_id, False, False)] + list(ix.accounts)
    return Instruction(FORWARDER, metas, ix.data)


# --------------------------------------------------------------------------- #
# transfer fee
# --------------------------------------------------------------------------- #
def test_transfer_fee_exceeds_maximum():
    admin = funded()
    with must_fail(Token2022.TransferFeeExceedsMaximum) as e:
        fee_mint(admin, bps=10_001)
    assert e.value.code == 30


def test_mint_required_for_transfer():
    admin, alice, bob = funded(), funded(), funded()
    mint = fee_mint(admin)
    a, b = open_ata(admin, alice, mint, 1_000), open_ata(admin, bob, mint)
    with must_fail(Token2022.MintRequiredForTransfer):
        alice.tx(T.transfer(10, source=a, destination=b, authority=alice))


def test_fee_mismatch():
    admin, alice, bob = funded(), funded(), funded()
    mint = fee_mint(admin, bps=100)
    a, b = open_ata(admin, alice, mint, 1_000), open_ata(admin, bob, mint)
    with must_fail(Token2022.FeeMismatch):
        alice.tx(T.transfer_checked_with_fee(1_000, DEC, 1, source=a, mint=mint, destination=b,
                                             authority=alice))   # real fee is 10
    alice.tx(T.transfer_checked_with_fee(1_000, DEC, 10, source=a, mint=mint, destination=b,
                                         authority=alice))


def test_account_has_withheld_transfer_fees():
    admin, alice, bob = funded(), funded(), funded()
    mint = fee_mint(admin, bps=100)
    a, b = open_ata(admin, alice, mint, 1_000), open_ata(admin, bob, mint)
    alice.tx(T.transfer_checked(1_000, DEC, source=a, mint=mint, destination=b, authority=alice))
    bob.tx(T.transfer_checked(990, DEC, source=b, mint=mint, destination=a, authority=bob))
    with must_fail(Token2022.AccountHasWithheldTransferFees):
        bob.tx(T.close_account(account=b, destination=bob, owner=bob))


def test_no_authority_exists():
    admin = funded()
    mint = make_mint(admin, [E.TransferFeeConfig],
                     lambda m: T.initialize_transfer_fee_config(None, None, 10, 100, mint=m))
    with must_fail(Token2022.NoAuthorityExists):
        admin.tx(T.set_transfer_fee(20, 100, mint=mint, authority=admin))


# --------------------------------------------------------------------------- #
# account extensions
# --------------------------------------------------------------------------- #
def test_no_memo():
    admin, alice, bob = funded(), funded(), funded()
    mint = make_mint(admin)
    a, b = open_ata(admin, alice, mint, 1_000), open_ata(admin, bob, mint)
    bob.tx(T.reallocate([E.MemoTransfer], account=b, payer=bob, owner=bob),
           T.enable_required_memo_transfers(account=b, owner=bob))
    with must_fail(Token2022.NoMemo) as e:
        alice.tx(T.transfer_checked(1, DEC, source=a, mint=mint, destination=b, authority=alice))
    assert e.value.code == 36


def test_immutable_owner():
    admin, alice = funded(), funded()
    mint = make_mint(admin)
    a = open_ata(admin, alice, mint)   # Token-2022 ATAs carry ImmutableOwner
    with must_fail(Token2022.ImmutableOwner):
        alice.tx(T.set_authority(AuthorityType.AccountOwner, Pubkey(9), account=a,
                                 authority=alice))


def test_non_transferable():
    admin, alice, bob = funded(), funded(), funded()
    mint = make_mint(admin, [E.NonTransferable],
                     lambda m: T.initialize_non_transferable_mint(mint=m))
    a, b = open_ata(admin, alice, mint, 100), open_ata(admin, bob, mint)
    with must_fail(Token2022.NonTransferable):
        alice.tx(T.transfer_checked(1, DEC, source=a, mint=mint, destination=b, authority=alice))


# --------------------------------------------------------------------------- #
# mint extensions
# --------------------------------------------------------------------------- #
def test_mint_paused():
    admin, alice, bob = funded(), funded(), funded()
    mint = make_mint(admin, [E.Pausable], lambda m: T.initialize_pausable_config(admin, mint=m))
    a, b = open_ata(admin, alice, mint, 100), open_ata(admin, bob, mint)
    admin.tx(T.pause(mint=mint, authority=admin))
    with must_fail(Token2022.MintPaused) as e:
        alice.tx(T.transfer_checked(1, DEC, source=a, mint=mint, destination=b, authority=alice))
    assert e.value.code == 67
    admin.tx(T.resume(mint=mint, authority=admin))
    alice.tx(T.transfer_checked(2, DEC, source=a, mint=mint, destination=b, authority=alice))


def test_mint_has_supply():
    admin, alice = funded(), funded()
    mint = make_mint(admin, [E.MintCloseAuthority],
                     lambda m: T.initialize_mint_close_authority(admin, mint=m))
    open_ata(admin, alice, mint, 5)
    with must_fail(Token2022.MintHasSupply):
        admin.tx(T.close_account(account=mint, destination=admin, owner=admin))


def test_extension_type_mismatch():
    admin = funded()
    mint = make_mint(admin)
    # GetAccountDataSize (tag 21, decode-only) accepts token-account extensions only
    get_size = Instruction(T.program_id, [AccountMeta(mint, False, False)],
                           bytes([21]) + int(E.TransferFeeConfig).to_bytes(2, "little"))
    with must_fail(Token2022.ExtensionTypeMismatch):
        admin.tx(get_size)


# --------------------------------------------------------------------------- #
# CPI guard (through the forwarder program)
# --------------------------------------------------------------------------- #
@pytest.fixture
def guarded():
    """alice's guarded account `a` with 1000 tokens, bob's account `b`."""
    svm.add_program_from_file(FORWARDER, str(FORWARDER_SO))
    admin, alice, bob = funded(), funded(), funded()
    mint = make_mint(admin)
    a, b = open_ata(admin, alice, mint, 1_000), open_ata(admin, bob, mint)
    alice.tx(T.reallocate([E.CpiGuard], account=a, payer=alice, owner=alice),
             T.enable_cpi_guard(account=a, owner=alice))
    return admin, alice, bob, mint, a, b


@needs_forwarder
def test_cpi_guard_transfer_blocked(guarded):
    admin, alice, bob, mint, a, b = guarded
    ix = T.transfer_checked(1, DEC, source=a, mint=mint, destination=b, authority=alice)
    with must_fail(Token2022.CpiGuardTransferBlocked) as e:
        alice.tx(via_cpi(ix))
    assert e.value.code == 42
    alice.tx(ix)   # a direct, non-CPI transfer is still allowed


@needs_forwarder
def test_cpi_guard_burn_blocked(guarded):
    admin, alice, bob, mint, a, b = guarded
    with must_fail(Token2022.CpiGuardBurnBlocked):
        alice.tx(via_cpi(T.burn_checked(1, DEC, account=a, mint=mint, authority=alice)))


@needs_forwarder
def test_cpi_guard_approve_blocked(guarded):
    admin, alice, bob, mint, a, b = guarded
    with must_fail(Token2022.CpiGuardApproveBlocked):
        alice.tx(via_cpi(T.approve(1, source=a, delegate=bob, authority=alice)))


@needs_forwarder
def test_cpi_guard_close_account_blocked(guarded):
    admin, alice, bob, mint, a, b = guarded
    alice.tx(T.burn_checked(1_000, DEC, account=a, mint=mint, authority=alice))
    with must_fail(Token2022.CpiGuardCloseAccountBlocked):
        alice.tx(via_cpi(T.close_account(account=a, destination=bob, owner=alice)))


@needs_forwarder
def test_cpi_guard_set_authority_blocked(guarded):
    admin, alice, bob, mint, a, b = guarded
    with must_fail(Token2022.CpiGuardSetAuthorityBlocked):
        alice.tx(via_cpi(T.set_authority(AuthorityType.CloseAccount, bob, account=a,
                                         authority=alice)))


@needs_forwarder
def test_cpi_guard_settings_locked(guarded):
    admin, alice, bob, mint, a, b = guarded
    with must_fail(Token2022.CpiGuardSettingsLocked):
        alice.tx(via_cpi(T.disable_cpi_guard(account=a, owner=alice)))


def test_cpi_guard_owner_change_blocked():
    admin, alice = funded(), funded()
    mint = make_mint(admin)
    acct = Account.new()   # not an ATA, so the owner is mutable
    n = T.account_len([E.CpiGuard])
    alice.tx(svm.system.create_account(svm.minimum_balance_for_rent_exemption(n), n,
                                       T.program_id, from_=alice, to=acct),
             T.initialize_account3(alice, account=acct, mint=mint),
             T.enable_cpi_guard(account=acct, owner=alice))
    with must_fail(Token2022.CpiGuardOwnerChangeBlocked):
        alice.tx(T.set_authority(AuthorityType.AccountOwner, Pubkey(9), account=acct,
                                 authority=alice))


# --------------------------------------------------------------------------- #
# classic codes come out of Token-2022 as Token-2022's own classes
# --------------------------------------------------------------------------- #
def test_shared_codes_from_token_2022():
    admin, alice, bob = funded(), funded(), funded()
    mint = make_mint(admin)
    a, b = open_ata(admin, alice, mint, 5), open_ata(admin, bob, mint)
    with must_fail(Token2022.InsufficientFunds):
        alice.tx(T.transfer_checked(6, DEC, source=a, mint=mint, destination=b, authority=alice))
    admin.tx(T.freeze_account(account=a, mint=mint, authority=admin))
    with must_fail(Token2022.AccountFrozen):
        alice.tx(T.transfer_checked(1, DEC, source=a, mint=mint, destination=b, authority=alice))
    svm.expire_blockhash()   # the same freeze again would otherwise be AlreadyProcessed
    with must_fail(Token2022.InvalidState):
        admin.tx(T.freeze_account(account=a, mint=mint, authority=admin))
