"""Tests for run_worker(): which loops start, startup seeding, and cleanup.

Every loop is replaced with a recorder that returns at once, so the TaskGroup
finishes on its own: nothing sleeps and nothing touches the network.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import pytest
import structlog.testing
from sqlalchemy.ext.asyncio import AsyncEngine

import yas.worker.runner as runner_mod
from tests.fakes.geocoder import FakeGeocoder
from tests.fakes.llm import FakeLLMClient
from yas.config import Settings
from yas.db.models import HouseholdSettings
from yas.worker.runner import _build_notifiers, run_worker

_LOOPS = (
    "_heartbeat_loop",
    "crawl_scheduler_loop",
    "daily_sweep_loop",
    "geocode_enricher_loop",
    "alert_delivery_loop",
    "daily_digest_loop",
    "daily_detector_loop",
)
_ALERT_LOOPS = {"alert_delivery_loop", "daily_digest_loop", "daily_detector_loop"}


def _settings(**overrides: Any) -> Settings:
    defaults: dict[str, Any] = {"anthropic_api_key": "sk-test"}
    defaults.update(overrides)
    return Settings(**defaults)


@dataclass
class _Closable:
    """Stands in for a resource the runner may own (fetcher, geocoder)."""

    closed: int = 0

    async def aclose(self) -> None:
        self.closed += 1


@dataclass
class _Harness:
    started: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = field(default_factory=dict)
    seeded: int = 0
    built: dict[str, Any] = field(default_factory=dict)
    fail: str | None = None

    @property
    def names(self) -> set[str]:
        return set(self.started)


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> _Harness:
    h = _Harness()

    def recorder(name: str) -> Callable[..., Any]:
        async def loop(*args: Any, **kwargs: Any) -> None:
            h.started[name] = (args, kwargs)
            if h.fail == name:
                raise RuntimeError(f"{name} exploded")

        return loop

    for name in _LOOPS:
        monkeypatch.setattr(runner_mod, name, recorder(name))

    async def seed(session: Any) -> None:
        h.seeded += 1

    monkeypatch.setattr(runner_mod, "seed_default_routing", seed)

    def factory(kind: str, make: Callable[[], Any]) -> Callable[..., Any]:
        def build(*_: Any, **__: Any) -> Any:
            h.built[kind] = make()
            return h.built[kind]

        return build

    monkeypatch.setattr(runner_mod, "DefaultFetcher", factory("fetcher", _Closable))
    monkeypatch.setattr(runner_mod, "NominatimClient", factory("geocoder", _Closable))
    monkeypatch.setattr(runner_mod, "AnthropicClient", factory("llm", FakeLLMClient))
    return h


# ---------------------------------------------------------------------------
# Which loops start
# ---------------------------------------------------------------------------


async def test_all_flags_on_starts_every_loop(engine: AsyncEngine, harness: _Harness) -> None:
    await run_worker(engine, _settings())
    assert harness.names == set(_LOOPS)


async def test_all_flags_off_starts_only_the_heartbeat(
    engine: AsyncEngine, harness: _Harness
) -> None:
    settings = _settings(
        crawl_scheduler_enabled=False,
        sweep_enabled=False,
        geocode_enabled=False,
        alerts_enabled=False,
    )
    await run_worker(engine, settings)
    assert harness.names == {"_heartbeat_loop"}


@pytest.mark.parametrize(
    ("flag", "gated"),
    [
        pytest.param("crawl_scheduler_enabled", {"crawl_scheduler_loop"}, id="crawl"),
        pytest.param("sweep_enabled", {"daily_sweep_loop"}, id="sweep"),
        pytest.param("geocode_enabled", {"geocode_enricher_loop"}, id="geocode"),
        pytest.param("alerts_enabled", _ALERT_LOOPS, id="alerts"),
    ],
)
async def test_each_flag_gates_only_its_own_loops(
    engine: AsyncEngine, harness: _Harness, flag: str, gated: set[str]
) -> None:
    await run_worker(engine, _settings(**{flag: False}))
    assert harness.names == set(_LOOPS) - gated


async def test_loops_receive_the_injected_dependencies(
    engine: AsyncEngine, harness: _Harness
) -> None:
    fetcher, llm, geocoder = _Closable(), FakeLLMClient(), FakeGeocoder()
    settings = _settings()
    await run_worker(engine, settings, fetcher=fetcher, llm=llm, geocoder=geocoder)

    _, crawl_kw = harness.started["crawl_scheduler_loop"]
    assert crawl_kw == {"engine": engine, "settings": settings, "fetcher": fetcher, "llm": llm}
    _, geo_kw = harness.started["geocode_enricher_loop"]
    assert geo_kw["geocoder"] is geocoder
    digest_args, _ = harness.started["daily_digest_loop"]
    assert digest_args == (engine, settings, llm)
    assert harness.built == {}


async def test_builds_its_own_dependencies_when_none_are_injected(
    engine: AsyncEngine, harness: _Harness
) -> None:
    await run_worker(engine, _settings())
    _, crawl_kw = harness.started["crawl_scheduler_loop"]
    assert crawl_kw["fetcher"] is harness.built["fetcher"]
    assert crawl_kw["llm"] is harness.built["llm"]
    _, geo_kw = harness.started["geocode_enricher_loop"]
    assert geo_kw["geocoder"] is harness.built["geocoder"]


# ---------------------------------------------------------------------------
# Routing seed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("alerts_enabled", "seeded"), [(True, 1), (False, 0)])
async def test_seeds_routing_only_when_alerts_are_enabled(
    engine: AsyncEngine, harness: _Harness, alerts_enabled: bool, seeded: int
) -> None:
    await run_worker(engine, _settings(alerts_enabled=alerts_enabled))
    assert harness.seeded == seeded


# ---------------------------------------------------------------------------
# Cleanup
# ---------------------------------------------------------------------------


async def test_closes_the_fetcher_and_geocoder_it_owns(
    engine: AsyncEngine, harness: _Harness
) -> None:
    await run_worker(engine, _settings())
    assert harness.built["fetcher"].closed == 1
    assert harness.built["geocoder"].closed == 1


async def test_closes_owned_resources_when_a_loop_fails(
    engine: AsyncEngine, harness: _Harness
) -> None:
    harness.fail = "daily_sweep_loop"
    with pytest.raises(ExceptionGroup) as info:
        await run_worker(engine, _settings())
    assert info.group_contains(RuntimeError, match="daily_sweep_loop exploded")
    assert harness.built["fetcher"].closed == 1
    assert harness.built["geocoder"].closed == 1


async def test_leaves_injected_resources_open(engine: AsyncEngine, harness: _Harness) -> None:
    """The caller (`all` mode shares them with the API) owns what it passed in."""
    fetcher, geocoder = _Closable(), _Closable()
    await run_worker(engine, _settings(), fetcher=fetcher, llm=FakeLLMClient(), geocoder=geocoder)
    assert fetcher.closed == 0
    assert geocoder.closed == 0


async def test_owned_geocoder_without_aclose_is_tolerated(
    engine: AsyncEngine, harness: _Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runner_mod, "NominatimClient", lambda **_: FakeGeocoder())
    await run_worker(engine, _settings())
    assert harness.built["fetcher"].closed == 1


async def test_logs_start_and_stop(engine: AsyncEngine, harness: _Harness) -> None:
    with structlog.testing.capture_logs() as logs:
        await run_worker(engine, _settings())
    events = [e["event"] for e in logs]
    assert events[0] == "worker.start"
    assert events[-1] == "worker.stop"


# ---------------------------------------------------------------------------
# _build_notifiers shim
# ---------------------------------------------------------------------------


async def test_build_notifiers_shim_delegates_and_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    import yas.alerts.notifier_builder as nb

    monkeypatch.setattr(nb, "_last_logged_keys", None)
    household = HouseholdSettings(
        id=1, ntfy_config_json={"base_url": "https://ntfy.example.com", "topic": "t"}
    )
    with structlog.testing.capture_logs() as logs:
        notifiers = _build_notifiers(household, _settings(pushover_user_key=None))
    assert set(notifiers) == {"ntfy"}
    assert [e["event"] for e in logs] == ["channels.constructed"]
    for n in notifiers.values():
        await n.aclose()
