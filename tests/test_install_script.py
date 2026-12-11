"""install.sh / uninstall.sh: the /Applications shortcut, with no LaunchAgent."""

import os
import shutil
import subprocess

import pytest
from conftest import REPO_DIR

SCRIPTS = ("install.sh", "uninstall.sh")


def run_script(script, app_dest, cwd=REPO_DIR):
    env = {**os.environ, "APP_DEST": str(app_dest)}
    return subprocess.run(
        ["bash", str(script)], cwd=cwd, env=env, capture_output=True, text=True, timeout=60
    )


def test_scripts_parse():
    for name in SCRIPTS:
        out = subprocess.run(
            ["bash", "-n", str(REPO_DIR / name)], capture_output=True, text=True, timeout=30
        )
        assert out.returncode == 0, out.stderr


def test_scripts_pass_shellcheck():
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("shellcheck not installed")
    out = subprocess.run(
        [shellcheck, *(str(REPO_DIR / name) for name in SCRIPTS)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert out.returncode == 0, out.stdout + out.stderr


def test_install_builds_bundle_layout(tmp_path):
    app_dest = tmp_path / "Applications" / "DocuCloak.app"
    out = run_script(REPO_DIR / "install.sh", app_dest)
    assert out.returncode == 0, out.stdout + out.stderr

    launcher = app_dest / "Contents" / "MacOS" / "DocuCloak"
    assert launcher.is_file() and os.access(launcher, os.X_OK)
    assert (app_dest / "Contents" / "Info.plist").is_file()
    assert (app_dest / "Contents" / "Resources" / ".docucloak-bundle").is_file()

    text = launcher.read_text()
    assert "/opt/homebrew/bin:/usr/local/bin" in text
    assert "./server.sh start" in text
    assert "LaunchAgent" not in text
    assert "5903" not in text, "the port comes from app.conf through server.sh"


def test_install_refuses_to_replace_an_unmarked_bundle(tmp_path):
    app_dest = tmp_path / "DocuCloak.app"
    app_dest.mkdir()
    (app_dest / "keep.txt").write_text("not ours")
    out = run_script(REPO_DIR / "install.sh", app_dest)
    assert out.returncode != 0
    assert (app_dest / "keep.txt").read_text() == "not ours"


def test_launcher_reports_a_moved_repo(tmp_path):
    repo = tmp_path / "repo with spaces"
    repo.mkdir()
    shutil.copy2(REPO_DIR / "install.sh", repo / "install.sh")
    app_dest = tmp_path / "DocuCloak.app"
    out = run_script(repo / "install.sh", app_dest, cwd=repo)
    assert out.returncode == 0, out.stdout + out.stderr

    repo.rename(tmp_path / "moved repo")
    launcher = app_dest / "Contents" / "MacOS" / "DocuCloak"
    out = subprocess.run(["bash", str(launcher)], capture_output=True, text=True, timeout=30)
    assert out.returncode != 0
    assert "DocuCloak moved, run install.sh again" in out.stderr


def test_uninstall_refuses_a_folder_without_the_marker(tmp_path):
    app_dest = tmp_path / "DocuCloak.app"
    app_dest.mkdir()
    (app_dest / "keep.txt").write_text("not ours")
    out = run_script(REPO_DIR / "uninstall.sh", app_dest)
    assert out.returncode != 0
    assert (app_dest / "keep.txt").read_text() == "not ours"


def test_uninstall_removes_the_marked_bundle(tmp_path):
    app_dest = tmp_path / "DocuCloak.app"
    out = run_script(REPO_DIR / "install.sh", app_dest)
    assert out.returncode == 0, out.stdout + out.stderr
    out = run_script(REPO_DIR / "uninstall.sh", app_dest)
    assert out.returncode == 0, out.stdout + out.stderr
    assert not app_dest.exists()
