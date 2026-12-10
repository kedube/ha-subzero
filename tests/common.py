"""Home Assistant's test helpers, from the package that matches its version."""

from yarl import URL

try:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        async_capture_events,
        async_fire_time_changed,
    )
except ImportError:  # Home Assistant before 2026.11
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        async_capture_events,
        async_fire_time_changed,
    )

__all__ = [
    "MockConfigEntry",
    "allow_signalr_server",
    "async_capture_events",
    "async_fire_time_changed",
]


def allow_signalr_server(monkeypatch, origin: str | URL) -> None:
    """Take a local test server for Sub-Zero's live-update service, instead of Azure's."""
    monkeypatch.setattr(
        "custom_components.subzero.api.is_signalr_endpoint",
        lambda url: URL(url).origin() == URL(origin),
    )
