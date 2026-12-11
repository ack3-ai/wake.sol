[← Index](./index.md)

# 2 · Accounts

`Account` is a **handle to the account at an address** in an SVM — the lens through which you read that account's state and, when it holds a keypair, act as fee payer / signer. Two things the name elides:

- **It need not exist on-chain.** Every address has an account *slot*; "doesn't exist" just means empty / not-yet-created. Check `exists`; `lamports` reads 0 for such a slot, while `data` / `owner` / `executable` / `rent_epoch` raise until the account is funded.
- **It may or may not hold a private key.** It can sign only when created with a keypair (`Account.new()` / `Account.named()` / `Account.from_secret()`); a bare-address view or a PDA is read/inspect-only (`can_sign == False`).

## Creating / viewing / deriving

```python
from wake_sol import Account, Pubkey, svm

a = Account.new()                       # fresh keypair → can sign
n = Account.named("alice", sol(1))      # keypair derived from the name → can sign
b = Account.from_secret(secret_bytes)   # known 64-byte secret → can sign
v = Account(some_pubkey)                # bare-address view → cannot sign
pda, bump = Account.find_program_address([b"seed", a], program_id)
# the same address again, with the bump spelled out (no search)
pda2 = Account.create_program_address([b"seed", a, bytes([bump])], program_id)
```

A **seed** is raw bytes (`bytes` / `bytearray` / `memoryview`), or a `Pubkey` / `Account` contributing its 32 address bytes — so `a`, `a.pubkey` and `a.pubkey.to_bytes()` are interchangeable in that list. Unlike everywhere else an address is accepted, `str` and `int` are **refused** here: as a seed, `"vault"` means the UTF-8 literal rather than base58, and a small `int` means an index or bump rather than a 32-byte address, so guessing would quietly derive a *different, perfectly valid* PDA instead of raising. Spell it out — `b"vault"` for a literal, `Pubkey(x)` for an address.

`Account.new()` draws its keypair from `wake_sol.random`, so it is reproducible from the seed but changes when the seed does. `Account.named(name, lamports=0)` instead derives the keypair from `name` alone, without touching `wake_sol.random`: the same name gives the same address in every run, every process and every SVM. Use it for accounts a [fork cache](13-forking.md) must already contain, or any address a test needs to be stable. It also sets `label = name`, and airdrops `lamports` if they are non-zero.

All of these bind to the global `svm` unless you pass `svm=other` (see [§5](05-svm-and-sysvars.md)). Keypairs created via `Account.new()`/`from_secret()` are remembered process-wide, so the harness can sign for them automatically later (see [§3](03-transactions.md)).

When you only need the **address** (no SVM-bound handle), the same derivations exist on `Pubkey` and return a bare `Pubkey`:

```python
pda, bump = Pubkey.find_program_address([b"seed"], program_id)   # -> (Pubkey, int)
pda2 = Pubkey.create_program_address([b"seed", bytes([bump])], program_id)  # -> Pubkey
```

## Reading state

Every read delegates to the bound SVM, so a handle is always current:

```python
acc.pubkey        # Pubkey (the address)
acc.exists        # bool — is there an account at this address?
acc.lamports      # int  — balance (0 if it doesn't exist)
acc.data          # bytes — account data (raises if it doesn't exist)
acc.can_sign      # bool — does it hold a keypair?
acc.secret        # bytes — 64-byte secret (raises if no keypair)
acc.svm           # the LiteSVM this handle is bound to
```

