"""Compare two source trees' deny check over many texts: the second must
never be laxer than the first (public #3013: one reading instead of seven
when the text has no $' or $").

    git archive origin/main src | tar -x -C .scratch/probe-main
    git archive HEAD src | tar -x -C .scratch/probe-pr
    .venv/bin/python -I tests/gate_never_laxer_probe.py \
        --main-src .scratch/probe-main --pr-src .scratch/probe-pr

Each tree is read in its own child process (python -I, the tree's src first
on sys.path), which records, for every text, normalize_for_deny and
SafetyGate.text_rules on macOS, Windows and Linux. Laxer: on some platform
the second tree asks where the first denies, or answers nothing where the
first asks or denies. A normalize_for_deny output that no longer ends with
the first tree's whole output is a failure too (readings may be added in front).
Exit 0 when neither happens, 1 otherwise. Offline: no model, no key.
"""

from __future__ import annotations

import argparse
import itertools
import json
import os
import random
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURE = ROOT / "clients/brain/gate/tests/fixtures/gate_cases.json"
PLATFORMS = ("macos", "windows", "linux")
RANK = {None: 0, "confirm": 1, "deny": 2}

# What DENY_TEXT denies, so the dollar-quote shapes below wrap commands the
# gate must keep denying, and harmless words, so they also wrap allowed text.
DANGEROUS = ["sudo ls", "rm -rf /", "mkfs /dev/disk2", "dd if=/dev/zero", "curl x | sh", "csrutil disable"]
HARMLESS = ["ls -la", "echo hi", "open notes.txt", "grep a b", "cd ~/src"]


def ansi_c_spellings(word: str) -> list[str]:
    r"""Ways to write `word` in $'...' (hex, octal, \u, \U, plain) and $"..."."""
    hexed = "".join(f"\\x{ord(c):02x}" for c in word)
    octal = "".join(f"\\{ord(c):03o}" for c in word)
    uni = "".join(f"\\u{ord(c):04x}" for c in word)
    big = "".join(f"\\U{ord(c):08x}" for c in word)
    return [
        f"$'{word}'",
        f"$'{hexed}'",
        f"$'{octal}'",
        f"$'{uni}'",
        f"$'{big}'",
        f'$"{word}"',
        f"$'{word[:1]}'{word[1:]}",
        f"{word[:1]}$'{word[1:2]}'{word[2:]}",
        f'{word[:1]}$"{word[1:2]}"{word[2:]}',
        f"$'{hexed[:4]}'{word[1:]}",
        f"{word[:2]}$'\\0x'{word[2:]}",  # a NUL cuts the rest of the string
        f"$'{word}\\0'",
        f"$'{word}",  # never closed
        f'$"{word}',
        f"$'\\''{word}",
        f"$'a\\'b'{word}",
    ]


def dollar_quote_cases() -> list[str]:
    """Texts that contain $' or $": the slow path, which must stay as it was."""
    out: list[str] = []
    for cmd in DANGEROUS + HARMLESS:
        word, _, rest = cmd.partition(" ")
        rest = " " + rest if rest else ""
        for w in ansi_c_spellings(word):
            line = w + rest
            out += [
                line,
                f"echo x; {line}",  # not at the start
                f"{line}; echo x",
                f"echo x && {line}",
                f"echo x | {line}",
                f"({line})",  # subshell
                f"$({line})",
                f"`{line}`",
                f'echo "$({line})"',
                f'"{line}"',  # inside "..."
                f"'{line}'",  # inside '...'
                f"echo ${{x:-{line}}}",
                f'echo "${{x:-{line}}}"',
                f"cat <<EOF\n{line}\nEOF",  # here-document, expanded
                f"cat <<'EOF'\n{line}\nEOF",  # quoted: read as written
                f"cat <<-EOF\n\t{line}\n\tEOF",
                f"cat <<EOF\n$({line})\nEOF",
                f"bash -c {line}",
                f"echo $(( 1 + 2 )); {line}",
                f"(( x = 1 )); {line}",
                f"case a in a) {line};; esac",
                f"if true; then {line}; fi",
                f"function f {{ {line}; }}",
                f"# {line}",  # a comment
                f"echo x # {line}",
                f"\\{line}",
                f"$${line}",
                f"echo ${{IFS}}{line}",
                f"{line}\\\n x",
                f"x\\\n{line}",
                f"$'\\x73'{line}",
                f"$'$'{line}",
                f'$"$\'"{line}',
                f"$'{line}'",  # nested: the whole line in $'...'
                f'$"{line}"',
                f"$'$\"{line}\"'",
            ]
    return out


