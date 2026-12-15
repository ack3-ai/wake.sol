//! Source-line coverage for the SBF programs under test.
//!
//! # How it works
//!
//! agave's SBF VM can record the register file after every executed
//! instruction. The switch is `solana_sbpf::vm::Config::enable_register_tracing`,
//! which both the interpreter and the JIT honour; the bpf-loader moves each
//! invocation's trace into the `InvokeContext`, and litesvm hands the finished
//! context to an [`InvocationInspectCallback`] after every transaction. Register
//! 11 is the program counter, so the trace is — for our purposes — a stream of
//! executed instruction indices.
//!
//! Turning that into `file:line` needs the program's own DWARF, which
//! `cargo build-sbf` emits into `target/sbpf-solana-solana/release/*.so` when the
//! program sets `[profile.release] debug = true`. That file is *not* the one you
//! deploy, and it cannot be: turning tracing on also sets
//! `enable_symbol_and_section_labels`, under which agave's ELF loader walks the
//! symbol table and rejects the program outright if any `STT_FUNC` symbol falls
//! outside `.text`'s VM range (`solana_sbpf::elf`, "Register all known function
//! names from the symbol table"). An unstripped build trips that and fails to
//! load as `InvalidAccountData` — but only when coverage is on, which makes it a
//! confusing failure to hit by accident. Strip `.symtab` and the same ELF loads
//! fine, so it is the symbol table specifically, not the debug sections.
//!
//! So the debug ELF is a *sidecar*: deploy `target/deploy/*.so` as usual, and
//! point coverage at the unstripped sibling. Both come out of one build, so
//! their `.text` is identical and the pcs line up exactly.
//! [`add_debug_elf`](coverage_add_debug_elf) registers one explicitly, and
//! `add_program_from_file` finds the sibling on its own for the standard
//! `cargo build-sbf` layout. If the deployed ELF happens to carry DWARF itself
//! (debug sections but no symbol table), that is used directly and no sidecar is
//! needed.
//!
//! Resolving against the *wrong* build would silently produce plausible, wrong
//! line numbers — the worst failure mode an auditing tool can have — so a
//! registered sidecar is accepted only if its `.text` matches the deployed one.
//!
//! An instruction's file address is `.text`'s vaddr + `pc * 8`, which the
//! DWARF line table maps to a source location.
//!
//! # Counting: why `max` and not `+= 1`
//!
//! A source line compiles to many instructions, so the obvious fold — walk the
//! trace, bump the line each instruction lands on — reports a one-line statement
//! as having run eleven times. This is not hypothetical: it is the documented
//! "Known problems" section of both DWARF-based tools in this space, and their
//! own committed fixtures show `DA:5,11` for a single execution.
//!
//! The upstream mitigation is to collapse *consecutive* trace entries sharing a
//! `(file, line)`. That helps, but being tied to execution order it reports a
//! single-line loop body as one hit however many times it spins.
//!
//! What LCOV actually asks for is the count gcov produces: a line's execution
//! count comes from the count of the *basic blocks* on it (`line->count +=
//! block->count`), never from instructions retired. So we charge a line once per
//! block entry, on the address axis rather than the time axis:
//!
//! - only `is_stmt` rows of the line table count. That flag marks the compiler's
//!   recommended breakpoint for a statement, and for LLVM output it amounts to
//!   "the first instruction attributed to this line". Every line-oriented DWARF
//!   consumer filters on it — gdb, kcov, cargo-tarpaulin — and notably
//!   `addr2line` discards it, which is why the line program is driven directly
//!   here;
//! - rows are walked in address order, and consecutive rows for the same line
//!   are one run charged once, so a statement spanning many instructions counts
//!   once per execution;
//! - across non-adjacent runs the line takes the **maximum**, not the sum. A
//!   line routinely owns several blocks — a macro expansion, a prologue and its
//!   epilogue — and a single pass through the line enters all of them, so
//!   summing multiplies the count by however many blocks the compiler chose.
//!
//! A loop therefore reports its true iteration count, and three transactions
//! through a `msg!` report 3 — where summing reports 9 and charging per
//! instruction reports 11.
//!
//! The cost is an undercount where one line is genuinely reached through
//! distinct blocks, such as a function inlined at several call sites: it reports
//! the busiest site rather than the total. That errs toward claiming *less*
//! coverage than was achieved, which is the safe direction here, and it does not
//! arise at the `opt-level = 0` this feature asks for.
//!
//! # Which file a line belongs to
//!
//! The SBF toolchain emits **no `DW_AT_comp_dir`**, so a locally compiled crate
//! records its sources as bare relative paths — `src/lib.rs`. In a minimal
//! program eighteen crates do that, `native_counter` and `borsh` and `sha2`
//! alike, and naively trusting the path merges all of their coverage into the
//! program's own file. Units are instead identified by the crate embedded in
//! `DW_AT_name` (`src/lib.rs/@/<crate>.<hash>-cgu.0`), and a relative path is
//! resolved only against a source root belonging to that same crate, and only if
//! the file is really there.
//!
//! # Known limitation: inlining
//!
//! A pc inside inlined code carries the *callee's* line, so an inlined helper is
//! credited to the library it came from rather than to the call site, and is
//! then dropped for being outside the source roots. Every tool in this space
//! behaves this way. It matters little at the `opt-level = 0` this feature asks
//! for, where nothing is inlined, and resolving it means walking the
//! `DW_TAG_inlined_subroutine` chain to find the outermost frame inside the
//! user's tree.

use std::collections::{BTreeMap, HashMap};
use std::path::Path;
use std::str::FromStr;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};

use litesvm::{InvocationInspectCallback, LiteSVM};
use pyo3::exceptions::PyRuntimeError;
use pyo3::prelude::*;
use solana_address::Address;
use solana_program_runtime::invoke_context::{Executable, InvokeContext, RegisterTrace};
use solana_transaction::sanitized::SanitizedTransaction;
use solana_transaction_context::{IndexOfAccount, InstructionContext};

/// Bytes per SBF instruction. A `pc` is an index into `.text`, so the file
/// address of instruction `pc` is `text_vaddr + pc * INSN_SIZE`. `lddw` occupies
/// two slots, which costs nothing here: the second slot is simply a pc that
/// never appears in a trace.
const INSN_SIZE: u64 = 8;

// --------------------------------------------------------------------------- #
// Runtime collection
// --------------------------------------------------------------------------- #

