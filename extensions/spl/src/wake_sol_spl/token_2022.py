"""Token-2022 — Python builder + decoder for the extension instructions.

:class:`Token2022` subclasses the core's :class:`wake_sol.Token` and only
swaps ``program_id``: every base builder (and ``ata_address`` / ``create_ata``)
is inherited unchanged and targets Token-2022. On top it adds the extension
builders a test commonly sends, :class:`ExtensionType`, and the pure size
helpers :meth:`Token2022.mint_len` / :meth:`Token2022.account_len`.

Every layout, tag and size here is taken from token-2022 program@v10.0.0 (the
build LiteSVM preloads): ``interface/src/instruction.rs``,
``interface/src/extension/*/instruction.rs`` and
``interface/src/extension/mod.rs``. Extension instructions are a 1-byte
``TokenInstruction`` tag followed by a 1-byte sub-instruction, so each
registers a 2-byte discriminator.

Importing this module registers Token-2022's decoder (the base set plus the
extension instructions) and its error catalog with the core.
"""

from __future__ import annotations

import struct
from enum import IntEnum
from typing import Iterable, Optional, Sequence

from wake_sol import (
    SYSTEM_PROGRAM_ID,
    TOKEN_2022_PROGRAM_ID,
    AccountSlot,
    AccountState,
    Instruction,
    InstructionMeta,
    MetaLike,
    Pubkey,
    Serialization,
    Token,
    as_meta,
    build_interface_from_module,
    build_metas,
    instruction,
    pubkey,
    slot,
    u8,
    u16,
    u64,
)
from wake_sol.ext import register_errors, register_program, token_base_interface

TOKEN_2022_PROGRAM = str(TOKEN_2022_PROGRAM_ID)
SYSTEM_PROGRAM = SYSTEM_PROGRAM_ID


def _pk(x) -> bytes:
    return Pubkey(x).to_bytes()


def _opt_pk(x) -> bytes:
    """``COption<Pubkey>`` in instruction data: a 1-byte tag, then the key if present."""
    return b"\x01" + _pk(x) if x is not None else b"\x00"


def _none(_d: bytes) -> dict:
    return {}


# --------------------------------------------------------------------------- #
# ExtensionType + sizes (interface/src/extension/mod.rs)
# --------------------------------------------------------------------------- #
class ExtensionType(IntEnum):
    """Token-2022's ``ExtensionType`` (the u16 type tag of each TLV entry)."""

    Uninitialized = 0
    TransferFeeConfig = 1
    TransferFeeAmount = 2
    MintCloseAuthority = 3
    ConfidentialTransferMint = 4
    ConfidentialTransferAccount = 5
    DefaultAccountState = 6
    ImmutableOwner = 7
    MemoTransfer = 8
    NonTransferable = 9
    InterestBearingConfig = 10
    CpiGuard = 11
    PermanentDelegate = 12
    NonTransferableAccount = 13
    TransferHook = 14
    TransferHookAccount = 15
    ConfidentialTransferFeeConfig = 16
    ConfidentialTransferFeeAmount = 17
    MetadataPointer = 18
    TokenMetadata = 19
    GroupPointer = 20
    TokenGroup = 21
    GroupMemberPointer = 22
    TokenGroupMember = 23
    ConfidentialMintBurn = 24
    ScaledUiAmount = 25
    Pausable = 26
    PausableAccount = 27


_E = ExtensionType

#: Packed value length of each fixed-size extension (``try_get_type_len``).
#: ``TokenMetadata`` is variable-length and deliberately absent.
EXTENSION_LEN: dict[ExtensionType, int] = {
    _E.Uninitialized: 0,
    _E.TransferFeeConfig: 108,             # 2 x OptionalNonZeroPubkey, u64, 2 x TransferFee(18)
    _E.TransferFeeAmount: 8,
    _E.MintCloseAuthority: 32,
    _E.ConfidentialTransferMint: 65,       # pubkey, bool, ElGamal pubkey
    _E.ConfidentialTransferAccount: 295,
    _E.DefaultAccountState: 1,
    _E.ImmutableOwner: 0,
    _E.MemoTransfer: 1,
    _E.NonTransferable: 0,
    _E.InterestBearingConfig: 52,
    _E.CpiGuard: 1,
    _E.PermanentDelegate: 32,
    _E.NonTransferableAccount: 0,
    _E.TransferHook: 64,
    _E.TransferHookAccount: 1,
    _E.ConfidentialTransferFeeConfig: 129,
    _E.ConfidentialTransferFeeAmount: 64,
    _E.MetadataPointer: 64,
    _E.GroupPointer: 64,
    _E.TokenGroup: 80,
    _E.GroupMemberPointer: 64,
    _E.TokenGroupMember: 72,
    _E.ConfidentialMintBurn: 196,
    _E.ScaledUiAmount: 56,
    _E.Pausable: 33,
    _E.PausableAccount: 0,
}

