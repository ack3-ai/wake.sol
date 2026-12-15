---
name: wake-sol-spl
description: Use when writing or fixing wake.sol (Python, litesvm) tests, fuzz tests or proofs of concept that involve SPL tokens — Token-2022 mints or extensions (transfer fee, pausable, default account state, CPI guard, required memo, permanent delegate, metadata, non-transferable), reading a token balance, mint supply or token-account state, giving an account tokens (deal_token), or asserting a Token-2022 error. Also use when a wake.sol test fails with UnknownError from the Token-2022 program, or when tempted to parse token account bytes by hand.
---

# wake-sol-spl: tokens in wake.sol tests

`wake-sol-spl` is the wake.sol extension for Token-2022 and token state. The core (`wake_sol`) has classic SPL Token builders (`Token`, also `svm.token`) and their errors. Everything below comes from `wake_sol_spl`.

## Load it first

Put this in `conftest.py` (or import from it in the test module):

```python
import wake_sol_spl  # noqa: F401  (registers Token-2022 with wake.sol)
```

Without the import, Token-2022 errors raise `UnknownError(code=...)` ("import wake_sol_spl") and Token-2022 extension instructions show as unknown in call traces. If it is not installed: `uv pip install -e extensions/spl` from the wake.sol repository, or add `wake-sol-spl` to the project's dependencies.

## Use the helpers, not hand-written code

| Instead of | Use |
|---|---|
| unpacking `Account(ata).data[64:72]` for a balance | `token_account(svm, ata).amount` |
| reading supply/decimals from mint bytes | `token_mint(svm, mint).supply`, `.decimals` |
| creating a mint authority and sending `mint_to` just to fund a test account | `deal_token(svm, owner, mint, amount)` (returns the owner's ATA) |
| computing a Token-2022 mint size by hand | `Token2022.mint_len([ExtensionType.TransferFeeConfig, ...])` |
| computing a transfer fee by hand | `token_mint(svm, mint).transfer_fee_config.fee(amount)` |
| `svm.token_2022`, `wake_sol.Token2022` (they do not exist) | `from wake_sol_spl import Token2022` |

```python
from wake_sol import svm, Account, AccountState, Token, must_fail
from wake_sol_spl import ExtensionType as E, Token2022, deal_token, token_account, token_mint

ata = deal_token(svm, alice, mint, 1_000 * 10**6)        # works on forks too (mainnet USDC)
assert token_account(svm, ata).amount == 1_000 * 10**6
```

`token_account` / `token_mint` read either token program (detected from the owner) and return typed values: `amount`, `owner`, `delegate`, `state`, `frozen`, and for Token-2022 the common extensions (`transfer_fee_config`, `paused`, `cpi_guard`, `memo_required`, `withheld_amount`, `metadata`, …). `extensions` has the raw bytes of every extension.

## Rules that prevent wrong tests

- **Match errors with the class of the program you sent to.** `Token.InsufficientFunds` and `Token2022.InsufficientFunds` are different classes; neither matches the other program's error. Use `TokenError` to accept either, `Token2022.Error` for any Token-2022 error.
- **In a test run against both programs, parametrize over `[Token, Token2022]`** and use `tok.InsufficientFunds`, `tok.transfer_checked(...)`: `Token2022` subclasses `Token`, so every base builder works on both.
- **Order mint set-up correctly:** `create_account` sized with `Token2022.mint_len(extensions)`, then each extension's `initialize_*`, then `initialize_mint2`. Token-account extensions need `reallocate` first.
- **`TokenMetadata` is variable-length:** `mint_len` refuses it. Size the mint for its fixed extensions and fund it with extra lamports.
- **`deal_token` changes supply by default** (`adjust_supply=True`) so supply invariants hold; pass `adjust_supply=False` to leave it. It refuses the native (wrapped SOL) mints: fund lamports and send `sync_native` instead.
- **Memo-required accounts** need a Memo-program instruction (`MEMO_PROGRAM_ID`) right before the transfer in the same transaction.

## More

The package README (`extensions/spl/README.md` in the wake.sol repository) lists every builder and field. Core docs: `docs/11-errors.md` (errors, `must_fail`), `docs/16-extensions.md` (extensions).
