"""Refresh only recognized, unmodified skill files. Standalone so --skill-only needs no board setup."""
import argparse
import hashlib
import os
from pathlib import Path
import shlex
import tempfile


ROOT = Path(__file__).resolve().parent


def installed(path):
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise SystemExit(f"Refusing to replace a link or special file at {path}")
    return path.read_bytes() if path.exists() else None


def sync(client, target, check):
    # The manifest also works in packaged runtimes without Git history. Match each digest to
    # its client and path, so e.g. Claude instructions copied into Codex count as local edits.
    known = {tuple(row.split()) for row in (ROOT / "stock-skills.sha256").read_text().splitlines()}
    names = ["SKILL.md"] + (["agents/openai.yaml"] if client == "codex" else [])
    updates = []
    for name in names:
        rel = f"{client}/skill/{name}"
        src, dest = ROOT / rel, target / name
        if target.is_symlink() or dest.parent.is_symlink():
            raise SystemExit(f"Refusing to update a linked skill directory at {dest.parent}")
        new, old = src.read_bytes(), installed(dest)
        if old == new:
            continue
        if old is not None and (hashlib.sha256(old).hexdigest(), rel) not in known:
            # A customized skill can contain private text. Show how to compare it locally.
            raise SystemExit(f"Local changes preserved at {dest}. Review with\n"
                             f"  diff -u {shlex.quote(str(dest))} {shlex.quote(str(src))}")
        updates.append((dest, old, new))
    if check:
        return

    # Preflight all managed files before writing any. Keep unrelated files untouched.
    for dest, old, new in updates:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
            tmp_path = Path(tmp.name)
            try:
                tmp.write(new)
                tmp.flush()
                if installed(dest) != old:
                    raise SystemExit(f"{dest} changed during installation. Review it before retrying.")
                if old is not None:
                    tmp_path.chmod(dest.stat().st_mode & 0o777)
                os.replace(tmp_path, dest)
            finally:
                if tmp_path.exists():
                    tmp_path.unlink()
    if updates:
        print(f"Updated {target}. Start a new session to load the skill.")
    else:
        print(f"Skill already current at {target}.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client", choices=["claude-code", "codex"])
    parser.add_argument("target", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        sync(args.client, args.target, args.check)
    except OSError as exc:
        parser.exit(1, f"Could not update the skill. {exc}\n")