/// Execution counts of one build of a program, indexed densely by pc.
struct BuildCounters {
    /// `hits[pc]` = times instruction `pc` executed. Dense rather than a map:
    /// this is bumped once per executed instruction on the VM's hot path, and a
    /// program's `.text` is bounded by the loader, so one `u64` per instruction
    /// slot is both smaller and faster than hashing.
    hits: Vec<u64>,
    /// The `.text` image as the loader left it: what identifies this build.
    /// Deterministic for a given ELF, so two loads of one build compare equal.
    loaded_text: Vec<u8>,
    /// The deployed ELF, captured when the build is first seen.
    elf: Option<Vec<u8>>,
    /// `.text` of `elf`, cached for sidecar matching at report time.
    elf_text: Option<Vec<u8>>,
}

impl BuildCounters {
    fn new(loaded_text: &[u8]) -> Self {
        Self {
            hits: vec![0; loaded_text.len() / INSN_SIZE as usize],
            loaded_text: loaded_text.to_vec(),
            elf: None,
            elf_text: None,
        }
    }
}

/// Every build that ran under one program id.
///
/// Usually one. Two happen when one run deploys different `.so` files at the
/// same address — a test suite where one file deploys the normal build and
/// another the coverage build, or an upgrade test. Their pcs index different
/// code, so mixing them into one counter array would credit each build with the
/// other's instructions, and resolving the result against either build's DWARF
/// would be wrong. Each build therefore keeps its own counters and is resolved
/// on its own.
#[derive(Default)]
struct ProgramCounters {
    builds: Vec<BuildCounters>,
    /// `(text pointer, text length, build index)` of the executable seen last.
    ///
    /// Finding the build means comparing `.text` images, which costs a memcmp of
    /// the whole section; doing that on every invocation would add microseconds
    /// to transactions whose traced execution is otherwise as cheap. An
    /// executable's text stays at one address for as long as the program cache
    /// holds it, so a pointer that matches the last one is that build again; the
    /// sampled comparison guards against a freed text's address being reused by
    /// another build of the same length.
    last: Option<(usize, usize, usize)>,
}

impl ProgramCounters {
    fn build_index(&mut self, text: &[u8]) -> usize {
        let ptr = text.as_ptr() as usize;
        if let Some((last_ptr, last_len, index)) = self.last {
            if last_ptr == ptr
                && last_len == text.len()
                && sampled_equal(&self.builds[index].loaded_text, text)
            {
                return index;
            }
        }
        let index = match self
            .builds
            .iter()
            .position(|b| b.loaded_text.as_slice() == text)
        {
            Some(index) => index,
            None => {
                self.builds.push(BuildCounters::new(text));
                self.builds.len() - 1
            }
        };
        self.last = Some((ptr, text.len(), index));
        index
    }
}

/// Compare 64 instructions spread across two equally long `.text` images.
fn sampled_equal(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let n = a.len() / INSN_SIZE as usize;
    if n == 0 {
        return true;
    }
    let step = (n / 64).max(1);
    (0..n).step_by(step).chain(std::iter::once(n - 1)).all(|i| {
        let at = i * INSN_SIZE as usize;
        a[at..at + INSN_SIZE as usize] == b[at..at + INSN_SIZE as usize]
    })
}

/// An unstripped ELF registered as a possible debug source for a program.
struct DebugElf {
    bytes: Vec<u8>,
    /// `.text` of `bytes`, computed once at registration.
    text: Option<Vec<u8>>,
    /// Where it was read from, for messages. `None` when the deployed ELF
    /// carried its own DWARF and was registered from bytes.
    path: Option<String>,
    /// Registered with `coverage.add_debug_elf`, rather than found next to a
    /// deployed file. Explicit ones are tried first.
    explicit: bool,
}

/// A `.so` deployed with `add_program_from_file` while coverage was on.
///
/// Kept so a report can say *which file* each build came from: a program id
/// alone does not tell the reader which of two builds was the stale one.
struct Deployment {
    path: String,
    text: Option<Vec<u8>>,
    /// The file the test asked for, when the coverage build was deployed in its
    /// place.
    requested: Option<String>,
}

#[derive(Default)]
struct Counters {
    programs: HashMap<Address, ProgramCounters>,
    /// Unstripped sidecar ELFs, keyed by the program they describe. Registered
    /// explicitly or discovered next to a deployed `.so`; see the module docs
    /// for why the debug build cannot simply be deployed.
    ///
    /// A list, not one per program: a target folder can hold builds of several
    /// arches, and one run can deploy two builds of a program. At report time
    /// each build takes the sidecar whose `.text` matches it, so registering a
    /// new sidecar never displaces one that matches.
    debug_elfs: HashMap<Address, Vec<DebugElf>>,
    deployments: HashMap<Address, Vec<Deployment>>,
}

/// Process-global counters, shared by every `LiteSVM` this process builds.
///
/// Deliberately *outside* the SVM: the pytest plugin resets the global SVM
/// before every test, and coverage is a property of the whole session, not of
/// one test. The callback installed into each new SVM holds a clone of this
/// `Arc`, so counts survive any number of resets.
static COUNTERS: OnceLock<Arc<Mutex<Counters>>> = OnceLock::new();

/// Whether new SVMs should be built with register tracing on.
///
/// Read by `base_svm`. Tracing is compiled into a program when it is *loaded*,
/// so this has to be set before any SVM is constructed — flipping it later
/// leaves already-loaded programs untraced. The pytest plugin sets it during
/// session start, ahead of the first SVM.
static ENABLED: AtomicBool = AtomicBool::new(false);

fn counters() -> &'static Arc<Mutex<Counters>> {
    COUNTERS.get_or_init(|| Arc::new(Mutex::new(Counters::default())))
}

/// Poisoning only means some other thread panicked mid-update; the counts are
/// still structurally sound and coverage is diagnostic, so we take the data
/// rather than propagating a panic into an unrelated test.
macro_rules! lock {
    ($m:expr) => {
        match $m.lock() {
            Ok(guard) => guard,
            Err(poisoned) => poisoned.into_inner(),
        }
    };
}

pub(crate) fn is_enabled() -> bool {
    ENABLED.load(Ordering::Relaxed)
}

