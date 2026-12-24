from __future__ import annotations

import os
import random
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
EXCLUDED_DIRS = {".venv", "var", ".git"}


def _is_excluded(path: Path) -> bool:
    return bool(set(path.relative_to(ROOT).parts) & EXCLUDED_DIRS)


def _delete_bytecode() -> None:
    for pyc in ROOT.rglob("*.pyc"):
        if not _is_excluded(pyc):
            pyc.unlink()
    caches = [path for path in ROOT.rglob("__pycache__") if not _is_excluded(path)]
    for cache in sorted(caches, key=lambda path: len(path.parts), reverse=True):
        shutil.rmtree(cache)


def _bytecode_artifacts() -> list[str]:
    artifacts: list[str] = []
    for dirpath, dirnames, filenames in os.walk(ROOT):
        dirnames[:] = [name for name in dirnames if name not in EXCLUDED_DIRS]
        path = Path(dirpath)
        if path.name == "__pycache__":
            artifacts.append(path.relative_to(ROOT).as_posix())
        for filename in filenames:
            if filename.endswith(".pyc"):
                artifacts.append((path / filename).relative_to(ROOT).as_posix())
    return sorted(artifacts)


def _random_free_port() -> int:
    ports = list(range(20000, 61000))
    random.shuffle(ports)
    for port in ports:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            return port
    raise RuntimeError("no free high port found")


def test_run_sh_startup_does_not_leave_repo_pycache():
    run_sh = ROOT / "run.sh"
    if not (ROOT / ".venv/bin/python").exists():
        pytest.fail("run.sh requires .venv/bin/python")
    assert run_sh.exists()
    assert os.access(run_sh, os.X_OK)

    _delete_bytecode()
    port = _random_free_port()
    env = os.environ.copy()
    env["AVOS_PORT"] = str(port)
    proc = subprocess.Popen(
        [str(run_sh)],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        url = f"http://127.0.0.1:{port}/api/overview"
        deadline = time.monotonic() + 15
        curl_result: subprocess.CompletedProcess[str] | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                output = proc.stdout.read() if proc.stdout else ""
                pytest.fail(f"run.sh exited early with {proc.returncode}: {output}")
            try:
                curl_result = subprocess.run(["curl", "-fsS", url], capture_output=True, text=True, timeout=2)
            except subprocess.TimeoutExpired:
                continue
            if curl_result.returncode == 0:
                assert '"id":"tmux"' in curl_result.stdout
                assert '"id":"skills"' in curl_result.stdout
                break
            time.sleep(0.25)
        else:
            stderr = curl_result.stderr if curl_result else "curl never ran"
            pytest.fail(f"curl /api/overview did not succeed: {stderr}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)

    assert _bytecode_artifacts() == []
