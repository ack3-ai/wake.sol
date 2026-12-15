"""`Account.named` and the token address constants. The token state readers
and `deal_token` are tested in the wake-sol-spl extension (extensions/spl)."""

from wake_sol import (
    MEMO_PROGRAM_ID,
    NATIVE_MINT,
    NATIVE_MINT_2022,
    TOKEN_2022_PROGRAM_ID,
    TOKEN_PROGRAM_ID,
    Account,
    LiteSVM,
    Pubkey,
    Token,
    random,
    svm,
)


# --------------------------------------------------------------------------- #
# Account.named + constants
# --------------------------------------------------------------------------- #
def test_account_named_is_stable_and_leaves_random_alone():
    state = random.getstate()
    a = Account.named("alice")
    assert random.getstate() == state
    assert Account.named("alice").pubkey == a.pubkey
    assert Account.named("bob").pubkey != a.pubkey
    assert a.label == "alice" and a.can_sign
    # derived from the name alone: the same address in every process and run
    assert str(a.pubkey) == str(Account.named("alice", svm=LiteSVM()).pubkey)


def test_account_named_airdrops():
    whale = Account.named("whale", 5 * 10**9)
    assert whale.lamports == 5 * 10**9
    whale.tx(svm.system.transfer(10**6, from_=whale, to=Account.new()))   # can sign


def test_constants():
    assert MEMO_PROGRAM_ID == Pubkey("MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr")
    assert NATIVE_MINT == Pubkey("So11111111111111111111111111111111111111112")
    assert NATIVE_MINT_2022 == Pubkey("9pan9bMn5HatX4EJdBwg9VgCa7Uz5HL8N1m5D3NdXejP")
    assert Account(MEMO_PROGRAM_ID).executable                    # preloaded by LiteSVM
    assert TOKEN_2022_PROGRAM_ID == Pubkey("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb")
    assert TOKEN_PROGRAM_ID == Token.program_id
