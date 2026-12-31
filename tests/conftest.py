"""
Shared pytest configuration.

Tests are offline by default and never write to the real home directory.
Two groups are opt-in:

- ``@pytest.mark.network`` talks to the IRS or ProPublica. Run with
  ``pytest --run-network``.
- Tests that take the ``real_return_paths`` fixture read real IRS e-file XML
  from folders named in ``NONPROFIT_NETWORKS_RETURNS_DIRS`` (separated by
  ``os.pathsep``). They are skipped when the variable is unset.
"""

import os
from pathlib import Path

import pytest

from nonprofit_networks import propublica_sdk


def pytest_addoption(parser):
    parser.addoption(
        "--run-network",
        action="store_true",
        default=False,
        help="run tests that talk to the IRS or ProPublica",
    )


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "network: needs the IRS or ProPublica (use --run-network)"
    )


def pytest_collection_modifyitems(config, items):
    if config.getoption("--run-network"):
        return
    skip = pytest.mark.skip(reason="needs the network; run with --run-network")
    for item in items:
        if "network" in item.keywords:
            item.add_marker(skip)


@pytest.fixture(autouse=True)
def _no_home_cache(tmp_path, monkeypatch):
    """A client built without cache_directory must not write under ~."""
    monkeypatch.setattr(
        propublica_sdk, "_DEFAULT_CONFIG_PATH", str(tmp_path / "default-cache")
    )


@pytest.fixture(scope="session")
def real_return_paths() -> list[Path]:
    """Every *.xml under the folders in NONPROFIT_NETWORKS_RETURNS_DIRS."""
    dirs = [
        d
        for d in os.environ.get("NONPROFIT_NETWORKS_RETURNS_DIRS", "").split(os.pathsep)
        if d
    ]
    if not dirs:
        pytest.skip("set NONPROFIT_NETWORKS_RETURNS_DIRS to folders of IRS e-file XML")
    paths = sorted({p for d in dirs for p in Path(d).rglob("*.xml")})
    if not paths:
        pytest.skip("no *.xml under NONPROFIT_NETWORKS_RETURNS_DIRS")
    return paths