/// Register an unstripped ELF as a debug source for `program_id`.
///
/// Called from `add_program_from_file`'s sibling lookup as well as from Python.
/// Storing the bytes rather than the path means a later `report()` cannot be
/// derailed by a rebuild that happened in between.
///
/// An ELF whose `.text` is already registered for the program is not stored
/// twice; registering it explicitly marks the stored one explicit.
fn register_debug_elf(program_id: Address, bytes: Vec<u8>, path: Option<String>, explicit: bool) {
    let text = text_of(&bytes);
    let mut counters = lock!(counters());
    let elfs = counters.debug_elfs.entry(program_id).or_default();
    if let Some(known) = elfs
        .iter_mut()
        .find(|e| text.is_some() && e.text == text)
    {
        if explicit && !known.explicit {
            known.explicit = true;
            known.path = path;
        }
        return;
    }
    elfs.push(DebugElf { bytes, text, path, explicit });
}

/// The folder `wake-sol build --cov` builds into, inside the target folder.
const COVERAGE_DIR: &str = "coverage";

/// The file `wake-sol build --cov` writes into its output folder after a clean
/// build. Its modification time is when that build finished.
const BUILD_STAMP: &str = "wake-sol-build.json";

/// The architecture folders `cargo build-sbf` writes unstripped builds to:
/// `--arch v0` (the default) to `sbpf-solana-solana`, `--arch v1` to
/// `sbpfv1-solana-solana`, and so on.
const SBF_TARGETS: [&str; 4] = [
    "sbpf-solana-solana",
    "sbpfv1-solana-solana",
    "sbpfv2-solana-solana",
    "sbpfv3-solana-solana",
];

/// Deployed files already handled, by path, size and modification time, so a
/// suite that redeploys the same `.so` in every test reads its sidecars once.
static SEEN_DEPLOYS: OnceLock<Mutex<std::collections::HashSet<(std::path::PathBuf, u64, std::time::SystemTime)>>> =
    OnceLock::new();

/// What `add_program_from_file` should deploy for `path` under coverage, and
/// the bookkeeping that lets a report resolve and name it.
///
/// If `path` is `<target>/deploy/<name>.so` and `wake-sol build --cov` has
/// built `<target>/coverage/deploy/<name>.so`, the coverage build is returned in
/// its place: tests keep naming the normal build, and `--cov` measures the build
/// that has line information. That build is refused when the normal build is
/// newer than it, because then the program changed after the coverage build and
/// `--cov` would silently measure old code.
///
/// The returned file's unstripped sibling is registered as a debug source; see
/// [`register_sibling_debug_elf`].
pub(crate) fn prepare_deploy(program_id: Address, path: &Path) -> Result<std::path::PathBuf, String> {
    let (deploy_path, requested) = match coverage_build_for(path)? {
        Some(coverage_build) => (coverage_build, Some(path.display().to_string())),
        None => (path.to_path_buf(), None),
    };

    let Ok(meta) = std::fs::metadata(&deploy_path) else {
        // Let the deploy itself report the missing file.
        return Ok(deploy_path);
    };
    let key = (
        deploy_path.clone(),
        meta.len(),
        meta.modified().unwrap_or(std::time::UNIX_EPOCH),
    );
    let seen = SEEN_DEPLOYS.get_or_init(|| Mutex::new(Default::default()));
    if !lock!(seen).insert(key) {
        return Ok(deploy_path);
    }

    if let Ok(bytes) = std::fs::read(&deploy_path) {
        let text = text_of(&bytes);
        let display = deploy_path.display().to_string();
        {
            let mut counters = lock!(counters());
            let deployments = counters.deployments.entry(program_id).or_default();
            if !deployments.iter().any(|d| d.path == display && d.text == text) {
                deployments.push(Deployment { path: display, text: text.clone(), requested });
            }
        }
        register_sibling_debug_elf(program_id, &deploy_path, bytes, text.as_deref());
    }
    Ok(deploy_path)
}

/// The coverage build standing in for the normal build at `path`, if there is one.
fn coverage_build_for(path: &Path) -> Result<Option<std::path::PathBuf>, String> {
    let (Some(name), Some(deploy_dir)) = (path.file_name(), path.parent()) else {
        return Ok(None);
    };
    if deploy_dir.file_name() != Some(std::ffi::OsStr::new("deploy")) {
        return Ok(None);
    }
    let Some(target) = deploy_dir.parent() else {
        return Ok(None);
    };
    if target.file_name() == Some(std::ffi::OsStr::new(COVERAGE_DIR)) {
        return Ok(None); // already the coverage build
    }
    let out = target.join(COVERAGE_DIR);
    let candidate = out.join("deploy").join(name);
    if !candidate.is_file() {
        return Ok(None);
    }
    let modified = |p: &Path| std::fs::metadata(p).and_then(|m| m.modified()).ok();
    // Only a build `wake-sol build --cov` finished cleanly stands in for the
    // normal one: it removes the stamp before building and writes it only after
    // a build without stack-frame errors, so a failed or hand-made build here is
    // never picked up silently.
    let Some(stamp) = modified(&out.join(BUILD_STAMP)) else {
        return Ok(None);
    };
    if let Some(normal) = modified(path) {
        if normal > stamp {
            return Err(format!(
                "{} is newer than the coverage build {}: the program was rebuilt after \
                 the last `wake-sol build --cov`, so coverage would measure old code. \
                 Rerun `wake-sol build --cov`, or delete {} to run {} instead.",
                path.display(),
                candidate.display(),
                out.display(),
                path.display(),
            ));
        }
    }
    Ok(Some(candidate))
}

