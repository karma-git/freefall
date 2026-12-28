# Contributing

Thanks for helping. A few rules keep this project safe to run on people's machines.

## What a PR needs

We review PRs that show their work and move the project forward. Most changes
here are written with a coding agent, so we want to see how yours was made,
that it works, and what it improves. Freefall acts on people's Macs, so every
change meets the same high bar, and we would rather review a few real fixes
well than many small ones.

### What we take

A PR claims and proves one of these:

- **A real bug fixed**, with a linked issue and a repro.
- **A speed gain** on our benchmark: `scripts/latency_bench.py --compare main`,
  with step p50 and p95 better by an amount you state, raw output attached.
- **An accuracy gain** on the 100-case suite: `scripts/e2e_suite.py`, with a
  pass count higher than main, raw output attached.
- **A safety fix.**

We do not take docs-only, typo, format, rename, comment-only or
dependency-bump PRs, or small changes that fix no issue, unless a maintainer
asked for them in an issue. A PR that changes fewer than about 20 lines of
code outside tests and links no issue is too small: open an issue describing
the bottleneck first.

### What every PR includes

The [pull request template](.github/pull_request_template.md) has a heading
for each of these:

1. **Agent log**: every prompt and message you sent to your AI or coding
   agent for this change. Paste it in a code block, add it as a file, or link
   a gist. Remove keys and personal data first.
2. **Demo video**: a short recording showing the problem, your fix working,
   and the tests. A YouTube, Loom or Vimeo link, a video dragged into the
   description, or a link to a video file. You or your agent can record it.
3. **Before and after proof**: a test in the PR that fails on main and passes
   on the PR, with both outputs.
4. **Impact**: which of the four kinds above it is, with the raw output, and
   why it matters to people who use Freefall.
5. **Commands to reproduce**: the exact commands behind every number.
   Maintainers rerun the benchmark and the suite on our own test Mac before
   review; if our numbers do not match yours within the margin you state,
   the PR is closed.
6. **Mac recording**, for anything that touches the Mac app (`app/`, Swift,
   permissions, capture or input): a recording of the fix on a real Mac, with
   your macOS version and chip.

### Ground rules

- One topic per PR, a clean history, and no unrelated changes.
- Never touch release, signing, CI or secrets. Permissions, capture, input
  and safety code is changed by maintainers unless an issue invited the
  change: link that issue, and a maintainer labels it `go`.
- New here? Open an issue first with the bottleneck and the approach you
  propose, and wait for a maintainer to label it `go`. That is the surest way
  to a PR we take.
- Maintainers review in their own order. Community members do not review or
  approve PRs.

### What the check does

A check reads the description when you open or edit a PR. It never runs your
code. If something is missing, it adds the `needs-evidence` label and one
comment that lists exactly what to add, and it updates that same comment as
you edit. When everything is there, it adds `ready-for-review`, which means a
maintainer will look, not that the PR is accepted. If a required section is
still missing 72 hours after the comment, the PR is closed; if anything else
is still missing after 7 days, it is closed too. Editing the description to
add what is missing reopens it. A PR that only fixes typos or whitespace in
the docs and links no issue is closed at once. PRs from maintainers, drafts
and Dependabot are exempt, and a maintainer can exempt any PR with the
`maintainer-exempt` label (reopening a closed PR does that too). If the check
got something wrong, say so in a comment and a maintainer will look.

## Setup

```bash
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/python -m pytest
```

### Windows development

