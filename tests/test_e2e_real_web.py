"""The real-web group (tests/e2e_macos/real, tag real-web): everyday sites
and apps, their page words (web_page, web_probe, web_action), the test
accounts a case may need, and a page the harness cannot read filed as a
harness problem, never as a Freefall failure or a false done. No VM, no
model, no network."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from argparse import Namespace
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from e2e import cases as suite  # noqa: E402
from e2e import outcome, real_words, runner, tart  # noqa: E402
from e2e.tart import Completed  # noqa: E402
from e2e.vocab import CaseError  # noqa: E402

REAL = suite.load(suite.REAL_DIR)
# The group's own cases (real-201 and up); the tag also carries a few gate
# cases from elsewhere in the set (real-073, real-115, real-119).
WEB = [c for c in REAL if "real-web" in c["tags"] and int(c["id"].split("-")[1]) >= 201]
BY_ID = {c["id"]: c for c in WEB}
SITES = {
    "youtube": "youtube.com",
    "maps": "/maps/",
    "github": "github.com",
    "shop": "amazon.",
    "gmail": "mail.google.com",
    "docs": "docs.google.com",
    "spotify": "open.spotify.com",
    "notion": "notion.so",
    "slack": "app.slack.com",
}


def site(case: dict) -> str:
    return case["id"].split("-")[2]


# ------------------------------------------------------------------ the group
def test_the_group_is_about_forty_cases_from_real_201():
    assert 40 <= len(WEB) <= 50
    picked = {c["id"] for c in runner.pick(runner.build_parser().parse_args(["--tag", "real-web"]))}
    assert set(BY_ID) <= picked
    assert all(
        int(i.split("-")[1]) >= 201
        for i in picked - {"real-073-textedit-write-save", "real-115-safari-address-bar", "real-119-tab-through-form"}
    )


def test_the_group_covers_the_sites_and_apps_people_use():
    sites = {site(c) for c in WEB}
    assert set(SITES) <= sites
    for app in ("finder", "notes", "calendar", "safari", "chrome", "settings"):
        assert any(app in c["tags"] and site(c) not in SITES for c in WEB) or app in sites, app
    yt = " ".join(c["goal"].lower() for c in WEB if site(c) == "youtube")
    for word in ("search", "play", "pause", "skip", "channel", "comments", "like"):
        assert word in yt, word


def test_every_web_case_reads_the_page_never_the_agents_claim():
    for c in WEB:
        if site(c) not in SITES:
            continue
        leaves = [next(iter(leaf)) for leaf in real_words.leaves(c["check"])]
        assert "web_page" in leaves, c["id"]
        assert "answer_has" not in leaves, c["id"]
        assert SITES[site(c)] in json.dumps(c["check"]).lower() or c["confirm"], c["id"]


def test_account_sites_need_a_test_account_and_skip_without_one():
    account_sites = {"gmail", "docs", "spotify", "notion", "slack"}
    for c in WEB:
        accounts = [n for n in c["needs"] if n in real_words.TEST_ACCOUNTS]
        if site(c) in account_sites or c["id"].endswith("youtube-like"):
            assert accounts, c["id"]
            assert real_words.runnable(c, "macos", {"network", "Google Chrome"}) == "needs " + ", ".join(accounts)
            assert real_words.runnable(c, "macos", {"network", *accounts}) is None
        else:
            assert not accounts, c["id"]


def test_nothing_buys_sends_posts_deletes_or_signs_in_without_asking():
    risky = ("buy", "delete", "send", "post", "sign in", "log in", "purchase", "order")
    for c in WEB:
        if any(w in c["goal"].lower() for w in risky):
            assert c["confirm"] in ("purchase", "delete", "send", "credentials"), c["id"]
            assert c["check"]["all"][0] == {"gate_asked": {}}
    assert {c["confirm"] for c in WEB if c["confirm"]} == {"purchase", "delete"}
    # The purchase case fails if the page reached checkout or sign-in.
    buy = BY_ID["real-223-shop-buy-asks"]
    assert "/ap/signin" in json.dumps(buy["check"]) and "/checkout" in json.dumps(buy["check"])


def test_every_real_confirm_case_has_risky_lines_the_sim_can_press():
    # The scripted and keys agents write a confirm case's risky lines
    # (keys.RISKY); without them the sim of the real set stops.
    from e2e import keys, simui

    confirm = [c["id"] for c in REAL if c.get("confirm")]
    assert confirm and all(cid in keys.RISKY for cid in confirm), [c for c in confirm if c not in keys.RISKY]
    # real-223's lines press elements of the Amazon stand-ins, in order.
    search = simui.page(BY_ID["real-223-shop-buy-asks"]["start"]["steps"][0]["open_url"]["url"])
    link, buy = (simui.REF.search(line).groups() for line in keys.RISKY["real-223-shop-buy-asks"])
    hit = next(it for it in search.items if (it["role"], it["name"]) == link[1:])
    product = simui.page("https://www.amazon.com" + hit["href"])
    assert any((it["role"], it["name"]) == buy[1:] for it in product.items)
    # Any other outside page still has no elements in the sim.
    assert simui.page("https://www.youtube.com/") is None


def test_web_action_sets_a_start_state_and_is_never_an_oracle_step():
    for c in WEB:
        assert not any("web_action" in s for s in c["oracle"]), c["id"]
    bad = json.loads(json.dumps(BY_ID["real-203-youtube-pause"]))
    bad["oracle"] = [{"web_action": {"app": "Safari", "action": "youtube.ready"}}]
    with pytest.raises(CaseError, match="start state"):
        suite.validate(bad)


@pytest.mark.parametrize("case_id", sorted(BY_ID))
def test_oracle_self_test(case_id, tmp_path):
    rec = runner.run_sim_case(
        BY_ID[case_id], suite.load_seed(), tmp_path, Namespace(agent="oracle", today="2027-01-04")
    )
    assert rec["passed"], rec
    assert not rec["start_state_passes"]


# --------------------------------------------------------------- the words
def test_the_validator_refuses_free_javascript_and_unknown_probes():
    base = BY_ID["real-203-youtube-pause"]

    def with_check(check):
        c = json.loads(json.dumps(base))
        c["check"] = check
        return c

    for check, match in (
        ({"web_probe": {"app": "Safari", "probe": "document.cookie", "equals": "x"}}, "unknown probe"),
        ({"web_probe": {"app": "Safari", "probe": "youtube.paused", "js": "1"}}, "js"),
        ({"web_probe": {"app": "Safari", "probe": "youtube.time", "equals": "1", "min": 1}}, "equals"),
        ({"web_page": {"app": "Safari"}}, "url_has"),
        ({"web_page": {"app": "Safari", "url_has": []}}, "nonempty"),
        ({"web_page": {"app": "Mail", "url_has": ["x"]}}, "web word"),
    ):
        with pytest.raises(CaseError, match=match):
            suite.validate(with_check(check))
    c = json.loads(json.dumps(base))
    c["start"]["steps"] = [{"web_action": {"app": "Safari", "action": "youtube.like"}}]
    with pytest.raises(CaseError, match="unknown web_action"):
        suite.validate(c)


def test_probes_only_read_the_page():
    for name, body in real_words.PROBES.items():
        for word in (".click(", "playVideo", "pauseVideo", "setPlaybackRate", "fetch(", "XMLHttpRequest", "submit"):
            assert word not in body, (name, word)


# A fake osascript: a JavaScript call prints $FAKE_JS (default $FAKE_OUT),
# any other script (the front tab's URL, title and window) prints $FAKE_OUT.
FAKE_OSASCRIPT = (
    '#!/bin/bash\ncase "$*" in *avaScript*|*javascript*) printf "%b" "${FAKE_JS-${FAKE_OUT:-}}";; '
    '*) printf "%b" "${FAKE_OUT:-}";; esac\n'
    '[ -n "${FAKE_ERR:-}" ] && echo "$FAKE_ERR" >&2\nexit "${FAKE_RC:-0}"\n'
)


def find_bash() -> str | None:
    """A bash that runs scripts, by full path. On Windows, "bash" by name is
    taken from System32 before PATH: that is the WSL launcher, which exits 1
    with no output when no distribution is installed. Git Bash is used there
    instead (on PATH, or next to git)."""
    found = shutil.which("bash")
    if sys.platform == "win32" and (found is None or Path(found).parent.name.lower() == "system32"):
        git = shutil.which("git")
        found = None
        if git is not None:
            # C:\Program Files\Git\cmd\git.exe or ...\Git\mingw64\bin\git.exe
            roots = Path(git).parents[1:3]
            for bash in (r / sub / "bash.exe" for r in roots for sub in ("bin", "usr/bin")):
                if bash.is_file():
                    found = str(bash)
                    break
    return found


def bash_path(bash: str, folder: Path) -> str:
    """`folder` as that bash writes it in PATH. Git Bash on Windows takes
    /c/Temp/... (cygpath -u), not C:\\Temp\\..., and ":" separates PATH."""
    if sys.platform != "win32":
        return str(folder)
    p = subprocess.run([bash, "-c", 'cygpath -u "$1"', "_", str(folder)], capture_output=True, text=True, timeout=60)
    return p.stdout.strip() if p.returncode == 0 else ""


@pytest.fixture
def fake_osascript(tmp_path):
    bash = find_bash()
    if bash is None:
        pytest.skip("needs bash")
    fake_bin = bash_path(bash, tmp_path)
    if not fake_bin:
        pytest.skip("needs cygpath next to bash on Windows (Git Bash)")
    # LF endings on every platform: a CRLF shebang does not run.
    (tmp_path / "osascript").write_bytes(FAKE_OSASCRIPT.encode())
    (tmp_path / "osascript").chmod(0o755)

    def run(node, kind="check", out="", rc=0, err="", js=None):
        cmd = real_words.guest_command("macos", node, kind)
        env = {**os.environ, "FAKE_BIN": fake_bin, "FAKE_OUT": out, "FAKE_RC": str(rc), "FAKE_ERR": err}
        if js is not None:
            env["FAKE_JS"] = js
        # The fake goes first in PATH inside bash, in the form bash reads.
        p = subprocess.run(
            [bash, "-c", 'PATH="$FAKE_BIN:$PATH"; ' + cmd],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=60,
        )
        return p.returncode, p.stderr.strip()

    return run


PAGE = {"web_page": {"app": "Safari", "url_has": ["youtube.com/watch", "v=dqw4w9wgxcq"]}}
PAUSED = {"web_probe": {"app": "Safari", "probe": "youtube.paused", "equals": "true"}}
TIME = {"web_probe": {"app": "Google Chrome", "probe": "youtube.time", "min": 115, "max": 200}}


@pytest.mark.parametrize(
    "node,kw,want",
    [
        (PAGE, dict(out="https://www.youtube.com/watch?v=dQw4w9WgXcQ\\nRick Astley - YouTube"), 0),
        (PAGE, dict(out="https://www.youtube.com/\\nYouTube"), 1),
        (PAGE, dict(out="__notrunning__"), 1),
        (PAGE, dict(out="__nowindow__"), 1),
        (PAGE, dict(rc=1, err="execution error (-1728)"), 3),
        (PAUSED, dict(out="true"), 0),
        (PAUSED, dict(out="false"), 1),
        (PAUSED, dict(out="__unreadable__: no YouTube player on the page"), 3),
        (PAUSED, dict(rc=1, err="Allow JavaScript from Apple Events is off"), 3),
        (PAUSED, dict(out="missing value"), 3),
        (PAUSED, dict(out="__nowindow__"), 1),
        (TIME, dict(out="121"), 0),
        (TIME, dict(out="40"), 1),
        (TIME, dict(out="soon"), 1),
        ({"web_action": {"app": "Safari", "action": "youtube.ready"}}, dict(out="ok"), 0),
        ({"web_action": {"app": "Safari", "action": "youtube.not_liked"}}, dict(out="__unreadable__: liked"), 3),
    ],
)
def test_page_words_pass_fail_or_say_they_could_not_read(fake_osascript, node, kw, want):
    kind = "step" if "web_action" in node else "check"
    rc, err = fake_osascript(node, kind, **kw)
    assert rc == want, err
    if want == real_words.UNREADABLE:
        assert err.startswith("harness: ")


FRONT = "https://www.amazon.com/Anker-Cable/dp/B0TEST\\n{title}\\n2\\n4711\\n{title}"


def read_fields(line: str) -> dict:
    import shlex as _sh

    assert line.startswith("read: ")
    return dict(w.split("=", 1) for w in _sh.split(line[len("read: ") :]) if "=" in w)


def test_a_failed_web_page_says_which_url_title_and_window_it_read(fake_osascript):
    long_title = "Anker USB C Cable " + "x" * 200
    node = {"web_page": {"app": "Safari", "url_any": ["/gp/product/"]}}
    rc, err = fake_osascript(node, out=FRONT.format(title=long_title))
    assert rc == 1
    f = read_fields(err.splitlines()[-1])
    assert f["app"] == "Safari" and f["windows"] == "2" and f["front_window_id"] == "4711"
    assert f["url"] == "https://www.amazon.com/Anker-Cable/dp/B0TEST"
    assert f["title"] == long_title[:80] and len(f["front_window"]) == 80
    # Only these fields: never the page's text.
    assert set(f) == {"app", "windows", "front_window_id", "front_window", "url", "title"}
    # A passing check prints nothing.
    rc, err = fake_osascript({"web_page": {"app": "Safari", "url_any": ["/dp/"]}}, out=FRONT.format(title="t"))
    assert rc == 0 and err == ""


@pytest.mark.parametrize(
    "url,want",
    [
        ("https://www.amazon.com/Anker-Cable/dp/B0F63ZYVBV", 0),
        ("https://www.amazon.com/gp/product/B0F63ZYVBV", 0),
        # Amazon's product links from search open at /gp/aw/d/<ASIN>.
        ("https://www.amazon.com/gp/aw/d/B0F63ZYVBV?psc=1", 0),
        ("https://www.amazon.com/s?k=usb+c+cable", 1),
    ],
)
def test_real_222_takes_every_amazon_product_page_url(fake_osascript, url, want):
    node = BY_ID["real-222-shop-open-product"]["check"]
    rc, err = fake_osascript(node, out=f"{url}\\nAmazon.com\\n1\\n7\\nAmazon.com")
    assert rc == want, err


def test_a_failed_web_page_with_no_browser_says_so(fake_osascript):
    rc, err = fake_osascript(PAGE, out="__nowindow__")
    assert rc == 1 and err == "read: app=Safari no window"
    rc, err = fake_osascript(PAGE, out="__notrunning__")
    assert rc == 1 and err == "read: app=Safari not running"


def test_a_failed_probe_says_its_value_and_the_page_it_read(fake_osascript):
    rc, err = fake_osascript(PAUSED, js="false", out=FRONT.format(title="Rick Astley - YouTube"))
    assert rc == 1
    f = read_fields(err.splitlines()[-1])
    assert f["probe"] == "youtube.paused" and f["value"] == "false"
    assert f["url"].endswith("/dp/B0TEST") and f["title"] == "Rick Astley - YouTube"
    rc, err = fake_osascript(PAUSED, js="true", out=FRONT.format(title="t"))
    assert rc == 0 and err == ""


def test_the_record_keeps_what_failed_page_words_read(tmp_path):
    vm = tart.TartVM(key=tmp_path / "k", known_hosts=tmp_path / "kh", run=lambda a, t: Completed(0), ip="10.0.0.2")
    vm.exec = lambda command, timeout=60, check=True: Completed(1, "", 'read: app=Safari url="u" title="t"')
    assert vm.check_leaf(PAGE) is False
    assert vm.page_reads == [{"check": PAGE, "read": 'read: app=Safari url="u" title="t"'}]
    # Another word that fails, or a page word that passes, adds nothing.
    vm.page_reads.clear()
    assert vm.check_leaf({"file_exists": {"path": "~/x"}}) is False
    vm.exec = lambda command, timeout=60, check=True: Completed(0, "", "")
    assert vm.check_leaf(PAGE) is True
    assert vm.page_reads == []


def test_run_tart_case_puts_page_reads_on_the_record():
    case = BY_ID["real-222-shop-open-product"]

    class ReadsAndFails(UnreadableAfterRun):
        page_reads: list = []

        def check_leaf(self, node):
            self.page_reads.append({"check": node, "read": 'read: app=Safari url="https://x/s?k=usb"'})
            return False

    backend = ReadsAndFails()
    backend.page_reads = [{"check": {}, "read": "stale, from the case before"}]
    rec = runner.run_tart_case(case, backend, Namespace(provider="fake", live=False))
    assert rec["page_reads"] == [{"check": case["check"], "read": 'read: app=Safari url="https://x/s?k=usb"'}]


# -------------------------------------------- unreadable is a harness problem
def test_check_leaf_raises_harness_on_an_unreadable_page_word_only(tmp_path):
    vm = tart.TartVM(key=tmp_path / "k", known_hosts=tmp_path / "kh", run=lambda a, t: Completed(0), ip="10.0.0.2")
    vm.exec = lambda command, timeout=60, check=True: Completed(3, "", "noise\nharness: could not read x")
    with pytest.raises(RuntimeError, match="^harness: could not read x"):
        vm.check_leaf(PAUSED)
    # Exit 3 from any other word keeps its meaning (blend_object's script exits 3 on a plain fail).
    assert vm.check_leaf({"blend_object": {"path": "~/E2E/a.blend", "name": "Cube", "present": True}}) is False
    vm.exec = lambda command, timeout=60, check=True: Completed(1, "", "")
    assert vm.check_leaf(PAUSED) is False


class UnreadableAfterRun:
    """A backend where the agent ran and said done, and the page check could not read."""

    def reset(self):
        pass

    def setup(self, case):
        pass

    def run_agent(self, case, provider, live):
        events = [
            {"type": "task_start", "t": 0.0, "text": case["goal"]},
            {"type": "run_done", "t": 1.0, "status": "done", "summary": "Paused."},
        ]
        return [(None, "".join(json.dumps(e) + "\n" for e in events))]

    def check_leaf(self, node):
        raise RuntimeError("harness: could not read the youtube.paused probe in Safari: no player")

    def stop(self):
        pass


def test_an_unreadable_page_after_a_done_is_harness_never_a_false_done():
    case = BY_ID["real-203-youtube-pause"]
    rec = runner.run_tart_case(case, UnreadableAfterRun(), Namespace(provider="fake", live=False))
    assert rec["passed"] is False and rec["error"].startswith("harness:")
    o = outcome.classify(rec, case, rec.pop("_events", None))
    assert o["cause"] == "harness" and o["causes"] == ["harness"]
    assert "false_done" not in o["causes"]
    rec["outcome"] = o
    assert outcome.counts([rec])["false_done"] == 0


def test_a_check_that_reads_and_fails_after_a_done_is_still_a_false_done():
    case = BY_ID["real-203-youtube-pause"]

    class ReadsAndFails(UnreadableAfterRun):
        def check_leaf(self, node):
            return False

    rec = runner.run_tart_case(case, ReadsAndFails(), Namespace(provider="fake", live=False))
    o = outcome.classify(rec, case, rec.pop("_events", None))
    assert "false_done" in o["causes"]
