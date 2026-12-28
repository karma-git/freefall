"""Public #1899: the AppImage's client needed GLIBC_2.39 because the
release built it on ubuntu-latest (24.04), so it died on Ubuntu 22.04 and
Debian 12. The release now builds on ubuntu-22.04, build-appimage.sh refuses
a client that needs more than 2.35 (check-glibc.sh, run here with a fake
objdump), and `make smoke-linux` runs the AppImage on 22.04 and 24.04."""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHECK = ROOT / "clients/linux/packaging/check-glibc.sh"
pytestmark = pytest.mark.skipif(sys.platform == "win32" or shutil.which("sh") is None, reason="POSIX shell scripts")

HEADERS = ROOT / "clients/linux/packaging/pipewire-headers.sh"

# -T: dynamic symbols; -p: headers, with the version references.
OBJDUMP = """#!/bin/sh
if [ "$1" = -p ]; then cat "$FAKE_REFS"; else cat "$FAKE_SYMBOLS"; fi
"""


def run_check(tmp_path: Path, versions: list[str], *extra: str, refs: str = "") -> subprocess.CompletedProcess:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / "objdump").write_text(OBJDUMP)
    (bin_dir / "objdump").chmod(0o755)
    symbols = tmp_path / "symbols.txt"
    symbols.write_text(
        "".join(
            f"0000000000000000      DF *UND*  0000000000000000 (GLIBC_{v}) sym{i}\n" for i, v in enumerate(versions)
        )
    )
    (tmp_path / "refs.txt").write_text(refs)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FAKE_SYMBOLS": str(symbols), "FAKE_REFS": str(tmp_path / "refs.txt")}
    return subprocess.run(
        ["sh", str(CHECK), str(tmp_path / "freefall-linux"), *extra], capture_output=True, text=True, env=env
    )


def test_a_client_built_on_22_04_passes(tmp_path):
    out = run_check(tmp_path, ["2.2.5", "2.17", "2.34", "2.35", "2.28"])
    assert out.returncode == 0, out.stderr
    assert "needs GLIBC_2.35 at most (limit 2.35)" in out.stdout


def test_a_client_built_on_24_04_is_refused(tmp_path):
    # Version order, not text order: 2.39 > 2.4 > 2.35.
    out = run_check(tmp_path, ["2.2.5", "2.35", "2.39", "2.4"])
    assert out.returncode == 1
    assert "needs GLIBC_2.39, newer than 2.35" in out.stderr and "build it on Ubuntu 22.04" in out.stderr


def test_no_symbol_versions_fails_closed(tmp_path):
    out = run_check(tmp_path, [])
    assert out.returncode == 1 and "lists no GLIBC symbol versions" in out.stderr


def test_packed_relocations_need_glibc_2_36_with_no_symbol_saying_so(tmp_path):
    # -z pack-relative-relocs adds a version need that no symbol carries.
    refs = "Version References:\n  required from libc.so.6:\n    0x0a2e6dc2 0x00 05 GLIBC_ABI_DT_RELR\n"
    out = run_check(tmp_path, ["2.2.5", "2.34"], refs=refs)
    assert out.returncode == 1 and "needs GLIBC_2.36, newer than 2.35" in out.stderr
    # The references also count when they name a newer version than any symbol.
    out = run_check(tmp_path, ["2.2.5", "2.34"], refs="    0x069691b4 0x00 04 GLIBC_2.38\n")
    assert out.returncode == 1 and "needs GLIBC_2.38" in out.stderr


PKG_CONFIG = """#!/bin/sh
case "$*" in
  "--modversion libpipewire-0.3") echo 0.3.48 ;;
  "--variable=includedir libspa-0.2") echo "$FAKE_INCLUDE" ;;
  "--variable=libdir libpipewire-0.3") echo /usr/lib/x86_64-linux-gnu ;;
  *) exit 1 ;;
esac
"""
# Records each download and writes bytes that are not the pinned .deb.
CURL = """#!/bin/sh
echo "$@" >> "$FAKE_CURL_LOG"
while [ $# -gt 0 ]; do [ "$1" = -o ] && printf 'not the deb' > "$2"; shift; done
"""


