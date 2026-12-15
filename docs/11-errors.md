[← Index](./index.md)

# 11 · Errors

## Raise by default

A **failed** `tx` / `simulate` **raises**; a successful one returns a `TransactionResult`. So the happy path needs no error checking, and a failure never slips through as a "successful-looking" result:

```python
res = alice.tx(svm.system.transfer(5_000_000, from_=alice, to=bob))
assert res.success is True and res.error is None      # success path: you get a result

with pytest.raises(TransactionFailed):
    alice.tx(svm.system.transfer(10**18, from_=alice, to=bob))   # overspend -> raises
```

The exception carries the execution **receipt** as `.tx` (a `TransactionResult` with `success is False`), and that receipt points back at the exception — `exc.tx.error is exc`:

```python
try:
    alice.tx(svm.system.transfer(10**18, from_=alice, to=bob))
except TransactionFailed as e:
    e.code               # 1              — the program/instruction error code (or None)
    e.instruction_index  # 0              — which top-level instruction failed
    e.msg                # "..."          — the on-chain message, when known
    e.tx.success         # False          — the failed receipt
    e.tx.call_trace      # CallTrace      — reachable via the receipt
    e.call_trace         # same trace, shortcut (raises if there's no receipt)
```

## The exception hierarchy

The raised type is **resolved** from the failure, so you can catch as narrowly or broadly as you like. Everything is a `TransactionFailed`:

```
TransactionFailed
├── SolanaError          native runtime errors (InvalidAccountData, InsufficientFundsForRent, …)
├── ProgramError         a program's own Custom(code) error
│   ├── SystemProgramError    (code 0 = AccountAlreadyInUse, 1 = ResultWithNegativeLamports, …)
│   ├── TokenError            either token program (see below)
│   │   ├── Token.Error       classic SPL Token: Token.InsufficientFunds, …
│   │   └── Token2022.Error   Token-2022: Token2022.InsufficientFunds, Token2022.MintPaused, …
│   └── <YourProgramError>    generated / registered program errors
├── AnchorError          the Anchor framework range (2000–2999, 3000–…)
└── UnknownError         a code matched by nobody — surfaced bare, never invented
```

Catching a base category matches every subclass under it:

```python
with pytest.raises(SystemProgramError.ResultWithNegativeLamports):   # the exact error
    _overspend()
with pytest.raises(ProgramError):        # SystemProgramError is a ProgramError
    _overspend()
with pytest.raises(TransactionFailed):   # ...and everything is a TransactionFailed
    _overspend()
```

### Program-scoped resolution

The same `Custom(code)` means different things in different programs, so resolution is **program-scoped** — the failing program disambiguates:

```python
# code 0, but a different named error depending on which program failed:
#   System  -> SystemProgramError.AccountAlreadyInUse
#   Token   -> Token.NotRentExempt
```

