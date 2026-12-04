"""Shared fixtures for the Phase 1 test suite.

All tests read the REAL copied fixtures (fixtures/) and the REAL
config.yaml — no hand-made scenario data for the scenario tests, so a
test can only pass when the code computes the right numbers from the
actual fixture files.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app.adapters import FixtureLoader, SqliteStore, load_config  # noqa: E402


@pytest.fixture(scope="session")
def project_root() -> Path:
    return PROJECT_ROOT


@pytest.fixture(scope="session")
def config(project_root):
    return load_config(project_root / "config.yaml")


@pytest.fixture(scope="session")
def fixtures(project_root):
    return FixtureLoader(project_root / "fixtures")


@pytest.fixture(scope="session")
def advanced(project_root):
    from app.adapters import AdvancedFixtureLoader

    return AdvancedFixtureLoader(project_root / "fixtures" / "advanced")


@pytest.fixture()
def store(tmp_path):
    db = SqliteStore(tmp_path / "test.db")
    yield db
    db.close()


def load_into_store(store, fixtures, scenario_id: str) -> dict:
    """Load one fixture into the store and return its computed SLI dict."""
    from app.core import compute_sli

    fixture = fixtures.load_scenario(scenario_id)
    store.load_observations(
        scenario_id, fixture["title"], fixture["file"], fixture["observations"]
    )
    return fixture
