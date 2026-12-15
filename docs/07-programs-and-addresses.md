[← Index](./index.md)

# 7 · Programs & addresses

## Built-in builders: `svm.system`, `svm.token`, `svm.token_2022`

The System, SPL Token, Token-2022 and Associated-Token programs ship as hand-written builders, following the same **data-first, accounts-keyword-only** convention as generated programs. Every builder is pure: it returns an `Instruction` and never reads chain state. To read a mint or token account, or set a balance, see [token state](02-accounts.md#token-balances-and-state).

```python
# System
svm.system.transfer(lamports, *, from_, to)
svm.system.create_account(lamports, space, owner, *, from_, to)
svm.system.assign(owner, *, account)
svm.system.allocate(space, *, account)

# SPL Token (and Token-2022: the same builders on svm.token_2022)
svm.token.initialize_mint2(decimals, mint_authority, freeze_authority=None, *, mint)
svm.token.initialize_account3(owner, *, account, mint)
svm.token.initialize_immutable_owner(*, account)
svm.token.transfer(amount, *, source, destination, authority)
svm.token.transfer_checked(amount, decimals, *, source, mint, destination, authority)
svm.token.mint_to(amount, *, mint, account, authority)
svm.token.mint_to_checked(amount, decimals, *, mint, account, authority)
svm.token.burn(amount, *, account, mint, authority)
svm.token.burn_checked(amount, decimals, *, account, mint, authority)
svm.token.approve(amount, *, source, delegate, authority)
svm.token.approve_checked(amount, decimals, *, source, mint, delegate, authority)
svm.token.revoke(*, source, authority)
svm.token.set_authority(authority_type, new_authority, *, account, authority)
svm.token.freeze_account(*, account, mint, authority)
svm.token.thaw_account(*, account, mint, authority)
svm.token.sync_native(*, account)
svm.token.close_account(*, account, destination, owner)

# Associated Token Account helpers (use the builder's own program id)
svm.token.ata_address(owner, mint)                       # -> Pubkey
svm.token.create_ata(funder, owner, mint)                # fails if it exists
svm.token.create_ata_idempotent(funder, owner, mint)     # no-op if it exists
```

Each returns an `Instruction` you hand to `account.tx(...)` / `simulate(...)`. They decode in call traces just like generated programs. `svm.system.program_id` / `svm.token.program_id` / `svm.token_2022.program_id` give the program addresses. `set_authority` takes an `AuthorityType` (`AuthorityType.MintTokens`, `.FreezeAccount`, `.AccountOwner`, `.CloseAccount`, and the Token-2022 extension authorities); `new_authority=None` removes it.

### Token-2022

`svm.token_2022` (the class `Token2022`, also importable from `wake_sol`) subclasses `svm.token` and only changes `program_id`. Every builder above, `ata_address` and `create_ata` included, targets Token-2022, so a test can run against both programs without changing a call site:

```python
@pytest.mark.parametrize("tok", [svm.token, svm.token_2022])
def test_transfer(tok):
    ...
    alice.tx(tok.transfer_checked(10, 6, source=a, mint=mint, destination=b, authority=alice))
```

On top of the base set it has the extension builders. Mint extensions are sent after `create_account` and before `initialize_mint2`; account extensions need room in the account first (`reallocate`).

```python
T = svm.token_2022
# transfer fee
T.initialize_transfer_fee_config(config_authority, withdraw_authority, basis_points, maximum_fee, *, mint)
T.set_transfer_fee(basis_points, maximum_fee, *, mint, authority)   # takes effect 2 epochs later
T.transfer_checked_with_fee(amount, decimals, fee, *, source, mint, destination, authority)
T.harvest_withheld_tokens_to_mint(*, mint, sources)
T.withdraw_withheld_tokens_from_mint(*, mint, destination, authority)
T.withdraw_withheld_tokens_from_accounts(*, mint, destination, authority, sources)
# default account state
T.initialize_default_account_state(AccountState.Frozen, *, mint)
T.update_default_account_state(state, *, mint, freeze_authority)
# pausable
T.initialize_pausable_config(authority, *, mint)
T.pause(*, mint, authority)
T.resume(*, mint, authority)
# other mint set-up
T.initialize_mint_close_authority(close_authority, *, mint)
T.initialize_permanent_delegate(delegate, *, mint)
T.initialize_metadata_pointer(authority, metadata_address, *, mint)
T.initialize_non_transferable_mint(*, mint)
# token-account extensions
T.reallocate([ExtensionType.CpiGuard, ExtensionType.MemoTransfer], *, account, payer, owner)
T.enable_cpi_guard(*, account, owner)
T.disable_cpi_guard(*, account, owner)
T.enable_required_memo_transfers(*, account, owner)
T.disable_required_memo_transfers(*, account, owner)
```

CPI guard and required memos are separate enable/disable builders with no boolean argument, because on the wire *enable* is 0 and *disable* is 1. A transfer into a memo-required account must follow a Memo-program instruction in the same transaction (`MEMO_PROGRAM_ID`).

Each builder class also carries its program's errors, as a generated program's class does. Match them with `must_fail(Token2022.MintPaused)`, `must_fail(Token.InsufficientFunds)`, or `must_fail(Token2022.Error)` for any Token-2022 error. The two programs' classes are distinct, so use the class of the program you sent to. See [Token and Token-2022 errors](11-errors.md#token-and-token-2022-errors).

Sizing a mint with extensions is the error-prone part, so it is computed for you. `mint_len` / `account_len` take `ExtensionType`s and return the data length Token-2022 expects (82 / 165 with none):

```python
from wake_sol import ExtensionType as E

n = T.mint_len([E.TransferFeeConfig, E.DefaultAccountState])    # 283
admin.tx(
    svm.system.create_account(svm.minimum_balance_for_rent_exemption(n), n, T.program_id,
                              from_=admin, to=mint),
    T.initialize_transfer_fee_config(admin, admin, 250, 5_000_000, mint=mint),
    T.initialize_default_account_state(AccountState.Frozen, mint=mint),
    T.initialize_mint2(6, admin, admin, mint=mint),
)
```

`TokenMetadata` is variable-length, so `mint_len` refuses it: size the mint for its fixed extensions and fund it with enough lamports for the metadata, which Token-2022 writes by reallocating the account. Layouts, tags and sizes follow Token-2022 program@v10.0.0, the build LiteSVM preloads. Confidential transfers, transfer hooks, interest-bearing and scaled-UI-amount mints, and token groups have no builders.

## Well-known address constants

Programs and sysvars are importable as `Pubkey` constants from the top level — no need to hand-type base58:

```python
from wake_sol import (
    SYSTEM_PROGRAM_ID, TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID,
    ASSOCIATED_TOKEN_PROGRAM_ID, MEMO_PROGRAM_ID, NATIVE_MINT, NATIVE_MINT_2022,
    RENT_SYSVAR, CLOCK_SYSVAR,
    INSTRUCTIONS_SYSVAR, RECENT_BLOCKHASHES_SYSVAR, SLOT_HASHES_SYSVAR,
    STAKE_HISTORY_SYSVAR, EPOCH_SCHEDULE_SYSVAR, REWARDS_SYSVAR,
    ED25519_PROGRAM_ID, SECP256K1_PROGRAM_ID, SECP256R1_PROGRAM_ID,
)
```

`SYSTEM_PROGRAM_ID == Pubkey(0)`. `MEMO_PROGRAM_ID` is SPL Memo v3, the one Token-2022's required-memo check looks for. `NATIVE_MINT` / `NATIVE_MINT_2022` are the wrapped-SOL mints of the two token programs; LiteSVM preloads neither. "Rent" is a **sysvar** (a read-only account), not a program — use `RENT_SYSVAR` as an account; compute rent-exemption with `svm.minimum_balance_for_rent_exemption(...)` (see [§5](05-svm-and-sysvars.md)). The three `*_PROGRAM_ID`s at the end are the signature-verification **precompiles** (always enabled) — build instructions for them with the `ed25519` / `secp256k1` / `secp256r1` modules ([§9](09-signing-and-precompiles.md)).

## Generated programs (`pytypes`)

For your own / dependency Anchor programs, `wake-sol gen` reads the IDL JSON and emits a self-registering Python module per program into a `pytypes/` package. Importing a generated module registers the program, so `decode_instruction` (and call traces) decode it, and you get a typed builder:

```python
from pytypes.my_program import MyProgram, PROGRAM_ID, SomeAccount

ix = MyProgram.do_thing(amount, side, *, payer=alice, target=pda)
alice.tx(ix)
```

Highlights of the generated surface:

- **Builders are classmethods** — call `MyProgram.do_thing(...)` directly; there is no instance state to construct. (`MyProgram().do_thing(...)` still works, but the `()` does nothing.)
- **Builders** follow the data-first / accounts-keyword-only convention; account params are `MetaLike` ([§6](06-types-and-encoding.md)).
- **Fixed-address accounts default automatically** — `system_program`, the token programs, and sysvars are filled from the IDL's `address` (or a well-known name), so you usually don't pass them. The exception is an account named just `token_program` in an IDL that gives it no address: Anchor uses that name for `Program<Token>`, `Program<Token2022>` and `Interface<TokenInterface>` alike, so the generator does not guess. The argument stays required and `wake-sol gen` prints a warning. Names that say which program they mean (`token_2022_program`, `associated_token_program`, `memo_program`, …) still default.
- **Types** are `@dataclass`es subclassing `BorshStruct`, so `SomeAccount(...).encode()` / `SomeAccount.decode(bytes)` work for seeding/reading account state ([§2](02-accounts.md), [§6](06-types-and-encoding.md)).
- Under pytest, a top-level `pytypes/` package is **auto-imported**, so generated programs are registered with no wiring.

The generator is deterministic and pins provenance for every emitted module (see the `__provenance__` block and `pytypes/_manifest.json`). Quick start:

```bash
wake-sol gen --target-idl ./target/idl --out ./pytypes   # generate builders for these programs
wake-sol gen check                                       # CI drift gate
wake-sol gen list                                        # show discovered programs
```

**`--target-idl` vs `--idls`.** `--target-idl` (default `target/idl`) is the set of programs you want *builders and decoders generated for* — your own program(s), the audit target. `--idls` (default `idls`) is a **dependency**-IDL root used only to *resolve types* referenced by the targets; nothing is generated for dep-only programs. So point `--target-idl` at what you're testing. `--only <base58>` narrows generation to specific program addresses (repeatable).

The remaining flags (all listed by `wake-sol gen --help`):

| Flag | Meaning |
|---|---|
| `--check` | regenerate in memory and diff against `--out`; writes nothing, exits 2 on drift (what `gen check` runs) |
| `--strict` | a per-program generation refusal becomes a hard failure instead of a refusing stub |
| `-v` | per-program generation log on stderr (repeatable) |