`acc.sign(message)` produces a detached ed25519 signature over arbitrary bytes as a `SignedMessage` (raises if the account can't sign) — for the signature-verification precompiles and off-chain signature checks; see [§9](09-signing-and-precompiles.md).

> `lamports` is typed `u64`, so it flows straight into builder args / struct fields of that width without a type-checker complaint. See [§6](06-types-and-encoding.md).

## Funding & seeding accounts

Three ways to put state at an address:

```python
# 1. airdrop lamports (creates/credits the account)
svm.airdrop(acc, sol(1))          # or the lamport count itself: 1_000_000_000

# 2. overwrite the whole account (lamports + data + owner + flags)
svm.set_account(addr, lamports=2_000_000, data=b"...", owner=some_program,
                executable=False, rent_epoch=0)

# 3. write the balance alone, leaving data / owner / flags untouched
acc.lamports = 2_000_000
acc.lamports += 500        # top up
acc.lamports -= 500        # burn
```

Every amount here is raw **lamports**, the runtime's own unit. `sol(x)` converts from SOL when a literal count is unreadable — `sol(1)`, `sol("1.5")`, `sol("0.000000001")` (one lamport) — and `LAMPORTS_PER_SOL` is the scale itself. It converts exactly or not at all: an amount that isn't a whole number of lamports raises rather than round, since the chain has no finer unit and rounding would change the value an assertion is about. Fractions are written as strings or `Decimal`; a `float` is refused, because it does not hold a decimal amount exactly — `1.001 * 10**9` is 1000999999, a silent lamport short.

All three are **cheatcodes** — they mint and burn lamports out of thin air, which no real chain permits. `acc.lamports = …` is the quietest of them: no transaction, no fee, no `TransactionResult`, just a state write. Two edges to know:

- **Assigning 0 deletes the account** — data and owner go with it. That is faithful to Solana, where a zero-lamport account is reaped, but it makes `acc.lamports = 0` a rather bigger hammer than it looks. To drain an account and keep its data, leave it a lamport.
- **A balance can't go negative.** `acc.lamports -= too_much` raises `ValueError` (Python does the subtraction, so the setter sees the negative result and reports it against the current balance).

Writing the balance of a *program* account re-loads its ELF into the program cache, and writing a *sysvar* account re-parses its data into the sysvar cache — correct, but not free.

`set_account` is how you seed arbitrary program state for a test — e.g. write a Borsh-encoded account body (with its 8-byte discriminator) produced by `SomeAccount(...).encode()` (see [§6](06-types-and-encoding.md)):

```python
data = MyAccount(owner=alice.pubkey, amount=42).encode()   # discriminator + body
svm.set_account(pda, lamports=svm.minimum_balance_for_rent_exemption(len(data)),
                data=data, owner=PROGRAM_ID)
```

Make an account rent-exempt with `svm.minimum_balance_for_rent_exemption(space)` (see [§5](05-svm-and-sysvars.md)).

## Token balances and state

The token builders (`svm.token`, `svm.token_2022`, [§7](07-programs-and-addresses.md)) only build instructions. Reading a mint or token account, and setting a token balance, sit next to `svm.airdrop`:

```python
acct = svm.token_account(ata)     # -> TokenAccount
acct.mint, acct.owner, acct.amount, acct.delegate, acct.delegated_amount
acct.state, acct.frozen, acct.close_authority, acct.is_native

m = svm.token_mint(mint)          # -> TokenMint
m.supply, m.decimals, m.mint_authority, m.freeze_authority

ata = svm.deal_token(alice, mint, 1_000 * 10**6)   # set alice's balance; returns her ATA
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
cfg = svm.token_mint(mint).transfer_fee_config
alice.tx(T.transfer_checked(amount, 6, source=a, mint=mint, destination=b, authority=alice))
assert svm.token_account(b).amount == before + amount - cfg.fee(amount)
```

**`svm.deal_token(owner, mint, amount, adjust_supply=True)`** is a cheatcode, like Foundry's `deal`: it sets `owner`'s balance in their associated token account to `amount`. If the account is missing it is first created with the real ATA instruction, so a Token-2022 account gets the size and extensions the mint requires (`ImmutableOwner`, `TransferFeeAmount`, …). The fee is paid by a fixed internal account, not by `owner`, which needs no lamports. Only the 8 amount bytes are then written; every extension is kept. With `adjust_supply` (the default) the mint's supply moves by the same difference, so supply invariants keep holding. It also works on a [fork](13-forking.md), for example to give an account mainnet USDC whose mint authority you do not hold. Pass `adjust_supply=False` to leave the supply untouched. The native (wrapped SOL) mints raise `NotImplementedError`: their balance is backed by lamports, so fund the account and send `sync_native` instead.

## Labels

Assign a human name to an address; it shows up in call-trace rendering and `str(account)`:

```python
alice.label = "alice"
str(alice)            # "alice"  (else a truncated base58, or a well-known program name)
```

## Equality & hashing

Two `Account`s are equal when they share the same address (keypair ignored), and they hash by address — so they work as dict keys / set members.
