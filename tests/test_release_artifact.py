"""Build and release artifacts carry the scripts the setup docs name.

Regression test for #86: the release zip omitted install.sh and
uninstall.sh, so the documented setup could not run from a download.
"""

import os
import re
import stat
import subprocess
import zipfile

from conftest import REPO_DIR

WORKFLOWS = ("build.yml", "release.yml")
SETUP_DOCS = ("README.md", "docs/getting-started.md")


def artifact_paths(workflow):
    """Entries of the artifact-path block in a workflow caller."""
    lines = (REPO_DIR / ".github" / "workflows" / workflow).read_text().splitlines()
    for index, line in enumerate(lines):
        if line.strip() == "artifact-path: |":
            indent = len(line) - len(line.lstrip())
            entries = []
            for following in lines[index + 1 :]:
                if following.strip() and len(following) - len(following.lstrip()) <= indent:
                    break
                if following.strip():
                    entries.append(following.strip())
            return entries
    raise AssertionError(f"{workflow} has no artifact-path block")


def documented_scripts():
    """Scripts the setup docs tell the user to run, e.g. ./install.sh."""
    scripts = set()
    for doc in SETUP_DOCS:
        text = (REPO_DIR / doc).read_text()
        scripts.update(re.findall(r"(?:\./|`)([A-Za-z0-9_.-]+\.(?:sh|command))\b", text))
    return scripts


def package(workflow, zip_path):
    """Zip a workflow artifact list the way the artifact upload does.

    Each entry keeps its on-disk mode in the zip external attributes, so
    the packaged modes can be checked, not only the workflow lists.
    """
    with zipfile.ZipFile(zip_path, "w") as archive:
        for entry in artifact_paths(workflow):
            path = REPO_DIR / entry
            files = sorted(p for p in path.rglob("*") if p.is_file()) if path.is_dir() else [path]
            for file in files:
                info = zipfile.ZipInfo(file.relative_to(REPO_DIR).as_posix())
                info.create_system = 3  # unix, so external_attr carries the mode
                info.external_attr = (file.stat().st_mode & 0xFFFF) << 16
                archive.writestr(info, file.read_bytes())


def test_artifact_lists_cover_the_documented_setup_scripts():
    scripts = documented_scripts()
    assert {"install.sh", "uninstall.sh"} <= scripts
    lists = {workflow: artifact_paths(workflow) for workflow in WORKFLOWS}
    for workflow, entries in lists.items():
        missing = scripts - set(entries)
        assert not missing, f"{workflow} artifact omits documented scripts: {sorted(missing)}"
    assert lists["build.yml"] == lists["release.yml"], "build and release artifact lists drift"


def test_packaged_zip_has_the_setup_scripts_executable(tmp_path):
    for workflow in WORKFLOWS:
        zip_path = tmp_path / f"{workflow}.zip"
        package(workflow, zip_path)
        with zipfile.ZipFile(zip_path) as archive:
            infos = {info.filename: info for info in archive.infolist()}
        for script in documented_scripts():
            assert script in infos, f"{workflow} package omits {script} at the top level"
            mode = infos[script].external_attr >> 16
            assert mode & stat.S_IXUSR, f"{script} is not executable in the {workflow} package"


def test_install_and_uninstall_run_from_the_unzipped_package(tmp_path):
    zip_path = tmp_path / "docucloak-web.zip"
    package("release.yml", zip_path)
    unzipped = tmp_path / "unzipped"
    with zipfile.ZipFile(zip_path) as archive:
        archive.extractall(unzipped)
        # extractall drops modes; restore the packaged ones, as unzip does.
        for info in archive.infolist():
            os.chmod(unzipped / info.filename, info.external_attr >> 16)

    app_dest = tmp_path / "Applications" / "DocuCloak.app"
    env = {**os.environ, "APP_DEST": str(app_dest)}
    out = subprocess.run(
        ["./install.sh"], cwd=unzipped, env=env, capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0, out.stdout + out.stderr
    assert (app_dest / "Contents" / "Resources" / ".docucloak-bundle").is_file()

    out = subprocess.run(
        ["./uninstall.sh"], cwd=unzipped, env=env, capture_output=True, text=True, timeout=60
    )
    assert out.returncode == 0, out.stdout + out.stderr
    assert not app_dest.exists()
