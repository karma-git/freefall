//! The deny patterns stay linear on adversarial input in the Rust engine
//! (review of #321). Same list and rules as
//! tests/test_gate_backtracking.py: every prefix with every unit of
//! fixtures/backtracking.json, repeated n times and to the 2,000-character
//! cap. A search must not grow faster than linear and must not hit the
//! backtrack limit (an error, which denies where Python may allow). Growth is
//! judged by comparing timings between input sizes, taken in turn, never by a
//! fixed number of ms. Each timing is the thread's CPU time ([`now_ms`]), so
//! time given to other work on a loaded machine does not count, and what load
//! is left (shared caches and cores) slows both sizes alike: it cannot fail a
//! linear search, and a real blowup still grows far past the limits.
//!
//! Two sets, picked by `FREEFALL_BACKTRACKING` (`make ci-rust` passes
//! `BACKTRACKING`; CI sets `pr` on pull requests). Both run every check on
//! every prefix with every unit: no pattern is left out.
//! - The full set (unset or `full`; pushes to main, the nightly run, local
//!   `make ci-rust`): each case is timed as below.
//! - The pull request set (`pr`): each case's eighth of the cap, half cap
//!   and cap are timed once, best of [`PR_RUNS`], in turn. The
//!   x 40 to x 80 pair runs only when the half cap and the cap answer
//!   differ (no half cap to cap pair), and the wide pair only when the
//!   eighth and the cap answer alike. A pair that fails this first try is retried exactly as in the full set (see [`fails_again`]),
//!   so a real regression fails in both sets. In a debug build the
//!   backtrack-limit test is left to the release step, which runs it on the
//!   same cases (the limit counts steps, so the build does not change it).

use std::path::PathBuf;
use std::thread::sleep;
use std::time::{Duration, Instant};

use freefall_gate::agent::{agent_search, starts_freefall_agent};
use freefall_gate::deny::{deny_text, normalize_for_deny, windows_asks, windows_deny_text};
use serde_json::Value;

/// Below this a timing is mostly noise, so growth is not judged on it.
const FLOOR_MS: f64 = 0.5;
/// Linear growth doubles the time when the input doubles; quadratic is 4x.
const MAX_RATIO: f64 = 3.0;
/// The wide pair: an eighth of the cap against the cap, three doublings, so
/// the limit is [`MAX_RATIO`] cubed: 27x. Linear grows 8x at most (less with
/// a fixed cost per call), quadratic 64x. Some patterns pass each doubling
/// at about 2.5x, which compounds to about 15x here (14.9x measured, windows
/// "" + "if x "), so a tighter limit would fail what the doubling check
/// accepts. This replaced a fixed cap of 15 ms
/// (macOS) and 40 ms (elsewhere) at the cap, which load failed on linear
/// cases: windows "cmd /c " with the units "/" and "\" took 13 to 15 ms on
/// an idle 4-core AMD EPYC and 15.6 to 21.4 ms on loaded dev CI runners.
const WIDE: usize = 8;
const WIDE_MAX_RATIO: f64 = 27.0;
/// A search this slow at a small size is exponential: fail before larger ones.
/// Small sizes take well under 1 ms, so load does not come near this.
const ABORT_MS: f64 = 500.0;
/// One case (a check on a prefix and a unit, every timing and retry) over
/// this is reported, as tests/test_gate_backtracking.py's CASE_S, but does
/// not fail: wall time measures the machine, not the pattern. The growth
/// checks fail a slow pattern, and the job's timeout-minutes bounds the run.
const CASE_S: f64 = 10.0;
/// The whole sweep over this is reported, as [`CASE_S`]: the full set takes
/// 10 to 12 minutes on the dev CI runners, the pull request set about a
/// quarter of that.
const FULL_BUDGET_S: f64 = 1800.0;
const PR_BUDGET_S: f64 = 600.0;
/// The pull request set's first try: best of this many runs per text.
const PR_RUNS: usize = 3;

/// Which set runs (see the module comment).
#[derive(Clone, Copy, PartialEq, Debug)]
enum Set {
    Full,
    Pr,
}

fn set() -> Set {
    match std::env::var("FREEFALL_BACKTRACKING").as_deref() {
        Ok("pr") => Set::Pr,
        Ok("full" | "") | Err(_) => Set::Full,
        Ok(other) => panic!("FREEFALL_BACKTRACKING={other:?}: want pr or full"),
    }
}

