"""Built-in SPL Token / Token-2022 — Python builder + decoder (1-byte tag, packed).

Ported to the unified convention: data args positional, accounts keyword-only.
Token is **not** Borsh (SPL Pack), so each instruction records
``serialization=PACK`` and the hand-written decode closures are supplied as
``decode_overrides``. Wire bytes are unchanged (golden-byte tested). Token-2022
shares the classic base instruction set: ``token_2022.Token2022`` subclasses
:class:`Token` and registers the base set plus its extensions. Layouts follow
token-2022 program@v10.0.0 (``interface/src/instruction.rs``).
"""

from __future__ import annotations

import struct
from enum import IntEnum
from typing import Optional, Sequence

from .._codec import (
    AccountSlot,
    InstructionMeta,
    MetaLike,
    Serialization,
    as_meta,
    build_interface_from_module,
    build_metas,
    instruction,
    pubkey,
    slot,
    u8,
    u64,
)
from .._interface import register
from .._native import AccountMeta, Instruction, Pubkey

TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
ATA_PROGRAM = Pubkey("ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL")
SYSTEM_PROGRAM = Pubkey("11111111111111111111111111111111")


def _pk(x) -> bytes:
    return Pubkey(x).to_bytes()


# --------------------------------------------------------------------------- #
# decode closures (SPL Pack); reused verbatim as decode_overrides
# --------------------------------------------------------------------------- #
def _none(_d: bytes) -> dict:
    return {}


def _amount(d: bytes) -> dict:
    (amount,) = struct.unpack_from("<Q", d, 0)
    return {"amount": amount}


def _amount_decimals(d: bytes) -> dict:
    amount, decimals = struct.unpack_from("<QB", d, 0)
    return {"amount": amount, "decimals": decimals}


def _initialize_mint(d: bytes) -> dict:
    out = {"decimals": d[0], "mint_authority": Pubkey(bytes(d[1:33]))}
    if len(d) > 33 and d[33] == 1:
        out["freeze_authority"] = Pubkey(bytes(d[34:66]))
    else:
        out["freeze_authority"] = None
    return out


def _owner(d: bytes) -> dict:
    return {"owner": Pubkey(bytes(d[0:32]))}


def _set_authority(d: bytes) -> dict:
    new = Pubkey(bytes(d[2:34])) if len(d) > 1 and d[1] == 1 else None
    return {"authority_type": AuthorityType(d[0]) if d[0] in _AUTHORITY_VALUES else d[0],
            "new_authority": new}


def _opt_pk(x) -> bytes:
    """``COption<Pubkey>`` in instruction data: a 1-byte tag, then the key if present."""
    return b"\x01" + _pk(x) if x is not None else b"\x00"


# --------------------------------------------------------------------------- #
# shared enums (values from token-2022 program@v10.0.0 `interface/src`)
# --------------------------------------------------------------------------- #
class AccountState(IntEnum):
    """A token account's ``state`` byte (``state.rs`` ``AccountState``)."""

    Uninitialized = 0
    Initialized = 1
    Frozen = 2


class AuthorityType(IntEnum):
    """``set_authority``'s ``authority_type`` (``instruction.rs`` ``AuthorityType``).
    Classic Token accepts only the first four; the rest are Token-2022 extension
    authorities."""

    MintTokens = 0
    FreezeAccount = 1
    AccountOwner = 2
    CloseAccount = 3
    TransferFeeConfig = 4
    WithheldWithdraw = 5
    CloseMint = 6
    InterestRate = 7
    PermanentDelegate = 8
    ConfidentialTransferMint = 9
    TransferHookProgramId = 10
    ConfidentialTransferFeeConfig = 11
    MetadataPointer = 12
    GroupPointer = 13
    GroupMemberPointer = 14
    ScaledUiAmount = 15
    Pause = 16


_AUTHORITY_VALUES = frozenset(int(a) for a in AuthorityType)


