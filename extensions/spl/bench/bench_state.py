"""Benchmark wake-sol-spl's token-state helpers against the core alone.

Each helper is compared with what a test would otherwise do using only the core:
read the raw account bytes and unpack a field, or overwrite the account. A
token transfer is included for scale, since a test usually reads state around
transactions.

    .venv/bin/python extensions/spl/bench/bench_state.py [--number N]

Prints the median time per call over 5 runs, in microseconds. Build the core
with ``maturin develop --release`` first: a debug build slows the core's side.
"""

from __future__ import annotations

import argparse
import statistics
import struct
import timeit

from wake_sol import Account, Token, svm
from wake_sol_spl import ExtensionType as E
from wake_sol_spl import Token2022, deal_token, token_account, token_mint

DEC = 6


def _mint(tok, admin, extensions=(), *setup):
    mint = Account.new()
    n = Token2022.mint_len(extensions) if extensions else 82
    admin.tx(svm.system.create_account(svm.minimum_balance_for_rent_exemption(n), n,
                                       tok.program_id, from_=admin, to=mint),
             *(f(mint) for f in setup),
             tok.initialize_mint2(DEC, admin, admin, mint=mint))
    return mint


def _setup():
    admin = Account.new()
    svm.airdrop(admin, 10**12)
    classic = _mint(Token, admin)
    fee = _mint(Token2022, admin, [E.TransferFeeConfig],
                lambda m: Token2022.initialize_transfer_fee_config(admin, admin, 250, 5_000,
                                                                   mint=m))
    alice, bob = Account.new(), Account.new()
    svm.airdrop(alice, 10**12)   # pays the reference transfer's fees
    a = deal_token(svm, alice, classic, 10**12)
    b = deal_token(svm, bob, classic, 0)
    t22 = deal_token(svm, alice, fee, 10**9)
    return {"admin": admin, "classic": classic, "fee": fee, "alice": alice,
            "a": a, "b": b, "t22": t22}


def _cases(s):
    a, t22, classic, fee, alice = s["a"], s["t22"], s["classic"], s["fee"], s["alice"]
    amount = struct.Struct("<Q")

    def raw_amount():
        return amount.unpack_from(Account(a).data, 64)[0]

    def raw_set_amount():
        acc = Account(a)
        data = bytearray(acc.data)
        data[64:72] = (5).to_bytes(8, "little")
        svm.set_account(acc, lamports=acc.lamports, data=bytes(data), owner=acc.owner)

    transfer = Token.transfer_checked(1, DEC, source=a, mint=classic, destination=s["b"],
                                      authority=alice)
    return [
        ("core: Account(ata).data + unpack amount", raw_amount),
        ("token_account(svm, ata)  classic", lambda: token_account(svm, a)),
        ("token_account(svm, ata)  Token-2022 + ext", lambda: token_account(svm, t22)),
        ("token_mint(svm, mint)    classic", lambda: token_mint(svm, classic)),
        ("token_mint(svm, mint)    Token-2022 + fee", lambda: token_mint(svm, fee)),
        # before the cases below, which overwrite alice's balance
        ("reference: Token.transfer_checked tx", lambda: alice.tx(transfer)),
        ("core: set_account(amount bytes)", raw_set_amount),
        ("deal_token(svm, ...)     existing ATA", lambda: deal_token(svm, alice, classic, 7)),
    ]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--number", type=int, default=2_000, help="calls per run")
    args = ap.parse_args(argv)

    svm.sigverify = False          # as under pytest
    svm.transaction_history = False  # so the repeated transfer is not deduplicated
    cases = _cases(_setup())
    width = max(len(name) for name, _ in cases)
    print(f"{'case':<{width}}  µs/call")
    for name, fn in cases:
        runs = timeit.repeat(fn, number=args.number, repeat=5)
        print(f"{name:<{width}}  {statistics.median(runs) / args.number * 1e6:8.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
