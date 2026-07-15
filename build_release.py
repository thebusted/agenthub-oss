#!/usr/bin/env python3
"""Build a clean distributable zip for agenthub-oss.

Uses an EXPLICIT ALLOWLIST of files/dirs (not a gitignore-inverse), so dev
cruft/secrets can never leak into a release artifact even if .gitignore is
wrong or missing an entry.
"""

import os
import shutil
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent

ALLOWLIST_FILES = [
    "agenthub_client.py",
    "requirements.txt",
    "Dockerfile",
    "docker-compose.yml",
    ".env.example",
    ".gitignore",
    "README.md",
    "LICENSE",
    "VERSION",
    "build_release.py",
]

ALLOWLIST_DIRS = [
    "server",
    "cli",
    "hooks",
    "tests",
    "docs",
]

COPYTREE_IGNORE = shutil.ignore_patterns(
    "__pycache__",
    "*.pyc",
    ".venv",
    "data",
    "*.db",
    "*.db-*",
    ".env",
)


def read_version() -> str:
    version_file = REPO_ROOT / "VERSION"
    return version_file.read_text().strip()


def stage_release(staging_dir: Path) -> None:
    for name in ALLOWLIST_FILES:
        src = REPO_ROOT / name
        if not src.exists():
            print(f"warning: skipping missing file {name}")
            continue
        shutil.copy2(src, staging_dir / name)

    for name in ALLOWLIST_DIRS:
        src = REPO_ROOT / name
        if not src.exists():
            print(f"warning: skipping missing dir {name}")
            continue
        shutil.copytree(src, staging_dir / name, ignore=COPYTREE_IGNORE)


def zip_staging(staging_dir: Path, zip_path: Path, arc_root_name: str) -> int:
    file_count = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(staging_dir.rglob("*")):
            if path.is_dir():
                continue
            arcname = Path(arc_root_name) / path.relative_to(staging_dir)
            zf.write(path, arcname)
            file_count += 1
    return file_count


def main() -> None:
    version = read_version()
    release_name = f"agenthub-{version}"

    dist_dir = REPO_ROOT / "dist"
    dist_dir.mkdir(exist_ok=True)

    staging_root = dist_dir / f".staging-{release_name}"
    if staging_root.exists():
        shutil.rmtree(staging_root)
    staging_dir = staging_root / release_name
    staging_dir.mkdir(parents=True)

    try:
        stage_release(staging_dir)

        zip_path = dist_dir / f"{release_name}.zip"
        file_count = zip_staging(staging_dir, zip_path, release_name)

        print(f"Built {zip_path} ({file_count} files)")
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)


if __name__ == "__main__":
    main()
