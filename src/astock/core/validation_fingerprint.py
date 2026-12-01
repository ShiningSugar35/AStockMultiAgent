"""Source fingerprint shared by the owned quality runner and maintenance evidence replay."""

import hashlib
from pathlib import Path


def validation_fingerprint(root: Path, input_files: list[str] | None = None) -> str:
    digest = hashlib.sha256()
    if input_files is not None:
        for relative in sorted(set(input_files)):
            path = root / relative
            if not path.resolve().is_relative_to(root.resolve()):
                raise ValueError("validation input escaped the project")
            digest.update(relative.encode("utf-8"))
            digest.update(
                hashlib.sha256(path.read_bytes()).digest() if path.is_file() else b"MISSING"
            )
        return digest.hexdigest()
    files = set(root.glob("*.md")) | {
        root / "pyproject.toml",
        root / "uv.lock",
        root / "conftest.py",
        root / "pytest.ini",
        root / "setup.cfg",
        root / "tox.ini",
        root / ".gitignore",
        root / ".gitattributes",
        root / ".pre-commit-config.yaml",
    }
    for directory in (
        "src",
        "tests",
        "configs",
        "migrations",
        "planning",
        "docs",
        "scripts",
        ".agents",
        ".github",
        "integrations",
        "skills",
        # Active audit manifests bind runtime source files and affect validation.
        # Hash that small metadata tree, not vendor code or runtime/object data.
        "third_party/audits",
        "third_party/qualifications",
    ):
        for path in (root / directory).rglob("*"):
            if any(part in {"__pycache__", ".pytest_cache", ".ruff_cache"} for part in path.parts):
                continue
            if path.is_file() and path.suffix not in {".pyc", ".pyo"}:
                files.add(path)
    for path in sorted(files):
        if path.is_file():
            digest.update(path.relative_to(root).as_posix().encode("utf-8"))
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()