/// A check: Python deny_text after normalize_for_deny, windows_deny, or the
/// typed Freefall agent rule.
type Check = fn(&str) -> bool;

/// This thread's CPU time in ms. Time the scheduler gives to other work does
/// not count: on a loaded machine a long run is preempted far more often than
/// a short one, so wall time grows the ratio between sizes, and CPU time does
/// not. 64-bit Linux and macOS; elsewhere (Windows CI runs this file in debug
/// only, where the timing tests are ignored) wall time.
#[cfg(all(target_pointer_width = "64", any(target_os = "linux", target_os = "macos")))]
fn now_ms() -> f64 {
    #[repr(C)]
    struct Timespec {
        tv_sec: i64,
        tv_nsec: i64,
    }
    unsafe extern "C" {
        fn clock_gettime(clock: i32, tp: *mut Timespec) -> i32;
    }
    const CLOCK_THREAD_CPUTIME_ID: i32 = if cfg!(target_os = "macos") { 16 } else { 3 };
    let mut t = Timespec { tv_sec: 0, tv_nsec: 0 };
    // SAFETY: `t` is a valid, writable timespec (two 64-bit fields on these
    // targets), and the clock id is the platform's thread CPU-time clock.
    let rc = unsafe { clock_gettime(CLOCK_THREAD_CPUTIME_ID, &mut t) };
    assert_eq!(rc, 0, "clock_gettime(CLOCK_THREAD_CPUTIME_ID)");
    t.tv_sec as f64 * 1000.0 + t.tv_nsec as f64 / 1e6
}

#[cfg(not(all(target_pointer_width = "64", any(target_os = "linux", target_os = "macos"))))]
fn now_ms() -> f64 {
    static START: std::sync::OnceLock<Instant> = std::sync::OnceLock::new();
    START.get_or_init(Instant::now).elapsed().as_secs_f64() * 1000.0
}

fn ms(check: Check, text: &str, runs: usize) -> f64 {
    (0..runs)
        .map(|_| {
            let start = now_ms();
            check(text);
            now_ms() - start
        })
        .fold(f64::INFINITY, f64::min)
}

/// Best of `runs` for each text, the runs taken in turn: a burst of other
/// work on the machine slows both texts alike instead of only the bigger one.
fn ms_pair(check: Check, small: &str, big: &str, runs: usize) -> (f64, f64) {
    (0..runs).fold((f64::INFINITY, f64::INFINITY), |(s, b), _| {
        (s.min(ms(check, small, 1)), b.min(ms(check, big, 1)))
    })
}

/// Best-of runs for each try: a pair fails only when every
/// try fails (other work on the machine makes single timings noisy).
const TRIES: [usize; 3] = [5, 15, 31];
/// A pair fails when every try of the first round fails, as
/// before, and every try of at least one of the next two rounds fails too,
/// each after a longer pause: load that lasts through one round (public
/// #432: a busy CI runner) seldom lasts into the next. A pair that passes
/// the first round returns at once, so a passing case costs what it did,
/// and a real super-linear search is caught about as often as before.
const ROUNDS: u32 = 3;
const PAUSE: Duration = Duration::from_millis(250);

/// True when `fails` holds on every try of the first round and of at least
/// one later round.
fn fails_again(mut fails: impl FnMut(usize) -> bool) -> bool {
    let mut round = |n: u32| {
        sleep(PAUSE * n);
        TRIES.iter().all(|&runs| fails(runs))
    };
    round(0) && (1..ROUNDS).any(round)
}

/// Whether the bigger text's time grows past `limit` times the smaller one's
/// ([`MAX_RATIO`] for a doubling, [`WIDE_MAX_RATIO`] for the wide pair).
fn too_steep(s: f64, b: f64, limit: f64) -> bool {
    b > FLOOR_MS && b > limit * s.max(FLOOR_MS / 2.0)
}

/// The two timings of the last failing try when the bigger text grows
/// faster than `limit` allows (see [`fails_again`]).
fn grows(check: Check, small: &str, big: &str, limit: f64) -> Option<(f64, f64)> {
    let mut last = (0.0, 0.0);
    let failed = fails_again(|runs| {
        let (s, b) = ms_pair(check, small, big, runs);
        last = (s, b);
        too_steep(s, b, limit)
    });
    failed.then_some(last)
}

