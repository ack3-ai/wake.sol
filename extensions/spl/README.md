# wake-sol-spl

Token-2022 support and token-state helpers for [wake.sol](../../README.md).

The wake.sol core already builds, decodes and names the errors of **classic SPL Token** (`svm.token`, `Token.InsufficientFunds`). This extension adds:

- **`Token2022`**: builders for Token-2022, its extension instructions in call traces, and its named errors (`Token2022.MintPaused`, …).
- **`token_mint(svm, mint)` / `token_account(svm, account)`**: typed readers for mints and token accounts of either program, extensions included.
- **`deal_token(svm, owner, mint, amount)`**: a cheatcode that sets a token balance, like Foundry's `deal`.

## Install and load

In this repository it is a uv workspace member:

```bash
uv pip install --python .venv/bin/python -e extensions/spl
```

Installing it changes nothing by itself. **Import it once**, for example in `conftest.py`, so every test sees Token-2022 decoded and its errors named:

```python
import wake_sol_spl  # noqa: F401  (registers Token-2022 with wake.sol)
```

Importing anything from it (`from wake_sol_spl import Token2022`) does the same. Without it, Token-2022 base instructions still decode (the core knows the shared base set), but extension instructions show as unknown, and every Token-2022 error is `UnknownError(code=…)` with a hint naming this package.

## Token-2022 builders

`Token2022` subclasses the core's `Token` and only changes `program_id`. Every `Token` builder, `ata_address` and `create_ata` included, targets Token-2022, so a test can run against both programs without changing a call site:

```python
from wake_sol import svm, Token
from wake_sol_spl import Token2022

@pytest.mark.parametrize("tok", [Token, Token2022])
def test_transfer(tok):
    ...
    alice.tx(tok.transfer_checked(10, 6, source=a, mint=mint, destination=b, authority=alice))
```

On top of the base set it has the extension builders. Mint extensions are sent after `create_account` and before `initialize_mint2`; account extensions need room in the account first (`reallocate`).

```python
T = Token2022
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

Sizing a mint with extensions is the error-prone part, so it is computed for you. `mint_len` / `account_len` take `ExtensionType`s and return the data length Token-2022 expects (82 / 165 with none):

```python
from wake_sol import svm, AccountState
from wake_sol_spl import ExtensionType as E, Token2022 as T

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

## Token-2022 errors

Token-2022's errors sit on its builder class, as classic Token's sit on `Token` and a generated program's on its own class:

```python
from wake_sol import Token, TokenError, must_fail
from wake_sol_spl import Token2022

with must_fail(Token2022.InsufficientFunds):           # Token-2022 only
    alice.tx(Token2022.transfer_checked(...))
with must_fail(Token2022.MintPaused):                  # 67
    alice.tx(Token2022.transfer_checked(...))
with must_fail(Token2022.CpiGuardTransferBlocked):     # 42, raised inside a CPI
    alice.tx(my_program.withdraw(...))

with must_fail(Token2022.Error):   # any Token-2022 error
    ...
with must_fail(TokenError):        # any error from either token program
    ...
```

`Token2022Error` is an alias of `Token2022.Error`.

Codes 0–19 exist in both programs under the same names, but as different classes: `Token.InsufficientFunds` does not match an `InsufficientFunds` raised by Token-2022, and the other way round. To accept either program, catch `TokenError` or pass the bare code (`must_fail(1)`). In a test run against both programs, use the class you sent the instruction with:

```python
@pytest.mark.parametrize("tok", [Token, Token2022])
def test_overdraw(tok):
    ...
    with must_fail(tok.InsufficientFunds):
        alice.tx(tok.transfer_checked(...))
```

`Token2022` carries codes 0–68 (program@v10.0.0). Common ones: `TransferFeeExceedsMaximum` (30), `MintRequiredForTransfer` (31), `FeeMismatch` (32), `ImmutableOwner` (34), `AccountHasWithheldTransferFees` (35), `NoMemo` (36), `NonTransferable` (37), the `CpiGuard…Blocked` family (41–47), `MintPaused` (67).

## Token balances and state

The builders only build instructions. To read a mint or token account, or set a token balance, pass the SVM:

```python
from wake_sol import svm
from wake_sol_spl import deal_token, token_account, token_mint

acct = token_account(svm, ata)    # -> TokenAccount
acct.mint, acct.owner, acct.amount, acct.delegate, acct.delegated_amount
acct.state, acct.frozen, acct.close_authority, acct.is_native

m = token_mint(svm, mint)         # -> TokenMint
m.supply, m.decimals, m.mint_authority, m.freeze_authority

ata = deal_token(svm, alice, mint, 1_000 * 10**6)   # set alice's balance; returns her ATA
```

Both readers work for SPL Token and Token-2022; the program is taken from the account's owner, and any other owner raises `ValueError`. For Token-2022 they also return the common extensions as typed fields (`None`, or `False`/`0`, when the extension is absent):

| `TokenMint` | `TokenAccount` |
|---|---|
| `transfer_fee_config` (both fees, their epochs, authorities, `withheld_amount`) | `withheld_amount` (fees waiting to be harvested) |
| `paused`, `pause_authority` | `cpi_guard`, `memo_required` |
| `default_account_state` | `immutable_owner`, `non_transferable` |
| `metadata_pointer`, `metadata` (name, symbol, uri, update authority, additional fields) | |
| `permanent_delegate`, `mint_close_authority`, `non_transferable` | |

`extensions` holds every extension's raw value bytes by `ExtensionType`, so an uncommon one is still readable. `transfer_fee_config.fee(amount, epoch=None)` gives the fee Token-2022 withholds from a transfer of `amount`: it picks the older or newer fee by epoch (default: the SVM's current epoch) and rounds as the program's `calculate_fee` does (ceiling, capped at the maximum):

```python
cfg = token_mint(svm, mint).transfer_fee_config
alice.tx(Token2022.transfer_checked(amount, 6, source=a, mint=mint, destination=b, authority=alice))
assert token_account(svm, b).amount == before + amount - cfg.fee(amount)
```

**`deal_token(svm, owner, mint, amount, adjust_supply=True)`** sets `owner`'s balance in their associated token account to `amount`. If the account is missing it is first created with the real ATA instruction, so a Token-2022 account gets the size and extensions the mint requires (`ImmutableOwner`, `TransferFeeAmount`, …). The fee is paid by a fixed internal account, not by `owner`, which needs no lamports. Only the 8 amount bytes are then written; every extension is kept. With `adjust_supply` (the default) the mint's supply moves by the same difference, so supply invariants keep holding. It also works on a [fork](../../docs/13-forking.md), for example to give an account mainnet USDC whose mint authority you do not hold. Pass `adjust_supply=False` to leave the supply untouched. The native (wrapped SOL) mints raise `NotImplementedError`: their balance is backed by lamports, so fund the account and send `sync_native` instead.

## For AI agents

[`src/wake_sol_spl/skill/SKILL.md`](src/wake_sol_spl/skill/SKILL.md) is an Agent Skill that tells a coding agent when and how to use this package. It is installed with the package; see [Extensions → AI agents](../../docs/16-extensions.md#ai-agents) for how to make it available to Claude Code in your project.

## Development

```bash
.venv/bin/python -m pytest -q extensions/spl/tests                 # tests
.venv/bin/python extensions/spl/bench/bench_state.py               # benchmarks
.venv/bin/python extensions/spl/tools/gen_errors.py [--check]      # regenerate the error catalog
```

The package imports only the public `wake_sol` and `wake_sol.ext` API, so it can move to its own repository unchanged (drop `[tool.uv.sources]` from `pyproject.toml`).
