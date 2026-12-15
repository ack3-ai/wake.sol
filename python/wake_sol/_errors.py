"""Structured transaction errors (user-facing guide: ``docs/11-errors.md``).

A failed transaction **raises** — the raised object *is* the specific error, a
subclass of :class:`TransactionFailed`. Catch it by type::

    with must_fail(MyProgram.TooSmall):              # exact
        payer.tx(ix)
    with must_fail(AnchorError.ConstraintHasOne):    # a framework constraint
        payer.tx(ix)
    with must_fail(MyProgram.Error):                 # any error from that program
        payer.tx(ix)

Hierarchy (the vocabulary you pass to ``must_fail`` / ``may_fail`` / catch)::

    TransactionFailed                     # any failed tx
    ├─ SolanaError.<Variant>              # runtime native errors (name-keyed)
    ├─ AnchorError.<Name>                 # framework codes (< 6000), bundled
    ├─ ProgramError                       # base for program-defined codes
    │   ├─ <Program>Error.<Name>          # generated per IDL errors[] (>= 6000)
    │   ├─ SystemProgramError.<Name>      # builtin: native System program
    │   └─ TokenError                     # builtin: either token program
    │       ├─ Token.Error.<Name>         #   classic SPL Token (Token.<Name>)
    │       └─ Token2022.Error.<Name>     #   Token-2022, from the wake-sol-spl extension
    └─ UnknownError                       # a Custom(code) matched by nobody

The base classes live in :mod:`._errors_base`; the concrete leaf classes are real
``class`` statements in the generated :mod:`._errors_catalog` package (so type
checkers see ``AnchorError.ConstraintSeeds`` etc.). This module attaches those
leaves onto their bases at import (the ``setattr`` loop below) and owns the
raise-path resolver :func:`build`. The token leaves are the exception: like a
generated program's, they hang off the builder class (``Token.InsufficientFunds``),
which imports them in its class body. Token-2022's catalog belongs to the
``wake-sol-spl`` extension, which registers it with ``register_errors(...,
fallback=False)``; until it is imported, a Token-2022 code raises ``UnknownError``
with a hint naming the extension.

The raised instance carries the error-intrinsic scalars flat (``code``,
``instruction_index``, ``account_index``) and links the execution receipt as
``.tx`` (a ``TransactionResult``): ``ex.tx.logs``, ``ex.tx.call_trace`` — the last
also reachable as the ``ex.call_trace`` shortcut.
Matching is by *type*. Resolution is *program-scoped* and CPI-depth-independent
(the ``Custom`` code bubbles up unchanged): a user program's codes are keyed by
``(program_id, code)``, so two programs using the same number — which Anchor
guarantees, numbering user errors from 6000 in every program — stay distinct.
Anchor's own framework codes (< 6000) mean the same thing everywhere and stay a
program-independent fallback. Builtin (native) programs — System and SPL
Token/Token-2022 — are scoped the same way and additionally do not fall through
at all, because their enums start at 0 and would otherwise be read as Anchor
codes. Every scoped lookup uses the program the runtime attributed the failure
to (recovered from the call trace and passed to ``build`` as
``program_id``), so System's ``Custom(0)`` and Token's ``Custom(0)`` stay distinct.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

from ._addresses import SYSTEM_PROGRAM_ID, TOKEN_2022_PROGRAM_ID, TOKEN_PROGRAM_ID
from ._errors_base import (
    AnchorError as AnchorError,
    ProgramError as ProgramError,
    SolanaError as SolanaError,
    SystemProgramError as SystemProgramError,
    TokenError as TokenError,
    TransactionFailed as TransactionFailed,
    UnknownError as UnknownError,
)
from ._errors_catalog.anchor import BY_CODE as _ANCHOR_BY_CODE
from ._errors_catalog.solana import BY_NAME as _SOLANA_BY_NAME
from ._errors_catalog.system import BY_CODE as _SYSTEM_BY_CODE
from ._errors_catalog.token import BY_CODE as _TOKEN_BY_CODE

ANCHOR_USER_ERROR_OFFSET = 6000

# --- attach the generated leaves onto their bases -------------------------- #
def _attach_leaves() -> None:
    """Bind each generated leaf as an attribute of its base — e.g.
    ``AnchorError.ConstraintSeeds`` — the runtime side of the ``if TYPE_CHECKING:``
    member declarations in ``_errors_base``. Same names can coexist across catalogs
    (e.g. Solana/Token ``InsufficientFunds``): distinct classes on distinct bases,
    never sharing a namespace. (Token's leaves are bound by the builder classes.)"""
    for base, leaves in (
        (SolanaError, _SOLANA_BY_NAME.values()),
        (AnchorError, _ANCHOR_BY_CODE.values()),
        (SystemProgramError, _SYSTEM_BY_CODE.values()),
    ):
        for cls in leaves:
            setattr(base, cls.__name__, cls)


_attach_leaves()

# Originating-program address (base58) -> that program's {code: class} table.
# A program listed here never falls through to the Anchor or user tables: its
# codes start at 0 and would otherwise be read as Anchor codes. Extensions add to
# it with ``register_errors(..., fallback=False)``.
_BUILTIN_BY_PROGRAM: dict[str, dict[int, type]] = {
    str(SYSTEM_PROGRAM_ID): _SYSTEM_BY_CODE,
    # Classic Token's table stops at 19, so a code past that from it stays
    # UnknownError instead of being read as a Token-2022-only variant.
    str(TOKEN_PROGRAM_ID): _TOKEN_BY_CODE,
    # Token-2022's table comes from the wake-sol-spl extension. Until it is
    # imported every Token-2022 code is UnknownError, never a classic Token class:
    # a test must not match differently depending on whether it was imported.
    str(TOKEN_2022_PROGRAM_ID): {},
}

# Shown on an UnknownError from a program whose error names an extension provides;
# removed when that extension registers its catalog.
_UNKNOWN_HINTS: dict[str, str] = {
    str(TOKEN_2022_PROGRAM_ID): "Token-2022 error names come from the wake-sol-spl "
                                "extension: import wake_sol_spl",
}


# --- per-program registry (populated by generated modules at import) ------- #
#
# Keyed by ``(program_id, code)``, not by ``code`` alone. Anchor allocates user
# error codes from 6000 upward *per program*, so any two Anchor programs in one
# ``pytypes/`` define 6000, 6001, … — with a code-keyed table the class you got
# back depended on import order, and a failure in one program was reported as
# the other's error. The program is known at both ends (the generator emits it,
# and the runtime attributes the failure), so it belongs in the key.
#
# ``program_id`` is ``None`` for a base registered without one. Those entries act
# as a catch-all for any program: it keeps hand-written registrations working,
# and is the only way a bare ``build(code=...)`` with no program can resolve.
_PROGRAM_BY_CODE: dict[tuple[str | None, int], type] = {}


def register_errors(base_cls: type, program_id=None, *, fallback: bool = True) -> None:
    """Register a generated ``<Program>Error`` base so its ``Custom`` codes
    resolve to their specific subclasses on the raise path.

    Pass ``program_id`` — generated modules do — and the codes are scoped to that
    program, so two programs using the same number stay distinct. Without it the
    codes are registered unscoped and match a failure from *any* program, which
    is the pre-existing behaviour and is ambiguous by construction.

    With ``fallback=False`` (needs ``program_id``) the table is the program's
    only one: a code it lacks raises ``UnknownError`` instead of falling back to
    unscoped registrations and Anchor's framework codes. Use it for a native
    program whose codes start at 0, as the core does for System and SPL Token.

    Re-registering the same program refreshes its classes.
    """
    key = str(program_id) if program_id is not None else None
    table = {}
    for sub in base_cls.__subclasses__():
        code = getattr(sub, "code", None)
        if code is not None:
            table[code] = sub
    if not fallback:
        if key is None:
            raise ValueError("register_errors(fallback=False) needs a program_id")
        _BUILTIN_BY_PROGRAM[key] = table
        _UNKNOWN_HINTS.pop(key, None)
        return
    for code, sub in table.items():
        _PROGRAM_BY_CODE[(key, code)] = sub


def build(code=None, native=None, instruction_index=None, account_index=None,
          program_id=None):
    """Resolve raw error fields to the most specific ``TransactionFailed``
    subclass and instantiate it. Called by the Rust failure path; the runtime
    sets ``.tx`` afterwards. Resolution:

    * a native name → ``SolanaError`` subclass;
    * a ``Custom`` code from a known builtin program (``program_id`` is System /
      SPL Token / Token-2022) → that program's table, program-scoped — an
      uncatalogued builtin code stays ``UnknownError`` rather than being misread as
      an Anchor/user code;
    * otherwise the per-program table, keyed by ``(program_id, code)`` so two
      programs using the same number stay distinct → unscoped registrations →
      Anchor table (< 6000) → ``UnknownError``.

    ``program_id`` is the base58 of the program the runtime attributed the failure
    to. ``None`` (an error built by hand, or an untraced path) can only reach
    unscoped registrations and the Anchor table — a generated program's codes are
    not guessed at, because without a program there is nothing to guess from."""
    if native is not None:
        cls = _SOLANA_BY_NAME.get(native, SolanaError)
        return cls(instruction_index=instruction_index, account_index=account_index)
    if code is not None:
        builtin = _BUILTIN_BY_PROGRAM.get(program_id) if program_id is not None else None
        if builtin is not None:
            cls = builtin.get(code)  # program-scoped: no fall-through to Anchor/user tables
            if cls is None:
                return UnknownError(code=code, instruction_index=instruction_index,
                                    account_index=account_index,
                                    hint=_UNKNOWN_HINTS.get(program_id))
            return cls(code=code, instruction_index=instruction_index,
                       account_index=account_index)
        # Scoped to the failing program first; only then the unscoped entries,
        # which a caller opted into by registering without a program id. A code
        # belonging to some *other* program is never consulted — that is the
        # misreport this key exists to prevent.
        cls = _PROGRAM_BY_CODE.get((program_id, code))
        if cls is None:
            cls = _PROGRAM_BY_CODE.get((None, code))
        # The Anchor framework table is genuinely program-independent — 2001 is
        # ConstraintHasOne in every Anchor program — so it stays a fallback.
        if cls is None and code < ANCHOR_USER_ERROR_OFFSET:
            cls = _ANCHOR_BY_CODE.get(code)
        if cls is None:
            return UnknownError(code=code, instruction_index=instruction_index,
                                account_index=account_index)
        return cls(code=code, instruction_index=instruction_index,
                   account_index=account_index)
    return TransactionFailed(instruction_index=instruction_index,
                             account_index=account_index)


# --- failure context managers ---------------------------------------------- #
class ExceptionWrapper:
    """Handle yielded by :func:`must_fail` / :func:`may_fail`; its ``value`` is
    the caught :class:`TransactionFailed` (``None`` if the body succeeded)."""

    value: TransactionFailed | None = None


def _split_expected(expected: tuple) -> tuple[tuple[type, ...], frozenset[int]]:
    """Partition the CM arguments into exception *types* (matched by ``isinstance``)
    and bare int *codes* (matched against the raised error's ``.code``). No args
    means "any failed tx". Anything else is refused rather than silently ignored."""
    if not expected:
        return (TransactionFailed,), frozenset()
    types: list[type] = []
    codes: set[int] = set()
    for x in expected:
        if isinstance(x, bool):  # bool is an int subclass; not a valid error code
            raise TypeError(f"expected a TransactionFailed subclass or int code, got {x!r}")
        if isinstance(x, type) and issubclass(x, TransactionFailed):
            types.append(x)
        elif isinstance(x, int):
            codes.add(x)
        else:
            raise TypeError(
                "must_fail/may_fail takes TransactionFailed subclasses or int "
                f"error codes; got {x!r}"
            )
    return tuple(types), frozenset(codes)


def _matches(e: TransactionFailed, types: tuple[type, ...], codes: frozenset[int]) -> bool:
    return isinstance(e, types) or (e.code is not None and e.code in codes)


@contextmanager
def must_fail(*expected: type | int) -> Iterator[ExceptionWrapper]:
    """Assert the body fails with one of ``expected`` (a ``TransactionFailed``
    subclass, matched by type, or a bare int matched against the error's ``code``).
    No args means "must fail with anything". Raises ``AssertionError`` if the
    body succeeds; re-raises a failure that doesn't match. The caught exception is
    available as the wrapper's ``value``::

        with must_fail(AnchorError.ConstraintHasOne):
            payer.tx(ix)
        with must_fail(6100) as e:        # any program/Anchor code == 6100
            payer.tx(ix)
        assert e.value.instruction_index == 0
    """
    types, codes = _split_expected(expected)
    w = ExceptionWrapper()
    try:
        yield w
    except TransactionFailed as e:
        if not _matches(e, types, codes):
            raise
        w.value = e
        return
    raise AssertionError(f"expected a failure matching {list(expected) or [TransactionFailed]}, "
                         "but the transaction succeeded")


@contextmanager
def may_fail(*expected: type | int) -> Iterator[ExceptionWrapper]:
    """Like :func:`must_fail`, but the body is allowed to succeed. If it *does*
    fail, the error must match one of ``expected`` (else it re-raises) — useful
    for fuzzing inputs that may or may not fail. The caught error (or ``None``) is
    the wrapper's ``value``."""
    types, codes = _split_expected(expected)
    w = ExceptionWrapper()
    try:
        yield w
    except TransactionFailed as e:
        if not _matches(e, types, codes):
            raise
        w.value = e
