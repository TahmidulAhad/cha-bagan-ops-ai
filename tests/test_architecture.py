"""Architecture test — the hexagonal boundary (Section 19).

The domain core (app/core) must import NO framework, database, HTTP,
LLM or telemetry library. If a core module ever imports one, the build
fails here. Checked by reading the import statements, not by running
the code, so the test stays honest even if the import would succeed.
"""

from __future__ import annotations

import ast
from pathlib import Path

BANNED_TOP_LEVEL = {
    "fastapi",
    "uvicorn",
    "sqlalchemy",
    "yaml",
    "httpx",
    "requests",
    "sqlite3",
    "openai",
    "anthropic",
    "opentelemetry",
    "pydantic",
    "starlette",
}


def _imports_of(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.add(node.module.split(".")[0])
    return names


def test_core_imports_no_framework_or_adapter_library(project_root):
    core_dir = project_root / "app" / "core"
    core_files = sorted(core_dir.glob("*.py"))
    assert core_files, "no core modules found"
    violations = {}
    for path in core_files:
        banned = _imports_of(path) & BANNED_TOP_LEVEL
        # Intra-core imports (app.core.*) resolve to "app" — allowed.
        if banned:
            violations[path.name] = sorted(banned)
    assert not violations, f"core modules import banned libraries: {violations}"


def test_core_does_not_import_adapters_or_api(project_root):
    """The core must not reach out to adapters or the API layer either —
    the dependency arrow points inward only."""
    core_dir = project_root / "app" / "core"
    for path in sorted(core_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("app.adapters"), path.name
                assert not node.module.startswith("app.api"), path.name
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("app.adapters"), path.name
                    assert not alias.name.startswith("app.api"), path.name
