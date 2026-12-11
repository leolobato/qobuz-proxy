"""How the DLNA poll loop reads a renderer that stopped or never got audio.

Covers GitHub #33 follow-ups: another controller stopping the renderer must not
look like a natural track end (the queue auto-advanced and took the renderer
back), and a track the proxy could not stream must be skipped even when the
renderer keeps reporting PLAYING.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest

from qobuz_proxy.backends.dlna.backend import (
    NEAR_END_POLL_INTERVAL_SECONDS,
    STATE_POLL_INTERVAL_SECONDS,
    STATE_UNREADABLE_LIMIT_SECONDS,
    DLNABackend,
)
from qobuz_proxy.backends.dlna.client import DLNAClient
from qobuz_proxy.backends.types import BackendTrackMetadata, PlaybackState

QOBUZ_URI = "http://proxy:7120/audio/123.flac"


@pytest.fixture
def backend():
    backend = DLNABackend("192.0.2.1", name="Kitchen")
    backend._current_proxy_url = QOBUZ_URI
    backend._state = PlaybackState.PLAYING
    backend._duration_ms = 200_000
    backend._playback_started_at = 0.0  # well past the start grace period
    client = AsyncMock(spec=DLNAClient)
    client.get_media_info.return_value = QOBUZ_URI
    client.get_transport_info.return_value = "STOPPED"
    client.get_position_info.return_value = 0
    backend._client = client
    backend.ended = MagicMock()
    backend.interrupted = MagicMock()
    backend.on_track_ended(backend.ended)
    backend.on_playback_interrupted(backend.interrupted)
    return backend


async def poll(backend, monkeypatch, times: int = 1) -> None:
    backend._is_connected = True
    ticks = 0

    async def tick(_):
        nonlocal ticks
        ticks += 1
        if ticks > times:
            backend._is_connected = False

    monkeypatch.setattr("qobuz_proxy.backends.dlna.backend.asyncio.sleep", tick)
    await backend._poll_state_loop()


async def test_stop_mid_track_is_not_a_track_end(backend, monkeypatch):
    backend._furthest_position_ms = 20_000
    await poll(backend, monkeypatch)
    backend.ended.assert_not_called()
    backend.interrupted.assert_called_once_with(20_000)


async def test_position_read_after_the_stop_does_not_hide_an_early_stop(backend, monkeypatch):
    """The player's monitor reads RelTime 0 right after a foreign Stop."""
    backend._furthest_position_ms = 20_000
    await backend.get_position()  # renderer now reports 0:00:00
    assert backend._position_ms == 0
    await poll(backend, monkeypatch)
    backend.interrupted.assert_called_once_with(20_000)
    backend.ended.assert_not_called()


async def test_stop_near_the_end_is_a_track_end(backend, monkeypatch):
    backend._furthest_position_ms = 198_000
    await poll(backend, monkeypatch)
    backend.ended.assert_called_once()
    backend.interrupted.assert_not_called()


async def test_stop_without_a_known_position_is_a_track_end(backend, monkeypatch):
    """Renderers that never report a position must keep advancing."""
    backend._furthest_position_ms = 0
    await poll(backend, monkeypatch)
    backend.ended.assert_called_once()


async def test_failed_state_read_is_not_a_stop(backend, monkeypatch):
    """GitHub #51: a SOAP timeout or Wi-Fi blip near the end of a track was read
    as STOPPED and advanced the queue while the renderer kept playing."""
    backend._furthest_position_ms = 199_000  # close enough to the end to count
    backend._client.get_transport_info.return_value = None
    await poll(backend, monkeypatch, times=3)
    backend.ended.assert_not_called()
    backend.interrupted.assert_not_called()
    assert backend._state == PlaybackState.PLAYING
    assert await backend.get_state() == PlaybackState.PLAYING


async def test_real_stop_after_failed_reads_still_ends_track(backend, monkeypatch):
    backend._furthest_position_ms = 199_000
    backend._client.get_transport_info.side_effect = [None, "STOPPED"]
    await poll(backend, monkeypatch, times=2)
    backend.ended.assert_called_once()


async def poll_offline(backend, monkeypatch, times: int, seconds_per_poll: float) -> None:
    """Poll while a clock advances, like reads that each time out on a dead renderer."""
    clock = [1000.0]
    monkeypatch.setattr("qobuz_proxy.backends.dlna.backend.time.monotonic", lambda: clock[0])
    backend._is_connected = True
    ticks = 0

    async def tick(_):
        nonlocal ticks
        ticks += 1
        clock[0] += seconds_per_poll
        if ticks > times:
            backend._is_connected = False

    monkeypatch.setattr("qobuz_proxy.backends.dlna.backend.asyncio.sleep", tick)
    await backend._poll_state_loop()