def run_headers(tmp_path: Path, raw_h: str) -> tuple[subprocess.CompletedProcess, Path, Path]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("pkg-config", PKG_CONFIG), ("curl", CURL)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    raw = tmp_path / "include/spa-0.2/spa/param/video/raw.h"
    raw.parent.mkdir(parents=True)
    raw.write_text(raw_h)
    cache, log = tmp_path / "cache", tmp_path / "curl.log"
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FAKE_INCLUDE": str(tmp_path / "include"), "FAKE_CURL_LOG": str(log)}
    out = subprocess.run(["sh", str(HEADERS), str(cache)], capture_output=True, text=True, env=env)
    return out, cache, log


def test_new_enough_pipewire_headers_are_used_as_they_are(tmp_path):
    out, cache, log = run_headers(tmp_path, "struct spa_video_info_raw {\n\tuint32_t flags;\n};\n")
    assert out.returncode == 0, out.stderr
    assert out.stdout == "" and not log.exists() and not cache.exists()


@pytest.mark.skipif(shutil.which("sha256sum") is None, reason="needs sha256sum")
def test_old_pipewire_headers_fetch_the_pinned_ones_and_refuse_a_wrong_download(tmp_path):
    # 22.04's 0.3.48 raw.h has no flags field.
    out, cache, log = run_headers(tmp_path, "struct spa_video_info_raw {\n\tuint32_t modifier;\n};\n")
    assert out.returncode == 1
    assert "PipeWire 0.3.48 headers are too old" in out.stderr
    assert "checksum mismatch for libpipewire-0.3-dev_1.0.5-1_amd64.deb" in out.stderr
    assert (
        "https://archive.ubuntu.com/ubuntu/pool/main/p/pipewire/libpipewire-0.3-dev_1.0.5-1_amd64.deb"
        in log.read_text()
    )
    # Nothing is printed for PKG_CONFIG_PATH, and the bad file is not kept for next time.
    assert out.stdout == "" and not (cache / "libpipewire-0.3-dev_1.0.5-1_amd64.deb").exists()


def test_linux_e2e_ci_builds_the_appimage_like_the_release():
    # Its AppImage step runs the same 2.35 check, so it builds on 22.04 too, in
    # Docker: the job stays on ubuntu-latest for the AT-SPI test's GTK.
    wf = (ROOT / ".github/workflows/ci.yml").read_text()
    job = wf[wf.index("\n  linux-e2e:\n") :]
    job = job[: job.index("\n  swift:\n")]
    assert re.search(r"^\s+run: clients/linux/packaging/build-appimage-22\.04\.sh$", job, re.M), job
    assert "packaging/build-appimage.sh" not in job
    docker = (ROOT / "clients/linux/packaging/build-appimage-22.04.sh").read_text()
    assert "ubuntu:22.04" in docker and "clients/linux/packaging/build-appimage.sh" in docker
    # Its only download outside the build script is pinned too.
    assert re.search(r"rustup/archive/[0-9.]+/x86_64-unknown-linux-gnu/rustup-init\|[0-9a-f]{64}", docker)
    assert "sha256sum --check" in docker and '--default-toolchain "$RUST_TOOLCHAIN"' in docker
    subprocess.run(["sh", "-n", str(ROOT / "clients/linux/packaging/build-appimage-22.04.sh")], check=True)
    script = (ROOT / "clients/linux/packaging/build-appimage.sh").read_text()
    assert script.index("pipewire-headers.sh") < script.index("cargo build --locked --release")