/// Find the unstripped build matching a deployed `.so` and register it as a
/// debug source for the program.
///
/// `cargo build-sbf` writes two artifacts per build: the stripped
/// `target/deploy/<name>.so` that gets deployed, and the full one under
/// `target/<arch folder>/<profile>/<name>.so`, where the arch folder is one of
/// [`SBF_TARGETS`]. They come out of one compilation, so the latter's DWARF
/// describes exactly the code that runs — and it cannot be deployed itself,
/// because its symbol table makes agave's loader reject it once tracing is on
/// (see the module docs).
///
/// One target folder can hold unstripped builds of several arches and
/// profiles, some of them stale, so the candidate whose `.text` matches the
/// deployed file is registered. If none matches, the newest is registered
/// anyway, so the report says the sidecar is stale rather than that there is no
/// line information at all.
///
/// Best effort by design: a project laid out differently registers its ELF
/// explicitly with `coverage.add_debug_elf` and nothing here has to know about
/// it. A silent miss shows up as `has_debug_info: false` in the report rather
/// than as wrong line numbers.
fn register_sibling_debug_elf(program_id: Address, path: &Path, deployed: Vec<u8>, deployed_text: Option<&[u8]>) {
    // A build stripped of `.symtab` but not of `.debug_*` is deployable *and*
    // self-describing, so there is nothing to look up.
    if has_line_table(&deployed) {
        register_debug_elf(program_id, deployed, Some(path.display().to_string()), false);
        return;
    }
    let (Some(name), Some(deploy_dir)) = (path.file_name(), path.parent()) else {
        return;
    };
    if deploy_dir.file_name() != Some(std::ffi::OsStr::new("deploy")) {
        return;
    }
    let Some(target) = deploy_dir.parent() else {
        return;
    };
    let mut newest: Option<(std::time::SystemTime, std::path::PathBuf, Vec<u8>)> = None;
    for arch in SBF_TARGETS {
        for profile in ["release", "debug"] {
            let candidate = target.join(arch).join(profile).join(name);
            let Ok(bytes) = std::fs::read(&candidate) else {
                continue;
            };
            if !has_line_table(&bytes) {
                continue;
            }
            if text_matches(text_of(&bytes).as_deref(), deployed_text) {
                register_debug_elf(program_id, bytes, Some(candidate.display().to_string()), false);
                return;
            }
            let modified = std::fs::metadata(&candidate)
                .and_then(|m| m.modified())
                .unwrap_or(std::time::UNIX_EPOCH);
            if newest.as_ref().is_none_or(|(t, _, _)| modified > *t) {
                newest = Some((modified, candidate, bytes));
            }
        }
    }
    if let Some((_, candidate, bytes)) = newest {
        register_debug_elf(program_id, bytes, Some(candidate.display().to_string()), false);
    }
}

/// Does this ELF carry the line table we need?
///
/// `.debug_info` alone is not enough — the line program is what maps addresses
/// to lines, and a build can be stripped of one without the other.
pub(crate) fn has_line_table(elf: &[u8]) -> bool {
    use object::{Object, ObjectSection};
    object::File::parse(elf)
        .ok()
        .and_then(|obj| obj.section_by_name(".debug_line").map(|s| s.size() > 0))
        .unwrap_or(false)
}

/// The callback litesvm invokes after each transaction.
pub(crate) struct CoverageCallback {
    counters: Arc<Mutex<Counters>>,
}

impl CoverageCallback {
    pub(crate) fn new() -> Self {
        Self { counters: Arc::clone(counters()) }
    }
}

impl InvocationInspectCallback for CoverageCallback {
    fn before_invocation(
        &self,
        _: &LiteSVM,
        _: &SanitizedTransaction,
        _: &[IndexOfAccount],
        _: &InvokeContext,
    ) {
    }

    fn after_invocation(
        &self,
        svm: &LiteSVM,
        invoke_context: &InvokeContext,
        register_tracing_enabled: bool,
    ) {
        if !register_tracing_enabled {
            return;
        }
        // One trace per program invocation, CPI included. The `InvokeContext` is
        // built fresh per transaction, so these are exactly this transaction's
        // invocations — there is no carry-over to subtract.
        invoke_context.iterate_vm_traces(
            &|instruction_context: InstructionContext,
              executable: &Executable,
              register_trace: RegisterTrace| {
                self.record(svm, instruction_context, executable, register_trace);
            },
        );
    }
}

impl CoverageCallback {
    fn record(
        &self,
        svm: &LiteSVM,
        instruction_context: InstructionContext,
        executable: &Executable,
        register_trace: RegisterTrace,
    ) {
        let Ok(program_id) = instruction_context.get_program_key() else {
            return;
        };
        let (_vm_addr, text) = executable.get_text_bytes();

        // Locked per invocation, not per instruction: a transaction has a
        // handful of invocations but can have hundreds of thousands of
        // instructions.
        let mut counters = lock!(self.counters);
        let program = counters.programs.entry(*program_id).or_default();
        let index = program.build_index(text);
        let entry = &mut program.builds[index];

        // Captured when the build is first seen. Programs are immutable once
        // deployed (an upgrade deploys a new one, which is a new build), so the
        // account still holds the ELF of the executable that just ran.
        if entry.elf.is_none() {
            if let Ok(bytes) = svm.accounts_db().try_program_elf_bytes(program_id) {
                entry.elf_text = text_of(&bytes);
                entry.elf = Some(bytes.to_vec());
            }
        }

        for regs in register_trace.iter() {
            // r11 is the program counter.
            let pc = regs[11] as usize;
            if let Some(slot) = entry.hits.get_mut(pc) {
                *slot = slot.saturating_add(1);
            }
        }
    }
}

// --------------------------------------------------------------------------- #
// DWARF resolution
// --------------------------------------------------------------------------- #

/// What we learned about one program while resolving it.
struct ProgramReport {
    program_id: String,
    /// Instructions executed at least once (distinct pcs, not total retired).
    instructions_covered: u64,
    /// Size of `.text` in instructions.
    instructions_total: u64,
    /// Whether the resolved ELF carries a line table at all. False is the most
    /// common reason for an empty report (built without `debug = true`), so it
    /// is surfaced rather than left to be inferred from a blank table.
    has_debug_info: bool,
    /// Statement rows that survived source-root filtering. Zero *with*
    /// `has_debug_info` is the other misconfiguration — the program has line
    /// info, but none of it lives under the roots the caller gave.
    lines_resolved: u64,
    /// Set when a sidecar was registered but its `.text` does not match the
    /// deployed program. Resolving anyway would emit confident, wrong line
    /// numbers, so the program is skipped and this says why.
    text_mismatch: bool,
    /// SHA-256 of the deployed `.text`: which build these line numbers describe.
    ///
    /// Within one run the sidecar is checked against the deployed program, but
    /// that check does not survive into an LCOV file — so merging two runs of
    /// *different* builds would silently combine line numbers that mean
    /// different things, and look perfectly healthy doing it. Reports carry this
    /// so a merge can refuse.
    text_sha256: String,
    /// How many different builds ran under this program id in this run. Each
    /// gets its own report entry; more than one is worth saying out loud.
    builds: u64,
    /// The file this build was deployed from, when `add_program_from_file`
    /// deployed it.
    deployed_path: Option<String>,
    /// The file the test asked to deploy, when the coverage build ran in its
    /// place.
    requested_path: Option<String>,
    /// The debug ELF this build was resolved against — or, with
    /// `text_mismatch`, the one that did not match.
    debug_elf_path: Option<String>,
}

/// Which debug source a build resolves against.
enum Sidecar<'a> {
    /// A registered ELF whose `.text` matches the build.
    Matching(&'a [u8]),
    /// ELFs are registered for the program, but none matches this build.
    Mismatch,
    /// Nothing registered: use the deployed bytes, which carry DWARF in the
    /// stripped-symtab case.
    None,
}

