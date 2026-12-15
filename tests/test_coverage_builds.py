"""Coverage across builds: SBF v1 sidecars, the coverage build standing in for
the normal one, and two builds of one program in one run.

Needs two builds of native-counter, one per SBF version:

    cd programs/native-counter
    cargo build-sbf --disable-remap-cwd                  # v0: target/deploy
    wake-sol build --cov                                 # v1: target/coverage

Each test copies the artifacts it needs into its own target folder, so it
controls exactly which sidecars sit next to which deployed file, and uses its
own program id, because registered debug ELFs are process-global and outlive a
test.
"""

import os
import shutil
from pathlib import Path

import pytest

from wake_sol import Account, Instruction, Pubkey, coverage, svm, writable

_PROGRAM = Path(__file__).parent.parent / "programs/native-counter"
_V0_DEPLOY = _PROGRAM / "target/deploy/native_counter.so"
_V0_DEBUG = _PROGRAM / "target/sbpf-solana-solana/release/native_counter.so"
_V1_DEPLOY = _PROGRAM / "target/coverage/deploy/native_counter.so"
_V1_DEBUG = _PROGRAM / "target/coverage/sbpfv1-solana-solana/release/native_counter.so"
_SRC = _PROGRAM / "src/lib.rs"

pytestmark = pytest.mark.skipif(
    not all(p.exists() for p in (_V0_DEPLOY, _V0_DEBUG, _V1_DEPLOY, _V1_DEBUG)),
    reason="native-counter v0 and v1 builds missing (run: cd programs/native-counter "
           "&& cargo build-sbf --disable-remap-cwd && wake-sol build --cov)",
)

_V0 = "sbpf-solana-solana"
_V1 = "sbpfv1-solana-solana"


def _line_of(needle: str) -> int:
    for i, text in enumerate(_SRC.read_text().splitlines(), start=1):
        if needle in text:
            return i
    raise AssertionError(f"{needle!r} not found in {_SRC}")


def _place(src: Path, dst: Path, mtime: float = None) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src, dst)
    if mtime is not None:
        os.utime(dst, (mtime, mtime))
    return dst


def _stamp(out: Path, mtime: float) -> None:
    stamp = out / "wake-sol-build.json"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.write_text("{}\n")
    os.utime(stamp, (mtime, mtime))


@pytest.fixture
def traced():
    """Coverage armed on a fresh SVM, and switched off again afterwards."""
    coverage.enable()
    coverage.reset()
    try:
        svm.reset()
        yield
    finally:
        coverage.disable()
        coverage.reset()
        svm.reset()


def _increment(program_id: Pubkey, n: int) -> None:
    svm.transaction_history = False  # byte-identical txs, sent repeatedly
    payer = Account.new()
    svm.airdrop(payer, 1_000_000_000)
    counter = Account.new()
    svm.set_account(
        counter,
        lamports=svm.minimum_balance_for_rent_exemption(8),
        data=bytes(8),
        owner=program_id,
    )
    for _ in range(n):
        payer.tx(Instruction(program_id, [writable(counter)], b""))
    assert int.from_bytes(counter.data[:8], "little") == n


def _entries(report: dict, program_id: Pubkey) -> list:
    return [p for p in report["programs"] if p["program_id"] == str(program_id)]


def _count(report: dict, statement: str) -> int:
    return report["files"][str(_SRC)][_line_of(statement)]


def test_v1_sidecar_is_found(traced, tmp_path):
    """`cargo build-sbf --arch v1` puts the unstripped build in
    `sbpfv1-solana-solana/`, not `sbpf-solana-solana/`."""
    program_id = Pubkey(os.urandom(32))
    deploy = _place(_V1_DEPLOY, tmp_path / "target/deploy/native_counter.so")
    _place(_V1_DEBUG, tmp_path / f"target/{_V1}/release/native_counter.so")

    svm.add_program_from_file(program_id, deploy)
    _increment(program_id, 2)

    report = coverage.report([_PROGRAM])
    [entry] = _entries(report, program_id)
    assert entry["has_debug_info"] and not entry["text_mismatch"]
    assert _V1 in entry["debug_elf_path"]
    assert _count(report, "let value = u64::from_le_bytes") == 2


