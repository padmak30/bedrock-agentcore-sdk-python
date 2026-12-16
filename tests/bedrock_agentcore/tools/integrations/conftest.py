import pytest

from bedrock_agentcore.tools.integrations.playwright import browser as browser_module
from bedrock_agentcore.tools.integrations.playwright.browser import PlaywrightBrowser

from .fakes import FakeEnv


@pytest.fixture
def fake(monkeypatch):
    env = FakeEnv()
    monkeypatch.setattr(browser_module, "_playwright_api", lambda: env.api)
    monkeypatch.setattr(browser_module, "BrowserClient", env.client_factory)
    return env


@pytest.fixture
def driver(fake, tmp_path):
    driver = PlaywrightBrowser("us-west-2", screenshot_dir=tmp_path / "shots")
    yield driver
    driver.close()