type LineCounts = BTreeMap<String, BTreeMap<u32, u64>>;

/// A directory of sources, tagged with the crate compiled from it.
///
/// The crate name is what makes a relative DWARF path resolvable; see
/// [`resolve_path`]. Python derives both from the source roots the caller gave,
/// reading `[package] name` out of the governing `Cargo.toml`.
struct RootSpec {
    dir: std::path::PathBuf,
    crate_name: String,
}

/// Resolve one build's pc counts into `file -> line -> count`.
///
/// Returns the per-file counts merged into `out`, plus a diagnostic record.
fn resolve_program(
    program_id: &Address,
    counters: &BuildCounters,
    sidecar: Sidecar<'_>,
    roots: &[RootSpec],
    out: &mut LineCounts,
) -> ProgramReport {
    let mut report = ProgramReport {
        program_id: program_id.to_string(),
        instructions_covered: counters.hits.iter().filter(|h| **h > 0).count() as u64,
        instructions_total: counters.hits.len() as u64,
        has_debug_info: false,
        lines_resolved: 0,
        text_mismatch: false,
        text_sha256: String::new(),
        builds: 1,
        deployed_path: None,
        requested_path: None,
        debug_elf_path: None,
    };

    use object::{Object, ObjectSection};

    // Identity of the code that actually ran, recorded before any of the ways
    // resolution can bail out — a report that resolved nothing still needs to
    // say which build it was about.
    if let Some(text) = counters.elf_text.as_deref() {
        report.text_sha256 = sha256_hex(text);
    }

    // A registered sidecar wins, but only if it describes the code that actually
    // ran — the caller has checked that.
    let elf = match (sidecar, counters.elf.as_deref()) {
        (Sidecar::Matching(sidecar), _) => sidecar,
        (Sidecar::Mismatch, _) => {
            report.text_mismatch = true;
            return report;
        }
        (Sidecar::None, Some(deployed)) => deployed,
        (Sidecar::None, None) => return report,
    };

    let Ok(obj) = object::File::parse(elf) else {
        return report;
    };

    report.has_debug_info = has_line_table(elf);

    let cache_key = format!(
        "{}\u{3}{}\u{3}{}\u{3}{}",
        program_id,
        report.text_sha256,
        report.instructions_total,
        roots_fingerprint(roots)
    );
    let cached = lock!(rows_cache()).get(&cache_key).cloned();
    let table = match cached {
        Some(table) => table,
        None => {
            // `.text`'s vaddr anchors pc -> file address. Without it we cannot
            // place a single instruction, so bail rather than guess at 0.
            let Some(text_addr) = obj.section_by_name(".text").map(|s| s.address()) else {
                return report;
            };
            let endian = if obj.is_little_endian() {
                gimli::RunTimeEndian::Little
            } else {
                gimli::RunTimeEndian::Big
            };
            let load_section = |id: gimli::SectionId| -> Result<gimli::EndianSlice<'_, gimli::RunTimeEndian>, gimli::Error> {
                let data = obj
                    .section_by_name(id.name())
                    .and_then(|s| s.data().ok())
                    .unwrap_or(&[]);
                Ok(gimli::EndianSlice::new(data, endian))
            };
            let Ok(dwarf) = gimli::Dwarf::load(load_section) else {
                return report;
            };
            let mut rows = match statement_rows(&dwarf, roots) {
                Ok(rows) => rows,
                Err(_) => return report,
            };
            // Address order is what makes "contiguous run" meaningful below; the
            // line program emits rows per sequence, not globally sorted. Sorted
            // once, before caching.
            rows.sort_by_key(|r| r.address);
            let table = Arc::new((text_addr, rows));
            lock!(rows_cache()).insert(cache_key, Arc::clone(&table));
            table
        }
    };

    let (text_addr, rows) = (table.0, &table.1);
    report.lines_resolved = rows.len() as u64;
    if rows.is_empty() {
        return report;
    }

    let hits_at = |addr: u64| -> u64 {
        if addr < text_addr {
            return 0;
        }
        let pc = (addr - text_addr) / INSN_SIZE;
        counters.hits.get(pc as usize).copied().unwrap_or(0)
    };

    let mut lines: LineCounts = BTreeMap::new();
    let mut prev: Option<(&str, u32)> = None;
    for row in rows.iter() {
        let key = (row.file.as_str(), row.line);
        // Every line that has code is seeded, executed or not — a coverage
        // report without its zeroes has no denominator.
        let slot = lines
            .entry(row.file.clone())
            .or_default()
            .entry(row.line)
            .or_insert(0);
        // One charge per *run* — consecutive rows for a line are that statement
        // continuing, and charging each would report the line as having run once
        // per instruction it compiled into. Across runs take the maximum, not
        // the sum: a line routinely owns several non-adjacent blocks (a macro
        // expansion, a prologue and its epilogue), and every one of them is
        // entered on the same single pass through the line. Summing reports
        // `msg!` as having run nine times for three transactions; the maximum
        // reports three.
        if prev != Some(key) {
            *slot = (*slot).max(hits_at(row.address));
        }
        prev = Some(key);
    }

    for (file, file_lines) in lines {
        let dst = out.entry(file).or_default();
        for (line, count) in file_lines {
            let slot = dst.entry(line).or_insert(0);
            *slot = slot.saturating_add(count);
        }
    }

    report
}

/// One statement-boundary row of the DWARF line table.
struct StmtRow {
    address: u64,
    file: String,
    line: u32,
}

/// Parsed line tables, reused across reports.
///
/// Resolving a program means parsing its DWARF and walking every line program —
/// work that depends only on the ELF and the source roots, never on what ran.
/// Measured at 8-13ms per report for programs of this size and *identical*
/// whether ten transactions have executed or a hundred, so a report loop would
/// otherwise pay it again every time for no reason.
///
/// Keyed by program, by the `.text` digest (so a redeployed or upgraded program
/// re-parses rather than resolving against stale lines) and by the source roots
/// (which filter the rows, so a report with different roots is a different
/// table).
type RowCache = HashMap<String, Arc<(u64, Vec<StmtRow>)>>;

static ROWS: OnceLock<Mutex<RowCache>> = OnceLock::new();

fn rows_cache() -> &'static Mutex<RowCache> {
    ROWS.get_or_init(|| Mutex::new(HashMap::new()))
}

fn roots_fingerprint(roots: &[RootSpec]) -> String {
    roots
        .iter()
        .map(|r| format!("{}\u{1}{}", r.dir.display(), r.crate_name))
        .collect::<Vec<_>>()
        .join("\u{2}")
}