#: Extensions that live on a token account (``get_account_type`` -> Account);
#: every other non-zero type lives on a mint.
ACCOUNT_EXTENSIONS = frozenset({
    _E.ImmutableOwner, _E.TransferFeeAmount, _E.ConfidentialTransferAccount,
    _E.MemoTransfer, _E.NonTransferableAccount, _E.TransferHookAccount, _E.CpiGuard,
    _E.ConfidentialTransferFeeAmount, _E.PausableAccount,
})

MINT_BASE_LEN = 82
ACCOUNT_BASE_LEN = 165
_MULTISIG_LEN = 355


def _tlv_len(extensions: Iterable[ExtensionType], want_account: bool, what: str) -> list[int]:
    seen: list[ExtensionType] = []
    for raw in extensions:
        ext = ExtensionType(raw)
        if ext not in seen:
            seen.append(ext)
    lens = []
    for ext in seen:
        if ext is _E.TokenMetadata:
            raise ValueError(
                "TokenMetadata is variable-length: size the mint for the fixed "
                "extensions and fund it with enough lamports for the metadata; "
                "Token-2022 reallocates the account when the metadata is written")
        if ext is _E.Uninitialized:
            raise ValueError("ExtensionType.Uninitialized is padding, not an extension")
        if (ext in ACCOUNT_EXTENSIONS) != want_account:
            raise ValueError(f"{ext.name} is not a {what} extension")
        lens.append(4 + EXTENSION_LEN[ext])        # u16 type + u16 length + value
    return lens


def _account_len(base: int, lens: list[int]) -> int:
    """``try_calculate_account_len``: the base state when there are no
    extensions, else base account + account-type byte + TLV entries, with two
    bytes of padding if the result would collide with a multisig's length."""
    if not lens:
        return base
    total = ACCOUNT_BASE_LEN + 1 + sum(lens)
    return total + 2 if total == _MULTISIG_LEN else total


# --------------------------------------------------------------------------- #
# decode closures for the extension instructions
# --------------------------------------------------------------------------- #
def _opt_pk_at(d: bytes, i: int) -> tuple[Optional[Pubkey], int]:
    if d[i] == 1:
        return Pubkey(bytes(d[i + 1:i + 33])), i + 33
    return None, i + 1


def _nonzero_pk(raw: bytes) -> Optional[Pubkey]:
    return Pubkey(bytes(raw)) if any(raw) else None


def _init_transfer_fee_config(d: bytes) -> dict:
    cfg, i = _opt_pk_at(d, 0)
    wd, i = _opt_pk_at(d, i)
    bps, max_fee = struct.unpack_from("<HQ", d, i)
    return {"transfer_fee_config_authority": cfg, "withdraw_withheld_authority": wd,
            "transfer_fee_basis_points": bps, "maximum_fee": max_fee}


def _set_transfer_fee(d: bytes) -> dict:
    bps, max_fee = struct.unpack_from("<HQ", d, 0)
    return {"transfer_fee_basis_points": bps, "maximum_fee": max_fee}


def _transfer_checked_with_fee(d: bytes) -> dict:
    amount, decimals, fee = struct.unpack_from("<QBQ", d, 0)
    return {"amount": amount, "decimals": decimals, "fee": fee}


def _num_token_accounts(d: bytes) -> dict:
    return {"num_token_accounts": d[0]}


def _state(d: bytes) -> dict:
    return {"state": AccountState(d[0]) if d[0] <= 2 else d[0]}


def _authority(d: bytes) -> dict:
    return {"authority": Pubkey(bytes(d[0:32]))}


def _close_authority(d: bytes) -> dict:
    return {"close_authority": _opt_pk_at(d, 0)[0]}


