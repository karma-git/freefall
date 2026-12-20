#!/usr/bin/env python3
"""Push-to-talk / VAD voice front-end for Freefall Drive mode on Linux Wayland.

Records from the default PipeWire/PulseAudio microphone (16 kHz mono), transcribes
locally via Freefall's configured STT (default: whisper:turbo via onnx-asr), and
dispatches the recognized command to `run-drive-wayland.sh`.

Usage:
  freefall-talk                 # record one spoken command (stops on pause or Enter)
  freefall-talk --loop          # keep listening after each run
  freefall-talk --dry-run       # record & transcribe only, do not execute Drive mode
  freefall-talk --toggle        # for COSMIC shortcut: 1st press starts, 2nd press stops & runs
"""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
import select
import shutil
import signal
import subprocess
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[3]
VENV_DIR = REPO_ROOT / ".venv"
VENV_PYTHON = VENV_DIR / "bin" / "python"
DRIVE_SCRIPT = Path(__file__).resolve().with_name("run-drive-wayland.sh")

if VENV_PYTHON.exists() and Path(sys.prefix).resolve() != VENV_DIR.resolve():
    os.execv(str(VENV_PYTHON), [str(VENV_PYTHON), str(Path(__file__).resolve()), *sys.argv[1:]])


def pid_file() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR") or "/tmp"
    return Path(runtime) / "freefall-talk.pid"


def notify(title: str, body: str = "", timeout_ms: int = 3000) -> None:
    if not shutil.which("notify-send"):
        return
    cmd = ["notify-send", "-a", "Freefall", "-t", str(timeout_ms), title]
    if body:
        cmd.append(body)
    subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def load_env_file() -> None:
    env_file = Path.home() / ".config" / "freefall" / "env"
    if not env_file.is_file():
        return
    for raw in env_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        os.environ.setdefault(key, val)


def try_signal_running_recorder() -> bool:
    pf = pid_file()
    if not pf.is_file():
        return False
    try:
        pid = int(pf.read_text(encoding="utf-8").strip())
        if pid <= 0 or pid == os.getpid():
            return False
        os.kill(pid, signal.SIGUSR1)
        return True
    except (ValueError, ProcessLookupError, PermissionError):
        pf.unlink(missing_ok=True)
        return False


async def capture_utterance(
    max_seconds: float,
    silence_ms: int,
    use_notify: bool,
) -> tuple[bytes, int]:
    from freefall.audio.sources import CHUNK_MS, mic_chunks
    from freefall.audio.vad import EnergyVAD

    rate = 16000
    vad = EnergyVAD(rate=rate, hangover_ms=silence_ms, max_utterance_s=max_seconds)
    raw_buf = bytearray()
    final_pcm: bytes | None = None
    heard_speech = False
    stop_requested = False

    def on_usr1(_signum, _frame):
        nonlocal stop_requested
        stop_requested = True

    prev_usr1 = signal.signal(signal.SIGUSR1, on_usr1)
    pf = pid_file()
    pf.write_text(f"{os.getpid()}\n", encoding="utf-8")

    started = time.monotonic()
    has_stdin = sys.stdin.isatty()

    print("🎤 Говори... (остановка после паузы, Enter или повторным хоткеем; Ctrl+C — выход)", flush=True)
    if use_notify:
        notify("🎤 Freefall слушает...", "Говори команду (пауза или повторный хоткей для запуска)", 5000)

    try:
        async for chunk, _sr in mic_chunks(rate=rate, chunk_ms=CHUNK_MS):
            raw_buf.extend(chunk)
            for ev in vad.feed(chunk, emit_speech=False):
                if ev.kind == "start":
                    heard_speech = True
                    print("   [запись речи...]", flush=True)
                elif ev.kind == "end" and ev.pcm:
                    final_pcm = ev.pcm
                    break
            if final_pcm is not None or stop_requested:
                break
            if has_stdin and select.select([sys.stdin], [], [], 0)[0]:
                sys.stdin.readline()
                break
            if time.monotonic() - started >= max_seconds:
                break
    finally:
        signal.signal(signal.SIGUSR1, prev_usr1)
        if pf.is_file() and pf.read_text(encoding="utf-8").strip() == str(os.getpid()):
            pf.unlink(missing_ok=True)

    pcm = final_pcm if final_pcm is not None else bytes(raw_buf)
    return pcm, rate


