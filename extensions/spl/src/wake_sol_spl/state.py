"""Token state readers and the ``deal_token`` cheatcode: ``token_mint(svm, ...)``,
``token_account(svm, ...)`` and ``deal_token(svm, ...)``.

These read or write chain state, so they take the SVM as their first argument,
unlike the pure ``Token`` / ``Token2022`` builders.

Both SPL Token and Token-2022 are supported. The program is detected from the
account's owner. Base state layouts are SPL Pack (``state.rs``): a mint is 82
bytes, a token account 165. A Token-2022 account with extensions pads a mint
to 165 bytes, then has a 1-byte account type at offset 165 and TLV entries
(u16 type, u16 length, value) from 166 (``extension/mod.rs``). Layouts and
values are from token-2022 program@v10.0.0.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from typing import Optional

from wake_sol import (
    NATIVE_MINT,
    NATIVE_MINT_2022,
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    Account,
    AccountState,
    Pubkey,
    Token,
)

from .token_2022 import ACCOUNT_BASE_LEN, MINT_BASE_LEN, ExtensionType, Token2022

_E = ExtensionType
_ACCOUNT_TYPE_MINT, _ACCOUNT_TYPE_ACCOUNT = 1, 2
_AMOUNT = slice(64, 72)   # token account `amount`
_SUPPLY = slice(36, 44)   # mint `supply`


# --------------------------------------------------------------------------- #
# value types
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class TransferFee:
    """One of a mint's two transfer fees (``extension/transfer_fee/mod.rs``)."""

    epoch: int
    """First epoch this fee applies to."""
    maximum_fee: int
    basis_points: int

    def fee(self, amount: int) -> int:
        """Token-2022's ``calculate_fee``: ``ceil(amount * bps / 10_000)``,
        capped at ``maximum_fee``."""
        if self.basis_points == 0 or amount == 0:
            return 0
        return min(-(-amount * self.basis_points // 10_000), self.maximum_fee)


@dataclass(frozen=True)
class TransferFeeConfig:
    """A mint's ``TransferFeeConfig`` extension."""

    transfer_fee_config_authority: Optional[Pubkey]
    withdraw_withheld_authority: Optional[Pubkey]
    withheld_amount: int
    """Fees harvested into the mint and not yet withdrawn."""
    older_transfer_fee: TransferFee
    newer_transfer_fee: TransferFee
    """In force from ``newer_transfer_fee.epoch``."""
    _svm: object = field(default=None, repr=False, compare=False)

    def epoch_fee(self, epoch: Optional[int] = None) -> TransferFee:
        """The fee in force at ``epoch`` (default: the SVM's current epoch),
        chosen as ``get_epoch_fee`` does."""
        if epoch is None:
            epoch = self._svm.clock.epoch
        if epoch >= self.newer_transfer_fee.epoch:
            return self.newer_transfer_fee
        return self.older_transfer_fee

    def fee(self, amount: int, epoch: Optional[int] = None) -> int:
        """The fee Token-2022 withholds from a transfer of ``amount`` at
        ``epoch`` (default: the current epoch)."""
        return self.epoch_fee(epoch).fee(amount)


@dataclass(frozen=True)
class MetadataPointer:
    authority: Optional[Pubkey]
    metadata_address: Optional[Pubkey]


@dataclass(frozen=True)
class TokenMetadata:
    """The ``TokenMetadata`` extension (``spl-token-metadata-interface``)."""

    update_authority: Optional[Pubkey]
    mint: Pubkey
    name: str
    symbol: str
    uri: str
    additional_metadata: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class TokenMint:
    """A decoded mint (``token_mint``). Extension fields are ``None`` when
    the mint does not carry that extension; ``extensions`` holds the raw value
    bytes of every extension present."""

    address: Pubkey
    program_id: Pubkey
    mint_authority: Optional[Pubkey]
    supply: int
    decimals: int
    is_initialized: bool
    freeze_authority: Optional[Pubkey]
    extensions: dict = field(default_factory=dict, repr=False)
    """``{ExtensionType | int: bytes}`` — raw TLV values, in account order (left
    out of ``repr``; the typed fields show the common ones)."""
    transfer_fee_config: Optional[TransferFeeConfig] = None
    mint_close_authority: Optional[Pubkey] = None
    permanent_delegate: Optional[Pubkey] = None
    default_account_state: Optional[AccountState] = None
    paused: Optional[bool] = None
    pause_authority: Optional[Pubkey] = None
    metadata_pointer: Optional[MetadataPointer] = None
    metadata: Optional[TokenMetadata] = None
    non_transferable: bool = False


@dataclass(frozen=True)
class TokenAccount:
    """A decoded token account (``token_account``). ``extensions`` holds the
    raw value bytes of every extension present."""

    address: Pubkey
    program_id: Pubkey
    mint: Pubkey
    owner: Pubkey
    amount: int
    delegate: Optional[Pubkey]
    state: AccountState
    is_native: Optional[int]
    """Rent-exempt reserve of a native (wrapped SOL) account, else ``None``."""
    delegated_amount: int
    close_authority: Optional[Pubkey]
    extensions: dict = field(default_factory=dict, repr=False)
    """``{ExtensionType | int: bytes}`` — raw TLV values, in account order (left
    out of ``repr``; the typed fields show the common ones)."""
    withheld_amount: int = 0
    """Transfer fees withheld here, waiting to be harvested (0 without the
    ``TransferFeeAmount`` extension)."""
    cpi_guard: bool = False
    memo_required: bool = False
    immutable_owner: bool = False
    non_transferable: bool = False

    @property
    def frozen(self) -> bool:
        return self.state == AccountState.Frozen


# --------------------------------------------------------------------------- #
# decoding
# --------------------------------------------------------------------------- #
# Fuzz invariants call the readers many times per flow, so decoding avoids the
# slow paths: enum calls (lookup tables instead), ``struct`` format parsing
# (precompiled), ``any()`` over 32 bytes (compared against zeros), and the
# frozen-dataclass ``__init__`` (``_build`` below).
_ZERO32 = bytes(32)
_U16x2 = struct.Struct("<HH").unpack_from
_U32 = struct.Struct("<I").unpack_from
_U64 = struct.Struct("<Q").unpack_from
_FEE = struct.Struct("<QQH").unpack_from
_MINT_HEAD = struct.Struct("<QB?").unpack_from
_EXT_BY_ID = {int(e): e for e in ExtensionType}
_STATE_BY_ID = {int(s): s for s in AccountState}


def _build(cls, attrs: dict):
    """Build the frozen dataclass ``cls`` from ``attrs``, its complete
    ``{field: value}`` dict, without its generated ``__init__``: that sets each
    field through ``object.__setattr__`` and costs about 1 us for a
    ``TokenMint``. The object is the one ``cls(**attrs)`` would build, so
    equality, ``repr`` and hashing are unchanged; ``tests/test_token_state.py``
    checks every reader result against the real constructor."""
    obj = _new(cls)
    _setattr(obj, "__dict__", attrs)
    return obj


_new = object.__new__
_setattr = object.__setattr__


def _coption_pubkey(data: bytes, offset: int) -> Optional[Pubkey]:
    """``COption<Pubkey>`` in account state: a 4-byte tag, then 32 bytes."""
    return Pubkey(data[offset + 4:offset + 36]) if data[offset] else None


def _nonzero_pubkey(data: bytes, offset: int = 0) -> Optional[Pubkey]:
    """``OptionalNonZeroPubkey`` at ``offset``: all zeros means none."""
    raw = data[offset:offset + 32]
    return Pubkey(raw) if raw != _ZERO32 else None


def _state(value: int) -> AccountState:
    state = _STATE_BY_ID.get(value)
    return AccountState(value) if state is None else state   # raises on a bad byte


def _tlv(data: bytes, base_len: int, account_type: int, what: str, address) -> dict:
    """The TLV entries after the base state, ``{type: value bytes}``."""
    end = len(data)
    if end == base_len:
        return {}
    if end <= ACCOUNT_BASE_LEN:
        raise ValueError(f"{address}: {end} bytes is not a valid {what}")
    if data[ACCOUNT_BASE_LEN] != account_type:
        raise ValueError(f"{address} is not a {what} (account type byte is "
                         f"{data[ACCOUNT_BASE_LEN]})")
    out, i, get = {}, ACCOUNT_BASE_LEN + 1, _EXT_BY_ID.get
    while i + 4 <= end:
        t, n = _U16x2(data, i)
        if not t:   # Uninitialized: the rest is padding
            break
        i += 4
        out[get(t, t)] = data[i:i + n]
        i += n
    return out


def _transfer_fee(raw: bytes, offset: int) -> TransferFee:
    epoch, maximum_fee, basis_points = _FEE(raw, offset)
    return _build(TransferFee, {"epoch": epoch, "maximum_fee": maximum_fee,
                                "basis_points": basis_points})


def _borsh_str(raw: bytes, i: int) -> tuple[str, int]:
    (n,) = _U32(raw, i)
    i += 4
    return raw[i:i + n].decode(), i + n


def _token_metadata(raw: bytes) -> TokenMetadata:
    name, i = _borsh_str(raw, 64)
    symbol, i = _borsh_str(raw, i)
    uri, i = _borsh_str(raw, i)
    extra = []
    if i + 4 <= len(raw):
        (count,) = _U32(raw, i)
        i += 4
        for _ in range(count):
            k, i = _borsh_str(raw, i)
            v, i = _borsh_str(raw, i)
            extra.append((k, v))
    return _build(TokenMetadata, {
        "update_authority": _nonzero_pubkey(raw), "mint": Pubkey(raw[32:64]),
        "name": name, "symbol": symbol, "uri": uri, "additional_metadata": tuple(extra)})


def _load(svm, address, what: str) -> tuple[Pubkey, bytes, Pubkey]:
    acc = Account(address, svm)
    try:
        owner = acc.owner
    except LookupError:
        raise ValueError(f"no account at {acc.pubkey}: cannot read it as a {what}") from None
    if owner != TOKEN_2022_PROGRAM_ID and owner != TOKEN_PROGRAM_ID:
        raise ValueError(f"{acc.pubkey} is owned by {owner}, not by SPL Token or "
                         f"Token-2022: it is not a {what}")
    return acc.pubkey, acc.data, owner


def token_mint(svm, address) -> TokenMint:
    """Decode the mint at ``address``: supply, decimals, authorities, the
    common Token-2022 extensions as typed fields (transfer fee, pausable,
    default account state, metadata, ...) and every extension's raw bytes in
    ``extensions``. Any owner other than the two token programs raises
    ``ValueError``."""
    pubkey, data, owner = _load(svm, address, "mint")
    if len(data) < MINT_BASE_LEN:
        raise ValueError(f"{pubkey}: {len(data)} bytes is too short for a mint")
    ext = _tlv(data, MINT_BASE_LEN, _ACCOUNT_TYPE_MINT, "mint", pubkey)
    fee_config = close_authority = delegate = default_state = paused = None
    pause_authority = pointer = metadata = None
    non_transferable = False
    if ext:
        if owner != TOKEN_2022_PROGRAM_ID:
            raise ValueError(f"{pubkey}: a classic SPL Token mint has no extensions")
        get = ext.get
        if (raw := get(_E.TransferFeeConfig)) is not None:
            fee_config = _build(TransferFeeConfig, {
                "transfer_fee_config_authority": _nonzero_pubkey(raw),
                "withdraw_withheld_authority": _nonzero_pubkey(raw, 32),
                "withheld_amount": _U64(raw, 64)[0],
                "older_transfer_fee": _transfer_fee(raw, 72),
                "newer_transfer_fee": _transfer_fee(raw, 90),
                "_svm": svm})
        if (raw := get(_E.MintCloseAuthority)) is not None:
            close_authority = _nonzero_pubkey(raw)
        if (raw := get(_E.PermanentDelegate)) is not None:
            delegate = _nonzero_pubkey(raw)
        if (raw := get(_E.DefaultAccountState)) is not None:
            default_state = _state(raw[0])
        if (raw := get(_E.Pausable)) is not None:
            pause_authority = _nonzero_pubkey(raw)
            paused = bool(raw[32])
        if (raw := get(_E.MetadataPointer)) is not None:
            pointer = _build(MetadataPointer, {"authority": _nonzero_pubkey(raw),
                                               "metadata_address": _nonzero_pubkey(raw, 32)})
        if (raw := get(_E.TokenMetadata)) is not None:
            metadata = _token_metadata(raw)
        non_transferable = _E.NonTransferable in ext
    supply, decimals, is_init = _MINT_HEAD(data, 36)
    return _build(TokenMint, {
        "address": pubkey, "program_id": owner, "mint_authority": _coption_pubkey(data, 0),
        "supply": supply, "decimals": decimals, "is_initialized": is_init,
        "freeze_authority": _coption_pubkey(data, 46), "extensions": ext,
        "transfer_fee_config": fee_config, "mint_close_authority": close_authority,
        "permanent_delegate": delegate, "default_account_state": default_state,
        "paused": paused, "pause_authority": pause_authority,
        "metadata_pointer": pointer, "metadata": metadata,
        "non_transferable": non_transferable})


def token_account(svm, address) -> TokenAccount:
    """Decode the token account at ``address``: base fields (mint, owner,
    amount, delegate, state, ...), the common Token-2022 extensions as typed
    fields, and every extension's raw bytes in ``extensions``. The program
    (SPL Token or Token-2022) is detected from the owner; any other owner
    raises ``ValueError``."""
    pubkey, data, owner = _load(svm, address, "token account")
    if len(data) < ACCOUNT_BASE_LEN:
        raise ValueError(f"{pubkey}: {len(data)} bytes is not a token account "
                         "(a mint, perhaps? use token_mint)")
    ext = _tlv(data, ACCOUNT_BASE_LEN, _ACCOUNT_TYPE_ACCOUNT, "token account", pubkey)
    withheld, cpi_guard, memo, immutable, non_transferable = 0, False, False, False, False
    if ext:
        if owner != TOKEN_2022_PROGRAM_ID:
            raise ValueError(f"{pubkey}: a classic SPL Token account has no extensions")
        get = ext.get
        if (raw := get(_E.TransferFeeAmount)) is not None:
            withheld = _U64(raw, 0)[0]
        if (raw := get(_E.CpiGuard)) is not None:
            cpi_guard = bool(raw[0])
        if (raw := get(_E.MemoTransfer)) is not None:
            memo = bool(raw[0])
        immutable = _E.ImmutableOwner in ext
        non_transferable = _E.NonTransferableAccount in ext
    return _build(TokenAccount, {
        "address": pubkey, "program_id": owner, "mint": Pubkey(data[0:32]),
        "owner": Pubkey(data[32:64]), "amount": _U64(data, 64)[0],
        "delegate": _coption_pubkey(data, 72), "state": _state(data[108]),
        "is_native": _U64(data, 113)[0] if data[109] else None,
        "delegated_amount": _U64(data, 121)[0], "close_authority": _coption_pubkey(data, 129),
        "extensions": ext, "withheld_amount": withheld, "cpi_guard": cpi_guard,
        "memo_required": memo, "immutable_owner": immutable,
        "non_transferable": non_transferable})


# --------------------------------------------------------------------------- #
# deal_token
# --------------------------------------------------------------------------- #
#: Fixed fee payer for the ATA creation ``deal_token`` may send. Its seed is a
#: constant, so it neither draws from ``wake_sol.random`` nor changes address
#: between runs (fork caches stay valid).
_DEAL_PAYER_NAME = "wake_sol.deal_token.payer"


def deal_token(svm, owner, mint, amount: int, adjust_supply: bool = True) -> Account:
    """**Cheatcode.** Set ``owner``'s balance of ``mint`` to ``amount`` and
    return the associated token account. A missing account is first created
    with the real ATA instruction (so Token-2022 sizing and required
    extensions are right), paid by a fixed internal payer; then only the
    ``amount`` bytes are written, keeping every extension. With
    ``adjust_supply`` (default) the mint's supply moves by the same
    difference, so supply invariants hold. Works for both token programs and
    on forks. The native (wrapped SOL) mints raise ``NotImplementedError``."""
    if not 0 <= amount < 2**64:
        raise ValueError(f"amount {amount} does not fit in a u64")
    mint_acc = Account(mint, svm)
    mint_pk = mint_acc.pubkey
    if mint_pk in (NATIVE_MINT, NATIVE_MINT_2022):
        raise NotImplementedError(
            "deal_token does not support the native (wrapped SOL) mint: its balance "
            "is backed by lamports. Fund the account and send sync_native instead")
    m = token_mint(svm, mint_pk)
    builder = Token2022 if m.program_id == TOKEN_2022_PROGRAM_ID else Token
    ata = Account(builder.ata_address(owner, mint_pk), svm)

    if not ata.exists:
        # The real ATA instruction sizes the account and adds the extensions the
        # mint requires (ImmutableOwner, TransferFeeAmount, ...).
        payer = Account.named(_DEAL_PAYER_NAME, svm=svm)
        payer.lamports = 10**9   # silent state write: no airdrop transaction
        try:
            payer.tx(builder.create_ata_idempotent(payer, owner, mint_pk))
        finally:
            payer.lamports = 0   # reaped: leaves no trace in the state

    acct = token_account(svm, ata.pubkey)
    data = bytearray(ata.data)
    data[_AMOUNT] = amount.to_bytes(8, "little")
    _write(svm, ata, bytes(data))

    if adjust_supply:
        new_supply = m.supply - acct.amount + amount
        if not 0 <= new_supply < 2**64:
            raise ValueError(f"adjusting {mint_pk}'s supply to {new_supply} would "
                             "overflow a u64; pass adjust_supply=False")
        mdata = bytearray(mint_acc.data)
        mdata[_SUPPLY] = new_supply.to_bytes(8, "little")
        _write(svm, mint_acc, bytes(mdata))
    return ata


def _write(svm, acc: Account, data: bytes) -> None:
    svm.set_account(acc, lamports=acc.lamports, data=data, owner=acc.owner,
                    executable=acc.executable, rent_epoch=acc.rent_epoch)