From the checkout in PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest
```

Keep Win32 calls behind platform checks. Test event encoding with a fake dispatcher, use synthetic frames, and bind local test servers to loopback only. The Swift app builds on macOS only.

## The merge gate: `make ci`

Nothing merges unless `make ci` passes. CI runs the same targets, one job per
part, on every pull request (macOS and Linux; Windows runs the same pytest and
cargo commands). It stops at the first problem:

| Part | Target | What it checks |
| --- | --- | --- |
| Lint | `make ci-lint` | `ruff check`, `ruff format --check`, `cargo fmt --check`; mypy prints its error count (report only for now) |
| Schema | `make ci-schema` | the protocol schema is valid, its examples validate, the brain's frames match it |
| Python | `make ci-python` | every test, with line coverage at or above the floor in the Makefile (macOS) |
| Rust | `make ci-rust` | `cargo clippy -D warnings` (also for the Windows backends), every client test, the deny patterns' timing guard (full set; `BACKTRACKING=pr` for the shorter pull request set, docs/ci.md) |
| Swift | `make ci-swift` | `swift build` and `swift test` (macOS only) |
| Security | `make ci-security` | gitleaks on the full history; pip-audit on every pin and lock; cargo-deny (advisories, licenses, crates.io only); actionlint, zizmor and the workflow policy; the leak scan |

`make fmt` formats Python and Rust and applies the safe lint fixes. The tools
are pinned and checksum-verified into `.tools/` by `scripts/ci/tools.sh`
(`make tools`); Rust is the pinned toolchain from rustup (`rustup toolchain
install 1.98.1 --component clippy,rustfmt` and `rustup target add
x86_64-pc-windows-msvc --toolchain 1.98.1`).

Run `make tools` to install the full set. Individual CI targets install only
their required binaries and share the same pinned Python tools environment
when needed. The standalone `make ci-leaks` and `make ci-conflicts` scans
use an existing project interpreter or Python 3.11+ on the path.
`make ci-workflows` checks the tool selection. To run just that check
offline, use `sh scripts/ci/test_tools.sh`.

Workflow policy (checked by `make ci-workflows`): no `pull_request_target`
except in the PR quality check (`pr-quality.yml`), which reads only a pull
request's description and metadata and never checks out its code; every action pinned by full commit SHA, a read-only token by default, a
timeout on every job, no `continue-on-error`. A test that cannot pass on
Windows yet is skipped by name in `tests/conftest.py` with its reason and
issue, never the whole job.

A test that runs over 2 minutes stops pytest with every thread's traceback
(`tests/hang_guard.py`), so a hang fails its job fast instead of at the job's
time limit. A test that needs longer says so with
`@pytest.mark.timeout_s(seconds)`; `FREEFALL_TEST_TIMEOUT_S=0` turns the limit
off for a debugger. Coverage (`make ci-python`) makes tests slower and CI
runners are slower still, so mark any test that takes over 40 s under
`make ci-python` (`--durations=40` lists them). On Windows each asyncio event loop opens
two loopback TCP ports, which stay taken for minutes after the loop closes:
in a test that makes many calls, share one loop (`asyncio.Runner`, as in
`tests/test_gate_always_ask.py`) rather than an `asyncio.run` per call.
`tests/conftest.py` also makes those ports close at once on Windows
(`tests/loopback_pairs.py`).


## How we review contributions

Freefall can see your screen and act in your apps, and many people send
changes, so every change goes through the same steps:

- **Read by the maintainer.** Every change is reviewed by the maintainer
  before it lands (`.github/CODEOWNERS`).
- **Outside pull requests are ported, not merged as they are** (since 15
  December 2026; the first 16 were merged directly). When we take a change
  from an outside pull request, we write it into our own tree with its
  tests, name the pull request in the commit and add its author as a
  co-author (`Co-authored-by`), so you keep the credit.
- **The merge gate.** `make ci` must pass: lint, every test (offline, no
  real screen or input), and the security checks above (secret scan on the
  full history, known-vulnerability audit of every pinned dependency,
  license and source checks, workflow policy).
- **The safety gate holds.** It asks before sending a
  message or email, deleting, purchases and payments, and entering
  credentials. No answer within 60 s means no, a client with no screen
  answers no unless told otherwise, and Space or Return asks when Freefall
  cannot tell what it would press. Quitting an app or closing a window or
  tab asks even with confirmations off. Details: [SECURITY.md](SECURITY.md).

## Rules

1. **Tests stay offline.** No network, no real screen injection. Use `providers/fake.py`, `decide/fake.py`, `httpx.MockTransport` and synthetic frames.
2. **Dry-run stays the default.** Anything that injects input must go through `act/executor.py`, the safety gate and the kill switch.
3. **No vendor SDKs.** Provider adapters use httpx directly and follow `providers/base.py` (`create(model, config)`, set `self.timing`, never put keys in errors).
4. **No remote telemetry or analytics,** ever. Local JSONL only.
5. **Pin exact versions** for any new dependency and explain why it is needed.
6. **No secrets in code, tests, fixtures or git history.**

## Adding a provider

1. Add `src/freefall/providers/<vendor>.py` with `create(model, config) -> Provider`.
2. Register the vendor alias in `providers/__init__.py` (`VENDORS`).
3. Add a key env var default in `config.py` (`DEFAULT_KEY_ENVS`) and a base URL if needed.
4. Add a mocked streaming test in `tests/test_providers.py`.

## Adding a decider

Implement `decide/base.py`'s `Decider` protocol in `decide/<name>.py` with `create(spec_rest, config)`, register it in `decide/__init__.py`, and test it with a mocked transport.

## Windows and Linux clients

The Windows and Linux clients are Rust, in `clients/` (shared core plus one
crate per OS); every test runs on any OS with fake backends:
`make test-clients`. The wire protocol is `protocol/freefall-protocol.v1.json`;
change it first, then the brain and the clients (`make test-protocol`). Layout,
technology choice and the first tasks per OS: `clients/MONOREPO.md`.

## Style

Python 3.11+, type hints, small modules, plain docstrings that say why. Run `make ci` before sending a change.
