"""The deny check reads a text with no $' or $" once instead of seven ways
(public #3013). It must answer as main's seven readings did, never laxer.

Two checks over tests/gate_never_laxer_probe.py's texts (dollar quotes in
many places, near misses with no dollar quote, ordinary text, seeded fuzz):

1. In this process: normalize_for_deny against main's seven readings as they
   were (copied below), on each text and on it joined the shell's way, and
   text_rules with each on macOS, Windows and Linux.
2. Main's tree against this one, each in its own process, when git can give
   main (GATE_PROBE_MAIN_REF, else origin/main or another remote's main that
   holds this package's gate). The script runs the same check by hand on any
   two trees. A copy of this tree with a deliberately laxer gate checks the
   same cross-tree path with no git ref, so it runs everywhere.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

from freefall.safety import gate
from freefall.safety.gate import (
    READINGS_SEP,
    SafetyGate,
    ansi_c_strings,
    ansi_c_strings_v1,
    join_continuations,
    normalize_for_deny,
)

import gate_never_laxer_probe as probe
from brain_host import as_brain_host

ROOT = Path(__file__).resolve().parents[1]


def mains_normalize_for_deny(text: str) -> str:
    """normalize_for_deny as main has it before #3013: every text read seven
    ways, whatever it holds. A copy, so this test still compares against
    main once the change is in."""
    out = re.sub(r"\$\{IFS\}|\$IFS", " ", text)
    out = re.sub(r"\\\r?\n", " ", out)
    readings = dict.fromkeys(
        [ansi_c_strings_v1(out)]
        + [
            ansi_c_strings(out, q, c, legacy)
            for q, c, legacy in (
                (True, True, False),
                (True, False, False),
                (True, True, True),
                (True, False, True),
                (False, True, False),
                (False, False, False),
            )
        ]
    )
    done = []
    for r in readings:
        r = re.sub(r"""(['"])([\w./-]*)\1""", r"\2", r)
        done.append(re.sub(r"\\(?=[A-Za-z0-9./-])", "", r))
    return READINGS_SEP.join(dict.fromkeys(done))


@pytest.fixture(scope="module")
def texts():
    return probe.corpus(n_fuzz=20_000, fixture=True)


def test_the_probe_texts_cover_both_paths(texts):
    dq = [t for t in texts if "$'" in t or '$"' in t]
    assert len(dq) > 4_000 and len(texts) - len(dq) > 20_000
    # Main denies plenty of them, so "never laxer" is not checked on allowed text only.
    assert sum(1 for t in probe.dollar_quote_cases() if gate.DENY_TEXT.search(mains_normalize_for_deny(t))) > 1_000
    assert sum(1 for t in probe.near_misses() if gate.DENY_TEXT.search(mains_normalize_for_deny(t))) > 500


def test_normalize_for_deny_reads_every_text_as_mains_seven_readings(texts):
    # Main's seven readings are still read as main joined them: public #3205
    # added readings of command substitutions (substitution_reading) in
    # front, so main's text is the end of this one and every match in it is
    # still found.
    changed = []
    for t in texts:
        for v in dict.fromkeys((t, join_continuations(t))):
            if not probe.reads_as_main(mains_normalize_for_deny(v), normalize_for_deny(v)):
                changed.append(v)
    assert not changed, changed[:20]


def test_the_gate_is_never_laxer_than_with_mains_readings(monkeypatch):
    # The verdicts themselves, on the hand-made texts (the fuzz is covered by
    # the readings check above): text_rules with this normalize_for_deny, then with
    # main's.
    texts = list(dict.fromkeys(probe.dollar_quote_cases() + probe.near_misses() + probe.ordinary_text()))
    gates = {}
    for p in probe.PLATFORMS:
        as_brain_host(monkeypatch, p)
        gates[p] = SafetyGate(platform=p)
    as_brain_host(monkeypatch, "macos")

    def answers():
        return [{p: getattr(g.text_rules(t), "action", None) for p, g in gates.items()} for t in texts]

    now = answers()
    with monkeypatch.context() as m:
        m.setattr(gate, "normalize_for_deny", mains_normalize_for_deny)
        before = answers()
    laxer = [
        (t, p, before[i][p], now[i][p])
        for i, t in enumerate(texts)
        for p in probe.PLATFORMS
        if probe.RANK[now[i][p]] < probe.RANK[before[i][p]]
    ]
    assert not laxer, laxer[:20]
    assert sum(1 for b in before if "deny" in b.values()) > 1_500


# The gate this test imports, as a path in a tree: src/freefall here, and
# whatever the export renames the package to in the public repo.
GATE_FILE = f"src/{gate.__name__.split('.')[0]}/safety/gate.py"


def _has_gate(git: str, repo: Path, ref: str) -> bool:
    got = subprocess.run([git, "-C", str(repo), "cat-file", "-e", f"{ref}:{GATE_FILE}"], capture_output=True)
    return got.returncode == 0


def _main_ref(git: str, repo: Path = ROOT) -> str:
    """GATE_PROBE_MAIN_REF if set, else origin/main, else another remote's
    main: the first that holds this package's gate. A ref without it is
    another repo's main (a checkout whose origin is the public repo, which
    ships src/freefall): its child would import this tree's package through
    the editable install and fail, comparing nothing."""
    named = os.environ.get("GATE_PROBE_MAIN_REF")
    if named:
        if not _has_gate(git, repo, named):
            pytest.fail(f"GATE_PROBE_MAIN_REF={named} has no {GATE_FILE}")
        return named
    got = subprocess.run(
        [git, "-C", str(repo), "for-each-ref", "--format=%(refname)", "refs/remotes"], capture_output=True, text=True
    )
    mains = sorted(r for r in got.stdout.split() if r.endswith("/main"))
    for ref in dict.fromkeys(["refs/remotes/origin/main", *mains]):
        if _has_gate(git, repo, ref):
            return ref
    pytest.skip(f"no remote main here holds {GATE_FILE} (set GATE_PROBE_MAIN_REF)")


def test_mains_ref_is_a_main_that_holds_this_gate(tmp_path, monkeypatch):
    # The reported failure: origin/main was the public repo's main (src/freefall),
    # so the main side imported this tree's package and the test failed.
    git = shutil.which("git")
    if git is None:
        pytest.skip("no git")
    monkeypatch.delenv("GATE_PROBE_MAIN_REF", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()

    def run(*args: str) -> str:
        return subprocess.run([git, "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()

    def commit(path: str) -> str:
        f = repo / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(path, encoding="utf-8")
        run("add", "-A")
        run("-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", path)
        return run("rev-parse", "HEAD")

    run("init", "-q")
    other = commit("src/another_name/safety/gate.py")
    run("update-ref", "refs/remotes/origin/main", other)
    with pytest.raises(pytest.skip.Exception):
        _main_ref(git, repo)
    ours = commit(GATE_FILE)
    run("update-ref", "refs/remotes/dev/main", ours)
    assert _main_ref(git, repo) == "refs/remotes/dev/main"
    run("update-ref", "refs/remotes/origin/main", ours)
    assert _main_ref(git, repo) == "refs/remotes/origin/main"
    monkeypatch.setenv("GATE_PROBE_MAIN_REF", other)
    with pytest.raises(pytest.fail.Exception, match="has no"):
        _main_ref(git, repo)


def _main_tree(tmp_path: Path) -> Path:
    git = shutil.which("git")
    if git is None:
        pytest.skip("no git to give main's tree")
    ref = _main_ref(git)
    tar = tmp_path / "main.tar"
    got = subprocess.run(
        [git, "-C", str(ROOT), "archive", "--format=tar", "-o", str(tar), ref, "src"], capture_output=True
    )
    if got.returncode != 0:
        pytest.skip(f"git has no {ref} here: {got.stderr.decode(errors='replace').strip()[:200]}")
    dest = tmp_path / "main"
    with tarfile.open(tar) as tf:
        tf.extractall(dest, filter="data")
    return dest


# Appended to a copy of this tree's gate: text with "sudo" is no longer
# denied or asked about, and normalize_for_deny is the same.
LAXER_VERDICT = """
_real_text_rules = SafetyGate.text_rules
SafetyGate.text_rules = lambda self, text: None if "sudo" in text else _real_text_rules(self, text)
"""
# Or normalize_for_deny drops "sudo", so the deny check stops seeing it.
LAXER_READING = """
_real_normalize_for_deny = normalize_for_deny
normalize_for_deny = lambda text: _real_normalize_for_deny(text).replace("sudo", "")
"""


@pytest.mark.parametrize("patch", [LAXER_VERDICT, LAXER_READING], ids=["verdict", "reading"])
def test_the_tree_probe_reports_a_laxer_tree(tmp_path, patch):
    # The cross-tree check needs no git ref here: this tree is main, and a
    # copy with a deliberately laxer gate is the change.
    laxer = tmp_path / "laxer"
    shutil.copytree(ROOT / "src", laxer / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    gate_file = laxer / GATE_FILE
    gate_file.write_text(gate_file.read_text(encoding="utf-8") + patch, encoding="utf-8")
    texts = probe.dollar_quote_cases() + probe.ordinary_text()
    r = probe.probe(ROOT, laxer, list(dict.fromkeys(texts)))
    assert Path(r["pr_src"]).is_relative_to(laxer.resolve()), r["pr_src"]
    assert r["laxer"]
    if patch is LAXER_VERDICT:
        assert all("sudo" in t for t, *_ in r["laxer"]), r["laxer"][:5]
    # Escapes such as $'\x73'udo spell it in the reading, not in the text.
    assert bool(r["changed"]) == (patch is LAXER_READING)


def test_this_tree_is_never_laxer_than_mains_tree(tmp_path):
    main = _main_tree(tmp_path)
    texts = probe.corpus(n_fuzz=5_000, fixture=False)
    r = probe.probe(main, ROOT, texts)
    assert Path(r["main_src"]).is_relative_to(main.resolve()), r["main_src"]
    assert Path(r["pr_src"]).is_relative_to(ROOT.resolve()), r["pr_src"]
    assert r["main_denies"] > 1_000
    assert not r["laxer"], r["laxer"][:20]
    assert not r["changed"], r["changed"][:20]
