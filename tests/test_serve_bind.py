"""`serve` listens on loopback only unless --allow-remote is passed (public
#1037) or FREEFALL_ALLOW_REMOTE_WS=1, its alias, is in
the process environment (public #615). Offline: serve() is replaced, or
refused before it opens a socket."""

import asyncio
import os
from dataclasses import fields

import pytest

from freefall import config, server
from freefall.cli import build_parser
from freefall.config import Config, _is_loopback, host_kind
from freefall.server import check_serve_host

ENV = "FREEFALL_ALLOW_REMOTE_WS"
TOKEN_ENV = "FREEFALL_MCP_TOKEN"
TOKEN = "t0k3n-" + "Qx9Lm4Tz7Wq2Zr8Vb5Nc1Kd6" + "Ae3Hf"


class Served(list):
    """(host, port) per serve() call; .flags holds each call's allow_remote."""


@pytest.fixture
def served(monkeypatch):
    """Hosts serve() was called with; serve() itself never listens."""
    seen = Served()

    async def fake_serve(host, port, cfg, on_listening=None, allow_remote=False):
        seen.append((host, port))
        flags.append(allow_remote)
        if on_listening is not None:
            on_listening()  # as the real serve does once the port is bound

    flags = []
    seen.flags = flags

    monkeypatch.delenv(ENV, raising=False)
    # The opt-in also needs the MCP HTTP token (test_serve_remote_token.py).
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    monkeypatch.setattr("freefall.server.serve", fake_serve)
    return seen


def run_serve(*argv):
    args = build_parser().parse_args(["serve", *argv, "--provider", "fake:demo", "--decider", "local"])
    return args.func(args)


# Check 1: by default serve binds to loopback.


def test_default_host_is_loopback(served, capsys):
    args = build_parser().parse_args(["serve"])
    assert args.host == "127.0.0.1"
    assert run_serve() in (None, 0)
    assert served == [("127.0.0.1", 8765)]
    out = capsys.readouterr()
    assert "warning" not in out.err
    assert "brain listening on ws://127.0.0.1:8765/v1/session" in out.out


@pytest.mark.parametrize(
    "host",
    [
        "0.0.0.0",
        "::",
        "[::]",
        "",
        "192.168.1.20",
        "10.0.0.5",
        "fe80::1",
        "203.0.113.10",
        "example.com",
        "127.1",
        "0x7f.0.0.1",
        "localhost.example.com",
        "127.0.0.1.nip.io",
        "studio.local",
    ],
)
def test_non_loopback_hosts_are_refused_without_the_env(served, capsys, host):
    assert run_serve("--host", host) == 2
    assert served == []
    out = capsys.readouterr()
    assert "brain listening on" not in out.out
    assert "error: refusing to listen on" in out.err
    assert "pass --allow-remote" in out.err and f"{ENV}=1" in out.err


@pytest.mark.parametrize(
    "host", ["127.0.0.1", "127.9.8.7", "::1", "localhost", "LOCALHOST", "localhost.", "::ffff:127.0.0.1"]
)
def test_loopback_hosts_listen_without_a_warning(served, capsys, host):
    assert run_serve("--host", host) in (None, 0)
    assert served == [(host, 8765)]
    assert "warning" not in capsys.readouterr().err


def test_ipv6_listening_line_is_bracketed(served, capsys):
    run_serve("--host", "::1", "--port", "9001")
    assert "brain listening on ws://[::1]:9001/v1/session" in capsys.readouterr().out


def test_serve_itself_refuses_before_opening_a_socket(monkeypatch):
    opened = []
    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setattr(server, "listen", lambda *a, **k: opened.append(a))
    for host in ("0.0.0.0", "::", "192.168.1.20"):
        with pytest.raises(ValueError, match=f"{ENV}=1"):
            asyncio.run(server.serve(host, 0, Config()))
    assert opened == []


# Check 2: the opt-in is read from the real process environment only.


@pytest.mark.parametrize("value", ["", "0", "true", "yes", " 1"])
def test_only_exactly_1_opts_in(served, monkeypatch, value):
    monkeypatch.setenv(ENV, value)
    assert run_serve("--host", "0.0.0.0") == 2
    assert served == []