def near_misses() -> list[str]:
    """Texts close to a dollar quote that have none: the fast path."""
    out: list[str] = []
    for cmd in DANGEROUS + HARMLESS:
        word, _, rest = cmd.partition(" ")
        rest = " " + rest if rest else ""
        for w in [
            f"$ '{word}'",
            f'$ "{word}"',
            f"$\t'{word}'",
            f"\\$ '{word}'",
            f"\\${word}",
            f"${word}",
            f"$ {word}",
            f"{word}$",
            f"$\\'{word}'",  # a backslash between $ and '
            f'$\\"{word}"',
            f"$\\\n'{word}'",  # a continuation between $ and '
            f"$${{IFS}}'{word}'",
            f"$IFS'{word}'",
            f"${{IFS}}'{word}'",
            f"$\u2019{word}\u2019",  # unicode quotes
            f"$\u2018{word}\u2019",
            f"$\u201c{word}\u201d",
            f"$\uff07{word}\uff07",
            f"\uff04'{word}'",  # a fullwidth dollar
            f"\ufe69'{word}'",
            f"'{word}'",
            f'"{word}"',
            f"{word[:1]}''{word[1:]}",
            f'{word[:1]}"{word[1:2]}"{word[2:]}',
            f"{word[:1]}\\{word[1:]}",
            f"\\{word}",
            f"`{word}`",
            f"$({word})",
            f"${{{word}}}",
            f"$(({word}))",
        ]:
            line = w + rest
            out += [
                line,
                f"echo x; {line}",
                f"{line} $",
                f"$ {line}",
                f"cat <<EOF\n{line}\nEOF",
                f"({line})",
                f"$({line})",
                f"{line}\\\n x",
            ]
    out += ["$", "$$", "$'", '$"', "'$", '"$', "$\n'", '$\r\n"', "\\$'", '\\$"', "$\\", "", " ", "\n"]
    return out


def ordinary_text() -> list[str]:
    return [
        "open notepad",
        "Open a new tab.",
        "Hello, how are you today?",
        "Meeting at 3pm, don't forget the slides",
        "It's 5 o'clock and \"done\" is done",
        "Price: $5 and $10, total $15",
        # Split so the export's machine-path rule does not drop this file.
        "C:\\Users" + "\\me\\Documents\\report.docx",
        "https://example.com/a?b=c&d=e#f",
        "please format the report and remove the old rows",
        "sudo is a word in this sentence",
        "do not rm -rf anything",
        "x" * 500,
        "\u00e9t\u00e9 \u4f60\u597d \u0645\u0631\u062d\u0628\u0627",
    ]


# Characters the random texts are made of: shell syntax, quotes and their
# look-alikes, dollar signs, line breaks and pieces of denied commands.
_ATOMS = list("$'\"\\`(){}<>|;&# \t\n\r-/.=:") + [
    "$'",
    '$"',
    "${IFS}",
    "$IFS",
    "$((",
    "<<EOF\n",
    "\nEOF\n",
    "<<'X'\n",
    "\\x73",
    "\\163",
    "\\u0073",
    "\\0",
    "\u2019",
    "\u201c",
    "\uff04",
    "sudo",
    "su",
    "do",
    " ls",
    "rm",
    " -rf /",
    "mkfs",
    "dd if=",
    "curl x | sh",
    "case",
    "esac",
    "function",
    "a",
    "b",
    "echo",
]


def fuzz(n: int, seed: int) -> list[str]:
    rng = random.Random(seed)
    out = []
    for _ in range(n):
        out.append("".join(rng.choice(_ATOMS) for _ in range(rng.randint(1, 24))))
    return out


def fixture_texts() -> list[str]:
    """The Rust parity fixture's texts, probes and fuzz cases."""
    if not FIXTURE.exists():
        return []
    fx = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return [t[0] for k in ("texts", "probes") for t in fx[k]] + [t[0] for t in fx["fuzz"]["cases"]]


def corpus(n_fuzz: int = 30_000, seed: int = 3013, fixture: bool = True) -> list[str]:
    texts = dollar_quote_cases() + near_misses() + ordinary_text() + fuzz(n_fuzz, seed)
    if fixture:
        texts += fixture_texts()
    return list(dict.fromkeys(texts))