async def listen_and_transcribe(
    stt_spec: str,
    language: str,
    max_seconds: float,
    silence_ms: int,
    use_notify: bool,
) -> str:
    from freefall.audio.stt import make_stt
    from freefall.config import load_config

    cfg = load_config()
    cfg.stt = stt_spec
    if language:
        cfg.stt_language = language
    stt = make_stt(stt_spec, cfg)

    pcm, rate = await capture_utterance(
        max_seconds=max_seconds,
        silence_ms=silence_ms,
        use_notify=use_notify,
    )
    if len(pcm) < rate:  # < 0.5 s of 16-bit mono audio
        return ""
    if use_notify:
        notify("⏳ Freefall распознаёт...", stt_spec, 2500)
    t0 = time.perf_counter()
    text = (await stt.transcribe(pcm, rate)).strip()
    ms = (time.perf_counter() - t0) * 1000.0
    print(f'🗣  "{text}" ({ms:.0f} ms, {stt_spec})', flush=True)
    return text


def main() -> int:
    load_env_file()
    parser = argparse.ArgumentParser(description="Voice launcher for Freefall Linux Drive mode")
    parser.add_argument(
        "--stt",
        default=os.environ.get("FREEFALL_STT", "whisper:turbo"),
        help="STT spec (default: whisper:turbo)",
    )
    parser.add_argument(
        "--language",
        default=os.environ.get("FREEFALL_STT_LANGUAGE", ""),
        help="ISO language code (e.g. ru, en) or empty for auto",
    )
    parser.add_argument("--max-seconds", type=float, default=20.0, help="Max recording length per utterance")
    parser.add_argument("--silence-ms", type=int, default=1100, help="Silence hangover in ms to end utterance")
    parser.add_argument("--dry-run", action="store_true", help="Only record and transcribe, do not run Drive mode")
    parser.add_argument("--loop", action="store_true", help="Keep listening for the next command after each run")
    parser.add_argument(
        "--toggle",
        action="store_true",
        help="Toggle mode for desktop shortcuts: signals a running recorder to stop, otherwise starts listening",
    )
    args = parser.parse_args()

    if args.toggle and try_signal_running_recorder():
        return 0

    use_notify = args.toggle or not sys.stdin.isatty()
    if use_notify and not sys.stdin.isatty():
        log_path = Path("/tmp/freefall-talk.log")
        log_f = open(log_path, "a", encoding="utf-8", buffering=1)
        sys.stdout = log_f
        sys.stderr = log_f
        print(f"\n=== freefall-talk {time.strftime('%Y-%m-%d %H:%M:%S')} ===", flush=True)

    try:
        while True:
            text = asyncio.run(
                listen_and_transcribe(
                    args.stt,
                    args.language,
                    args.max_seconds,
                    args.silence_ms,
                    use_notify=use_notify,
                )
            )
            if not text:
                print("(тишина — ничего не распознано)", flush=True)
                if use_notify:
                    notify("Freefall", "Тишина — ничего не распознано", 2500)
                if not args.loop:
                    return 0
                continue
            if use_notify:
                notify("🗣 Freefall", text, 4000)
            if args.dry_run:
                if not args.loop:
                    return 0
                continue
            rc = subprocess.run([str(DRIVE_SCRIPT), text]).returncode
            if not args.loop:
                return rc
    except KeyboardInterrupt:
        print("\nОстановлено.", flush=True)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
