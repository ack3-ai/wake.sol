"""Token-2022's error catalog and how its codes resolve, once wake_sol_spl is
imported (it registers the catalog). Triggering the errors against the real
program is in `test_spl_token_2022_errors.py`.

Resolution is checked through ``wake_sol._errors.build``, the function the
runtime calls on a failure; it is not public API, so these tests may need
updating if the core changes it.
"""

from wake_sol import TOKEN_2022_PROGRAM_ID, TOKEN_PROGRAM_ID, Token, TokenError, UnknownError
from wake_sol import _errors as E
import wake_sol_spl
from wake_sol_spl import Token2022
from wake_sol_spl._errors import BY_CODE as T22

_TOKEN = str(TOKEN_PROGRAM_ID)


def test_token_errors_resolve_to_their_own_program():
    # The same shared code is a different class per program: each program's
    # leaves sit under its own `Error`, and the two bases are siblings.
    t22 = str(TOKEN_2022_PROGRAM_ID)
    classic, t22_err = E.build(code=17, program_id=_TOKEN), E.build(code=17, program_id=t22)
    assert type(classic) is Token.AccountFrozen and type(t22_err) is Token2022.AccountFrozen
    assert not isinstance(classic, Token2022.Error) and not isinstance(t22_err, Token.Error)
    assert isinstance(classic, TokenError) and isinstance(t22_err, TokenError)


def test_token_error_classes_are_per_program():
    import wake_sol
    # Token2022 subclasses Token for the builders; it must not inherit the leaves.
    assert Token2022.InsufficientFunds is not Token.InsufficientFunds
    assert Token2022.Error is not Token.Error
    assert not issubclass(Token2022.Error, Token.Error)
    assert not issubclass(Token.Error, Token2022.Error)
    assert issubclass(Token.Error, TokenError) and issubclass(Token2022.Error, TokenError)
    assert issubclass(Token2022.MintPaused, Token2022.Error)
    assert not hasattr(Token, "MintPaused")          # classic stops at code 19
    assert not hasattr(TokenError, "InsufficientFunds")   # no flat leaves
    for cls in (Token, Token2022):
        for name in ("InsufficientFunds", "AccountFrozen", "InvalidState"):
            assert getattr(cls, name).__qualname__ == f"{cls.__name__}.{name}"
    assert wake_sol.SplTokenError is Token.Error
    assert wake_sol_spl.Token2022Error is Token2022.Error


def test_token_2022_extension_codes_resolve_only_for_token_2022():
    t22 = str(TOKEN_2022_PROGRAM_ID)
    for code, cls in ((30, Token2022.TransferFeeExceedsMaximum), (36, Token2022.NoMemo),
                      (42, Token2022.CpiGuardTransferBlocked), (67, Token2022.MintPaused),
                      (68, Token2022.PendingBalanceNonZero)):
        e = E.build(code=code, program_id=t22)
        assert type(e) is cls and e.code == code and e.msg
    # Classic Token never raises a code past 19: it stays bare, not misread.
    e = E.build(code=67, program_id=_TOKEN)
    assert isinstance(e, UnknownError) and e.code == 67
    e = E.build(code=69, program_id=t22)
    assert isinstance(e, UnknownError) and e.hint is None   # registered: no hint


def test_token_catalog_matches_upstream_numbering():
    CLASSIC = {c.code: c for c in Token.Error.__subclasses__()}
    assert sorted(T22) == list(range(69))
    assert sorted(CLASSIC) == list(range(20))
    # the shared codes carry the same names in both programs
    assert all(CLASSIC[c].__name__ == T22[c].__name__ for c in CLASSIC)
    # spot checks against token-2022 program@v10.0.0 `interface/src/error.rs`
    assert T22[13] is Token2022.InvalidState and CLASSIC[13] is Token.InvalidState
    assert T22[20] is Token2022.ExtensionTypeMismatch
    assert T22[41] is Token2022.CpiGuardSettingsLocked
    assert T22[48] is Token2022.ExtensionNotFound
