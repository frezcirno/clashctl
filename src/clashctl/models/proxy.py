from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from pydantic import Field, RootModel, field_validator

from clashctl.models.base import ClashModel
from clashctl.models.enums import ProxyType


class History(ClashModel):
    time: datetime
    delay: int


class ProbeResult(ClashModel):
    alive: bool = True
    history: Optional[List[History]] = None


class Proxy(ClashModel):
    proxy_type: ProxyType = Field(alias="type")
    history: List[History] = Field(default_factory=list)
    udp: Optional[bool] = None
    all: Optional[List[str]] = None
    now: Optional[str] = None
    # mihomo groups report their configured health-check `url` here. A
    # Selector left at mihomo's default URL sends "" instead.
    test_url: Optional[str] = None
    expected_status: Optional[str] = Field(default=None, coerce_numbers_to_str=True)
    extra: Optional[Dict[str, ProbeResult]] = None

    @field_validator("proxy_type", mode="before")
    @classmethod
    def _coerce_proxy_type(cls, v: Any) -> Any:
        # Pydantic's JSON-fastpath skips Enum._missing_; route through it.
        return ProxyType(v) if isinstance(v, str) else v

    @field_validator("history", mode="before")
    @classmethod
    def _coerce_history(cls, v: Any) -> Any:
        return [] if v is None else v

    @property
    def latest_delay(self) -> Optional[int]:
        if not self.history:
            return None
        return self.history[-1].delay

    def delay_for(self, url: Optional[str]) -> Optional[int]:
        """A shared node can pass one service's check and fail another's."""
        if not url or self.extra is None:
            return self.latest_delay
        result = self.extra.get(url)
        if result is None or not result.history:
            return None
        return result.history[-1].delay if result.alive else 0


class Proxies(RootModel[Dict[str, Proxy]]):
    """Wrapper for `GET /proxies` response: `{"proxies": {...}}`."""

    root: Dict[str, Proxy] = Field(default_factory=dict)

    def __getitem__(self, name: str) -> Proxy:
        return self.root[name]

    def __contains__(self, name: object) -> bool:
        return name in self.root

    def __iter__(self) -> Iterator[Tuple[str, Proxy]]:  # type: ignore[override]
        return iter(self.root.items())

    def __len__(self) -> int:
        return len(self.root)

    def items(self) -> Iterator[Tuple[str, Proxy]]:
        return iter(self.root.items())

    def get(self, name: str) -> Optional[Proxy]:
        return self.root.get(name)

    def auto_fallback(self, group: Proxy) -> Optional[Proxy]:
        """Recognize selectors whose first member checks the same concrete nodes."""
        if not group.proxy_type.is_selector() or not group.all:
            return None
        auto = self.get(group.all[0])
        if (
            auto
            and auto.proxy_type is ProxyType.Fallback
            and auto.all
            and auto.all == group.all[1:]
        ):
            return auto
        return None

    def groups(self) -> Iterator[Tuple[str, Proxy]]:
        for n, p in self.root.items():
            if p.proxy_type.is_group():
                yield n, p

    def normal(self) -> Iterator[Tuple[str, Proxy]]:
        for n, p in self.root.items():
            if p.proxy_type.is_normal():
                yield n, p

    def built_ins(self) -> Iterator[Tuple[str, Proxy]]:
        for n, p in self.root.items():
            if p.proxy_type.is_built_in():
                yield n, p

    def selectors(self) -> Iterator[Tuple[str, Proxy]]:
        for n, p in self.root.items():
            if p.proxy_type.is_selector():
                yield n, p


class ProxiesEnvelope(ClashModel):
    """The actual `/proxies` envelope; we usually unwrap it."""

    proxies: Dict[str, Proxy]


class Delay(ClashModel):
    delay: int
