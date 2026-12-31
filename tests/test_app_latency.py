from __future__ import annotations

import pytest

from clashctl.config import AppConfig
from clashctl.models import Proxies, Proxy
from clashctl.tui.app import ClashCtlApp


class _FakeClash:
    def __init__(self, proxies: Proxies) -> None:
        self._proxies = proxies
        self.urls: list[str] = []
        self.expected: list[str | None] = []

    async def delay(
        self, proxy: str, test_url: str, timeout_ms: int, expected: str | None = None
    ) -> None:
        self.urls.append(test_url)
        self.expected.append(expected)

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
    assert fake.expected == [None, None]


async def test_pinned_selector_probes_all_leaves_with_service_status() -> None:
    proxies = Proxies.model_validate(
        {
            "G": {"type": "Selector", "all": ["AUTO", "A", "B"], "now": "B"},
            "AUTO": {
                "type": "Fallback",
                "all": ["A", "B"],
                "now": "A",
                "testUrl": "https://example.org/test",
                "expectedStatus": "200",
            },
            "A": {"type": "AnyTLS"},
            "B": {"type": "VLESS"},
        }
    )
    app = ClashCtlApp(AppConfig())
    fake = _FakeClash(proxies)
    app.clash = fake  # type: ignore[assignment]
    app.state.proxies = proxies
    await app._test_group_latency("G")
    assert fake.urls == ["https://example.org/test"] * 2
    assert fake.expected == ["200", "200"]
