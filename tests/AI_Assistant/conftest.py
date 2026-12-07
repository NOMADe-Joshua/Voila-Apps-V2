"""Fixtures for AI_Assistant's tests: never reach NOMAD or the KI-Toolbox."""

from pathlib import Path

import pytest

MODULES = [
    "data_manager",
    "plot_manager",
    "query_manager",
    "llm_backends",
    "gui_components",
    "app",
]
FIXTURE_PATH = Path(__file__).parent / "fixtures" / "demo_batch.json"


@pytest.fixture(scope="module")
def mods(app_loader):
    return app_loader("AI_Assistant", MODULES)


@pytest.fixture
def demo(mods):
    """The demo batch, loaded the way the app's demo button loads it."""
    return mods["data_manager"].DataManager().load_offline(FIXTURE_PATH)


@pytest.fixture(autouse=True)
def _no_configured_keys(monkeypatch):
    """Tests decide themselves which API key and endpoint are configured."""
    for name in ("PEROTF_KIT_TOOLBOX_API_KEY", "PEROTF_KIT_TOOLBOX_URL"):
        monkeypatch.delenv(name, raising=False)