/// The pull request set's pair: `first` is a try already taken (best of
/// [`PR_RUNS`]). It passes when that try passes; when it fails, the pair is
/// judged as [`grows`] judges it, every try and round, so only the cost of a
/// passing pair is smaller.
fn grows_after(check: Check, small: &str, big: &str, first: (f64, f64), limit: f64) -> Option<(f64, f64)> {
    if too_steep(first.0, first.1, limit) {
        grows(check, small, big, limit)
    } else {
        None
    }
}

/// One run: the time and the answer.
fn timed(check: Check, text: &str) -> (f64, bool) {
    let start = now_ms();
    let answer = check(text);
    (now_ms() - start, answer)
}

/// Best of `runs` for each text, taken in turn as in [`ms_pair`], and each
/// text's answer, which the runs give (no extra run).
fn ms_answers<const N: usize>(check: Check, texts: [&str; N], runs: usize) -> ([f64; N], [bool; N]) {
    let (mut best, mut answers) = ([f64::INFINITY; N], [false; N]);
    for _ in 0..runs {
        for (i, text) in texts.iter().enumerate() {
            let (t, a) = timed(check, text);
            best[i] = best[i].min(t);
            answers[i] = a;
        }
    }
    (best, answers)
}

/// The cases' inputs, from fixtures/backtracking.json.
struct Fixture {
    prefixes: Vec<String>,
    units: Vec<String>,
    sizes: Vec<usize>,
    cap: usize,
}

fn fixture() -> Fixture {
    let p = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/backtracking.json");
    let data: Value = serde_json::from_str(&std::fs::read_to_string(p).unwrap()).unwrap();
    let strs = |k: &str| -> Vec<String> {
        data[k]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap().to_string())
            .collect()
    };
    Fixture {
        prefixes: strs("prefixes"),
        units: strs("units"),
        sizes: data["sizes"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_u64().unwrap() as usize)
            .collect(),
        cap: data["cap"].as_u64().unwrap() as usize,
    }
}

/// One case: `check` on `prefix` and `unit` repeated. Pushes each failure to
/// `slow` and returns the time at the cap (best of the first try) and, in
/// the pull request set, the wide pair's first-try ratio (0 when it is not
/// judged), which the summary prints so the margin to the limit shows.
fn case(
    set: Set,
    check: Check,
    label: &str,
    prefix: &str,
    unit: &str,
    f: &Fixture,
    slow: &mut Vec<String>,
) -> (f64, f64) {
    let text = |n: usize| format!("{prefix}{}", unit.repeat(n));
    if let Some(&n) = f.sizes.iter().find(|&&n| ms(check, &text(n), 1) > ABORT_MS) {
        slow.push(format!("{label} x {n}: over {ABORT_MS} ms"));
        return (0.0, 0.0);
    }
    let last = f.sizes.len() - 1;
    let small_pair = (text(f.sizes[last - 1]), text(f.sizes[last]), "x 40 to x 80");
    let (eighth_text, half_text, cap_text) = (
        whole(prefix, unit, f.cap / WIDE),
        whole(prefix, unit, f.cap / 2),
        whole(prefix, unit, f.cap),
    );
    const HALF: &str = "half cap to cap";
    const EIGHTH: &str = "an eighth of the cap to cap";
    let mut found = vec![];
    let mut wide = 0.0;
    let at_cap = match set {
        Set::Full => {
            let mut pairs = vec![(small_pair.0, small_pair.1, small_pair.2, MAX_RATIO)];
            // Only runs with the same answer compare: a match ends early.
            let cap_answer = check(&cap_text);
            if check(&half_text) == cap_answer {
                pairs.push((half_text, cap_text.clone(), HALF, MAX_RATIO));
            }
            if check(&eighth_text) == cap_answer {
                pairs.push((eighth_text, cap_text.clone(), EIGHTH, WIDE_MAX_RATIO));
            }
            for (small, big, what, limit) in pairs {
                found.extend(grows(check, &small, &big, limit).map(|g| (g, what)));
            }
            ms(check, &cap_text, TRIES[0])
        }
        Set::Pr => {
            let (t, a) = ms_answers(check, [&eighth_text, &half_text, &cap_text], PR_RUNS);
            if a[1] == a[2] {
                found.extend(grows_after(check, &half_text, &cap_text, (t[1], t[2]), MAX_RATIO).map(|g| (g, HALF)));
            } else {
                let (small, big, what) = small_pair;
                found.extend(grows(check, &small, &big, MAX_RATIO).map(|g| (g, what)));
            }
            if a[0] == a[2] {
                if t[2] > FLOOR_MS {
                    wide = t[2] / t[0].max(FLOOR_MS / 2.0);
                }
                found.extend(
                    grows_after(check, &eighth_text, &cap_text, (t[0], t[2]), WIDE_MAX_RATIO).map(|g| (g, EIGHTH)),
                );
            }
            t[2]
        }
    };
    for ((s, b), what) in found {
        slow.push(format!("{label}: {what} {s:.2} -> {b:.2} ms"));
    }
    (at_cap, wide)
}

