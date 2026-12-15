[← Index](./index.md)

# 5 · The SVM & sysvars

`svm` is the process-global [`LiteSVM`](https://github.com/LiteSVM/litesvm) instance. Make independent chains with `LiteSVM()` and bind accounts to them with `Account(addr, svm=other)`.

```python
from wake_sol import svm, LiteSVM
chain_b = LiteSVM()                  # separate state
chain_b = LiteSVM(sigverify=False, blockhash_check=False)
```

## Config toggles

```python
svm.sigverify = False           # skip signature verification
svm.blockhash_check = False     # skip recent-blockhash check
svm.transaction_history = False # allow duplicate (byte-identical) transactions
```

Each is also a constructor keyword (`LiteSVM(sigverify=False, …)`) and toggles in place, preserving account state. A `LiteSVM` starts with all three on. Under pytest the plugin resets the global `svm` before each test to `sigverify=False`, `blockhash_check=True` and `transaction_history=True`, whatever the previous test set; `svm.reset()` keeps the current values.

### Signature verification

Under pytest, signature verification is **off by default**, in unit tests and fuzz tests alike. This matches Solidity test tools, where a test acts as any address without signing, and Solana fuzzers such as Mollusk and Trident. It is the biggest speed setting: verifying signatures costs about 35 µs per transaction, often more than the program's own execution ([Coverage](15-coverage.md)), and with `transaction_history` also off (as inside `FuzzTest.run`), `tx` skips ed25519 signing entirely.

The program's own signer checks still run: they read the instruction's signer flags, not the signatures. What changes is `tx`: it no longer refuses a required signer whose key the harness doesn't hold, and fills in a placeholder signature instead ([Transactions](03-transactions.md)). So a test or flow that marks the wrong account as signer sends a transaction no real cluster would accept, and can report a false finding or prove an attack that needs a key the attacker doesn't have.

It also turns off replay rejection. litesvm checks for duplicate transactions only while `sigverify` is on, so with it off a byte-identical transaction runs again even with `transaction_history` on ([Transaction history](#transaction-history--duplicate-transactions) below).

Turn real signing on where that matters, such as a proof of concept that must show the attack is possible with the attacker's own keys, or a test that relies on duplicates being rejected:

```python
svm.sigverify = True          # in a test body; in a fuzz test, in pre_sequence
```

The plugin turns it off again before the next test. A `LiteSVM()` you construct yourself starts with it on.

### Transaction history & duplicate transactions

`transaction_history` controls litesvm's per-**signature** deduplication. A transaction's signature is fixed by its message (instructions + accounts + recent blockhash) and signers, so two *byte-identical* transactions have the *same* signature. With history on, the second is rejected as `AlreadyProcessed`; with it off, it runs again. litesvm only checks while `sigverify` is on, so a duplicate-rejection test under pytest also sets `svm.sigverify = True`.

**The default differs by context — this is deliberate, and the subtle part:**

| Context | `transaction_history` | Behavior |
| --- | --- | --- |
| `LiteSVM()` outside pytest | **`True`** (default) | a repeated identical tx → `AlreadyProcessed` |
| a pytest test (the global `svm`) | **`True`**, but `sigverify` is off | repeated identical txs execute again, until you set `svm.sigverify = True` |
| inside `FuzzTest.run(...)` | **`False`** (default) | repeated identical txs just execute again |

Why the flip: a fuzz flow routinely re-sends the same instruction. On a real cluster you'd resubmit under a fresh recent blockhash (so a new signature); litesvm has no moving blockhash, so identical txs would otherwise collide. `run()` turns history off so a fuzzer can re-issue the same action freely. Override it per run with `MyFuzz.run(..., transaction_history=True)`, or set `svm.transaction_history` directly. The pytest plugin restores `True` before every test, so a fuzz run never leaks the setting into the next test.

Two things to know when it's off:

- A byte-identical transaction can apply **twice** — impossible on a real cluster, where a signature lands exactly once. That matches a fuzzer's intent (each flow = one real action), but **if you're specifically auditing replay / idempotency, re-enable it (`transaction_history=True`) and set `svm.sigverify = True` in `pre_sequence`.**
- litesvm keeps no per-signature history while it's off, so the dedup above is the only thing that changes (the harness exposes no transaction-lookup API either way). The `TransactionResult` returned by `tx()` / `simulate()` is unaffected.

If you want per-signature uniqueness *without* the dedup papercut, keep history on and rotate the blockhash yourself with `svm.expire_blockhash()` before each send — the faithful analogue of resubmitting on-chain.

## Feature gates

The runtime starts from **mainnet-beta's feature set** (a pinned snapshot), so behavior matches mainnet out of the box. You can query and flip individual feature-gate pubkeys:

```python
from wake_sol import LiteSVM, Pubkey

PICO_INFLATION = Pubkey("4RWNif6C2WCNiKVW7otP4G7dkmkHGyKQWRpuZ1pxKU5m")

svm.is_feature_active(PICO_INFLATION)   # True — active on mainnet
```

Set the feature set **at construction** with `activate=` / `deactivate=` (deltas applied on top of the mainnet baseline) — e.g. to test behavior *before* a feature activated, or a not-yet-live one:

```python
svm = LiteSVM(deactivate=[PICO_INFLATION], activate=[SOME_PENDING_FEATURE])
```

Or change it **on a live SVM** with the `activate_features` / `deactivate_features` cheatcodes — these rebuild the runtime under the new feature set (and recompile deployed programs) while **preserving account state**, mirroring a mainnet feature activation at an epoch boundary:

```python
svm.activate_features(SOME_PENDING_FEATURE)     # account balances etc. survive
svm.deactivate_features(SOME_PENDING_FEATURE)
```

A common guard is to skip a test when a feature it depends on isn't active:

```python
if not svm.is_feature_active(FEATURE):
    pytest.skip("requires FEATURE")
```

## Accounts, programs, blockhash, slot

```python
svm.airdrop(addr, lamports)                         # credit lamports
svm.set_account(addr, lamports=…, data=…, owner=…)  # overwrite an account
svm.minimum_balance_for_rent_exemption(space)       # rent-exempt min for `space` bytes
svm.latest_blockhash()                              # current blockhash (bytes)
svm.expire_blockhash()                              # force a new blockhash
svm.warp_to_slot(slot)                              # jump the clock to `slot`
svm.add_program_from_file(program_id, path)         # deploy a BPF program (str or Path)
svm.add_program(program_id, so_bytes)
svm.send_transaction(tx_bytes); svm.simulate_transaction(tx_bytes)
svm.reset()                                         # wipe all accounts back to genesis
```

Built-in program builders live here too: `svm.system` and `svm.token` (see [Programs & addresses](07-programs-and-addresses.md)).

The SVM also hosts two larger features with their own pages: **Address Lookup Tables** (`svm.create_lookup_table`, `svm.address_lookup_table`) → [Lookup tables](12-lookup-tables.md), and **mainnet forking** (`svm.fork`, `svm.fork_programs`, …) → [Mainnet forking](13-forking.md).

## Computing rent

You don't read the rent sysvar to size a deposit — ask the SVM:

```python
svm.minimum_balance_for_rent_exemption(0)     # 890880   (empty account)
svm.minimum_balance_for_rent_exemption(165)   # 2039280  (SPL token account)
```

## Transaction fees

Fees are exposed as an immutable snapshot and changed with a partial,
keyword-only setter. Compute-fee bins map a maximum compute-unit limit to a fee
in lamports; their order in the input mapping does not matter.

```python
svm.fees
# FeeStructure(lamports_per_signature=0, lamports_per_write_lock=0,
#              compute_fee_bins={1400000: 0})

svm.set_fees(lamports_per_signature=5_000)  # opt into mainnet's signature fee
svm.set_fees(compute_fee_bins={200_000: 0, 1_400_000: 1_000})
```

Omitted fields remain unchanged. An empty `compute_fee_bins={}` explicitly
removes all base compute fees. `reset()` restores the fee configuration passed
to the `LiteSVM(...)` constructor.

## Sysvars

Cluster parameters (clock, rent, …) are exposed as typed objects. **Reads** go through litesvm's `get_sysvar`; **writes** through `set_sysvar`, which updates the cached sysvar the runtime actually uses during execution (not just the backing account). Setters are **partial** — only the keywords you pass change; the rest keep their values.

### Clock (time / slot travel)

```python
c = svm.clock        # Clock(slot, epoch, unix_timestamp, epoch_start_timestamp, leader_schedule_epoch)
c.unix_timestamp, c.slot, c.epoch

svm.set_clock(unix_timestamp=1_900_000_000, slot=12_345)   # epoch etc. untouched
svm.warp_to_timestamp(2_000_000_000)                       # set only block time
svm.warp_to_slot(500)                                      # jump slot (recomputes epoch)
```

### Rent

```python
r = svm.rent          # Rent(lamports_per_byte_year, exemption_threshold, burn_percent)
svm.set_rent(burn_percent=0)                # disable rent burn for a test
```

(For "what balance is rent-exempt", prefer `minimum_balance_for_rent_exemption` above.)

### Epoch schedule & last-restart slot

```python
es = svm.epoch_schedule   # EpochSchedule(slots_per_epoch, leader_schedule_slot_offset, warmup, …)
svm.set_epoch_schedule(warmup=False)

svm.last_restart_slot           # int
svm.set_last_restart_slot(7)
```

### Read-only sysvars

```python
svm.epoch_rewards        # EpochRewards(distribution_starting_block_height, num_partitions,
                         #              parent_blockhash: bytes, total_points, …)
svm.slot_hashes          # list[tuple[int, bytes]] — [(slot, hash_bytes), …], newest first
```

> The sysvar value objects (`Clock`, `Rent`, `EpochSchedule`, `EpochRewards`) are importable from `wake_sol` for type annotations. `StakeHistory` isn't currently wrapped.
