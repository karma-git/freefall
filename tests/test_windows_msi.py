"""Run the MSI staging step with Cargo and the download stubbed out."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows MSI build script")
SCRIPT = Path("clients/windows/packaging/build-msi.ps1")


@pytest.mark.parametrize(
    "target, error",
    [
        ("clients/target", None),
        ("short path", None),
        ("short [path]", None),
        (None, "did not report"),
        ("failed", "cargo build failed"),
    ],
)
def test_msi_stages_only_the_reported_client(tmp_path, target, error):
    script = tmp_path / SCRIPT
    script.parent.mkdir(parents=True)
    shutil.copyfile(Path(__file__).resolve().parents[1] / SCRIPT, script)
    default = tmp_path / "clients/target/release/freefall-windows.exe"
    default.parent.mkdir(parents=True)
    if target != "short path":
        default.write_bytes(b"old")
    messages = [{"reason": "compiler-artifact", "target": {"name": "other"}, "executable": str(default)}]
    if target:
        client = tmp_path / target / "release/freefall-windows.exe"
        client.parent.mkdir(parents=True, exist_ok=True)
        client.write_bytes(b"current")
        messages.append(
            {"reason": "compiler-artifact", "target": {"name": "freefall-windows"}, "executable": str(client)}
        )
    messages.append({"reason": "build-finished", "success": target != "failed"})
    (tmp_path / "cargo.jsonl").write_text("\n".join(map(json.dumps, messages)), encoding="utf-8")

    # Stop before the first download. No toolchain, installer or network access.
    command = r"""
    function cargo {
        $global:LASTEXITCODE = if (Test-Path failed) { 1 } else { 0 }
        if ($args -contains '--message-format=json-render-diagnostics') { Get-Content cargo.jsonl }
    }
    function hostpy { $global:LASTEXITCODE = 0 }  # the client's import check passes
    function Invoke-WebRequest { throw 'reached download' }
    try {
        & .\clients\windows\packaging\build-msi.ps1 -PythonSha256 ('0' * 64) -HostPython hostpy
    } catch {
        Write-Output $_.Exception.Message
    }
    """
    result = subprocess.run(
        [shutil.which("pwsh") or "powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    staged = script.parent / "out/stage/bin/freefall-windows.exe"
    if error:
        assert error in result.stdout
        assert not staged.exists()
    else:
        assert "reached download" in result.stdout
        assert staged.read_bytes() == b"current"
