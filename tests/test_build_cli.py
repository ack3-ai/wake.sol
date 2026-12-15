"""`wake-sol build --cov`, against a stand-in `cargo` on PATH.

The real toolchain takes tens of seconds and a platform-tools install; what is
tested here is what the command adds around it — the settings it passes, the
folder it builds into, the stack-frame errors it refuses, and the stamp that
lets `--cov` pick the build up.
"""

import json
import os
import stat
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from wake_sol._build import demangle
from wake_sol.cli import cli

_FAKE_CARGO = """#!{python}
import json, os, sys
from pathlib import Path

log = Path(os.environ["FAKE_CARGO_LOG"])
args = sys.argv[1:]
if args[0] == "metadata":
    if os.environ.get("FAKE_METADATA_FAIL"):
        sys.exit(101)
    root = Path(os.environ["FAKE_PROJECT"])
    print(json.dumps({{
        "target_directory": str(root / "target"),
        "packages": [{{
            "name": "my-prog",
            "manifest_path": str(root / "Cargo.toml"),
            "targets": [{{"name": "my-prog", "crate_types": ["cdylib", "lib"]}}],
        }}],
    }}))
    sys.exit(0)

with log.open("a") as f:
    f.write(json.dumps({{
        "args": args,
        "env": {{k: v for k, v in os.environ.items()
                if k.startswith("CARGO_") or k == "SBF_OUT_PATH"}},
    }}) + "\\n")
out = Path(os.environ["CARGO_TARGET_DIR"])
(out / "deploy").mkdir(parents=True, exist_ok=True)
(out / "deploy" / "my_prog.so").write_bytes(b"elf")
if os.environ.get("FAKE_FRAME_ERRORS"):
    for _ in range(3):
        print("Error: A function call in method "
              "_ZN7my_prog9__private8__global12create_vault17h00894553aba36a1dE "
              "overwrites values in the frame. Please, decrease stack usage.")
    print("Error: Function _ZN7my_prog7handler17h1111111111111111E Stack offset "
          "of 4160 exceeded max offset of 4096 by 64 bytes")
sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
"""


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A project folder and a stand-in `cargo` that logs each build."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    cargo = bin_dir / "cargo"
    cargo.write_text(_FAKE_CARGO.format(python=sys.executable))
    cargo.chmod(cargo.stat().st_mode | stat.S_IEXEC)

    root = tmp_path / "proj"
    root.mkdir()
    (root / "Cargo.toml").write_text('[package]\nname = "my-prog"\n')
    monkeypatch.chdir(root)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_CARGO_LOG", str(tmp_path / "cargo.log"))
    monkeypatch.setenv("FAKE_PROJECT", str(root))
    for name in ("CARGO_TARGET_DIR", "SBF_OUT_PATH", "FAKE_FRAME_ERRORS", "FAKE_EXIT"):
        monkeypatch.delenv(name, raising=False)
    return root


def _builds(root: Path) -> list:
    log = root.parent / "cargo.log"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _run(*args: str):
    return CliRunner().invoke(cli, ["build", *args], catch_exceptions=False)


def test_builds_into_target_coverage_with_coverage_settings(project):
    result = _run("--cov")
    assert result.exit_code == 0, result.output

    [build] = _builds(project)
    assert build["args"] == ["build-sbf", "--arch", "v1", "--disable-remap-cwd"]
    out = project / "target" / "coverage"
    assert build["env"]["CARGO_TARGET_DIR"] == str(out)
    assert build["env"]["CARGO_PROFILE_RELEASE_DEBUG"] == "true"
    assert build["env"]["CARGO_PROFILE_RELEASE_LTO"] == "off"
    assert build["env"]["CARGO_PROFILE_RELEASE_OPT_LEVEL"] == "0"

    stamp = json.loads((out / "wake-sol-build.json").read_text())
    assert stamp["arch"] == "v1" and stamp["opt_level"] == "0"
    assert stamp["programs"] == [str(out / "deploy" / "my_prog.so")]
    assert "target/coverage/deploy/my_prog.so" in result.output


def test_options_and_passthrough(project, tmp_path):
    out = tmp_path / "elsewhere"
    result = _run(
        "--cov", "--arch", "v0", "--opt-level", "1", "--out", str(out),
        "--manifest-path", "Cargo.toml",
        "--", "--tools-version", "v1.52", "--", "--locked",
    )
    assert result.exit_code == 0, result.output

    [build] = _builds(project)
    assert build["args"] == [
        "build-sbf", "--arch", "v0", "--disable-remap-cwd",
        "--manifest-path", "Cargo.toml",
        "--tools-version", "v1.52", "--", "--locked",
    ]
    assert build["env"]["CARGO_TARGET_DIR"] == str(out)
    assert build["env"]["CARGO_PROFILE_RELEASE_OPT_LEVEL"] == "1"
    assert (out / "wake-sol-build.json").exists()


def test_sbf_out_path_is_not_inherited(project, monkeypatch, tmp_path):
    """It would put the deployable file away from its debug build."""
    monkeypatch.setenv("SBF_OUT_PATH", str(tmp_path / "somewhere"))
    assert _run("--cov").exit_code == 0
    [build] = _builds(project)
    assert "SBF_OUT_PATH" not in build["env"]


def test_stack_frame_errors_fail_the_build(project, monkeypatch):
    """The toolchain reports them and exits 0."""
    out = project / "target" / "coverage"
    _run("--cov")
    assert (out / "wake-sol-build.json").exists()

    monkeypatch.setenv("FAKE_FRAME_ERRORS", "1")
    result = _run("--cov", "--arch", "v0")
    assert result.exit_code == 1
    assert "4 stack-frame error(s) in 2 function(s)" in result.output
    assert "my_prog::__private::__global::create_vault" in result.output
    assert "my_prog::handler" in result.output
    assert "Build for SBF v1" in result.output
    # Neither the broken program nor the previous build's stamp survives.
    assert not (out / "deploy" / "my_prog.so").exists()
    assert not (out / "wake-sol-build.json").exists()


def test_cargo_failure_is_passed_on(project, monkeypatch):
    monkeypatch.setenv("FAKE_EXIT", "101")
    result = _run("--cov")
    assert result.exit_code == 101
    assert "cargo build-sbf failed" in result.output
    assert not (project / "target/coverage/wake-sol-build.json").exists()


def test_without_metadata_builds_next_to_the_manifest(project, monkeypatch):
    monkeypatch.setenv("FAKE_METADATA_FAIL", "1")
    result = _run("--cov")
    assert result.exit_code == 0, result.output
    [build] = _builds(project)
    assert build["env"]["CARGO_TARGET_DIR"] == str(project / "target" / "coverage")


def test_requires_cov(project):
    result = _run()
    assert result.exit_code == 2
    assert "pass --cov" in result.output
    assert _builds(project) == []


@pytest.mark.parametrize(
    "symbol, name",
    [
        ("_ZN11async_vault9__private8__global21create_redeem_request17h00894553aba36a1dE",
         "async_vault::__private::__global::create_redeem_request"),
        ("_ZN4core5slice4sort6stable9driftsort17h0123456789abcdefE",
         "core::slice::sort::stable::driftsort"),
        ("_ZN68_$LT$anchor_lang..error..ErrorCode$u20$as$u20$core..fmt..Display$GT$3fmt17h0123456789abcdefE",
         "<anchor_lang::error::ErrorCode as core::fmt::Display>::fmt"),
        ("not_mangled", "not_mangled"),
    ],
)
def test_demangle(symbol, name):
    assert demangle(symbol) == name
