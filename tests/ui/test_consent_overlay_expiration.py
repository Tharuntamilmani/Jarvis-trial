"""UI tests for ConsentOverlay expiration countdown and fail-closed approval."""

from __future__ import annotations

from PySide6.QtWidgets import QApplication

from jarvis.desktop.viewmodels.chat_models import ConsentRequest
from jarvis.desktop.views.consent_overlay import ConsentOverlay


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _request(*, expires_at: float, ttl_seconds: float = 30.0) -> ConsentRequest:
    return ConsentRequest(
        request_id="req-ui-1",
        provider="groq",
        model="llama-3.3-70b-versatile",
        reason="Local model unavailable",
        system_prompt="You are JARVIS.",
        user_message="Hello",
        scope="system prompt + current user message only (2 messages)",
        fingerprint="a" * 64,
        expires_at=expires_at,
        ttl_seconds=ttl_seconds,
        one_time=True,
    )


def test_consent_overlay_countdown_displays_usage_and_disables_on_expiry() -> None:
    _app()
    now = [1000.0]
    overlay = ConsentOverlay(clock=lambda: now[0])
    approved: list[tuple[str, str]] = []
    denied: list[str] = []
    overlay.approved.connect(lambda rid, fp: approved.append((rid, fp)))
    overlay.denied.connect(denied.append)

    overlay.show_request(_request(expires_at=1030.0, ttl_seconds=30.0))
    assert overlay.approve_button.isEnabled() is True
    assert "One-time" in overlay._usage.text()  # noqa: SLF001
    assert "30s" in overlay._expiration.text()  # noqa: SLF001
    assert overlay._countdown_timer.isActive() is True  # noqa: SLF001

    # Advance clock halfway
    now[0] = 1015.0
    overlay._refresh_countdown()  # noqa: SLF001
    assert "15s" in overlay._expiration.text()  # noqa: SLF001
    assert overlay.approve_button.isEnabled() is True

    # Reach expiration
    now[0] = 1030.0
    overlay._refresh_countdown()  # noqa: SLF001
    assert overlay.approve_button.isEnabled() is False
    assert "Expired" in overlay._expiration.text()  # noqa: SLF001
    assert overlay._countdown_timer.isActive() is False  # noqa: SLF001
    assert approved == []

    overlay.close()


def test_consent_overlay_rejects_approve_click_if_expired_between_display_and_click() -> (
    None
):
    _app()
    now = [1000.0]
    overlay = ConsentOverlay(clock=lambda: now[0])
    approved: list[tuple[str, str]] = []
    denied: list[str] = []
    overlay.approved.connect(lambda rid, fp: approved.append((rid, fp)))
    overlay.denied.connect(denied.append)

    overlay.show_request(_request(expires_at=1010.0, ttl_seconds=10.0))
    assert overlay.approve_button.isEnabled() is True

    # Clock jumps past expiration before timer tick, user clicks Approve
    now[0] = 1010.5
    overlay._approve()  # noqa: SLF001

    assert approved == []
    assert denied == ["req-ui-1"]
    assert overlay._countdown_timer.isActive() is False  # noqa: SLF001
    overlay.close()


def test_consent_overlay_stops_timer_on_hide_and_close() -> None:
    _app()
    now = [1000.0]
    overlay = ConsentOverlay(clock=lambda: now[0])
    overlay.show_request(_request(expires_at=1030.0, ttl_seconds=30.0))
    assert overlay._countdown_timer.isActive() is True  # noqa: SLF001

    overlay.hide_request()
    assert overlay._countdown_timer.isActive() is False  # noqa: SLF001

    overlay.show_request(_request(expires_at=1030.0, ttl_seconds=30.0))
    assert overlay._countdown_timer.isActive() is True  # noqa: SLF001
    overlay.close()
    assert overlay._countdown_timer.isActive() is False  # noqa: SLF001


def test_consent_overlay_uses_monotonic_deadline_immune_to_wall_clock_rollback() -> (
    None
):
    _app()
    wall_now = [1_700_000_000.0]
    mono_now = [500.0]
    overlay = ConsentOverlay(
        clock=lambda: wall_now[0],
        monotonic_clock=lambda: mono_now[0],
    )
    approved: list[tuple[str, str]] = []
    denied: list[str] = []
    overlay.approved.connect(lambda rid, fp: approved.append((rid, fp)))
    overlay.denied.connect(denied.append)

    req = ConsentRequest(
        request_id="req-ui-mono",
        provider="groq",
        model="llama-3.3-70b-versatile",
        reason="Local model unavailable",
        system_prompt="You are JARVIS.",
        user_message="Hello",
        scope="system prompt + current message",
        fingerprint="b" * 64,
        expires_at=1_700_000_030.0,
        ttl_seconds=30.0,
        one_time=True,
        monotonic_deadline=530.0,
    )
    overlay.show_request(req)
    assert "30s" in overlay._expiration.text()  # noqa: SLF001

    # Wall clock moves backwards 1 hour, monotonic advances 31s -> MUST expire & disable
    wall_now[0] -= 3600.0
    mono_now[0] = 531.0
    overlay._refresh_countdown()  # noqa: SLF001
    assert overlay.approve_button.isEnabled() is False
    assert "Expired" in overlay._expiration.text()  # noqa: SLF001

    overlay._approve()  # noqa: SLF001
    assert approved == []
    assert denied == ["req-ui-mono"]
    overlay.close()