def test_config_files_and_dotenv_cannot_opt_in(served, monkeypatch, tmp_path, capsys):
    lines = f'{ENV} = "1"\nallow_remote_ws = true\nfreefall_allow_remote_ws = "1"\n'
    user = tmp_path / "user.toml"
    user.write_text(lines)
    work = tmp_path / "work"
    work.mkdir()
    (work / "freefall.toml").write_text(lines)
    (work / ".env").write_text(f"{ENV}=1\n")
    monkeypatch.chdir(work)
    monkeypatch.setattr(config, "CONFIG_PATHS", [user, config.CWD_CONFIG])
    # The dev repo's <FIELD> env form is not a way in either: it is not a Config field.
    # Two literals: the public export rewrites the dev prefix to FREEFALL_, which
    # would turn one literal into ENV itself and make the test opt itself in.
    field_form = "OPEN_SKY" + "DIVE_ALLOW_REMOTE_WS"
    assert field_form != ENV
    monkeypatch.setenv(field_form, "1")
    assert run_serve("--host", "0.0.0.0") == 2
    assert run_serve("--host", "0.0.0.0", "--config", str(user)) == 2
    assert served == []
    assert ENV not in os.environ
    assert not any("remote" in f.name for f in fields(Config))


# Check 3: with the opt-in, a warning names the address.


@pytest.mark.parametrize(
    ("host", "shown", "where"),
    [
        ("0.0.0.0", "0.0.0.0:8765", "every network interface of this machine"),
        ("::", "[::]:8765", "every network interface of this machine"),
        ("192.168.1.20", "192.168.1.20:8765", "an address on your local network"),
        ("fe80::1", "[fe80::1]:8765", "an address on your local network"),
        ("studio.local", "studio.local:8765", "an address on your local network"),
        ("203.0.113.10", "203.0.113.10:8765", "an address other machines can reach"),
        ("brain.example.com", "brain.example.com:8765", "an address other machines can reach"),
    ],
)
def test_opt_in_warns_with_the_address(served, monkeypatch, capsys, host, shown, where):
    monkeypatch.setenv(ENV, "1")
    assert run_serve("--host", host) in (None, 0)
    assert served == [(host, 8765)]
    out = capsys.readouterr()
    assert f"warning: {ENV}=1: the brain is listening on {shown}, {where}." in out.err
    assert "Authorization: Bearer" in out.err
    assert f"brain listening on ws://{shown}/v1/session" in out.out


def test_opt_in_gives_no_warning_on_loopback(monkeypatch):
    monkeypatch.setenv(ENV, "1")
    assert check_serve_host("127.0.0.1", 8765) is None


# Public #1037: the --allow-remote flag; the env var is its alias.


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_loopback_needs_no_flag(served, capsys, host):
    assert run_serve("--host", host) in (None, 0)
    assert served == [(host, 8765)] and served.flags == [False]
    out = capsys.readouterr()
    assert "warning" not in out.err and "error" not in out.err


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.20", "203.0.113.10", "brain.example.com"])
def test_non_loopback_is_refused_without_the_flag(served, capsys, host):
    assert build_parser().parse_args(["serve", "--host", host]).allow_remote is False
    assert run_serve("--host", host) == 2
    assert served == []
    assert "pass --allow-remote" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("host", "shown", "where"),
    [
        ("0.0.0.0", "0.0.0.0:8765", "every network interface of this machine"),
        ("::", "[::]:8765", "every network interface of this machine"),
        ("192.168.1.20", "192.168.1.20:8765", "an address on your local network"),
        ("203.0.113.10", "203.0.113.10:8765", "an address other machines can reach"),
    ],
)
def test_allow_remote_flag_lets_a_non_loopback_host_listen(served, capsys, host, shown, where):
    assert ENV not in os.environ
    assert run_serve("--host", host, "--allow-remote") in (None, 0)
    assert served == [(host, 8765)] and served.flags == [True]
    out = capsys.readouterr()
    assert f"warning: --allow-remote: the brain is listening on {shown}, {where}." in out.err
    assert "Authorization: Bearer" in out.err
    assert f"brain listening on ws://{shown}/v1/session" in out.out


def test_allow_remote_on_loopback_gives_no_warning(served, capsys):
    assert run_serve("--host", "127.0.0.1", "--allow-remote") in (None, 0)
    assert served == [("127.0.0.1", 8765)]
    assert "warning" not in capsys.readouterr().err
    assert check_serve_host("::1", 8765, allow_remote=True) is None