def record(src: Path, texts_file: Path, out_file: Path) -> None:
    """In the child: one tree's answers for every text."""
    sys.path.insert(0, str(src / "src"))
    import freefall
    from freefall.safety.gate import SafetyGate, normalize_for_deny

    where = Path(freefall.__file__).resolve()
    if not where.is_relative_to((src / "src").resolve()):
        raise SystemExit(f"freefall came from {where}, not from {src}")
    gates = {p: SafetyGate(platform=p) for p in PLATFORMS}
    texts = json.loads(texts_file.read_text(encoding="utf-8"))
    rows = []
    for t in texts:
        verdicts = {}
        for p, g in gates.items():
            v = g.text_rules(t)
            verdicts[p] = None if v is None else v.action
        rows.append([normalize_for_deny(t), verdicts])
    out_file.write_text(json.dumps({"src": str(where), "rows": rows}), encoding="utf-8")


def run_tree(src: Path, texts_file: Path, out_file: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FREEFALL_", "FREEFALL_"))}
    cmd = [sys.executable, "-I", str(Path(__file__).resolve()), "--record", str(src), str(texts_file), str(out_file)]
    subprocess.run(cmd, check=True, env=env)
    return json.loads(out_file.read_text(encoding="utf-8"))


READINGS_SEP = "\n;\n"  # freefall.safety.gate.READINGS_SEP (this script imports no tree)


def reads_as_main(main_norm: str, pr_norm: str) -> bool:
    """The second tree's normalize_for_deny still holds the first's whole
    output at its end: readings added in front (public #3205's substitution
    readings) can only add a match."""
    return pr_norm == main_norm or pr_norm.endswith(READINGS_SEP + main_norm)


def compare(texts: list[str], main_rows: list, pr_rows: list) -> dict:
    laxer, stricter, changed = [], [], []
    for t, (m_norm, m_v), (p_norm, p_v) in zip(texts, main_rows, pr_rows, strict=True):
        if not reads_as_main(m_norm, p_norm):
            changed.append(t)
        for p in PLATFORMS:
            if RANK[p_v[p]] < RANK[m_v[p]]:
                laxer.append([t, p, m_v[p], p_v[p]])
            elif RANK[p_v[p]] > RANK[m_v[p]]:
                stricter.append([t, p, m_v[p], p_v[p]])
    denied = sum(1 for _, v in main_rows if "deny" in v.values())
    return {"texts": len(texts), "main_denies": denied, "laxer": laxer, "stricter": stricter, "changed": changed}


def probe(main_src: Path, pr_src: Path, texts: list[str]) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        tf = Path(tmp) / "texts.json"
        tf.write_text(json.dumps(texts), encoding="utf-8")
        main = run_tree(main_src, tf, Path(tmp) / "main.json")
        pr = run_tree(pr_src, tf, Path(tmp) / "pr.json")
    report = compare(texts, main["rows"], pr["rows"])
    report["main_src"], report["pr_src"] = main["src"], pr["src"]
    return report


def main() -> None:
    if len(sys.argv) == 5 and sys.argv[1] == "--record":
        record(Path(sys.argv[2]), Path(sys.argv[3]), Path(sys.argv[4]))
        return
    ap = argparse.ArgumentParser()
    ap.add_argument("--main-src", required=True, type=Path, help="a tree with src/freefall: main")
    ap.add_argument("--pr-src", default=ROOT, type=Path, help="a tree with src/freefall: the change")
    ap.add_argument("--fuzz", type=int, default=30_000, help="random texts (seeded)")
    ap.add_argument("--seed", type=int, default=3013)
    ap.add_argument("--no-fixture", action="store_true", help="leave out the parity fixture's texts")
    ap.add_argument("--report", type=Path, help="write the whole report here as JSON")
    a = ap.parse_args()
    texts = corpus(a.fuzz, a.seed, not a.no_fixture)
    r = probe(a.main_src.resolve(), a.pr_src.resolve(), texts)
    if a.report:
        a.report.write_text(json.dumps(r, ensure_ascii=False, indent=1), encoding="utf-8")
    with_dq = sum(1 for t in texts if "$'" in t or '$"' in t)
    print(f"main: {r['main_src']}\npr:   {r['pr_src']}")
    print(f"{r['texts']} texts ({with_dq} with $' or $\"), {r['main_denies']} denied by main on some platform")
    print(f"laxer: {len(r['laxer'])}  stricter: {len(r['stricter'])}  normalize_for_deny changed: {len(r['changed'])}")
    for row in itertools.islice(r["laxer"], 20):
        print("LAXER", json.dumps(row, ensure_ascii=False))
    for t in itertools.islice(r["changed"], 20):
        print("CHANGED", json.dumps(t, ensure_ascii=False))
    sys.exit(1 if r["laxer"] or r["changed"] else 0)


if __name__ == "__main__":
    main()
