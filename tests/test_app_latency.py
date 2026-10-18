from __future__ import annotations

import pytest

from clashctl.config import AppConfig
from clashctl.models import Proxies, Proxy
from clashctl.tui.app import ClashCtlApp


class _FakeClash:
    def __init__(self, proxies: Proxies) -> None:
        self._proxies = proxies
        self.urls: list[str] = []

    async def delay(self, proxy: str, test_url: str, timeout_ms: int) -> None:
        self.urls.append(test_url)

    async def proxies(self) -> Proxies:
        return self._proxies


@pytest.mark.parametrize(
    ("group_url", "expected"),
    [
        ("https://cp.cloudflare.com", "https://cp.cloudflare.com"),
        # mihomo Selector at the default URL reports "".
        ("", AppConfig().ui.test_url),
        (None, AppConfig().ui.test_url),
    ],
)
async def test_latency_probe_uses_group_test_url(group_url: str | None, expected: str) -> None:
    proxies = Proxies(
        {
            "G": Proxy.model_validate({"type": "URLTest", "all": ["A", "B"], "testUrl": group_url}),
            "A": Proxy.model_validate({"type": "Shadowsocks"}),
            "B": Proxy.model_validate({"type": "Vmess"}),
        }
    )
    app = ClashCtlApp(AppConfig())
    fake = _FakeClash(proxies)
    app.clash = fake  # type: ignore[assignment]
    app.state.proxies = proxies

    await app._test_group_latency("G")

    assert fake.urls == [expected, expected]
