"""Tests for build_notifiers() and log_constructed()."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
import structlog.testing

import yas.alerts.notifier_builder as nb
from tests.fakes.notifier import FakeNotifier
from yas.alerts.channels.base import Notifier
from yas.alerts.channels.email import EmailChannel
from yas.alerts.channels.ntfy import NtfyChannel
from yas.alerts.channels.pushover import PushoverChannel
from yas.alerts.notifier_builder import build_notifiers, log_constructed
from yas.config import Settings
from yas.db.models import HouseholdSettings

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_SMTP = {
    "transport": "smtp",
    "host": "127.0.0.1",
    "port": 25,
    "use_tls": False,
    "from_addr": "yas@example.com",
    "to_addrs": ["user@example.com"],
}
_NTFY = {"base_url": "https://ntfy.example.com", "topic": "kids"}


def _settings(**overrides: object) -> Settings:
    """Pushover credentials default to None explicitly, so a YAS_PUSHOVER_* var in
    the developer's environment can't change which channels get built."""
    defaults: dict[str, Any] = {
        "anthropic_api_key": "sk-test",
        "pushover_user_key": None,
        "pushover_app_token": None,
        "ntfy_auth_token": None,
        "smtp_password": None,
        "forwardemail_api_token": None,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _household(**cfg: Any) -> HouseholdSettings:
    return HouseholdSettings(id=1, **cfg)


def _warnings(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [e for e in logs if e["log_level"] == "warning"]


async def _close(notifiers: dict[str, Notifier]) -> None:
    for n in notifiers.values():
        await n.aclose()


@pytest.fixture(autouse=True)
def _reset_last_logged(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """log_constructed() dedups against a module global; start every test fresh."""
    monkeypatch.setattr(nb, "_last_logged_keys", None)
    yield


# ---------------------------------------------------------------------------
# build_notifiers
# ---------------------------------------------------------------------------


def test_no_household_and_no_env_builds_nothing_silently() -> None:
    with structlog.testing.capture_logs() as logs:
        assert build_notifiers(None, _settings()) == {}
    assert logs == []


async def test_no_household_still_builds_pushover_from_env() -> None:
    settings = _settings(pushover_user_key="u-env", pushover_app_token="t-env")
    notifiers = build_notifiers(None, settings)
    assert set(notifiers) == {"pushover"}
    await _close(notifiers)


async def test_pushover_from_env_only_with_null_config() -> None:
    settings = _settings(pushover_user_key="u-env", pushover_app_token="t-env")
    with structlog.testing.capture_logs() as logs:
        notifiers = build_notifiers(_household(pushover_config_json=None), settings)
    assert set(notifiers) == {"pushover"}
    assert isinstance(notifiers["pushover"], PushoverChannel)
    assert _warnings(logs) == []
    await _close(notifiers)


def test_pushover_null_config_and_no_env_builds_nothing_and_does_not_warn() -> None:
    """The common fresh-install case: nothing to build, nothing worth a warning."""
    with structlog.testing.capture_logs() as logs:
        notifiers = build_notifiers(_household(pushover_config_json=None), _settings())
    assert notifiers == {}
    assert logs == []


def test_pushover_saved_config_without_credentials_is_dropped_with_warning() -> None:
    """A saved row the user expects to work, but which can't, is worth a warning."""
    with structlog.testing.capture_logs() as logs:
        notifiers = build_notifiers(_household(pushover_config_json={"devices": []}), _settings())
    assert "pushover" not in notifiers
    [warning] = _warnings(logs)
    assert warning["event"] == "channel.disabled"
    assert warning["channel"] == "pushover"
    assert "user key" in warning["reason"]


@pytest.mark.parametrize(
    ("field", "channel", "bad_config", "reason"),
    [
        pytest.param(
            "smtp_config_json",
            "email",
            {**_SMTP, "transport": "pigeon"},
            "pigeon",
            id="email-unknown-transport",
        ),
        pytest.param(
            "smtp_config_json",
            "email",
            {k: v for k, v in _SMTP.items() if k != "from_addr"},
            "from_addr",
            id="email-missing-field",
        ),
        pytest.param("ntfy_config_json", "ntfy", {"base_url": "https://n"}, "topic", id="ntfy"),
    ],
)
async def test_invalid_config_drops_channel_and_warns(
    field: str, channel: str, bad_config: dict[str, Any], reason: str
) -> None:
    """The constructor raises ValueError; the channel is dropped, the others are
    still built, and a warning names the channel and why."""
    good = {"smtp_config_json": _SMTP, "ntfy_config_json": _NTFY}
    household = _household(**{**good, field: bad_config})
    with structlog.testing.capture_logs() as logs:
        notifiers = build_notifiers(household, _settings())
    assert channel not in notifiers
    assert set(notifiers) == {"email", "ntfy"} - {channel}
    [warning] = _warnings(logs)
    assert warning["event"] == "channel.disabled"
    assert warning["channel"] == channel
    assert reason in warning["reason"]
    await _close(notifiers)


def test_null_email_and_ntfy_configs_are_skipped_silently() -> None:
    household = _household(smtp_config_json=None, ntfy_config_json=None)
    with structlog.testing.capture_logs() as logs:
        notifiers = build_notifiers(household, _settings())
    assert notifiers == {}
    assert logs == []


async def test_valid_email_and_ntfy_configs_are_built() -> None:
    household = _household(smtp_config_json=_SMTP, ntfy_config_json=_NTFY)
    with structlog.testing.capture_logs() as logs:
        notifiers = build_notifiers(household, _settings())
    assert isinstance(notifiers["email"], EmailChannel)
    assert isinstance(notifiers["ntfy"], NtfyChannel)
    assert logs == []
    await _close(notifiers)


# ---------------------------------------------------------------------------
# log_constructed
# ---------------------------------------------------------------------------


def _ns(*names: str) -> dict[str, Notifier]:
    return {n: FakeNotifier(name=n) for n in names}


def test_log_constructed_logs_first_set() -> None:
    with structlog.testing.capture_logs() as logs:
        log_constructed(_ns("pushover", "email"))
    assert logs == [
        {"event": "channels.constructed", "log_level": "info", "channels": ["email", "pushover"]}
    ]


def test_log_constructed_is_silent_while_the_set_is_unchanged() -> None:
    """The delivery loop rebuilds every tick; an unchanged set must not re-log,
    and key order doesn't count as a change."""
    log_constructed(_ns("email", "ntfy"))
    with structlog.testing.capture_logs() as logs:
        log_constructed(_ns("email", "ntfy"))
        log_constructed(_ns("ntfy", "email"))
    assert logs == []


def test_log_constructed_logs_again_when_the_set_changes() -> None:
    log_constructed(_ns("email"))
    with structlog.testing.capture_logs() as logs:
        log_constructed(_ns("email", "ntfy"))
        log_constructed(_ns("email", "ntfy"))
        log_constructed(_ns("ntfy"))
    assert [e["channels"] for e in logs] == [["email", "ntfy"], ["ntfy"]]


def test_log_constructed_warns_once_when_nothing_was_built() -> None:
    with structlog.testing.capture_logs() as logs:
        log_constructed({})
        log_constructed({})
    assert [(e["event"], e["log_level"]) for e in logs] == [
        ("channels.none_constructed", "warning")
    ]


def test_log_constructed_warns_when_every_channel_goes_away() -> None:
    log_constructed(_ns("email"))
    with structlog.testing.capture_logs() as logs:
        log_constructed({})
    assert [e["event"] for e in logs] == ["channels.none_constructed"]