def test_matching_sidecar_wins_over_a_stale_one(traced, tmp_path):
    """A target folder holding sidecars of two arches resolves against the one
    whose `.text` matches the deployed file, whichever is newer."""
    program_id = Pubkey(os.urandom(32))
    deploy = _place(_V1_DEPLOY, tmp_path / "target/deploy/native_counter.so")
    _place(_V1_DEBUG, tmp_path / f"target/{_V1}/release/native_counter.so", mtime=1_000)
    _place(_V0_DEBUG, tmp_path / f"target/{_V0}/release/native_counter.so", mtime=2_000)

    svm.add_program_from_file(program_id, deploy)
    _increment(program_id, 1)

    [entry] = _entries(coverage.report([_PROGRAM]), program_id)
    assert not entry["text_mismatch"]
    assert _V1 in entry["debug_elf_path"]


def test_found_sidecar_does_not_replace_an_explicit_one(traced, tmp_path):
    """Registering the right ELF and then deploying next to a stale sidecar
    used to let the stale one replace it."""
    program_id = Pubkey(os.urandom(32))
    deploy = _place(_V1_DEPLOY, tmp_path / "target/deploy/native_counter.so")
    _place(_V0_DEBUG, tmp_path / f"target/{_V0}/release/native_counter.so")

    coverage.add_debug_elf(program_id, _V1_DEBUG)
    svm.add_program_from_file(program_id, deploy)
    _increment(program_id, 1)

    [entry] = _entries(coverage.report([_PROGRAM]), program_id)
    assert entry["has_debug_info"] and not entry["text_mismatch"]
    assert entry["debug_elf_path"] == str(_V1_DEBUG)


def test_only_a_stale_sidecar_is_reported_as_a_mismatch(traced, tmp_path):
    program_id = Pubkey(os.urandom(32))
    deploy = _place(_V1_DEPLOY, tmp_path / "target/deploy/native_counter.so")
    _place(_V0_DEBUG, tmp_path / f"target/{_V0}/release/native_counter.so")

    svm.add_program_from_file(program_id, deploy)
    _increment(program_id, 1)

    report = coverage.report([_PROGRAM])
    [entry] = _entries(report, program_id)
    assert entry["text_mismatch"]
    assert _V0 in entry["debug_elf_path"]
    assert entry["deployed_path"] == str(deploy)
    assert "does not match" in coverage.summary(data=report)


def test_two_builds_of_one_program_keep_their_own_lines(traced, tmp_path):
    """One run deploying the normal build in one test and the coverage build in
    another: each build resolves against its own debug ELF, and the counts add
    up across them."""
    program_id = Pubkey(os.urandom(32))
    v0 = _place(_V0_DEPLOY, tmp_path / "a/target/deploy/native_counter.so")
    _place(_V0_DEBUG, tmp_path / f"a/target/{_V0}/release/native_counter.so")
    v1 = _place(_V1_DEPLOY, tmp_path / "b/target/deploy/native_counter.so")
    _place(_V1_DEBUG, tmp_path / f"b/target/{_V1}/release/native_counter.so")

    svm.add_program_from_file(program_id, v0)
    _increment(program_id, 2)
    svm.reset()  # the next test
    svm.add_program_from_file(program_id, v1)
    _increment(program_id, 3)

    report = coverage.report([_PROGRAM])
    entries = _entries(report, program_id)
    assert len(entries) == 2
    assert {e["deployed_path"] for e in entries} == {str(v0), str(v1)}
    assert all(e["builds"] == 2 and e["has_debug_info"] for e in entries)
    assert not any(e["text_mismatch"] for e in entries)
    assert _count(report, "let value = u64::from_le_bytes") == 5
    assert "2 different builds" in coverage.summary(data=report)


def test_build_without_debug_elf_does_not_discard_the_other(traced, tmp_path):
    """The case that used to drop every line of the program: the build that ran
    first had no matching debug ELF, and the whole program was skipped."""
    program_id = Pubkey(os.urandom(32))
    # The normal build, with only a stale sidecar beside it.
    v0 = _place(_V0_DEPLOY, tmp_path / "a/target/deploy/native_counter.so")
    _place(_V1_DEBUG, tmp_path / f"a/target/{_V0}/release/native_counter.so")
    v1 = _place(_V1_DEPLOY, tmp_path / "b/target/deploy/native_counter.so")
    _place(_V1_DEBUG, tmp_path / f"b/target/{_V1}/release/native_counter.so")

    svm.add_program_from_file(program_id, v0)
    _increment(program_id, 2)
    svm.reset()
    svm.add_program_from_file(program_id, v1)
    _increment(program_id, 3)

    report = coverage.report([_PROGRAM])
    by_path = {e["deployed_path"]: e for e in _entries(report, program_id)}
    assert by_path[str(v0)]["text_mismatch"]
    assert not by_path[str(v1)]["text_mismatch"]
    assert _count(report, "let value = u64::from_le_bytes") == 3