/// The prefix and as many whole units as fit in `length` characters.
fn whole(prefix: &str, unit: &str, length: usize) -> String {
    let n = (length.saturating_sub(prefix.chars().count()) / unit.chars().count()).max(1);
    format!("{prefix}{}", unit.repeat(n))
}

fn deny(t: &str) -> bool {
    deny_text(&normalize_for_deny(t))
}

/// The typed Freefall agent rule (agent.rs): denies or asks, or neither.
fn agent(t: &str) -> bool {
    starts_freefall_agent(t).is_some()
}

#[test]
#[cfg_attr(
    debug_assertions,
    ignore = "timing: make ci-rust and test-gate-parity run it with --release"
)]
fn every_deny_pattern_stays_linear_on_adversarial_repeats() {
    let set = set();
    let f = fixture();
    let checks: [(&str, Check); 4] = [
        ("deny", deny),
        ("windows", windows_deny_text),
        ("windows_ask", windows_asks),
        ("agent", agent),
    ];
    let budget = if set == Set::Pr { PR_BUDGET_S } else { FULL_BUDGET_S };
    let sweep = Instant::now();
    let (mut slow, mut cases, mut long) = (vec![], 0usize, vec![]);
    let mut worst = (0.0, String::new());
    let mut steepest = (0.0, String::new());
    for prefix in &f.prefixes {
        for unit in &f.units {
            for (name, check) in checks {
                let label = format!("{name} {prefix:?} + {unit:?}");
                let start = Instant::now();
                let (at_cap, wide) = case(set, check, &label, prefix, unit, &f, &mut slow);
                let took = start.elapsed().as_secs_f64();
                if took > CASE_S {
                    long.push(format!("{label}: the case took {took:.1} s (over {CASE_S} s)"));
                }
                if wide > steepest.0 {
                    steepest = (wide, label.clone());
                }
                if at_cap > worst.0 {
                    worst = (at_cap, label);
                }
                cases += 1;
            }
        }
    }
    let took = sweep.elapsed().as_secs_f64();
    eprintln!(
        "{set:?} set: {cases} cases in {took:.1} s; slowest at the cap: {:.2} ms, {}",
        worst.0, worst.1
    );
    if set == Set::Pr {
        eprintln!(
            "steepest wide pair (first try): {:.1}x of {WIDE_MAX_RATIO}x, {}",
            steepest.0, steepest.1
        );
    }
    assert_eq!(
        cases,
        f.prefixes.len() * f.units.len() * checks.len(),
        "every case runs in every set"
    );
    if took > budget {
        long.push(format!("the {set:?} set took {took:.0} s (over {budget} s)"));
    }
    // Reported, not failed: see CASE_S.
    for line in &long {
        eprintln!("slow machine: {line}");
    }
    assert!(slow.is_empty(), "{}", slow.join("\n"));
}

/// Quadratic on purpose: every character against every other one.
fn quadratic(t: &str) -> bool {
    let b = t.as_bytes();
    let mut same = 0usize;
    for &x in b {
        for &y in b {
            same += usize::from(std::hint::black_box(x == y));
        }
    }
    std::hint::black_box(same) == 0
}