@pytest.mark.parametrize("opt_in", [["--allow-remote"], []])
def test_the_opt_in_without_the_token_is_refused(served, monkeypatch, capsys, opt_in):
    monkeypatch.delenv(TOKEN_ENV)
    if not opt_in:
        monkeypatch.setenv(ENV, "1")
    assert run_serve("--host", "0.0.0.0", *opt_in) == 2
    assert served == []
    err = capsys.readouterr().err
    assert "error: refusing to listen on 0.0.0.0:8765" in err and TOKEN_ENV in err
    assert "Authorization: Bearer" in err


def test_env_var_is_an_alias_for_the_flag(served, monkeypatch, capsys):
    monkeypatch.setenv(ENV, "1")
    assert run_serve("--host", "0.0.0.0") in (None, 0)
    assert served == [("0.0.0.0", 8765)]
    err = capsys.readouterr().err
    assert f"warning: {ENV}=1: the brain is listening on 0.0.0.0:8765" in err
    # The same host is refused with neither, and allowed by either alone.
    monkeypatch.delenv(ENV)
    with pytest.raises(ValueError, match="--allow-remote"):
        check_serve_host("0.0.0.0", 8765)
    assert "--allow-remote:" in check_serve_host("0.0.0.0", 8765, allow_remote=True)
    monkeypatch.setenv(ENV, "1")
    assert f"{ENV}=1:" in check_serve_host("0.0.0.0", 8765)
    # When both are given, the warning names the flag.
    assert check_serve_host("0.0.0.0", 8765, allow_remote=True).startswith("--allow-remote:")


def test_serve_itself_takes_the_flag(monkeypatch):
    opened = []

    class Opened(Exception):
        pass

    def fake_listen(handler, host, port, **kwargs):
        opened.append(host)
        raise Opened

    monkeypatch.delenv(ENV, raising=False)
    monkeypatch.setenv(TOKEN_ENV, TOKEN)
    monkeypatch.setattr(server, "listen", fake_listen)
    with pytest.raises(ValueError, match="--allow-remote"):
        asyncio.run(server.serve("0.0.0.0", 0, Config()))
    assert opened == []
    with pytest.raises(Opened):
        asyncio.run(server.serve("0.0.0.0", 0, Config(), allow_remote=True))
    assert opened == ["0.0.0.0"]


# Check 4: the same loopback and LAN rules as the app's brain URL
# (BrainLaunch.hostKind, app/Tests/FreefallCoreTests/BrainURLTests.swift).

BRAIN_URL_HOST_KINDS = [
    ("localhost", "loopback"),
    ("LOCALHOST", "loopback"),
    ("127.0.0.1", "loopback"),
    ("127.9.8.7", "loopback"),
    ("::1", "loopback"),
    ("[::1]", "loopback"),
    ("10.0.0.5", "lan"),
    ("172.16.0.1", "lan"),
    ("172.31.255.254", "lan"),
    ("192.168.1.20", "lan"),
    ("169.254.3.4", "lan"),
    ("fd00::1", "lan"),
    ("[fc12::9]", "lan"),
    ("fe80::1%en0", "lan"),
    ("studio.local", "lan"),
    ("172.32.0.1", "remote"),
    ("192.169.1.1", "remote"),
    ("8.8.8.8", "remote"),
    ("2001:db8::1", "remote"),
    ("brain.example.com", "remote"),
    ("localhost.example.com", "remote"),
    ("127.0.0.1.nip.io", "remote"),
    ("127.1", "remote"),
    ("0x7f.0.0.1", "remote"),
    ("0127.0.0.1", "remote"),
    ("nas", "remote"),
    (".local", "remote"),
    ("local.example.com", "remote"),
]


@pytest.mark.parametrize(("host", "kind"), BRAIN_URL_HOST_KINDS)
def test_host_kind_matches_the_brain_url_rules(host, kind):
    assert host_kind(host) == kind
    assert _is_loopback(host) == (kind == "loopback")


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "", None, "localhost.", "studio.local.", "stu dio.local"])
def test_host_kind_edges(host):
    expected = {"localhost.": "loopback", "studio.local.": "lan"}.get(host, "remote")
    assert host_kind(host) == expected