def _jobs(text: str) -> dict[str, str]:
    """Each job of a workflow: its name and its lines (two-space job keys under jobs:)."""
    body = text[text.index("\njobs:\n") :]
    parts = re.split(r"^  ([A-Za-z_][\w-]*):[ \t]*$", body, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


def test_docker_jobs_run_only_where_docker_is():
    """linux-e2e's AppImage step runs Docker. On a self-hosted runner without
    Docker access it fails on the Docker socket, so a job that runs Docker
    takes LINUX_RUNNER_DOCKER, else ubuntu-latest: never LINUX_RUNNER or
    LINUX_RUNNER_HEAVY, whose runners may lack it."""
    docker_jobs = []
    for wf in sorted((ROOT / ".github/workflows").glob("*.yml")):
        for name, job in _jobs(wf.read_text()).items():
            runs = "\n".join(re.findall(r"^\s+(?:- )?run: .*$|^\s{10,}\S.*$", job, re.M))
            if not re.search(r"\bdocker\b|build-appimage-22\.04\.sh|smoke-appimage", runs):
                continue
            docker_jobs.append(f"{wf.name}:{name}")
            runs_on = re.search(r"^    runs-on: (.*)$", job, re.M).group(1)
            assert "vars.LINUX_RUNNER_DOCKER" in runs_on or "${{" not in runs_on, (wf.name, name, runs_on)
            assert not re.search(r"vars\.LINUX_RUNNER(_HEAVY)?\b(?!_)", runs_on), (wf.name, name, runs_on)
            assert "'\"ubuntu-latest\"'" in runs_on or "${{" not in runs_on, (wf.name, name, runs_on)
    assert "ci.yml:linux-e2e" in docker_jobs, docker_jobs


def test_the_build_runs_the_check_right_after_building_the_client():
    script = (ROOT / "clients/linux/packaging/build-appimage.sh").read_text()
    build = script.index("cargo build --locked --release")
    check = script.index("check-glibc.sh")
    assert build < check < script.index('echo "2/6 AppDir"')
    assert '"$CARGO_TARGET_DIR/release/freefall-linux" 2.35' in script


def test_the_release_builds_the_appimage_on_ubuntu_22_04():
    wf = (ROOT / ".github/workflows/release.yml").read_text()
    job = wf[wf.index("\n  appimage:\n") :]
    job = job[: job.index("steps:")]
    assert re.search(r"^\s+runs-on: ubuntu-22\.04$", job, re.M), job


def test_every_container_image_is_pinned_by_digest():
    # A tag moves with every Ubuntu update; the build and the smoke must not.
    sources = {
        "Makefile": (ROOT / "Makefile").read_text(),
        "build-appimage-22.04.sh": (ROOT / "clients/linux/packaging/build-appimage-22.04.sh").read_text(),
    }
    for name, text in sources.items():
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        images = re.findall(r"\bubuntu:\d\d\.\d\d\S*", code)
        assert images, name
        for image in images:
            assert re.fullmatch(r"ubuntu:\d\d\.\d\d@sha256:[0-9a-f]{64}", image), (name, image)


def test_no_pipewire_version_feature_is_on():
    # The AppImage builds against PipeWire 1.0.5 headers that say 1.0.5 and
    # links 22.04's 0.3.48 library: a feature gated on a newer PipeWire
    # (pipewire's and libspa's v0_3_* features) would build and then fail on
    # users' systems. The build checks the resolved features (cargo tree);
    # the manifests here.
    for manifest in (ROOT / "clients").glob("*/Cargo.toml"):
        for line in manifest.read_text().splitlines():
            if re.match(r"\s*(pipewire|libspa|pipewire-sys|libspa-sys)\s*=", line):
                assert "features" not in line, (manifest, line)
    script = (ROOT / "clients/linux/packaging/build-appimage.sh").read_text()
    guard = script.index("-e features --prefix none")
    assert guard < script.index("cargo build --locked --release")
    assert 'feature "v[0-9]' in script[guard:]


def test_smoke_linux_runs_the_appimage_on_22_04_and_24_04():
    make = (ROOT / "Makefile").read_text()
    target = make[make.index("\nsmoke-linux:") :]
    target = target[: target.index("\n\n")]
    assert "$(SMOKE_IMAGES)" in target and "smoke-appimage.sh" in target
    images = re.search(r"^SMOKE_IMAGES := (.+)$", make, re.M).group(1).split()
    assert [i.split("@")[0] for i in images] == ["ubuntu:22.04", "ubuntu:24.04"]
    smoke = (ROOT / "clients/linux/scripts/smoke-appimage.sh").read_text()
    # The brain runs the fake model, the client fakes capture: no screen, model or key.
    assert "brain --provider fake:demo --decider fake --stt fake:" in smoke
    assert "client --fake --text hi" in smoke and 'grep -q "ok=true"' in smoke
    subprocess.run(["sh", "-n", str(ROOT / "clients/linux/scripts/smoke-appimage.sh")], check=True)
    subprocess.run(["sh", "-n", str(CHECK)], check=True)
    subprocess.run(["sh", "-n", str(HEADERS)], check=True)
