"""Build Oracle deploy tarball from working tree (selected paths, no secrets/state)."""
from __future__ import annotations

import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
OUT = Path("_nirvana-deploy.tgz")
INCLUDE_DIRS = [
    "nirvana", "oracle", "knowledge", "templates", "core", "api", "services",
    "analytics", "config", "pipeline", "scripts", "workers", "otel", "eda",
    "policies", "feeds", "sql", "tools", "docs",
]
INCLUDE_FILES = [
    "requirements.txt", "config.yaml", ".env.example", "manifest_check.py",
]
EXCLUDE_PARTS = {"__pycache__", ".pytest_cache", "state"}
EXCLUDE_SUFFIX = (".pyc", ".pyo", ".log", ".tmp")


def _should_skip(p: Path) -> bool:
    rel_parts = set(p.parts)
    if rel_parts & EXCLUDE_PARTS:
        return True
    if p.name.endswith(EXCLUDE_SUFFIX):
        return True
    if p.name == ".env":
        return True
    return False


def main() -> None:
    files: list[Path] = []
    for name in INCLUDE_FILES:
        p = ROOT / name
        if p.exists():
            files.append(p)
    for py in sorted(ROOT.glob("*.py")):
        if py.name.startswith("_") or py.name.endswith("_patch.py"):
            continue
        files.append(py)
    for d in INCLUDE_DIRS:
        base = ROOT / d
        if not base.exists():
            continue
        for p in sorted(base.rglob("*")):
            if p.is_file() and not _should_skip(p.relative_to(ROOT)):
                files.append(p)
    with tarfile.open(OUT, "w:gz") as tar:
        for p in files:
            tar.add(p, arcname=str(p.relative_to(ROOT)).replace("\\", "/"))
    print("packaged files:", len(files), "size MB:", round(OUT.stat().st_size / (1024 * 1024), 2))


if __name__ == "__main__":
    main()
