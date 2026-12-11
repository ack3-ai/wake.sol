"""Regression tests for TransactionFailed.__eq__ / __hash__.

Uses the built-in SPL Token catalog rather than a generated program: the
semantics under test belong to `_errors_base`, and the catalog already supplies
the shape they need — two sibling errors with distinct codes under a per-program
base (`Token.Error`), itself under `TokenError` and the `ProgramError` category. Generated
`pytypes` errors have the same shape (see `test_gen.py`), so they compare
identically.
"""
from wake_sol import ProgramError, Token, TokenError
from wake_sol._errors_base import TransactionFailed


def test_instance_and_class_forms():
    caught = Token.InsufficientFunds(instruction_index=0)
    assert caught == Token.InsufficientFunds()   # instance: type + code
    assert caught == Token.InsufficientFunds     # class: isinstance
    assert caught == Token.Error                      # program base
    assert caught == TokenError                       # either token program
    assert caught == ProgramError                     # category base
    assert caught == TransactionFailed                # root
    assert Token.InsufficientFunds == caught     # reflected


def test_negatives_and_foreign_types():
    caught = Token.InsufficientFunds(instruction_index=0)
    assert caught != Token.OwnerMismatch()
    assert caught != Token.OwnerMismatch
    assert caught != 1 and caught != "x" and caught is not None
    assert not (caught == object)      # non-error class -> NotImplemented -> False


def test_positional_detail_ignored_but_readable():
    a = Token.InsufficientFunds(instruction_index=0)
    b = Token.InsufficientFunds(instruction_index=3, account_index=2)
    assert a == b                                     # where != which
    assert a.instruction_index == 0 and b.instruction_index == 3


def test_hashable_and_consistent():
    a = Token.InsufficientFunds(instruction_index=0)
    b = Token.InsufficientFunds()
    assert hash(a) == hash(b)
    assert len({a, b}) == 1
    assert len({a, Token.OwnerMismatch()}) == 2