def go_offline(backend) -> None:
    backend._client.get_transport_info.return_value = None
    backend._client.get_media_info.return_value = None
    backend._client.get_track_uri.return_value = None
    backend._client.get_position_info.return_value = None


async def test_renderer_that_stays_unreachable_interrupts_playback(backend, monkeypatch):
    """A renderer switched off mid-track must not look like it plays forever."""
    backend._furthest_position_ms = 20_000
    go_offline(backend)
    await poll_offline(
        backend, monkeypatch, times=4, seconds_per_poll=STATE_UNREADABLE_LIMIT_SECONDS / 2
    )
    backend.interrupted.assert_called_once_with(20_000)
    backend.ended.assert_not_called()
    assert backend._state == PlaybackState.STOPPED
    assert await backend.get_state() == PlaybackState.STOPPED


async def test_short_outage_keeps_playing(backend, monkeypatch):
    backend._furthest_position_ms = 20_000
    go_offline(backend)
    await poll_offline(backend, monkeypatch, times=2, seconds_per_poll=STATE_POLL_INTERVAL_SECONDS)
    backend.interrupted.assert_not_called()
    assert backend._state == PlaybackState.PLAYING


async def test_renderer_back_after_outage_does_not_end_the_track(backend, monkeypatch):
    """Once given up on, the renderer's own stop of that URL is not a track end."""
    backend._furthest_position_ms = 199_000
    go_offline(backend)
    backend._client.get_transport_info.side_effect = [None, None, None, "PLAYING", "STOPPED"]
    await poll_offline(
        backend, monkeypatch, times=5, seconds_per_poll=STATE_UNREADABLE_LIMIT_SECONDS / 2
    )
    backend.interrupted.assert_called_once_with(199_000)
    backend.ended.assert_not_called()


async def test_earlier_outage_does_not_count_against_a_new_track(backend, monkeypatch):
    """An outage timestamp left from before must not turn one blip into a stop."""
    backend._state_unreadable_since = -10_000.0  # long ago, never cleared
    backend._client.set_av_transport_uri.return_value = True
    backend._client.play.return_value = True
    metadata = BackendTrackMetadata(track_id="456", title="Next", artist="Artist")
    await backend.play("http://proxy:7120/audio/456.flac", metadata)
    backend._playback_started_at = 0.0
    backend._client.get_media_info.return_value = backend._current_proxy_url
    backend._client.get_transport_info.return_value = None
    await poll_offline(backend, monkeypatch, times=1, seconds_per_poll=STATE_POLL_INTERVAL_SECONDS)
    backend.interrupted.assert_not_called()
    assert backend._state == PlaybackState.PLAYING


async def test_paused_renderer_that_stays_unreachable_reads_as_stopped(backend, monkeypatch):
    backend._state = PlaybackState.PAUSED
    go_offline(backend)
    await poll_offline(
        backend, monkeypatch, times=4, seconds_per_poll=STATE_UNREADABLE_LIMIT_SECONDS / 2
    )
    backend.interrupted.assert_not_called()
    backend.ended.assert_not_called()
    assert await backend.get_state() == PlaybackState.STOPPED


async def test_undeliverable_track_is_skipped_while_state_is_unreadable(backend, monkeypatch):
    """The #33 skip does not need the transport state, so a silent renderer gets it too."""
    backend._client.get_transport_info.return_value = None
    backend._on_delivery_failure("123", True)
    await poll(backend, monkeypatch, times=3)
    backend.ended.assert_called_once()
    backend.interrupted.assert_not_called()


async def test_stream_cut_short_by_the_proxy_still_advances(backend, monkeypatch):
    backend._furthest_position_ms = 20_000
    backend._on_delivery_failure("123", False)
    await poll(backend, monkeypatch)
    backend.ended.assert_called_once()
    backend.interrupted.assert_not_called()


@pytest.mark.parametrize("transport", ["PLAYING", "TRANSITIONING", "STOPPED"])
async def test_undeliverable_track_is_skipped_once(backend, monkeypatch, transport):
    """GitHub #33: the CDN could not serve the first bytes and the renderer sat
    in PLAYING with no audio; the proxy never moved on."""
    backend._client.get_transport_info.return_value = transport
    backend._on_delivery_failure("123", True)
    await poll(backend, monkeypatch, times=3)
    backend.ended.assert_called_once()
    backend.interrupted.assert_not_called()


async def test_failed_stream_ends_the_track_once(backend, monkeypatch):
    """GitHub #52: after the skip, the renderer reported PLAYING and then STOPPED
    for the same URL, and that stop was taken for a second track end."""
    backend._furthest_position_ms = 199_000
    backend._on_delivery_failure("123", True)
    backend._client.get_transport_info.side_effect = ["PLAYING", "PLAYING", "STOPPED", "STOPPED"]
    await poll(backend, monkeypatch, times=4)
    backend.ended.assert_called_once()
    backend.interrupted.assert_not_called()


