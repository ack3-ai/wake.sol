"""`wake-sol build --cov`: build a program for coverage without editing it.

Coverage needs a build with DWARF, without LTO and, for complete line
attribution, without optimization (see docs/15-coverage.md). Asking users to
put that in `[profile.release]` means editing the program's `Cargo.toml` and
changing its normal build too, which is often not possible (a vendored program
or a git submodule) and never wanted. Cargo reads every profile setting from
`CARGO_PROFILE_RELEASE_*` variables as well, and `cargo build-sbf` honours
`CARGO_TARGET_DIR`, so this builds the same sources with coverage settings into
a folder of their own:

    <target>/coverage/deploy/<name>.so                    deploy this
    <target>/coverage/sbpfv1-solana-solana/release/...    its DWARF

The defaults are SBF v1 and `opt-level = 0`. SBF v0 gives every function a
fixed 4 KiB stack frame, and unoptimized code — Anchor handlers especially —
overflows it. The toolchain reports that and still exits 0, writing a program
with undefined behaviour, so the output is scanned and the build fails here.
SBF v1 sizes frames per function, which removes the problem, and its feature
gate is active on mainnet, so the default SVM runs it.

On success a stamp is written into the output folder. Under `--cov`,
`add_program_from_file("<target>/deploy/<name>.so")` deploys the coverage build
in place of the normal one when the stamp is there, and refuses it when the
normal build is newer than the stamp.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence

import click

#: Must match `COVERAGE_DIR` in src/coverage.rs.
COVERAGE_DIR = "coverage"
#: Must match `BUILD_STAMP` in src/coverage.rs.
BUILD_STAMP = "wake-sol-build.json"

ARCHES = ("v0", "v1", "v2", "v3")
OPT_LEVELS = ("0", "1", "2", "3", "s", "z")

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")

#: The two stack-frame diagnostics of the SBF LLVM backend. Both are printed as
#: `Error:` lines while the build carries on and exits 0.
_FRAME_MARKERS = ("overwrites values in the frame", "exceeded max offset")
_FRAME_FUNCTION = re.compile(r"(?:in method|Function)\s+(\S+)")


def demangle(symbol: str) -> str:
    """`a::b::c` for a legacy Rust symbol (`_ZN1a1b1c17h<hash>E`).

    Anything else comes back unchanged. Only the common escapes are decoded;
    this is for naming a function in an error message, not a full demangler.
    """
    if not (symbol.startswith("_ZN") and symbol.endswith("E")):
        return symbol
    body, parts, i = symbol[3:-1], [], 0
    while i < len(body):
        j = i
        while j < len(body) and body[j].isdigit():
            j += 1
        if j == i:
            return symbol
        n = int(body[i:j])
        parts.append(body[j:j + n])
        i = j + n
    if parts and re.fullmatch(r"h[0-9a-f]{16}", parts[-1]):
        parts.pop()
    escapes = {
        "$LT$": "<", "$GT$": ">", "$RF$": "&", "$BP$": "*", "$C$": ",",
        "$u20$": " ", "$u27$": "'", "$u5b$": "[", "$u5d$": "]",
        "$u7b$": "{", "$u7d$": "}", "$u7e$": "~", "..": "::",
    }
    out = []
    for part in parts:
        if part.startswith("_$"):
            part = part[1:]
        for k, v in escapes.items():
            part = part.replace(k, v)
        out.append(part)
    return "::".join(out)


def _metadata(manifest_path: Optional[Path], env: Dict[str, str], cargo: str) -> Optional[dict]:
    cmd = [cargo, "metadata", "--format-version", "1", "--no-deps"]
    if manifest_path is not None:
        cmd += ["--manifest-path", str(manifest_path)]
    try:
        result = subprocess.run(cmd, env=env, capture_output=True, text=True)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    try:
        return json.loads(result.stdout)
    except ValueError:
        return None


def _program_names(metadata: Optional[dict], manifest: Path) -> List[str]:
    """The `.so` names `cargo build-sbf` will write for `manifest`.

    The package the manifest describes, or every workspace member for a virtual
    manifest — which is what `cargo build-sbf` builds in each case.
    """
    if metadata is None:
        return []
    packages = metadata.get("packages", [])
    selected = [
        p for p in packages
        if Path(p.get("manifest_path", "")).resolve() == manifest.resolve()
    ] or packages
    names = []
    for package in selected:
        for target in package.get("targets", []):
            if "cdylib" in target.get("crate_types", []):
                names.append(target["name"].replace("-", "_"))
    return names


def _display(path: Path) -> str:
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def build_for_coverage(
    *,
    manifest_path: Optional[Path],
    arch: str,
    opt_level: str,
    out: Optional[Path],
    cargo_args: Sequence[str],
    cargo: str = "cargo",
) -> int:
    """Run the coverage build; returns the process exit code."""
    env = dict(os.environ)
    manifest = (manifest_path or Path("Cargo.toml")).resolve()

    metadata = _metadata(manifest_path, env, cargo)
    if out is None:
        if metadata is not None and metadata.get("target_directory"):
            target = Path(metadata["target_directory"])
        else:
            target = manifest.parent / "target"
            click.echo(
                f"note: `cargo metadata` failed; building into {_display(target)}/"
                f"{COVERAGE_DIR}. Pass --out to choose the folder.",
                err=True,
            )
        out = target / COVERAGE_DIR
        default_out = True
    else:
        default_out = False
    out = out.resolve()

    # Gone until this build succeeds: a failed build must never be picked up as
    # the coverage build of the previous success.
    stamp = out / BUILD_STAMP
    try:
        stamp.unlink()
    except FileNotFoundError:
        pass

    env.update({
        "CARGO_TARGET_DIR": str(out),
        "CARGO_PROFILE_RELEASE_DEBUG": "true",
        "CARGO_PROFILE_RELEASE_STRIP": "none",
        "CARGO_PROFILE_RELEASE_LTO": "off",
        "CARGO_PROFILE_RELEASE_OPT_LEVEL": opt_level,
    })
    # `cargo build-sbf` would otherwise put the deployable `.so` there instead
    # of next to its debug build, where the sidecar lookup expects it.
    env.pop("SBF_OUT_PATH", None)
    if sys.stdout.isatty() and "CARGO_TERM_COLOR" not in env:
        env["CARGO_TERM_COLOR"] = "always"

    cmd = [cargo, "build-sbf", "--arch", arch, "--disable-remap-cwd"]
    if manifest_path is not None:
        cmd += ["--manifest-path", str(manifest_path)]
    cmd += list(cargo_args)

    click.echo(
        f"Building for coverage: SBF {arch}, opt-level {opt_level}, into {_display(out)}",
        err=True,
    )
    frame_lines = 0
    functions: List[str] = []
    try:
        proc = subprocess.Popen(
            cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, errors="replace", bufsize=1,
        )
    except OSError as exc:
        raise click.ClickException(f"could not run {cmd[0]}: {exc}")
    assert proc.stdout is not None
    for raw in proc.stdout:
        sys.stdout.write(raw)
        sys.stdout.flush()
        line = _ANSI.sub("", raw)
        if any(marker in line for marker in _FRAME_MARKERS):
            frame_lines += 1
            match = _FRAME_FUNCTION.search(line)
            if match:
                name = demangle(match.group(1))
                if name not in functions:
                    functions.append(name)
    code = proc.wait()

    if code != 0:
        click.echo(f"error: cargo build-sbf failed (exit {code})", err=True)
        return code

    if frame_lines:
        _remove_deployables(out, _program_names(metadata, manifest))
        shown = "".join(f"\n  {f}" for f in functions[:10])
        more = f"\n  … and {len(functions) - 10} more" if len(functions) > 10 else ""
        if arch == "v0":
            hint = (
                "SBF v0 gives every function a fixed 4 KiB stack frame, which "
                "unoptimized code often exceeds. Build for SBF v1 (the default), "
                "which sizes frames per function, or keep v0 with --opt-level 1."
            )
        else:
            hint = (
                f"A function needs more stack than SBF {arch} allows. Raise "
                f"--opt-level, or reduce the stack use of the functions above."
            )
        click.echo(
            f"error: cargo build-sbf exited 0, but reported {frame_lines} stack-frame "
            f"error(s) in {len(functions) or 'some'} function(s):{shown}{more}\n"
            f"A program built like this runs with undefined behaviour, so its "
            f"deployable .so was removed. {hint}",
            err=True,
        )
        return 1

    names = _program_names(metadata, manifest)
    built = [out / "deploy" / f"{n}.so" for n in names]
    built = [p for p in built if p.is_file()] or sorted((out / "deploy").glob("*.so"))
    stamp.write_text(json.dumps({
        "arch": arch,
        "opt_level": opt_level,
        "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "command": cmd,
        "programs": [str(p) for p in built],
    }, indent=2) + "\n")

    click.echo(f"Coverage build ready (SBF {arch}, opt-level {opt_level}):", err=True)
    for p in built:
        click.echo(f"  {_display(p)}", err=True)
    if default_out:
        click.echo(
            "Under --cov, add_program_from_file(\"…/deploy/<name>.so\") deploys "
            "these in place of the normal build.",
            err=True,
        )
    else:
        click.echo(
            "Deploy one with add_program_from_file(...); --cov finds its debug "
            "ELF next to it.",
            err=True,
        )
    return 0


def _remove_deployables(out: Path, names: Sequence[str]) -> None:
    """Delete the deployable `.so` of a build that must not run.

    Only the deployable file: the unstripped build stays for inspection, and
    cargo replays the stack-frame errors on an unchanged rerun anyway (checked
    with platform tools v1.52), so the next run fails the same way and removes
    the file again.
    """
    deploy = out / "deploy"
    targets = [deploy / f"{n}.so" for n in names] if names else list(deploy.glob("*.so"))
    for path in targets:
        try:
            path.unlink()
        except OSError:
            pass
