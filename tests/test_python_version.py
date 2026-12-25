"""server.sh refuses a Python older than 3.11 and ignores an old .venv."""

import subprocess

from conftest import REPO_DIR

SERVER = (REPO_DIR / "server.sh").read_text()
FUNCTIONS = "new_enough_python() {" + SERVER.split("new_enough_python() {", 1)[1]
FUNCTIONS = FUNCTIONS.split("running_pid() {", 1)[0]


def check(tmp_path, python_ok, venv_ok=None):
    """Run require_python with stand-ins that pass or fail the version test."""

    def stub(path, ok):
        path.write_text(f"#!/bin/sh\nexit {0 if ok else 1}\n")
        path.chmod(0o755)

    stub(tmp_path / "python3", python_ok)
    chosen = "python3"
    if venv_ok is not None:
        stub(tmp_path / "venv-python", venv_ok)
        chosen = str(tmp_path / "venv-python")
    script = f'APP_TITLE=DocuCloak; PYTHON="{chosen}"\n{FUNCTIONS}require_python && echo "$PYTHON"'
    return subprocess.run(
        ["bash", "-c", script],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_old_python_stops(tmp_path):
    result = check(tmp_path, python_ok=False)
    assert result.returncode == 1
    assert "needs Python 3.11" in result.stderr


def test_old_venv_falls_back(tmp_path):
    result = check(tmp_path, python_ok=True, venv_ok=False)
    assert result.stdout.strip() == "python3"
    assert "Ignoring .venv" in result.stderr


def test_good_venv_is_kept(tmp_path):
    result = check(tmp_path, python_ok=False, venv_ok=True)
    assert result.stdout.strip().endswith("venv-python")