A code no catalog claims (and that isn't in the Anchor range) resolves to `UnknownError` with the raw `.code` — the harness refuses to guess.

### Token and Token-2022 errors

Each token program's errors sit on its builder class, the same way a generated program's do (`MyProgram.TooSmall`, `MyProgram.Error`). The class names the program that raised the error:

```python
from wake_sol import Token, Token2022, TokenError

with must_fail(Token.InsufficientFunds):               # classic SPL Token only
    alice.tx(svm.token.transfer_checked(...))
with must_fail(Token2022.InsufficientFunds):           # Token-2022 only
    alice.tx(svm.token_2022.transfer_checked(...))
with must_fail(Token2022.MintPaused):                  # 67, Token-2022 only
    alice.tx(svm.token_2022.transfer_checked(...))
with must_fail(Token2022.CpiGuardTransferBlocked):     # 42, raised inside a CPI
    alice.tx(my_program.withdraw(...))

with must_fail(Token.Error):       # any classic SPL Token error
    ...
with must_fail(Token2022.Error):   # any Token-2022 error
    ...
with must_fail(TokenError):        # any error from either token program
    ...
```

`svm.token` and `svm.token_2022` are these classes, so `svm.token_2022.MintPaused` is the same class. `SplTokenError` and `Token2022Error` are exported aliases of `Token.Error` and `Token2022.Error`.

Codes 0–19 exist in both programs under the same names, but as different classes. `Token.InsufficientFunds` does not match an `InsufficientFunds` raised by Token-2022, and `Token2022.InsufficientFunds` does not match one raised by classic Token. To accept either program, catch `TokenError`, or pass the bare code (`must_fail(1)`). In a test run against both programs, use the class from the builder you sent the instruction with:

```python
@pytest.mark.parametrize("tok", [svm.token, svm.token_2022])
def test_overdraw(tok):
    ...
    with must_fail(tok.InsufficientFunds):
        alice.tx(tok.transfer_checked(...))
```

`Token` carries codes 0–19. `Token2022` carries 0–68 (program@v10.0.0). Classic SPL Token never raises a code past 19, so a code of 20 or more from it stays `UnknownError`. Common Token-2022 codes: `TransferFeeExceedsMaximum` (30), `MintRequiredForTransfer` (31), `FeeMismatch` (32), `ImmutableOwner` (34), `AccountHasWithheldTransferFees` (35), `NoMemo` (36), `NonTransferable` (37), the `CpiGuard…Blocked` family (41–47), `MintPaused` (67).

## `must_fail` / `may_fail`

For the common "this *should* fail" assertion, use the context managers (importable from `wake_sol`) instead of a bare `pytest.raises`. `must_fail` **requires** a matching failure; `may_fail` **allows** success. Both expose the captured exception as `.value`:

```python
from wake_sol import must_fail, may_fail, SystemProgramError

# must fail, with this specific error
with must_fail(SystemProgramError.ResultWithNegativeLamports) as e:
    alice.tx(svm.system.transfer(10**18, from_=alice, to=bob))
assert e.value.code == 1

# may or may not fail; e.value is None if it succeeded
with may_fail(SystemProgramError.ResultWithNegativeLamports) as e:
    alice.tx(maybe_failing_ix)
```

The matcher argument is flexible:

| You pass | Matches |
|---|---|
| an exception **type** (`Token.InsufficientFunds`, `ProgramError`, `TransactionFailed`) | that type or any subclass |
| a bare **int** (`must_fail(1)`) | any failure whose `.code` equals it (program-agnostic) |
| **nothing** (`must_fail()`) | any transaction failure |

Semantics that make these safe as assertions:

- `must_fail(...)` raises `AssertionError` if the body **succeeds** (it was supposed to fail).
- A failure that **doesn't match** the expected type/code is *not* swallowed — it propagates unchanged, so a wrong-error failure still surfaces as itself.
- A non-type, non-int argument (a string, `True`, a non-exception class) raises `TypeError` — misuse fails loudly.

## Custom program errors: `register_errors`

Generated `pytypes` programs emit an error class per IDL `errors[]` entry, **nested on the program's builder class** and rooted at a per-program `Error` base, and they **register themselves on import** — so a failure in that program resolves to the generated class automatically:

```python
# generated in pytypes/my_program.py, registered when you import it:
#   class MyProgram:
#       class Error(ProgramError): ...            # every error below is one
#       class TooSmall(Error): code = 6100; msg = "value is too small"

with must_fail(MyProgram.TooSmall) as e:
    payer.tx(MyProgram.do_thing(0, ...))
assert e.value.code == 6100
```

Nesting is what makes them read as what they are — errors *that program* defines — and puts them one attribute away from the builder you are already calling. Catch `MyProgram.Error` to match any error from that program.

Each class is also aliased at module level, so a direct import keeps working and the base is available under its `<Program>Error` name:

```python
from pytypes.my_program import TooSmall, MyProgramError   # aliases, same objects
assert TooSmall is MyProgram.TooSmall
assert MyProgramError is MyProgram.Error
```

## Comparing a caught error

Errors compare with `==` against either an instance or a class, so you can assert
on a captured `.value` without reaching for `isinstance`:

```python
with may_fail() as e:
    payer.tx(ix)

assert e.value == MyProgram.TooSmall()       # same error, same code
assert e.value == MyProgram.TooSmall         # isinstance test (no parentheses)
assert e.value == MyProgram.Error            # any error from that program
assert e.value == ProgramError               # any program-defined code
```

Comparison ignores `instruction_index` / `account_index` / `tx` — those record
*where* the error surfaced, not *which* error it is, so assert on them separately
when they matter:

```python
assert e.value == MyProgram.TooSmall and e.value.instruction_index == 0
```

Prefer `must_fail(MyProgram.TooSmall)` when the call *must* fail — it also
asserts that a failure happened at all, which a post-hoc `==` cannot.

To register a hand-written error family (no IDL), subclass `ProgramError` and call `register_errors`:

```python
from wake_sol import ProgramError, register_errors

class MyProgError(ProgramError): ...
class DoomViolated(MyProgError):
    code = 61234
    msg = "doom was violated"

register_errors(MyProgError, MY_PROGRAM_ID)   # Custom(61234) *from that program*
```

The program id is what keeps two programs' codes apart. Anchor numbers user
errors from 6000 in **every** program, so any two of them define 6000, 6001, …
Resolution is keyed by `(program_id, code)`: a failure attributed to one program
never resolves to another's class, and a code that program does not define stays
`UnknownError` rather than borrowing a neighbour's meaning. Generated modules
pass their `PROGRAM_ID` automatically.

Omitting it still works and registers the codes *unscoped*, matching a failure
from any program — fine for a single-program project, ambiguous by construction
once there are two.

Matching a bare number is unaffected either way: `must_fail(6100)` compares
against the raised error's `.code` and never consults the registry.