/// Every `is_stmt` row of every compilation unit, resolved to a real file.
///
/// `is_stmt` marks the rows the compiler considers a recommended breakpoint —
/// the beginning of a statement. Filtering on it is what every line-oriented
/// DWARF consumer does (gdb, kcov, cargo-tarpaulin), and for LLVM output it
/// amounts to "the first instruction attributed to this line", which is exactly
/// the boundary a hit count should be charged to.
fn statement_rows<R: gimli::Reader>(
    dwarf: &gimli::Dwarf<R>,
    roots: &[RootSpec],
) -> Result<Vec<StmtRow>, gimli::Error> {
    let mut out = Vec::new();
    let mut units = dwarf.units();
    while let Some(header) = units.next()? {
        let unit = dwarf.unit(header)?;
        let unit_ref = unit.unit_ref(dwarf);
        let krate = unit_crate_name(&unit_ref);

        let Some(program) = unit.line_program.clone() else {
            continue;
        };
        // Resolving a path means touching the filesystem, and a unit's rows
        // reference the same handful of files thousands of times over.
        let mut resolved: HashMap<u64, Option<String>> = HashMap::new();
        let mut rows = program.rows();
        while let Some((line_header, row)) = rows.next_row()? {
            if row.end_sequence() || !row.is_stmt() {
                continue;
            }
            let Some(line) = row.line() else {
                continue; // line 0: compiler-generated, belongs to no statement
            };
            let index = row.file_index();
            let file = match resolved.entry(index) {
                std::collections::hash_map::Entry::Occupied(e) => e.get().clone(),
                std::collections::hash_map::Entry::Vacant(e) => {
                    let path = row
                        .file(line_header)
                        .and_then(|f| compose_path(&unit_ref, line_header, f).ok())
                        .flatten();
                    e.insert(path.and_then(|p| resolve_path(&p, krate.as_deref(), roots)))
                        .clone()
                }
            };
            if let Some(file) = file {
                let line = line.get() as u32;
                // A line past the end of the file is proof of a misattribution:
                // in a build without `--disable-remap-cwd`, one crate's
                // `src/lib.rs` is indistinguishable from another's, and generics
                // instantiated across crates land in the wrong file. This cannot
                // reject a genuine row, so it is a free safety net.
                if line as usize > line_count(&file) {
                    continue;
                }
                out.push(StmtRow { address: row.address(), file, line });
            }
        }
    }
    Ok(out)
}

/// The crate a compilation unit belongs to.
///
/// The SBF toolchain emits no `DW_AT_comp_dir` and names each unit
/// `src/lib.rs/@/<crate>.<hash>-cgu.<n>`, so this is the only thing separating
/// one crate's `src/lib.rs` from another's — and in a typical program eighteen
/// crates claim that same path. Without this every dependency's coverage would
/// be merged into the program's own file.
fn unit_crate_name<R: gimli::Reader>(unit: &gimli::UnitRef<'_, R>) -> Option<String> {
    let name = unit.name.as_ref()?.to_string_lossy().ok()?;
    let tail = name.split("/@/").nth(1)?;
    Some(tail.split('.').next()?.to_string())
}

/// A line-table file entry as a path: compilation directory, then the entry's
/// directory, then its name — each replacing what came before if it is itself
/// absolute.
///
/// `DW_AT_comp_dir` is the piece that makes a path unambiguous, and it is
/// present only when the program was built with `--disable-remap-cwd`. Without
/// it everything below the compilation directory stays relative, and
/// [`resolve_path`] has to fall back to matching by crate.
fn compose_path<R: gimli::Reader>(
    unit: &gimli::UnitRef<'_, R>,
    header: &gimli::LineProgramHeader<R>,
    file: &gimli::FileEntry<R>,
) -> Result<Option<String>, gimli::Error> {
    let mut path = String::new();
    if let Some(comp_dir) = unit.comp_dir.as_ref() {
        push_component(&mut path, comp_dir.to_string_lossy()?.as_ref());
    }
    // Directory index 0 is the compilation unit's own directory, already
    // covered by comp_dir above.
    if file.directory_index() != 0 {
        if let Some(dir) = file.directory(header) {
            push_component(&mut path, unit.attr_string(dir)?.to_string_lossy()?.as_ref());
        }
    }
    push_component(
        &mut path,
        unit.attr_string(file.path_name())?.to_string_lossy()?.as_ref(),
    );
    Ok(Some(path))
}

/// Number of lines in a source file, cached.
///
/// An unreadable file imposes no bound (`usize::MAX`) rather than a bound of
/// zero: the check exists to catch misattribution, and must never be the reason
/// a report comes back empty.
///
/// Process-global because the same handful of files is asked about across every
/// program and every report.
fn line_count(path: &str) -> usize {
    static CACHE: OnceLock<Mutex<HashMap<String, usize>>> = OnceLock::new();
    let cache = CACHE.get_or_init(|| Mutex::new(HashMap::new()));
    if let Some(n) = lock!(cache).get(path) {
        return *n;
    }
    let n = std::fs::read_to_string(path)
        .map(|s| s.lines().count())
        .unwrap_or(usize::MAX);
    lock!(cache).insert(path.to_string(), n);
    n
}

fn push_component(path: &mut String, component: &str) {
    if component.starts_with('/') {
        path.clear();
    } else if !path.is_empty() && !path.ends_with('/') {
        path.push('/');
    }
    path.push_str(component);
}

/// Place a DWARF path in the user's tree, or reject it.
///
/// Absolute paths (the prebuilt toolchain's, and dependencies compiled
/// elsewhere) are kept only if they fall under a source root. Relative paths
/// carry no directory at all, so they are resolved against the root belonging to
/// the same crate as the unit that emitted them, and only if the file is really
/// there — which is what keeps `borsh`'s `src/lib.rs` out of the program's.
fn resolve_path(path: &str, krate: Option<&str>, roots: &[RootSpec]) -> Option<String> {
    let candidate = Path::new(path);
    if candidate.is_absolute() {
        if roots.is_empty() || roots.iter().any(|r| candidate.starts_with(&r.dir)) {
            return Some(path.to_string());
        }
        return None;
    }
    let krate = krate?;
    for root in roots {
        if root.crate_name != krate {
            continue;
        }
        let joined = root.dir.join(candidate);
        if joined.is_file() {
            return Some(joined.to_string_lossy().into_owned());
        }
    }
    None
}

