[← Index](./index.md)

# 16 · Extensions

The wake.sol core covers the SVM, accounts, transactions, call traces, errors, fuzzing and the built-in System and classic SPL Token programs. Support for further programs and higher-level helpers comes as **extensions**: separate packages that build on the core's public API.

| Extension | Package / import | Adds |
|---|---|---|
| [SPL](../extensions/spl/README.md) | `wake-sol-spl` / `wake_sol_spl` | Token-2022 builders, extension instructions and errors; typed `token_mint` / `token_account` readers for both token programs; the `deal_token` cheatcode |

## Installing and loading

Install an extension like any package. In this repository the extensions are uv workspace members:

```bash
uv pip install --python .venv/bin/python -e extensions/spl
```

**Installing changes nothing; importing does.** An extension registers its programs' decoders and error names with the core when it is imported, so import it once where every test sees it, usually `conftest.py`:

```python
import wake_sol_spl  # noqa: F401
```

Importing anything from the extension has the same effect. This is deliberate: a test suite behaves the same on every machine, whatever else happens to be installed.

Without the extension the core still runs the programs; it only knows less about them. For Token-2022, base instructions decode (they are classic Token's), extension instructions show as unknown, and errors raise `UnknownError` with a hint naming the package:

```
UnknownError(code=67, ix=0): Token-2022 error names come from the wake-sol-spl extension: import wake_sol_spl
```

A Token-2022 error is never reported as a classic `Token.<Name>` class, so a test never matches differently depending on whether the extension was imported.

## AI agents

Each extension ships an [Agent Skill](https://agentskills.io): a `SKILL.md` that tells a coding agent when to use the extension and how to avoid the common mistakes (for wake-sol-spl: import it in `conftest.py`, use `token_account` instead of unpacking bytes, match errors with the right program's class, …). It is installed with the package, under `skill/` in the package directory.

To make it available to Claude Code in a project, copy it into the project's skills folder:

```bash
mkdir -p .claude/skills/wake-sol-spl
cp "$(python -c 'import wake_sol_spl, pathlib; print(pathlib.Path(wake_sol_spl.__file__).parent / "skill" / "SKILL.md")')" \
   .claude/skills/wake-sol-spl/SKILL.md
```

Claude Code then loads it whenever a task matches its description, such as writing a test with a Token-2022 mint or a token balance. Other agents that read `SKILL.md` files work the same way.

## Writing an extension

An extension lives in `extensions/<name>/` as its own package, so it can move to its own repository unchanged:

```
extensions/<name>/
├── pyproject.toml          # depends on "wake.sol>=0.N,<0.N+1"; [tool.uv.sources] wake.sol = { workspace = true }
├── README.md
├── src/wake_sol_<name>/
│   ├── __init__.py         # public API; importing it registers with the core
│   └── skill/SKILL.md      # the Agent Skill
├── tests/
├── bench/                  # benchmarks against doing the same with the core alone
└── tools/                  # generators, if any
```

Rules:

- **Import only `wake_sol` and `wake_sol.ext`**, never `wake_sol._*`. If you need something private, make it public in the core first.
- **Register on import.** Use `wake_sol.ext`:
  - `register_program(interface)` decodes a program's instructions in call traces. Registering a program id again replaces its interface, so an extension can widen what the core decodes.
  - `register_errors(base, program_id, fallback=False)` makes failures raise the program's named errors. Use `fallback=False` for a native program whose codes start at 0, so an unknown code is `UnknownError` rather than an Anchor code.
  - `token_base_interface(program_id, name)` is the SPL Token base instruction set, for a program that extends it.
- **Take the SVM as an argument** (`token_account(svm, ata)`) rather than adding methods to `LiteSVM`: an extension cannot add them, and a function shows where it comes from.
- **Ship tests, a benchmark and a `SKILL.md`.** The benchmark answers whether a helper is worth having over the core alone.

## Where to go next

- The SPL extension's builders, errors and readers → [wake-sol-spl](../extensions/spl/README.md)
- Errors and `UnknownError` → [Errors](11-errors.md)
- Classic SPL Token builders in the core → [Programs & addresses](07-programs-and-addresses.md)