async def test_track_played_again_can_end_again(backend, monkeypatch):
    backend._furthest_position_ms = 199_000
    await poll(backend, monkeypatch)
    backend.ended.assert_called_once()

    # The same track is played again (same proxy URL) and ends again.
    proxy = MagicMock()
    proxy.register_track.return_value = QOBUZ_URI
    backend._proxy_server = proxy
    backend._client.set_av_transport_uri.return_value = True
    backend._client.play.return_value = True
    meta = MagicMock(track_id="123", duration_ms=200_000, title="t", artist="a")
    meta.album = "b"
    meta.artwork_url = ""
    meta.sample_rate = 44100
    meta.bit_depth = 16
    await backend._play("https://cdn/123", meta)
    backend._playback_started_at = 0.0  # past the start grace period
    backend._furthest_position_ms = 199_000
    await poll(backend, monkeypatch)
    assert backend.ended.call_count == 2


async def test_failure_of_another_url_is_ignored(backend, monkeypatch):
    backend._client.get_transport_info.return_value = "PLAYING"
    backend._on_delivery_failure("456_2", True)
    await poll(backend, monkeypatch)
    backend.ended.assert_not_called()


async def test_new_play_forgets_an_earlier_failure_of_the_same_track(backend):
    backend._on_delivery_failure("123", True)
    proxy = MagicMock()
    proxy.register_track.return_value = QOBUZ_URI
    backend._proxy_server = proxy
    backend._client.set_av_transport_uri.return_value = True
    backend._client.play.return_value = True
    meta = MagicMock(track_id="123", duration_ms=200_000, title="t", artist="a")
    meta.album = "b"
    meta.artwork_url = ""
    meta.sample_rate = 44100
    meta.bit_depth = 16
    await backend._play("https://cdn/123", meta)
    assert "123" not in backend._delivery_failures


def test_poll_is_fast_only_near_the_end_of_a_playing_track(backend):
    """The natural end is noticed sooner by polling faster in the last seconds."""
    backend._duration_ms = 200_000
    backend._furthest_position_ms = 100_000
    assert backend._next_poll_delay() == STATE_POLL_INTERVAL_SECONDS

    backend._furthest_position_ms = 195_000
    assert backend._next_poll_delay() == NEAR_END_POLL_INTERVAL_SECONDS

    backend._state = PlaybackState.PAUSED
    assert backend._next_poll_delay() == STATE_POLL_INTERVAL_SECONDS

    backend._state = PlaybackState.PLAYING
    backend._duration_ms = 0  # unknown duration: keep the normal interval
    assert backend._next_poll_delay() == STATE_POLL_INTERVAL_SECONDS


async def test_transitioning_then_stopped_at_the_end_is_a_track_end(backend, monkeypatch):
    """Renderers often pass through TRANSITIONING as a track ends. Fast polling
    near the end catches it; the STOPPED that follows must still advance."""
    backend._furthest_position_ms = 198_000
    backend._client.get_transport_info.side_effect = ["TRANSITIONING", "STOPPED", "STOPPED"]
    await poll(backend, monkeypatch, times=3)
    backend.ended.assert_called_once()
    backend.interrupted.assert_not_called()


async def test_stop_in_grace_period_keeps_the_armed_next_track(backend, monkeypatch):
    """A short track can report STOPPED right after it starts while the next
    track is already armed. The grace period must not drop that next track, or
    the renderer moving on to it looks like another controller."""
    import time

    backend._playback_started_at = time.monotonic()
    backend._next_track_proxy_url = "http://proxy:7120/audio/456.flac"
    await poll(backend, monkeypatch)
    assert backend._next_track_proxy_url == "http://proxy:7120/audio/456.flac"
    backend.ended.assert_not_called()


async def test_gapless_move_seen_after_transitioning_records_playing(backend, monkeypatch):
    """The renderer was caught in TRANSITIONING, then is found playing the armed
    next track. The backend must record PLAYING, or that track's end is lost."""
    next_uri = "http://proxy:7120/audio/456.flac"
    backend._state = PlaybackState.LOADING
    backend._loading_after_playing = True
    backend._next_track_proxy_url = next_uri
    backend._next_track_metadata = MagicMock(duration_ms=180_000)
    backend._client.get_transport_info.return_value = "PLAYING"
    backend._client.get_media_info.return_value = next_uri
    await poll(backend, monkeypatch)
    assert backend._state == PlaybackState.PLAYING
    assert backend._current_proxy_url == next_uri