/// The pauses, rounds and interleaving above must not hide real growth. The
/// text triples here, so a quadratic grows 9x against the 3x limit and
/// noise on a busy machine cannot bring it under (doubling gives 4x, close
/// enough to 3x that a loaded run can read under it on one try).
#[test]
#[cfg_attr(
    debug_assertions,
    ignore = "timing: make ci-rust and test-gate-parity run it with --release"
)]
fn the_growth_check_still_catches_a_quadratic_search() {
    let (small, big) = ("a".repeat(1500), "a".repeat(4500));
    let grown = grows(quadratic, &small, &big, MAX_RATIO);
    assert!(grown.is_some(), "a quadratic search passed the growth check");
    // The pull request set's first try, then its retries.
    let first = ms_pair(quadratic, &small, &big, PR_RUNS);
    let grown = grows_after(quadratic, &small, &big, first, MAX_RATIO);
    assert!(
        grown.is_some(),
        "a quadratic search passed the pull request set's growth check"
    );
    // The wide pair: an eighth of the size to the whole, 64x for a quadratic.
    // The eighth (1,600 characters, 2.56 M comparisons) must sit above the
    // floor, or the floor caps the ratio near the limit: at 562 to 4,500
    // characters it read under 27x in one of two runs.
    let (small, big) = ("a".repeat(12_800 / WIDE), "a".repeat(12_800));
    assert!(
        grows(quadratic, &small, &big, WIDE_MAX_RATIO).is_some(),
        "a quadratic search passed the wide growth check"
    );
}

/// Linear on purpose, and slow enough to be judged: many passes over the text.
fn linear(t: &str) -> bool {
    let mut same = 0usize;
    for _ in 0..4000 {
        for &x in t.as_bytes() {
            same += usize::from(std::hint::black_box(x == b'a'));
        }
    }
    std::hint::black_box(same) == 0
}

/// Load on the machine must not fail a linear search: two busy threads per
/// core run while both growth checks time the linear check above at the
/// fixture's sizes (an eighth of the cap, half, the cap).
#[test]
#[cfg_attr(
    debug_assertions,
    ignore = "timing: make ci-rust and test-gate-parity run it with --release"
)]
fn load_does_not_fail_a_linear_search() {
    use std::sync::Arc;
    use std::sync::atomic::{AtomicBool, Ordering};
    let cap = fixture().cap;
    let stop = Arc::new(AtomicBool::new(false));
    let cores = std::thread::available_parallelism().map_or(4, |n| n.get());
    let busy: Vec<_> = (0..2 * cores)
        .map(|_| {
            let stop = Arc::clone(&stop);
            std::thread::spawn(move || {
                let mut x = 0u64;
                while !stop.load(Ordering::Relaxed) {
                    x = std::hint::black_box(x.wrapping_add(1));
                }
            })
        })
        .collect();
    let (eighth, half, whole) = ("a".repeat(cap / WIDE), "a".repeat(cap / 2), "a".repeat(cap));
    let wide = grows(linear, &eighth, &whole, WIDE_MAX_RATIO);
    let pair = grows(linear, &half, &whole, MAX_RATIO);
    stop.store(true, Ordering::Relaxed);
    for t in busy {
        t.join().unwrap();
    }
    assert!(wide.is_none(), "load failed a linear search, wide pair: {wide:?}");
    assert!(pair.is_none(), "load failed a linear search, half cap pair: {pair:?}");
}

/// The backtrack limit is an error, which denies: none of these may hit it,
/// in the deny patterns or in the agent patterns (agent.rs).
#[test]
fn no_adversarial_repeat_reaches_the_backtrack_limit() {
    // 90 to 120 s in a debug build on the dev CI runners, 18 s in release.
    if cfg!(debug_assertions) && set() == Set::Pr {
        eprintln!("pull request set: the release step (make ci-rust) runs this test");
        return;
    }
    let f = fixture();
    for prefix in &f.prefixes {
        for unit in &f.units {
            let t = whole(prefix, unit, f.cap);
            assert!(
                freefall_gate::deny::deny_search(&normalize_for_deny(&t)).is_ok(),
                "deny {t:?}"
            );
            assert!(freefall_gate::deny::windows_search(&t).is_ok(), "windows {t:?}");
            assert!(agent_search(&t).is_ok(), "agent {t:?}");
        }
    }
}