# --------------------------------------------------------------------------- #
# builder (svm.token)
# --------------------------------------------------------------------------- #
class Token:
    """Builder namespace for SPL Token instructions (reached via ``svm.token``).

    Targets classic Token. :class:`~wake_sol.Token2022` (``svm.token_2022``)
    inherits every method unchanged and sends to Token-2022 instead."""

    program_id = Pubkey(TOKEN_PROGRAM)

    # ---- instructions (registered) ----
    @classmethod
    @instruction(InstructionMeta(
        name="initialize_mint2", discriminator=b"\x14", serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),),
    ))
    def initialize_mint2(cls, decimals: u8, mint_authority: pubkey,
                         freeze_authority: Optional[pubkey] = None, *,
                         mint: MetaLike,
                         remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        data = bytes([0x14, decimals]) + _pk(mint_authority)
        data += (b"\x01" + _pk(freeze_authority)) if freeze_authority is not None else b"\x00"
        metas = build_metas(cls.program_id, slot(mint, False, True, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="initialize_account3", discriminator=b"\x12", serialization=Serialization.PACK,
        accounts=(AccountSlot("account", is_writable=True), AccountSlot("mint")),
    ))
    def initialize_account3(cls, owner: pubkey, *, account: MetaLike, mint: MetaLike,
                            remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        data = b"\x12" + _pk(owner)
        metas = build_metas(cls.program_id,
                            slot(account, False, True, False),
                            slot(mint, False, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="transfer_checked", discriminator=b"\x0c", serialization=Serialization.PACK,
        accounts=(AccountSlot("source", is_writable=True), AccountSlot("mint"),
                  AccountSlot("destination", is_writable=True),
                  AccountSlot("authority", is_signer=True)),
    ))
    def transfer_checked(cls, amount: u64, decimals: u8, *,
                         source: MetaLike, mint: MetaLike, destination: MetaLike,
                         authority: MetaLike,
                         remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        data = b"\x0c" + struct.pack("<QB", amount, decimals)
        metas = build_metas(cls.program_id,
                            slot(source, False, True, False),
                            slot(mint, False, False, False),
                            slot(destination, False, True, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="transfer", discriminator=b"\x03", serialization=Serialization.PACK,
        accounts=(AccountSlot("source", is_writable=True),
                  AccountSlot("destination", is_writable=True),
                  AccountSlot("authority", is_signer=True)),
    ))
    def transfer(cls, amount: u64, *, source: MetaLike, destination: MetaLike,
                 authority: MetaLike,
                 remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        data = b"\x03" + struct.pack("<Q", amount)
        metas = build_metas(cls.program_id,
                            slot(source, False, True, False),
                            slot(destination, False, True, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="mint_to_checked", discriminator=b"\x0e", serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),
                  AccountSlot("account", is_writable=True),
                  AccountSlot("authority", is_signer=True)),
    ))
    def mint_to_checked(cls, amount: u64, decimals: u8, *,
                        mint: MetaLike, account: MetaLike, authority: MetaLike,
                        remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        data = b"\x0e" + struct.pack("<QB", amount, decimals)
        metas = build_metas(cls.program_id,
                            slot(mint, False, True, False),
                            slot(account, False, True, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="burn_checked", discriminator=b"\x0f", serialization=Serialization.PACK,
        accounts=(AccountSlot("account", is_writable=True),
                  AccountSlot("mint", is_writable=True),
                  AccountSlot("authority", is_signer=True)),
    ))
    def burn_checked(cls, amount: u64, decimals: u8, *,
                     account: MetaLike, mint: MetaLike, authority: MetaLike,
                     remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        data = b"\x0f" + struct.pack("<QB", amount, decimals)
        metas = build_metas(cls.program_id,
                            slot(account, False, True, False),
                            slot(mint, False, True, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="close_account", discriminator=b"\x09", serialization=Serialization.PACK,
        accounts=(AccountSlot("account", is_writable=True),
                  AccountSlot("destination", is_writable=True),
                  AccountSlot("owner", is_signer=True)),
    ))
    def close_account(cls, *, account: MetaLike, destination: MetaLike, owner: MetaLike,
                      remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        data = b"\x09"
        metas = build_metas(cls.program_id,
                            slot(account, False, True, False),
                            slot(destination, False, True, False),
                            slot(owner, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="approve", discriminator=b"\x04", serialization=Serialization.PACK,
        accounts=(AccountSlot("source", is_writable=True), AccountSlot("delegate"),
                  AccountSlot("authority", is_signer=True)),
    ))
    def approve(cls, amount: u64, *, source: MetaLike, delegate: MetaLike,
                authority: MetaLike,
                remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        data = b"\x04" + struct.pack("<Q", amount)
        metas = build_metas(cls.program_id,
                            slot(source, False, True, False),
                            slot(delegate, False, False, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="revoke", discriminator=b"\x05", serialization=Serialization.PACK,
        accounts=(AccountSlot("source", is_writable=True),
                  AccountSlot("authority", is_signer=True)),
    ))
    def revoke(cls, *, source: MetaLike, authority: MetaLike,
               remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        data = b"\x05"
        metas = build_metas(cls.program_id,
                            slot(source, False, True, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="set_authority", discriminator=b"\x06", serialization=Serialization.PACK,
        accounts=(AccountSlot("account", is_writable=True),
                  AccountSlot("authority", is_signer=True)),
    ))
    def set_authority(cls, authority_type: u8, new_authority: Optional[pubkey], *,
                      account: MetaLike, authority: MetaLike,
                      remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        """Change one authority of a mint or token account. ``authority_type`` is an
        :class:`AuthorityType`; ``new_authority=None`` removes the authority."""
        data = b"\x06" + bytes([int(authority_type)]) + _opt_pk(new_authority)
        metas = build_metas(cls.program_id,
                            slot(account, False, True, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="mint_to", discriminator=b"\x07", serialization=Serialization.PACK,
        accounts=(AccountSlot("mint", is_writable=True),
                  AccountSlot("account", is_writable=True),
                  AccountSlot("authority", is_signer=True)),
    ))
    def mint_to(cls, amount: u64, *, mint: MetaLike, account: MetaLike, authority: MetaLike,
                remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        data = b"\x07" + struct.pack("<Q", amount)
        metas = build_metas(cls.program_id,
                            slot(mint, False, True, False),
                            slot(account, False, True, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="burn", discriminator=b"\x08", serialization=Serialization.PACK,
        accounts=(AccountSlot("account", is_writable=True),
                  AccountSlot("mint", is_writable=True),
                  AccountSlot("authority", is_signer=True)),
    ))
    def burn(cls, amount: u64, *, account: MetaLike, mint: MetaLike, authority: MetaLike,
             remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        data = b"\x08" + struct.pack("<Q", amount)
        metas = build_metas(cls.program_id,
                            slot(account, False, True, False),
                            slot(mint, False, True, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="freeze_account", discriminator=b"\x0a", serialization=Serialization.PACK,
        accounts=(AccountSlot("account", is_writable=True), AccountSlot("mint"),
                  AccountSlot("authority", is_signer=True)),
    ))
    def freeze_account(cls, *, account: MetaLike, mint: MetaLike, authority: MetaLike,
                       remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        """Freeze a token account; ``authority`` is the mint's freeze authority."""
        metas = build_metas(cls.program_id,
                            slot(account, False, True, False),
                            slot(mint, False, False, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, b"\x0a")

    @classmethod
    @instruction(InstructionMeta(
        name="thaw_account", discriminator=b"\x0b", serialization=Serialization.PACK,
        accounts=(AccountSlot("account", is_writable=True), AccountSlot("mint"),
                  AccountSlot("authority", is_signer=True)),
    ))
    def thaw_account(cls, *, account: MetaLike, mint: MetaLike, authority: MetaLike,
                     remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        """Thaw a frozen token account; ``authority`` is the mint's freeze authority."""
        metas = build_metas(cls.program_id,
                            slot(account, False, True, False),
                            slot(mint, False, False, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, b"\x0b")

    @classmethod
    @instruction(InstructionMeta(
        name="approve_checked", discriminator=b"\x0d", serialization=Serialization.PACK,
        accounts=(AccountSlot("source", is_writable=True), AccountSlot("mint"),
                  AccountSlot("delegate"), AccountSlot("authority", is_signer=True)),
    ))
    def approve_checked(cls, amount: u64, decimals: u8, *, source: MetaLike, mint: MetaLike,
                        delegate: MetaLike, authority: MetaLike,
                        remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        data = b"\x0d" + struct.pack("<QB", amount, decimals)
        metas = build_metas(cls.program_id,
                            slot(source, False, True, False),
                            slot(mint, False, False, False),
                            slot(delegate, False, False, False),
                            slot(authority, True, False, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, data)

    @classmethod
    @instruction(InstructionMeta(
        name="sync_native", discriminator=b"\x11", serialization=Serialization.PACK,
        accounts=(AccountSlot("account", is_writable=True),),
    ))
    def sync_native(cls, *, account: MetaLike,
                    remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        """Set a native (wrapped SOL) token account's ``amount`` to its lamports
        above rent exemption."""
        metas = build_metas(cls.program_id, slot(account, False, True, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, b"\x11")

    @classmethod
    @instruction(InstructionMeta(
        name="initialize_immutable_owner", discriminator=b"\x16",
        serialization=Serialization.PACK,
        accounts=(AccountSlot("account", is_writable=True),),
    ))
    def initialize_immutable_owner(cls, *, account: MetaLike,
                                   remaining_accounts: Sequence[MetaLike] = ()) -> Instruction:
        """Mark an uninitialized token account's owner as immutable. Send it before
        ``initialize_account3``."""
        metas = build_metas(cls.program_id, slot(account, False, True, False))
        metas += [as_meta(m) for m in remaining_accounts]
        return Instruction(cls.program_id, metas, b"\x16")

    # ---- ATA convenience (targets the Associated Token Account program) ----
    @classmethod
    def ata_address(cls, owner: MetaLike, mint: MetaLike) -> Pubkey:
        addr, _bump = Pubkey.find_program_address(
            [_pk(owner), _pk(cls.program_id), _pk(mint)], ATA_PROGRAM)
        return addr

    @classmethod
    def create_ata(cls, funder: MetaLike, owner: MetaLike, mint: MetaLike) -> Instruction:
        """Create ``owner``'s associated token account for ``mint``. Fails if it
        already exists; see :meth:`create_ata_idempotent`."""
        return cls._ata_ix(funder, owner, mint, b"\x00")   # ATA Create

    @classmethod
    def create_ata_idempotent(cls, funder: MetaLike, owner: MetaLike,
                              mint: MetaLike) -> Instruction:
        """Like :meth:`create_ata`, but succeeds without change if the account
        already exists with the right owner and mint."""
        return cls._ata_ix(funder, owner, mint, b"\x01")   # ATA CreateIdempotent

    @classmethod
    def _ata_ix(cls, funder, owner, mint, tag: bytes) -> Instruction:
        metas = [
            AccountMeta(funder, True, True),
            AccountMeta(cls.ata_address(owner, mint), False, True),
            AccountMeta(owner, False, False),
            AccountMeta(mint, False, False),
            AccountMeta(SYSTEM_PROGRAM, False, False),
            AccountMeta(cls.program_id, False, False),
        ]
        return Instruction(ATA_PROGRAM, metas, tag)


# --------------------------------------------------------------------------- #
# registration (Token-2022 reuses the base set; see `token_2022`)
# --------------------------------------------------------------------------- #
_OVERRIDES = {
    "initialize_mint2": _initialize_mint,
    "initialize_account3": _owner,
    "transfer_checked": _amount_decimals,
    "transfer": _amount,
    "mint_to_checked": _amount_decimals,
    "burn_checked": _amount_decimals,
    "close_account": _none,
    "approve": _amount,
    "revoke": _none,
    "set_authority": _set_authority,
    "mint_to": _amount,
    "burn": _amount,
    "freeze_account": _none,
    "thaw_account": _none,
    "approve_checked": _amount_decimals,
    "sync_native": _none,
    "initialize_immutable_owner": _none,
}


def base_interface(program_id: str, name: str):
    """The shared base instruction set as an unregistered interface. Classic Token
    registers it as is; ``token_2022`` adds its extension instructions first."""
    iface = build_interface_from_module(__name__, Token, program_id, name,
                                        decode_overrides=_OVERRIDES)
    # decode-only instructions (no builder method)
    iface.add("initialize_mint", b"\x00", ["mint", "rent"], _initialize_mint)
    iface.add("initialize_account", b"\x01", ["account", "mint", "owner", "rent"])
    iface.add("initialize_multisig", b"\x02", ["multisig", "rent"])
    iface.add("initialize_account2", b"\x10", ["account", "mint", "rent"], _owner)
    iface.add("initialize_multisig2", b"\x13", ["multisig"])
    iface.add("get_account_data_size", b"\x15", ["mint"])
    return iface


register(base_interface(TOKEN_PROGRAM, "Token Program"))
# Token-2022's interface (base set + extensions) is registered by `token_2022`.