fn sha256_hex(bytes: &[u8]) -> String {
    use sha2::{Digest, Sha256};
    Sha256::digest(bytes).iter().fold(String::new(), |mut s, b| {
        use std::fmt::Write;
        let _ = write!(s, "{b:02x}");
        s
    })
}

/// The `.text` image of an ELF, if it parses and has one.
fn text_of(elf: &[u8]) -> Option<Vec<u8>> {
    use object::{Object, ObjectSection};
    let obj = object::File::parse(elf).ok()?;
    let text = obj.section_by_name(".text")?;
    text.data().ok().map(|d| d.to_vec())
}

/// Do two `.text` images describe the same code?
///
/// Compared instruction-wise rather than byte-wise because the loader rewrites
/// the 4-byte immediate of every `call` in place, replacing the relative target
/// with an internal function key. A deployed image and the build it came from
/// therefore differ at exactly those bytes while being the same program, so the
/// immediate is excluded and the rest of the instruction still has to match.
fn text_matches(a: Option<&[u8]>, b: Option<&[u8]>) -> bool {
    let (Some(a), Some(b)) = (a, b) else {
        return false;
    };
    if a.len() != b.len() {
        return false;
    }
    const CALL_IMM: u8 = 0x85;
    for (ia, ib) in a.chunks_exact(8).zip(b.chunks_exact(8)) {
        if ia[0] == CALL_IMM && ib[0] == CALL_IMM {
            if ia[..4] != ib[..4] {
                return false;
            }
            continue;
        }
        if ia != ib {
            return false;
        }
    }
    true
}

// --------------------------------------------------------------------------- #
// Reporting
// --------------------------------------------------------------------------- #

fn build_report(roots: &[(String, String)]) -> (LineCounts, Vec<ProgramReport>) {
    let roots: Vec<RootSpec> = roots
        .iter()
        .map(|(dir, crate_name)| RootSpec {
            dir: std::path::PathBuf::from(dir),
            crate_name: crate_name.clone(),
        })
        .collect();
    let counters = lock!(counters());
    let mut lines: LineCounts = BTreeMap::new();
    let mut programs = Vec::new();
    for (program_id, program) in counters.programs.iter() {
        let elfs: &[DebugElf] = counters
            .debug_elfs
            .get(program_id)
            .map(Vec::as_slice)
            .unwrap_or(&[]);
        let deployments: &[Deployment] = counters
            .deployments
            .get(program_id)
            .map(Vec::as_slice)
            .unwrap_or(&[]);
        for build in &program.builds {
            let (sidecar, debug_elf_path) = choose_sidecar(elfs, build);
            let mut report = resolve_program(program_id, build, sidecar, &roots, &mut lines);
            report.builds = program.builds.len() as u64;
            report.debug_elf_path = debug_elf_path;
            if let Some(d) = deployments
                .iter()
                .rev()
                .find(|d| d.text.is_some() && d.text == build.elf_text)
            {
                report.deployed_path = Some(d.path.clone());
                report.requested_path = d.requested.clone();
            }
            programs.push(report);
        }
    }
    programs.sort_by(|a, b| {
        (&a.program_id, &a.deployed_path, &a.text_sha256)
            .cmp(&(&b.program_id, &b.deployed_path, &b.text_sha256))
    });
    (lines, programs)
}

/// The registered ELF that describes `build`: explicit registrations first,
/// newest first within each. With none matching, the one a mismatch is
/// reported against is chosen in the same order.
fn choose_sidecar<'a>(elfs: &'a [DebugElf], build: &BuildCounters) -> (Sidecar<'a>, Option<String>) {
    let ordered = || {
        elfs.iter()
            .rev()
            .filter(|e| e.explicit)
            .chain(elfs.iter().rev().filter(|e| !e.explicit))
    };
    if let Some(e) = ordered().find(|e| text_matches(e.text.as_deref(), build.elf_text.as_deref())) {
        return (Sidecar::Matching(&e.bytes), e.path.clone());
    }
    match ordered().next() {
        // Without the deployed ELF there is nothing to check against; the only
        // registered source is the best there is.
        Some(e) if build.elf.is_none() => (Sidecar::Matching(&e.bytes), e.path.clone()),
        Some(e) => (Sidecar::Mismatch, e.path.clone()),
        None => (Sidecar::None, None),
    }
}

// --------------------------------------------------------------------------- #
// Python surface
// --------------------------------------------------------------------------- #

/// Arm coverage for SVMs built from here on.
///
/// Must run before the first SVM is constructed: register tracing is baked into
/// a program's executable when it is loaded, so enabling it afterwards would
/// silently collect nothing.
#[pyfunction]
fn coverage_enable() {
    ENABLED.store(true, Ordering::Relaxed);
}

/// Disarm coverage. SVMs built after the next `reset()` stop tracing; counts
/// already collected are kept until [`coverage_reset`].
#[pyfunction]
fn coverage_disable() {
    ENABLED.store(false, Ordering::Relaxed);
}

#[pyfunction]
fn coverage_enabled() -> bool {
    is_enabled()
}

/// Drop every counter, keeping coverage armed.
///
/// Registered debug ELFs are kept: they describe the programs, not the run, and
/// re-reading them on every reset would be pure cost.
#[pyfunction]
fn coverage_reset() {
    lock!(counters()).programs.clear();
}

/// Point coverage at the unstripped build of an already-deployed program.
///
/// `program_id` is base58. The ELF is read now and kept, so a later rebuild
/// cannot change what a report resolves against.
#[pyfunction]
fn coverage_add_debug_elf(program_id: &str, path: &str) -> PyResult<()> {
    let address = Address::from_str(program_id)
        .map_err(|e| PyRuntimeError::new_err(format!("bad program id {program_id}: {e}")))?;
    let bytes = std::fs::read(path)
        .map_err(|e| PyRuntimeError::new_err(format!("reading {path}: {e}")))?;
    if !has_line_table(&bytes) {
        return Err(PyRuntimeError::new_err(format!(
            "{path} has no .debug_line section — build the program with \
             `wake-sol build --cov` (or `[profile.release] debug = true`) and pass \
             the unstripped ELF from target/sbpf*-solana-solana/release/, not \
             target/deploy/"
        )));
    }
    register_debug_elf(address, bytes, Some(path.to_string()), true);
    Ok(())
}

