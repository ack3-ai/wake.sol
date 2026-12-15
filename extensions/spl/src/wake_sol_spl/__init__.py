"""wake-sol-spl: Token-2022 and token-state helpers for wake.sol.

Importing it registers Token-2022 with the core: call traces decode its
extension instructions, and failed transactions raise ``Token2022.<Name>``
errors instead of ``UnknownError``. Import it once, for example in
``conftest.py``::

    import wake_sol_spl  # noqa: F401

What it adds:

* ``Token2022``: builders for Token-2022 (every classic ``Token`` builder, sent
  to Token-2022, plus the extension ones), ``ExtensionType``, and the
  ``mint_len`` / ``account_len`` size helpers. Its errors: ``Token2022.MintPaused``,
  ``Token2022.Error``.
* ``token_mint(svm, mint)`` / ``token_account(svm, account)``: typed readers for
  either token program, extensions included.
* ``deal_token(svm, owner, mint, amount)``: set a token balance (a cheatcode).

Built on the public ``wake_sol`` and ``wake_sol.ext`` API only.
"""

from .state import (
    MetadataPointer,
    TokenAccount,
    TokenMetadata,
    TokenMint,
    TransferFee,
    TransferFeeConfig,
    deal_token,
    token_account,
    token_mint,
)
from .token_2022 import ExtensionType, Token2022

#: Any error from Token-2022, as generated programs alias theirs.
Token2022Error = Token2022.Error

__all__ = [
    "ExtensionType",
    "MetadataPointer",
    "Token2022",
    "Token2022Error",
    "TokenAccount",
    "TokenMetadata",
    "TokenMint",
    "TransferFee",
    "TransferFeeConfig",
    "deal_token",
    "token_account",
    "token_mint",
]
