"""Adapters: everything outside the domain core."""

from .advanced_loader import AdvancedFixtureLoader, flatten_attributes
from .config_loader import ConfigError, load_config
from .fixture_loader import FixtureError, FixtureLoader
from .otel_collector import CollectorError, CollectorPipeline
from .own_telemetry import OwnTelemetry, StageClock
from .sqlite_store import SqliteStore

__all__ = [
    "AdvancedFixtureLoader",
    "CollectorError",
    "CollectorPipeline",
    "ConfigError",
    "FixtureError",
    "FixtureLoader",
    "OwnTelemetry",
    "SqliteStore",
    "StageClock",
    "flatten_attributes",
    "load_config",
]