/// `{"files": {path: {line: count}}, "programs": [...]}`.
#[pyfunction]
#[pyo3(signature = (roots = vec![]))]
fn coverage_report(py: Python<'_>, roots: Vec<(String, String)>) -> PyResult<Py<PyAny>> {
    let (lines, programs) = build_report(&roots);

    let files = pyo3::types::PyDict::new(py);
    for (file, file_lines) in &lines {
        let d = pyo3::types::PyDict::new(py);
        for (line, count) in file_lines {
            d.set_item(line, count)?;
        }
        files.set_item(file, d)?;
    }

    let progs = pyo3::types::PyList::empty(py);
    for p in &programs {
        let d = pyo3::types::PyDict::new(py);
        d.set_item("program_id", &p.program_id)?;
        d.set_item("instructions_covered", p.instructions_covered)?;
        d.set_item("instructions_total", p.instructions_total)?;
        d.set_item("has_debug_info", p.has_debug_info)?;
        d.set_item("lines_resolved", p.lines_resolved)?;
        d.set_item("text_mismatch", p.text_mismatch)?;
        d.set_item("text_sha256", &p.text_sha256)?;
        d.set_item("builds", p.builds)?;
        d.set_item("deployed_path", &p.deployed_path)?;
        d.set_item("requested_path", &p.requested_path)?;
        d.set_item("debug_elf_path", &p.debug_elf_path)?;
        progs.append(d)?;
    }

    let out = pyo3::types::PyDict::new(py);
    out.set_item("files", files)?;
    out.set_item("programs", progs)?;
    Ok(out.into_any().unbind())
}

/// LCOV text, as `genhtml`, codecov and the editor gutters consume it.
fn to_lcov(lines: &LineCounts) -> String {
    let mut out = String::new();
    for (file, file_lines) in lines {
        out.push_str("TN:\n");
        out.push_str(&format!("SF:{file}\n"));
        for (line, count) in file_lines {
            out.push_str(&format!("DA:{line},{count}\n"));
        }
        out.push_str(&format!("LF:{}\n", file_lines.len()));
        out.push_str(&format!(
            "LH:{}\n",
            file_lines.values().filter(|c| **c > 0).count()
        ));
        out.push_str("end_of_record\n");
    }
    out
}

/// The build-identity sidecar: which build each program's line numbers describe.
///
/// A program normally has one entry. When several builds of it ran, the digests
/// of those whose lines are in the report are listed under `builds`, and
/// `text_sha256` holds the first of them, so a reader that knows only the
/// single-build form still compares something meaningful.
fn to_meta_json(programs: &[ProgramReport]) -> String {
    let mut by_id: BTreeMap<&str, Vec<&ProgramReport>> = BTreeMap::new();
    for p in programs {
        by_id.entry(p.program_id.as_str()).or_default().push(p);
    }
    let mut out = String::from("{\n  \"programs\": {\n");
    for (i, (program_id, builds)) in by_id.iter().enumerate() {
        if i > 0 {
            out.push_str(",\n");
        }
        let contributing: Vec<&&ProgramReport> = builds
            .iter()
            .filter(|p| p.lines_resolved > 0 && !p.text_mismatch)
            .collect();
        let chosen: Vec<&&ProgramReport> = if contributing.is_empty() {
            builds.iter().collect()
        } else {
            contributing
        };
        let mut digests: Vec<&str> = chosen
            .iter()
            .map(|p| p.text_sha256.as_str())
            .filter(|d| !d.is_empty())
            .collect();
        digests.sort_unstable();
        digests.dedup();
        let total = chosen.iter().map(|p| p.instructions_total).max().unwrap_or(0);
        out.push_str(&format!(
            "    \"{}\": {{\n      \"text_sha256\": \"{}\",\n      \"instructions_total\": {}",
            program_id,
            digests.first().copied().unwrap_or(""),
            total
        ));
        if digests.len() > 1 {
            let list: Vec<String> = digests.iter().map(|d| format!("\"{d}\"")).collect();
            out.push_str(&format!(",\n      \"builds\": [{}]", list.join(", ")));
        }
        out.push_str("\n    }");
    }
    out.push_str("\n  }\n}\n");
    out
}

/// Collect, format and write the report and its sidecar — in one call.
///
/// Deliberately one call rather than a Python loop over `report()`: a live
/// export runs on a background thread while the main thread is inside
/// back-to-back transactions, and Python-level work yields the GIL between every
/// step. Doing this from Python stretched a 4ms export to **1192ms** under that
/// contention, which is not live in any useful sense. Holding the GIL once, for
/// the whole export, keeps it at its true cost and bounds the main thread's
/// stall to the same figure.
#[pyfunction]
#[pyo3(signature = (path, roots = vec![]))]
fn coverage_lcov(path: &str, roots: Vec<(String, String)>) -> PyResult<usize> {
    let (lines, programs) = build_report(&roots);
    let n = lines.len();
    write_atomic(path, &to_lcov(&lines))
        .map_err(|e| PyRuntimeError::new_err(format!("writing {path}: {e}")))?;
    // Best effort: a missing sidecar only costs the cross-build merge check,
    // and must not fail the export that already succeeded.
    let _ = write_atomic(&format!("{path}.meta.json"), &to_meta_json(&programs));
    Ok(n)
}

/// Write to a temporary beside the target, then rename it into place.
///
/// The report is rewritten every few seconds while an editor extension watches
/// it and re-reads on every change. A plain write truncates first, so a reader
/// that looks during the window sees half a file and renders nonsense coverage —
/// and a Ctrl+C landing there would leave that half-file on disk as the final
/// report. Rename within a directory is atomic, so a reader sees either the
/// previous report or the complete new one, never a partial one.
fn write_atomic(path: &str, contents: &str) -> std::io::Result<()> {
    // Pid-qualified so two processes writing the same path cannot collide on
    // the temporary and hand each other a truncated file.
    let tmp = format!("{path}.{}.tmp", std::process::id());
    std::fs::write(&tmp, contents)?;
    if let Err(e) = std::fs::rename(&tmp, path) {
        let _ = std::fs::remove_file(&tmp);
        return Err(e);
    }
    Ok(())
}

pub(crate) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(coverage_enable, m)?)?;
    m.add_function(wrap_pyfunction!(coverage_disable, m)?)?;
    m.add_function(wrap_pyfunction!(coverage_enabled, m)?)?;
    m.add_function(wrap_pyfunction!(coverage_reset, m)?)?;
    m.add_function(wrap_pyfunction!(coverage_add_debug_elf, m)?)?;
    m.add_function(wrap_pyfunction!(coverage_report, m)?)?;
    m.add_function(wrap_pyfunction!(coverage_lcov, m)?)?;
    Ok(())
}