def _layout(root: Path, *, normal_mtime: float, stamp_mtime=None) -> Path:
    """`target/deploy` holding the v0 build and `target/coverage` the v1 one."""
    normal = _place(_V0_DEPLOY, root / "target/deploy/native_counter.so", normal_mtime)
    _place(_V0_DEBUG, root / f"target/{_V0}/release/native_counter.so")
    _place(_V1_DEPLOY, root / "target/coverage/deploy/native_counter.so")
    _place(_V1_DEBUG, root / f"target/coverage/{_V1}/release/native_counter.so")
    if stamp_mtime is not None:
        _stamp(root / "target/coverage", stamp_mtime)
    return normal


def test_coverage_build_stands_in_for_the_normal_one(traced, tmp_path):
    program_id = Pubkey(os.urandom(32))
    normal = _layout(tmp_path, normal_mtime=1_000, stamp_mtime=2_000)

    svm.add_program_from_file(program_id, normal)
    _increment(program_id, 1)

    report = coverage.report([_PROGRAM])
    [entry] = _entries(report, program_id)
    coverage_build = tmp_path / "target/coverage/deploy/native_counter.so"
    assert entry["deployed_path"] == str(coverage_build)
    assert entry["requested_path"] == str(normal)
    assert _V1 in entry["debug_elf_path"]
    assert "in place of" in coverage.summary(data=report)


def test_stale_coverage_build_is_refused(traced, tmp_path):
    """The program was rebuilt after `wake-sol build --cov`: running the old
    coverage build would measure old code without saying so."""
    normal = _layout(tmp_path, normal_mtime=3_000, stamp_mtime=2_000)
    with pytest.raises(RuntimeError, match="newer than the coverage build"):
        svm.add_program_from_file(Pubkey(os.urandom(32)), normal)


def test_coverage_build_without_stamp_is_not_used(traced, tmp_path):
    """Only a build `wake-sol build --cov` finished cleanly stands in."""
    program_id = Pubkey(os.urandom(32))
    normal = _layout(tmp_path, normal_mtime=1_000)

    svm.add_program_from_file(program_id, normal)
    _increment(program_id, 1)

    [entry] = _entries(coverage.report([_PROGRAM]), program_id)
    assert entry["deployed_path"] == str(normal)
    assert entry["requested_path"] is None


def test_no_stand_in_without_coverage(tmp_path):
    """Without coverage the normal build runs, stale coverage build or not."""
    assert not coverage.enabled()
    normal = _layout(tmp_path, normal_mtime=3_000, stamp_mtime=2_000)
    svm.add_program_from_file(Pubkey(os.urandom(32)), normal)


def test_meta_lists_every_build_with_lines(traced, tmp_path):
    program_id = Pubkey(os.urandom(32))
    v0 = _place(_V0_DEPLOY, tmp_path / "a/target/deploy/native_counter.so")
    _place(_V0_DEBUG, tmp_path / f"a/target/{_V0}/release/native_counter.so")
    v1 = _place(_V1_DEPLOY, tmp_path / "b/target/deploy/native_counter.so")
    _place(_V1_DEBUG, tmp_path / f"b/target/{_V1}/release/native_counter.so")

    svm.add_program_from_file(program_id, v0)
    _increment(program_id, 1)
    svm.reset()
    svm.add_program_from_file(program_id, v1)
    _increment(program_id, 1)

    out = tmp_path / "lcov.info"
    coverage.write_lcov(out, [_PROGRAM])
    import json

    native = json.loads(out.with_name("lcov.info.meta.json").read_text())
    entry = native["programs"][str(program_id)]
    assert len(entry["builds"]) == 2
    assert entry["text_sha256"] == entry["builds"][0]
    # The Python writer, used by the -P server, agrees with the native one.
    python = coverage._meta_programs(coverage.report([_PROGRAM])["programs"])
    assert python[str(program_id)] == entry
