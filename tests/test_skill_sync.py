"""Exercise the actual installer wrappers in private homes without credentials or any CLI setup."""
import hashlib
import os
from pathlib import Path
import shutil
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1] / "integrations"


def test_shipped_files_can_be_upgraded_after_the_next_release():
    manifest = (ROOT / "stock-skills.sha256").read_text().splitlines()
    for name in ("codex/skill/SKILL.md", "codex/skill/agents/openai.yaml", "claude-code/skill/SKILL.md"):
        digest = hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
        assert f"{digest}  {name}" in manifest, (
            f"From integrations/, append shasum -a 256 {name} to stock-skills.sha256 to recognize this release")


@pytest.fixture(params=["codex", "claude-code"])
def client(request, tmp_path):
    """Simulate a release changing its instructions after the machine installed a stock skill."""
    name = request.param
    bundle = tmp_path / "release"
    shutil.copytree(ROOT / name / "skill", bundle / name / "skill")
    shutil.copy(ROOT / name / "install.sh", bundle / name)
    for item in ("skill_sync.py", "stock-skills.sha256"):
        shutil.copy(ROOT / item, bundle)
    home = tmp_path / "home"
    home.mkdir()
    work = home / "Claude Work"
    target = (work if name == "claude-code" else home / ".agents") / "skills" / "agent-comms"

    def run(*args):
        return subprocess.run(["bash", str(bundle / name / "install.sh"), "--skill-only", *args],
                              env={"HOME": str(home), "CLAUDE_CONFIG_DIR": str(work), "PATH": os.environ["PATH"]},
                              text=True, capture_output=True, timeout=15)

    return bundle / name / "skill" / "SKILL.md", target / "SKILL.md", run


def test_skill_only_installs_upgrades_and_preserves_neighbors(client):
    source, dest, run = client
    assert run().returncode == 0
    assert dest.read_bytes() == source.read_bytes()
    note = dest.with_name("notes.md")
    note.write_text("local context")
    source.write_text("new version")
    result = run()
    assert result.returncode == 0, result.stderr
    assert dest.read_text() == "new version" and note.read_text() == "local context"
    inode = dest.stat().st_ino
    assert "already current" in run().stdout
    assert dest.stat().st_ino == inode


def test_customized_copy_stays_private_and_is_not_overwritten(client):
    source, dest, run = client
    dest.parent.mkdir(parents=True)
    dest.write_text("private local edits")
    result = run()
    assert result.returncode != 0 and "diff -u" in result.stderr
    assert "private local edits" not in result.stderr + result.stdout
    assert dest.read_text() == "private local edits"
    assert not (dest.parent / "agents").exists()


@pytest.mark.parametrize("client", ["codex"], indirect=True)
def test_preflight_refuses_custom_codex_metadata_before_touching_instructions(client):
    source, dest, run = client
    assert run().returncode == 0
    old = dest.read_bytes()
    source.write_text("future release")
    metadata = dest.parent / "agents" / "openai.yaml"
    metadata.write_text("private local edits")
    assert run().returncode != 0
    assert dest.read_bytes() == old and metadata.read_text() == "private local edits"


def test_refuses_dangling_symlink_or_mixed_mode(client):
    source, dest, run = client
    assert run("--wake").returncode != 0 and not dest.exists()
    dest.parent.mkdir(parents=True)
    other = dest.with_name("missing")
    dest.symlink_to(other)
    assert run().returncode != 0 and dest.is_symlink() and not other.exists()


def test_refuses_linked_skill_folder(client):
    source, dest, run = client
    dest.parent.parent.mkdir(parents=True)
    other = dest.parent.with_name("private")
    other.mkdir()
    dest.parent.symlink_to(other, target_is_directory=True)
    assert run().returncode != 0
    assert list(other.iterdir()) == []