def _delegate(d: bytes) -> dict:
    return {"delegate": Pubkey(bytes(d[0:32]))}


def _metadata_pointer(d: bytes) -> dict:
    return {"authority": _nonzero_pk(d[0:32]), "metadata_address": _nonzero_pk(d[32:64])}


def _extension_types(d: bytes) -> dict:
    return {"extension_types": [ExtensionType(t) if t in _E._value2member_map_ else t
                                for (t,) in struct.iter_unpack("<H", bytes(d))]}


# --------------------------------------------------------------------------- #
# builder
# --------------------------------------------------------------------------- #
class Token2022(Token):
    """Builder namespace for Token-2022 instructions.

    Inherits every :class:`Token` builder, sending to Token-2022, and adds the
    extension builders. Pure: nothing here reads chain state. Read mints and
    token accounts with :func:`wake_sol_spl.token_mint` / :func:`wake_sol_spl.token_account`."""

    program_id = Pubkey(TOKEN_2022_PROGRAM)

    # ---- errors ----
    # The program's error codes, one class each, and ``Error`` (catch it to match
    # any of them). Generated by ``wake_sol._gen.errors_catalog`` — do not edit.
    # >>>GEN:errors>>>
    from ._errors import (
        Error as Error,
        NotRentExempt as NotRentExempt,
        InsufficientFunds as InsufficientFunds,
        InvalidMint as InvalidMint,
        MintMismatch as MintMismatch,
        OwnerMismatch as OwnerMismatch,
        FixedSupply as FixedSupply,
        AlreadyInUse as AlreadyInUse,
        InvalidNumberOfProvidedSigners as InvalidNumberOfProvidedSigners,
        InvalidNumberOfRequiredSigners as InvalidNumberOfRequiredSigners,
        UninitializedState as UninitializedState,
        NativeNotSupported as NativeNotSupported,
        NonNativeHasBalance as NonNativeHasBalance,
        InvalidInstruction as InvalidInstruction,
        InvalidState as InvalidState,
        Overflow as Overflow,
        AuthorityTypeNotSupported as AuthorityTypeNotSupported,
        MintCannotFreeze as MintCannotFreeze,
        AccountFrozen as AccountFrozen,
        MintDecimalsMismatch as MintDecimalsMismatch,
        NonNativeNotSupported as NonNativeNotSupported,
        ExtensionTypeMismatch as ExtensionTypeMismatch,
        ExtensionBaseMismatch as ExtensionBaseMismatch,
        ExtensionAlreadyInitialized as ExtensionAlreadyInitialized,
        ConfidentialTransferAccountHasBalance as ConfidentialTransferAccountHasBalance,
        ConfidentialTransferAccountNotApproved as ConfidentialTransferAccountNotApproved,
        ConfidentialTransferDepositsAndTransfersDisabled as ConfidentialTransferDepositsAndTransfersDisabled,
        ConfidentialTransferElGamalPubkeyMismatch as ConfidentialTransferElGamalPubkeyMismatch,
        ConfidentialTransferBalanceMismatch as ConfidentialTransferBalanceMismatch,
        MintHasSupply as MintHasSupply,
        NoAuthorityExists as NoAuthorityExists,
        TransferFeeExceedsMaximum as TransferFeeExceedsMaximum,
        MintRequiredForTransfer as MintRequiredForTransfer,
        FeeMismatch as FeeMismatch,
        FeeParametersMismatch as FeeParametersMismatch,
        ImmutableOwner as ImmutableOwner,
        AccountHasWithheldTransferFees as AccountHasWithheldTransferFees,
        NoMemo as NoMemo,
        NonTransferable as NonTransferable,
        NonTransferableNeedsImmutableOwnership as NonTransferableNeedsImmutableOwnership,
        MaximumPendingBalanceCreditCounterExceeded as MaximumPendingBalanceCreditCounterExceeded,
        MaximumDepositAmountExceeded as MaximumDepositAmountExceeded,
        CpiGuardSettingsLocked as CpiGuardSettingsLocked,
        CpiGuardTransferBlocked as CpiGuardTransferBlocked,
        CpiGuardBurnBlocked as CpiGuardBurnBlocked,
        CpiGuardCloseAccountBlocked as CpiGuardCloseAccountBlocked,
        CpiGuardApproveBlocked as CpiGuardApproveBlocked,
        CpiGuardSetAuthorityBlocked as CpiGuardSetAuthorityBlocked,
        CpiGuardOwnerChangeBlocked as CpiGuardOwnerChangeBlocked,
        ExtensionNotFound as ExtensionNotFound,
        NonConfidentialTransfersDisabled as NonConfidentialTransfersDisabled,
        ConfidentialTransferFeeAccountHasWithheldFee as ConfidentialTransferFeeAccountHasWithheldFee,
        InvalidExtensionCombination as InvalidExtensionCombination,
        InvalidLengthForAlloc as InvalidLengthForAlloc,
        AccountDecryption as AccountDecryption,
        ProofGeneration as ProofGeneration,
        InvalidProofInstructionOffset as InvalidProofInstructionOffset,
        HarvestToMintDisabled as HarvestToMintDisabled,
        SplitProofContextStateAccountsNotSupported as SplitProofContextStateAccountsNotSupported,
        NotEnoughProofContextStateAccounts as NotEnoughProofContextStateAccounts,
        MalformedCiphertext as MalformedCiphertext,
        CiphertextArithmeticFailed as CiphertextArithmeticFailed,
        PedersenCommitmentMismatch as PedersenCommitmentMismatch,
        RangeProofLengthMismatch as RangeProofLengthMismatch,
        IllegalBitLength as IllegalBitLength,
        FeeCalculation as FeeCalculation,
        IllegalMintBurnConversion as IllegalMintBurnConversion,
        InvalidScale as InvalidScale,
        MintPaused as MintPaused,
        PendingBalanceNonZero as PendingBalanceNonZero,
    )
    # <<<GEN:errors<<<

    # ---- sizes ----
    @classmethod
    def mint_len(cls, extensions: Iterable[ExtensionType] = ()) -> int:
        """Data length of a mint carrying the fixed-size ``extensions`` (82 with
        none). Pass it to ``system.create_account`` before initializing them."""
        return _account_len(MINT_BASE_LEN, _tlv_len(extensions, False, "mint"))

    @classmethod
    def account_len(cls, extensions: Iterable[ExtensionType] = ()) -> int:
        """Data length of a token account carrying ``extensions`` (165 with none)."""
        return _account_len(ACCOUNT_BASE_LEN, _tlv_len(extensions, True, "token account"))

    # ---- transfer fee (tag 26) ----
    @classmethod
    @instruction(InstructionMeta(
        name="initialize_transfer_fee_config", discriminator=b"\x1a\x00",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),),
    ))
    def initialize_transfer_fee_config(cls, transfer_fee_config_authority: Optional[pubkey],
                                       withdraw_withheld_authority: Optional[pubkey],
                                       transfer_fee_basis_points: u16, maximum_fee: u64, *,
                                       mint: MetaLike,
                                       remaining_accounts: Sequence[MetaLike] = ()
                                       ) -> Instruction:
        """Set a new mint's transfer fee. Send before ``initialize_mint2``."""
        data = (b"\x1a\x00" + _opt_pk(transfer_fee_config_authority)
                + _opt_pk(withdraw_withheld_authority)
                + struct.pack("<HQ", transfer_fee_basis_points, maximum_fee))
        metas = build_metas(cls.program_id, slot(mint, False, True, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="transfer_checked_with_fee", discriminator=b"\x1a\x01",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("source", is_writable=True), AccountSlot("mint"),
                  AccountSlot("destination", is_writable=True),
                  AccountSlot("authority", is_signer=True)),
    ))
    def transfer_checked_with_fee(cls, amount: u64, decimals: u8, fee: u64, *,
                                  source: MetaLike, mint: MetaLike, destination: MetaLike,
                                  authority: MetaLike,
                                  remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        """``transfer_checked`` that also asserts the fee Token-2022 will withhold."""
        data = b"\x1a\x01" + struct.pack("<QBQ", amount, decimals, fee)
        metas = build_metas(cls.program_id,
                            slot(source, False, True, False),
                            slot(mint, False, False, False),
                            slot(destination, False, True, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="withdraw_withheld_tokens_from_mint", discriminator=b"\x1a\x02",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),
                  AccountSlot("destination", is_writable=True),
                  AccountSlot("authority", is_signer=True)),
    ))
    def withdraw_withheld_tokens_from_mint(cls, *, mint: MetaLike, destination: MetaLike,
                                           authority: MetaLike,
                                           remaining_accounts: Sequence[MetaLike] = ()
                                           ) -> Instruction:
        """Move the fees harvested into the mint to ``destination``."""
        metas = build_metas(cls.program_id,
                            slot(mint, False, True, False),
                            slot(destination, False, True, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, b"\x1a\x02")

    @classmethod
    @instruction(InstructionMeta(
        name="withdraw_withheld_tokens_from_accounts", discriminator=b"\x1a\x03",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("mint"), AccountSlot("destination", is_writable=True),
                  AccountSlot("authority", is_signer=True)),
    ))
    def withdraw_withheld_tokens_from_accounts(cls, *, mint: MetaLike, destination: MetaLike,
                                               authority: MetaLike,
                                               sources: Sequence[MetaLike]) -> Instruction:
        """Move the fees withheld in ``sources`` straight to ``destination``.
        ``authority`` must be a single signer (no multisig)."""
        sources = list(sources)
        data = b"\x1a\x03" + bytes([len(sources)])
        metas = build_metas(cls.program_id,
                            slot(mint, False, False, False),
                            slot(destination, False, True, False),
                            slot(authority, True, False, False))
        metas += build_metas(cls.program_id, *(slot(s, False, True, False) for s in sources))
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="harvest_withheld_tokens_to_mint", discriminator=b"\x1a\x04",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),),
    ))
    def harvest_withheld_tokens_to_mint(cls, *, mint: MetaLike,
                                        sources: Sequence[MetaLike]) -> Instruction:
        """Move the fees withheld in ``sources`` into the mint. Permissionless."""
        metas = build_metas(cls.program_id, slot(mint, False, True, False))
        metas += build_metas(cls.program_id, *(slot(s, False, True, False) for s in sources))
        return Instruction(cls.program_id, metas, b"\x1a\x04")

    @classmethod
    @instruction(InstructionMeta(
        name="set_transfer_fee", discriminator=b"\x1a\x05", serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),
                  AccountSlot("authority", is_signer=True)),
    ))
    def set_transfer_fee(cls, transfer_fee_basis_points: u16, maximum_fee: u64, *,
                         mint: MetaLike, authority: MetaLike,
                         remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        """Schedule a new transfer fee. It takes effect two epochs later."""
        data = b"\x1a\x05" + struct.pack("<HQ", transfer_fee_basis_points, maximum_fee)
        metas = build_metas(cls.program_id,
                            slot(mint, False, True, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    # ---- default account state (tag 28) ----
    @classmethod
    @instruction(InstructionMeta(
        name="initialize_default_account_state", discriminator=b"\x1c\x00",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),),
    ))
    def initialize_default_account_state(cls, state: u8, *, mint: MetaLike,
                                         remaining_accounts: Sequence[MetaLike] = ()
                                         ) -> Instruction:
        """Set the :class:`AccountState` new token accounts start in. Send before
        ``initialize_mint2``."""
        metas = build_metas(cls.program_id, slot(mint, False, True, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, b"\x1c\x00" + bytes([int(state)]))

    @classmethod
    @instruction(InstructionMeta(
        name="update_default_account_state", discriminator=b"\x1c\x01",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),
                  AccountSlot("freeze_authority", is_signer=True)),
    ))
    def update_default_account_state(cls, state: u8, *, mint: MetaLike,
                                     freeze_authority: MetaLike,
                                     remaining_accounts: Sequence[MetaLike] = ()
                                     ) -> Instruction:
        metas = build_metas(cls.program_id,
                            slot(mint, False, True, False),
                            slot(freeze_authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, b"\x1c\x01" + bytes([int(state)]))

    # ---- reallocate (tag 29) ----
    @classmethod
    @instruction(InstructionMeta(
        name="reallocate", discriminator=b"\x1d", serialization=Serialization.PACK,
        accounts=(AccountSlot("account", is_writable=True),
                  AccountSlot("payer", is_signer=True, is_writable=True),
                  AccountSlot("system_program"),
                  AccountSlot("owner", is_signer=True)),
    ))
    def reallocate(cls, extension_types: list[u16], *, account: MetaLike, payer: MetaLike,
                   owner: MetaLike, system_program: MetaLike = SYSTEM_PROGRAM,
                   remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        """Grow a token account so it can hold ``extension_types`` (e.g.
        ``[ExtensionType.CpiGuard]``); ``payer`` covers the extra rent."""
        data = b"\x1d" + b"".join(struct.pack("<H", int(t)) for t in extension_types)
        metas = build_metas(cls.program_id,
                            slot(account, False, True, False),
                            slot(payer, True, True, False),
                            slot(system_program, False, False, False),
                            slot(owner, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    # ---- memo transfer (tag 30). Wire: Enable = 0, Disable = 1. ----
    @classmethod
    @instruction(InstructionMeta(
        name="enable_required_memo_transfers", discriminator=b"\x1e\x00",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("account", is_writable=True),
                  AccountSlot("owner", is_signer=True)),
    ))
    def enable_required_memo_transfers(cls, *, account: MetaLike, owner: MetaLike,
                                       remaining_accounts: Sequence[MetaLike] = ()
                                       ) -> Instruction:
        """Require a Memo instruction before every incoming transfer. The account
        must have room for ``ExtensionType.MemoTransfer`` (see :meth:`reallocate`)."""
        return cls._account_toggle(b"\x1e\x00", account, owner, remaining_accounts)

    @classmethod
    @instruction(InstructionMeta(
        name="disable_required_memo_transfers", discriminator=b"\x1e\x01",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("account", is_writable=True),
                  AccountSlot("owner", is_signer=True)),
    ))
    def disable_required_memo_transfers(cls, *, account: MetaLike, owner: MetaLike,
                                        remaining_accounts: Sequence[MetaLike] = ()
                                        ) -> Instruction:
        return cls._account_toggle(b"\x1e\x01", account, owner, remaining_accounts)

    # ---- CPI guard (tag 34). Wire: Enable = 0, Disable = 1. ----
    @classmethod
    @instruction(InstructionMeta(
        name="enable_cpi_guard", discriminator=b"\x22\x00", serialization=Serialization.PACK,
        accounts=(AccountSlot("account", is_writable=True),
                  AccountSlot("owner", is_signer=True)),
    ))
    def enable_cpi_guard(cls, *, account: MetaLike, owner: MetaLike,
                         remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        """Block owner-signed transfers, burns, approvals and closes made via CPI.
        The account must have room for ``ExtensionType.CpiGuard`` (see
        :meth:`reallocate`)."""
        return cls._account_toggle(b"\x22\x00", account, owner, remaining_accounts)

    @classmethod
    @instruction(InstructionMeta(
        name="disable_cpi_guard", discriminator=b"\x22\x01", serialization=Serialization.PACK,
        accounts=(AccountSlot("account", is_writable=True),
                  AccountSlot("owner", is_signer=True)),
    ))
    def disable_cpi_guard(cls, *, account: MetaLike, owner: MetaLike,
                          remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        return cls._account_toggle(b"\x22\x01", account, owner, remaining_accounts)

    @classmethod
    def _account_toggle(cls, data: bytes, account, owner, remaining_accounts) -> Instruction:
        metas = build_metas(cls.program_id,
                            slot(account, False, True, False),
                            slot(owner, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    # ---- pausable (tag 44) ----
    @classmethod
    @instruction(InstructionMeta(
        name="initialize_pausable_config", discriminator=b"\x2c\x00",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),),
    ))
    def initialize_pausable_config(cls, authority: pubkey, *, mint: MetaLike,
                                   remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        """Make the mint pausable by ``authority``. Send before ``initialize_mint2``."""
        metas = build_metas(cls.program_id, slot(mint, False, True, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, b"\x2c\x00" + _pk(authority))

    @classmethod
    @instruction(InstructionMeta(
        name="pause", discriminator=b"\x2c\x01", serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),
                  AccountSlot("authority", is_signer=True)),
    ))
    def pause(cls, *, mint: MetaLike, authority: MetaLike,
              remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        """Stop transfers, mints and burns of this token."""
        return cls._mint_authority_ix(b"\x2c\x01", mint, authority, remaining_accounts)

    @classmethod
    @instruction(InstructionMeta(
        name="resume", discriminator=b"\x2c\x02", serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),
                  AccountSlot("authority", is_signer=True)),
    ))
    def resume(cls, *, mint: MetaLike, authority: MetaLike,
               remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        return cls._mint_authority_ix(b"\x2c\x02", mint, authority, remaining_accounts)

    @classmethod
    def _mint_authority_ix(cls, data: bytes, mint, authority, remaining_accounts) -> Instruction:
        metas = build_metas(cls.program_id,
                            slot(mint, False, True, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    # ---- mint set-up extensions (each sent before ``initialize_mint2``) ----
    @classmethod
    @instruction(InstructionMeta(
        name="initialize_mint_close_authority", discriminator=b"\x19",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),),
    ))
    def initialize_mint_close_authority(cls, close_authority: Optional[pubkey], *,
                                        mint: MetaLike,
                                        remaining_accounts: Sequence[MetaLike] = ()
                                        ) -> Instruction:
        metas = build_metas(cls.program_id, slot(mint, False, True, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, b"\x19" + _opt_pk(close_authority))

    @classmethod
    @instruction(InstructionMeta(
        name="initialize_non_transferable_mint", discriminator=b"\x20",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),),
    ))
    def initialize_non_transferable_mint(cls, *, mint: MetaLike,
                                         remaining_accounts: Sequence[MetaLike] = ()
                                         ) -> Instruction:
        metas = build_metas(cls.program_id, slot(mint, False, True, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, b"\x20")

    @classmethod
    @instruction(InstructionMeta(
        name="initialize_permanent_delegate", discriminator=b"\x23",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),),
    ))
    def initialize_permanent_delegate(cls, delegate: pubkey, *, mint: MetaLike,
                                      remaining_accounts: Sequence[MetaLike] = ()
                                      ) -> Instruction:
        """Let ``delegate`` transfer or burn from every account of this mint."""
        metas = build_metas(cls.program_id, slot(mint, False, True, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, b"\x23" + _pk(delegate))

    @classmethod
    @instruction(InstructionMeta(
        name="initialize_metadata_pointer", discriminator=b"\x27\x00",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),),
    ))
    def initialize_metadata_pointer(cls, authority: Optional[pubkey],
                                    metadata_address: Optional[pubkey], *, mint: MetaLike,
                                    remaining_accounts: Sequence[MetaLike] = ()
                                    ) -> Instruction:
        """Point the mint at its metadata (usually the mint itself)."""
        zero = bytes(32)
        data = (b"\x27\x00" + (_pk(authority) if authority is not None else zero)
                + (_pk(metadata_address) if metadata_address is not None else zero))
        metas = build_metas(cls.program_id, slot(mint, False, True, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)


# --------------------------------------------------------------------------- #
# registration: base set + extensions, under the Token-2022 program id
# --------------------------------------------------------------------------- #
_OVERRIDES = {
    "initialize_transfer_fee_config": _init_transfer_fee_config,
    "transfer_checked_with_fee": _transfer_checked_with_fee,
    "withdraw_withheld_tokens_from_mint": _none,
    "withdraw_withheld_tokens_from_accounts": _num_token_accounts,
    "harvest_withheld_tokens_to_mint": _none,
    "set_transfer_fee": _set_transfer_fee,
    "initialize_default_account_state": _state,
    "update_default_account_state": _state,
    "reallocate": _extension_types,
    "enable_required_memo_transfers": _none,
    "disable_required_memo_transfers": _none,
    "enable_cpi_guard": _none,
    "disable_cpi_guard": _none,
    "initialize_pausable_config": _authority,
    "pause": _none,
    "resume": _none,
    "initialize_mint_close_authority": _close_authority,
    "initialize_non_transferable_mint": _none,
    "initialize_permanent_delegate": _delegate,
    "initialize_metadata_pointer": _metadata_pointer,
}

_iface = token_base_interface(TOKEN_2022_PROGRAM, "Token-2022 Program")
_iface.include(build_interface_from_module(__name__, Token2022, TOKEN_2022_PROGRAM,
                                           "Token-2022 Program", decode_overrides=_OVERRIDES))
register_program(_iface)   # replaces the core's base-set-only registration
# Token-2022's codes start at 0 like classic Token's: no fallback to Anchor codes.
register_errors(Token2022.Error, TOKEN_2022_PROGRAM_ID, fallback=False)
