"""The API for wake.sol extensions.

An extension is a separate package (for example ``wake-sol-spl`` in
``extensions/spl``) that adds support for more programs. It imports from
``wake_sol`` and from this module only, never from ``wake_sol._*``, so it keeps
working when it moves to its own repository. Everything an extension registers
takes effect when the extension is imported; installing it alone changes nothing.

* :func:`register_program` makes the call trace decode a program's instructions.
  Registering a program id again replaces its interface, so an extension can
  widen what the core decodes for a program.
* :func:`register_errors` makes a failed transaction raise a program's named
  errors. Pass ``fallback=False`` for a native program whose codes start at 0, so
  an unknown code raises ``UnknownError`` instead of being read as an Anchor code.
* :func:`token_base_interface` is the SPL Token base instruction set, for a
  program that extends it (Token-2022).
"""

from ._errors import register_errors
from ._interface import ProgramInterface
from ._interface import register as register_program
from ._programs.token import base_interface as token_base_interface

__all__ = [
    "ProgramInterface",
    "register_errors",
    "register_program",
    "token_base_interface",
]
