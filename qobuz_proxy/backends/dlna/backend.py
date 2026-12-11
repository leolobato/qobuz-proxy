"""
DLNA audio backend.

Implements AudioBackend interface for DLNA/UPnP renderers.
"""

import asyncio
import hashlib
import logging
import re
import time
from typing import Awaitable, Callable, Optional, TYPE_CHECKING
from urllib.parse import urlsplit

from qobuz_proxy.backends.base import AudioBackend
from qobuz_proxy.backends.types import (
    BackendInfo,
    BackendTrackMetadata,
    BufferStatus,
    PlaybackState,
)
from .client import DLNAClient, DLNAClientError, DLNAUnsupportedDeviceError, SoapResult
from .capabilities import (
    DLNACapabilities,
    CapabilityCache,
    parse_protocol_info_sink,
    apply_device_overrides,
    build_protocol_info,
)

if TYPE_CHECKING:
    from .proxy_server import AudioProxyServer

logger = logging.getLogger(__name__)

# State polling interval
STATE_POLL_INTERVAL_SECONDS = 2.0

# In the last seconds of a track, poll faster so the natural end is noticed
# (and the next track started) sooner. The window covers the normal interval
# plus a renderer position that lags a little.
NEAR_END_POLL_INTERVAL_SECONDS = 0.5
NEAR_END_WINDOW_MS = 6_000

# Grace period after starting playback to ignore STOPPED state (seconds)
# This prevents false track-ended events while the device is loading
PLAYBACK_START_GRACE_PERIOD_SECONDS = 5.0
# How long the transport state may stay unreadable before the renderer counts as
# gone. One failed read is a blip, not a stop (GitHub #51), but a renderer that
# was switched off or left the network must not look like it plays forever.
# A read of an unreachable renderer can itself take ~36 s (3 SOAP attempts with
# a 10 s timeout), so in practice the renderer is given up on 30 s to a bit over
# a minute after it went silent.
STATE_UNREADABLE_LIMIT_SECONDS = 30.0

# A stop with more than this much of the track left is not a natural track end
# (another controller or the device's own buttons stopped it). Covers the poll
# interval plus renderers whose reported position lags a little.
EARLY_STOP_MARGIN_MS = 15_000

# Placeholder Bose SoundTouch puts in CurrentURI after a Stop (GitHub #43).
# Matched exactly: other qplay: URIs may be a real source.
IDLE_PLACEHOLDER_URI = "qplay://"
# Transport states of a renderer that is not playing anything. SoundTouch
# reports PAUSED_PLAYBACK after a Stop.
NOT_PLAYING_STATES = ("STOPPED", "PAUSED_PLAYBACK", "NO_MEDIA_PRESENT")

# Class-level capability cache (shared across instances)
_capability_cache = CapabilityCache()


def _proxy_key(url: str) -> str:
    """Audio proxy registration key of one of our proxy URLs."""
    return urlsplit(url).path.rsplit("/", 1)[-1].rsplit(".", 1)[0]


def _source_label(uri: Optional[str]) -> str:
    """Identify sources without logging credentials, signed queries, or opaque IDs."""
    if not uri:
        return "none"
    fingerprint = hashlib.sha256(uri.encode()).hexdigest()[:12]
    try:
        parsed = urlsplit(uri)
        # Our audio paths contain only track IDs and optional generation numbers.
        path = (
            parsed.path if re.fullmatch(r"/audio/\d+(?:_\d+)?\.(?:flac|mp3)", parsed.path) else ""
        )
        return f"{parsed.scheme}://{parsed.hostname or ''}{path} [sha256={fingerprint}]"
    except ValueError:
        return f"unparseable [sha256={fingerprint}]"


def _is_idle_placeholder(uri: Optional[str]) -> bool:
    return uri is not None and uri.strip().lower() == IDLE_PLACEHOLDER_URI


def _format_ms(ms: int) -> str:
    seconds = ms // 1000
    return f"{seconds // 60}:{seconds % 60:02d}"


class DLNABackend(AudioBackend):
    """
    DLNA/UPnP audio backend.

    Connects to DLNA renderers and controls playback via SOAP commands.
    Uses polling to monitor device state.

    Note: This backend expects URLs to be provided by the Audio Proxy Server.
    It does not handle URL proxying itself.
    """

    def __init__(
        self,
        ip: str,
        port: int = 1400,
        fixed_volume: bool = False,
        name: Optional[str] = None,
        description_url: Optional[str] = None,
    ):
        """
        Initialize DLNA backend.

        Args:
            ip: DLNA device IP address
            port: DLNA device port (default 1400 for Sonos)
            fixed_volume: If True, ignore volume commands
            name: Display name (auto-detected if not provided)
            description_url: Full URL to UPnP device description XML
        """
        super().__init__(name or f"DLNA ({ip})")
        self._ip = ip
        self._port = port
        self._fixed_volume = fixed_volume
        self._description_url = description_url

        self._client: Optional[DLNAClient] = None
        self._poll_task: Optional[asyncio.Task] = None

        self._current_metadata: Optional[BackendTrackMetadata] = None
        self._position_ms: int = 0
        # Furthest position reached on the current track. Positions read after
        # a stop drop back to 0, so a stop is judged against this instead.
        self._furthest_position_ms: int = 0
        self._duration_ms: int = 0
        # Whether the renderer went PLAYING -> TRANSITIONING (reported as
        # LOADING). Many renderers pass through TRANSITIONING at the end of a
        # track, so a STOPPED that follows must still count as a track end.
        self._loading_after_playing = False

        # Audio proxy server for URL handling
        self._proxy_server: Optional["AudioProxyServer"] = None
        # Proxy keys the audio proxy failed to serve -> True if the renderer got
        # no audio at all, False if the stream was cut short.
        self._delivery_failures: dict[str, bool] = {}
        # Proxy URL whose track end was already reported: one end per playback
        # attempt, so a later stop of the same URL is not a second end.
        self._end_reported_for: Optional[str] = None
        # When the current run of failed transport-state reads began (monotonic).
        self._state_unreadable_since: Optional[float] = None

        # Device capabilities
        self._capabilities: Optional[DLNACapabilities] = None

        # Track when playback was started to avoid false track-ended events
        # during device loading/transition period
        self._playback_started_at: float = 0.0

        # Gapless playback state
        self._next_track_proxy_url: Optional[str] = None
        self._next_track_metadata: Optional[BackendTrackMetadata] = None
        self._next_track_queue_nr: Optional[int] = None  # Sonos queue position of armed track
        self._gapless_supported: bool = True
        self._current_proxy_url: Optional[str] = None

        # Sonos queue-based playback (for Sonos app metadata display)
        self._is_sonos: bool = False
        self._sonos_queue_head_url: Optional[str] = None
        self._external_playback = False
        self._starting_playback = False
        self._stopping_playback = False
        self._last_stop_at: Optional[float] = None
        self._on_external_playback: Optional[Callable[[], Awaitable[None]]] = None

    def on_external_playback(self, callback: Callable[[], Awaitable[None]]) -> None:
        """Register a callback for another source taking over the renderer."""
        self._on_external_playback = callback

    def prepare_for_selection(self) -> None:
        """Allow a fresh Qobuz selection to load audio after an external takeover."""
        if self._external_playback:
            self._current_proxy_url = None
            self._external_playback = False

    async def check_external_playback(self) -> bool:
        """Detect source changes even when the cached Qobuz state is paused."""
        await self._owns_transport()
        return self._external_playback

    async def can_apply_remote_state(self) -> bool:
        """Require source confirmation for snapshots of an already loaded transport."""
        if not self._current_proxy_url:
            return not self._external_playback
        if await self._owns_transport():
            return True
        # upmpdcli 1.9+ clears CurrentURI when stopped. An idle renderer with
        # nothing loaded belongs to no other source, so the app may load onto it
        # again; refusing left the speaker dead after switching away and back
        # (GitHub #35). An empty URI while playing may be a device-internal
        # source (AirPlay, line-in), so that still fails closed.
        if (
            self._is_sonos
            or self._external_playback
            or self._starting_playback
            or self._stopping_playback
            or not self._client
        ):
            return False
        uri = await self._client.get_media_info()
        # After our own Stop, SoundTouch shows a placeholder in CurrentURI
        # (GitHub #43). While nothing plays it is idle too.
        if _is_idle_placeholder(uri) and self._last_stop_at is not None:
            return await self._client.get_transport_info() in NOT_PLAYING_STATES
        if uri != "":
            return False
        return await self._client.get_transport_info() in ("STOPPED", "NO_MEDIA_PRESENT")

    async def _read_source_uri(self) -> Optional[str]:
        """URI of what the renderer is playing, or None when the read failed."""
        assert self._client
        # For Sonos queue playback, GetMediaInfo.CurrentURI returns the queue
        # URI, not the track URL. GetPositionInfo.TrackURI names the track.
        if self._is_sonos:
            return await self._client.get_track_uri()
        uri = await self._client.get_media_info()
        if uri == "" or _is_idle_placeholder(uri):
            # Bose SoundTouch leaves CurrentURI empty while it plays or has
            # paused our stream, and shows a placeholder at its natural end;
            # TrackURI still names it (GitHub #43).
            track_uri = await self._client.get_track_uri()
            if track_uri and track_uri in (self._current_proxy_url, self._next_track_proxy_url):
                return track_uri
            if track_uri is None and _is_idle_placeholder(uri):
                # Placeholder with no TrackURI (the read failed or it was empty):
                # unknown, not a takeover, so one failed read at a natural track
                # end does not leave the session.
                return None
        return uri

    async def _owns_transport(self) -> bool:
        """Only control the current or armed Qobuz track; unknown sources fail closed."""
        if (
            self._external_playback
            or self._starting_playback
            or self._stopping_playback
            or not self._client
            or not self._current_proxy_url
        ):
            return False
        expected = self._current_proxy_url
        armed_at_read = self._next_track_proxy_url
        current_uri = await self._read_source_uri()
        # A concurrent explicit play may have replaced the track during the read.
        if (
            self._external_playback
            or self._starting_playback
            or self._stopping_playback
            or expected != self._current_proxy_url
            or not current_uri
        ):
            return False
        if current_uri in (self._current_proxy_url, self._next_track_proxy_url):
            return True
        # Sonos Stop resets TrackURI to the first entry of our retained queue,
        # even after gapless playback advanced to a later entry. Only accept
        # that exact URI following our own successful stop, while still stopped.
        if (
            self._is_sonos
            and self._last_stop_at is not None
            and current_uri == self._sonos_queue_head_url
        ):
            transport = await self._client.get_transport_info()
            if (
                self._external_playback
                or self._starting_playback
                or self._stopping_playback
                or expected != self._current_proxy_url
                or self._last_stop_at is None
                or current_uri != self._sonos_queue_head_url
            ):
                return False
            if not transport:
                return False
            if transport == "STOPPED":
                logger.debug("[%s] Sonos reported Qobuz queue head after Stop", self.name)
                return True
        # After our own Stop, SoundTouch shows a placeholder in CurrentURI and
        # an unrelated TrackURI (GitHub #43). While nothing plays, the renderer
        # is idle: not ours to control, but not taken over either.
        if _is_idle_placeholder(current_uri) and self._last_stop_at is not None:
            transport = await self._client.get_transport_info()
            if (
                self._external_playback
                or self._starting_playback
                or self._stopping_playback
                or expected != self._current_proxy_url
                or self._last_stop_at is None
            ):
                return False
            if transport is None or transport in NOT_PLAYING_STATES:
                return False
        # Renderers can briefly report the old source while loading our URI.
        if time.monotonic() - self._playback_started_at < PLAYBACK_START_GRACE_PERIOD_SECONDS:
            return False
        logger.warning(
            "[%s] Source mismatch: observed=%s expected=%s armed_at_read=%s armed_now=%s "
            "cached_state=%s last_successful_stop_age_s=%s",
            self.name,
            _source_label(current_uri),
            _source_label(expected),
            _source_label(armed_at_read),
            _source_label(self._next_track_proxy_url),
            self._state.name,
            round(time.monotonic() - self._last_stop_at, 3)
            if self._last_stop_at is not None
            else None,
        )
        self._external_playback = True
        self._next_track_proxy_url = None
        self._next_track_metadata = None
        self._next_track_queue_nr = None
        logger.info("[%s] External source took over; releasing Qobuz playback control", self.name)
        if self._on_external_playback:
            await self._on_external_playback()
        return False

    # =========================================================================
    # Lifecycle
    # =========================================================================

    def set_proxy_server(self, proxy: "AudioProxyServer") -> None:
        """
        Set the audio proxy server for URL proxying.

        When set, all playback URLs will be routed through the proxy,
        which handles Qobuz URL expiration transparently.

        Args:
            proxy: AudioProxyServer instance
        """
        self._proxy_server = proxy
        proxy.set_delivery_failure_callback(self._on_delivery_failure)
        logger.info("Audio proxy server configured for DLNA backend")

    def _on_delivery_failure(self, proxy_key: str, before_audio: bool) -> None:
        """Remember a track the renderer could not get (fully) from the proxy."""
        self._delivery_failures[proxy_key] = before_audio or self._delivery_failures.get(
            proxy_key, False
        )

    async def connect(self) -> bool:
        """Connect to DLNA device."""
        try:
            self._client = DLNAClient(self._ip, self._port, description_url=self._description_url)
            device_info = await self._client.connect()

            # Update name from device
            if device_info.friendly_name:
                self.name = device_info.friendly_name

            # Detect Sonos devices for queue-based playback
            self._is_sonos = "sonos" in (device_info.manufacturer or "").lower()
            if self._is_sonos:
                logger.info("Sonos device detected — using queue-based playback")

            # Query device capabilities
            await self._discover_capabilities(device_info)

            self._is_connected = True

            # Start state polling
            self._poll_task = asyncio.create_task(self._poll_state_loop())

            logger.info(f"Connected to DLNA device: {self.name}")
            return True

        except DLNAUnsupportedDeviceError as e:
            # The device is up but is not a usable renderer: a setup problem
            # the user needs to see, not an offline speaker.
            logger.error(f"DLNA device cannot be used as a renderer: {e}")
            return False
        except DLNAClientError as e:
            # An unreachable renderer is an expected state (powered off,
            # still booting); the caller retries with backoff. Log at info
            # so an offline speaker does not look like a crash in the logs.
            logger.info(f"DLNA device not reachable: {e}")
            return False
        except Exception as e:
            logger.error(f"Unexpected error connecting to DLNA: {e}", exc_info=True)
            return False

    async def _discover_capabilities(self, device_info) -> None:
        """Query and parse device capabilities."""
        # Check cache first
        device_id = device_info.udn or self._ip
        cached = _capability_cache.get(device_id)
        if cached:
            logger.debug(f"Using cached capabilities for {device_id}")
            self._capabilities = cached
            return

        # Query GetProtocolInfo
        try:
            if not self._client:
                return
            sink = await self._client.get_protocol_info()
            if sink:
                self._capabilities = parse_protocol_info_sink(sink)
                # Apply device-specific overrides
                apply_device_overrides(
                    self._capabilities,
                    device_info.manufacturer,
                    device_info.model_name,
                )
                # Cache the result
                _capability_cache.set(device_id, self._capabilities)
            else:
                logger.debug("GetProtocolInfo not supported, using defaults")
                self._capabilities = None
        except Exception as e:
            logger.warning(f"Failed to discover capabilities: {e}")
            self._capabilities = None

    async def disconnect(self) -> None:
        """Disconnect from DLNA device."""
        self._is_connected = False

        if self._poll_task:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass

        if self._client:
            # Stop playback before disconnecting
            try:
                await self.stop()
            except Exception:
                pass
            await self._client.disconnect()

        logger.info(f"Disconnected from DLNA device: {self.name}")

    # =========================================================================
    # Playback Control
    # =========================================================================

    async def play(self, url: str, metadata: BackendTrackMetadata) -> None:
        """Start playback of track."""
        if not self._client:
            raise RuntimeError("Not connected")
        if await self.check_external_playback():
            raise RuntimeError("External source owns renderer; select it again in Qobuz")
        self._starting_playback = True
        try:
            await self._play(url, metadata)
        finally:
            self._starting_playback = False

    async def _play(self, url: str, metadata: BackendTrackMetadata) -> None:
        """Load audio while source polling is suspended during the transport change."""

        # Clear gapless state — explicit play invalidates armed next track
        # (no queue removal needed: Sonos play clears the whole queue)
        self._next_track_proxy_url = None
        self._next_track_metadata = None
        self._next_track_queue_nr = None

        self._current_metadata = metadata
        self._duration_ms = metadata.duration_ms

        # Determine content type from URL or default to FLAC
        content_type = "audio/flac"
        if ".mp3" in url.lower() or "format=5" in url.lower():
            content_type = "audio/mpeg"

        # Register with proxy server if available
        actual_url = url
        if self._proxy_server:
            actual_url = self._proxy_server.register_track(
                track_id=metadata.track_id,
                qobuz_url=url,
                content_type=content_type,
            )
            logger.debug(f"Using proxy URL: {actual_url}")
        # Failures from an earlier attempt at this URL are not this play's.
        self._delivery_failures.pop(_proxy_key(actual_url), None)

        # Build DIDL-Lite metadata
        didl = self._build_didl(actual_url, metadata, content_type)

        # Start playback — Sonos uses queue for proper app metadata display
        if self._is_sonos:
            success = await self._play_via_queue(actual_url, didl)
        else:
            success = await self._play_via_transport(actual_url, didl)

        if success:
            self._external_playback = False
            self._last_stop_at = None
            self._position_ms = 0
            self._furthest_position_ms = 0
            self._current_proxy_url = actual_url
            self._playback_started_at = time.monotonic()
            self._loading_after_playing = False
            self._end_reported_for = None
            self._state_unreadable_since = None
            self._notify_state_change(PlaybackState.PLAYING)
            logger.info(f"Playing: {metadata.artist} - {metadata.title}")

    async def _play_via_transport(self, url: str, didl: str) -> bool:
        """Start playback using SetAVTransportURI (standard DLNA).

        If the first attempt fails (e.g. the renderer is wedged after a rapid
        track switch), recover the connection and reset the device transport,
        then retry once before reporting an error. This lets a stuck renderer
        recover without restarting the addon or power-cycling the device.
        """
        assert self._client
        stage = await self._try_transport_sequence(url, didl)
        if stage is None:
            return True

        logger.warning(f"Playback {stage} failed; attempting transport recovery")
        # Recover the HTTP session and clear the device's stuck transport.
        await self._client.reset_session()
        try:
            await self._client.stop()
        except Exception:
            pass

        stage = await self._try_transport_sequence(url, didl)
        if stage is None:
            logger.info("Transport recovery succeeded")
            return True

        if stage == "play":
            self._notify_playback_error("Failed to start playback")
        else:
            self._notify_playback_error("Failed to set transport URI")
        return False

    async def _try_transport_sequence(self, url: str, didl: str) -> Optional[str]:
        """Run SetAVTransportURI + Play once.

        Returns None on success, or the name of the failed stage
        ("set_uri" or "play").
        """
        assert self._client
        if not await self._client.set_av_transport_uri(url, didl):
            return "set_uri"
        if not await self._client.play():
            return "play"
        return None

    async def _play_via_queue(self, url: str, didl: str) -> bool:
        """Start playback using Sonos queue (shows metadata in Sonos app)."""
        assert self._client
        self._sonos_queue_head_url = None
        if not await self._client.clear_queue():
            logger.warning("Failed to clear queue, falling back to transport URI")
            return await self._play_via_transport(url, didl)

        if not await self._client.add_uri_to_queue(url, didl):
            logger.warning("Failed to add to queue, falling back to transport URI")
            return await self._play_via_transport(url, didl)

        if await self._client.play_from_queue(0):
            self._sonos_queue_head_url = url
            return True

        self._notify_playback_error("Failed to play from queue")
        return False

    async def pause(self) -> None:
        """Pause playback."""
        if self._client and await self._owns_transport() and await self._client.pause():
            self._notify_state_change(PlaybackState.PAUSED)

    async def resume(self) -> bool:
        """Resume playback.

        Returns True only when the renderer accepted the play command — a
        failed SOAP call must not be reported as a successful resume.
        """
        if self._client and await self._owns_transport() and await self._client.play():
            self._end_reported_for = None
            self._state_unreadable_since = None
            self._notify_state_change(PlaybackState.PLAYING)
            return True
        return False

    async def stop(self, *, next_track_id: Optional[str] = None) -> None:
        """Stop playback."""
        owns_transport = await self._owns_transport()
        outgoing_next = self._next_track_proxy_url
        # Clear gapless state
        self._next_track_proxy_url = None
        self._next_track_metadata = None
        self._next_track_queue_nr = None

        if not self._client or not owns_transport:
            return
        self._stopping_playback = True
        try:
            stopped = await self._client.stop()
        finally:
            self._stopping_playback = False
        if stopped:
            self._last_stop_at = time.monotonic()
            logger.info(
                "[%s] Qobuz stopped transport: current=%s cleared_next=%s replacement_track_id=%s",
                self.name,
                _source_label(self._current_proxy_url),
                _source_label(outgoing_next),
                next_track_id,
            )
            self._position_ms = 0
            self._furthest_position_ms = 0
            self._playback_started_at = 0.0  # Clear grace period
            self._notify_state_change(PlaybackState.STOPPED)

    # =========================================================================
    # Position Control
    # =========================================================================

    async def seek(self, position_ms: int) -> None:
        """Seek to position."""
        if not await self._owns_transport():
            raise RuntimeError("Cannot seek: renderer is not playing the Qobuz track")
        if self._client and await self._client.seek(position_ms):
            self._end_reported_for = None
            self._state_unreadable_since = None
            self._position_ms = position_ms
            self._furthest_position_ms = position_ms
            self._notify_position_update(position_ms)

    async def get_position(self) -> int:
        """Get current position."""
        if self._client and await self._owns_transport():
            pos = await self._client.get_position_info()
            if pos is not None:
                self._position_ms = pos
                self._furthest_position_ms = max(self._furthest_position_ms, pos)
                logger.debug(f"DLNA position: {pos}ms")
            else:
                logger.debug("DLNA position: None returned")
        return self._position_ms

    # =========================================================================
    # Volume Control
    # =========================================================================

    async def set_volume(self, level: int) -> None:
        """Set volume (0-100)."""
        if self._fixed_volume:
            logger.debug("Fixed volume mode: ignoring set_volume")
            return
        if await self.check_external_playback():
            return

        clamped = max(0, min(100, level))
        if self._client:
            await self._client.set_volume(clamped)
            self._volume = clamped

    async def get_volume(self) -> int:
        """Get current volume (0-100)."""
        if self._fixed_volume:
            return 100

        if self._client:
            vol = await self._client.get_volume()
            if vol is not None:
                self._volume = vol
        return self._volume

    # =========================================================================
    # State
    # =========================================================================

    async def get_state(self) -> PlaybackState:
        """Get current playback state from device (the last known one if the read fails)."""
        state = await self._read_state()
        return self._state if state is None else state

    async def _read_state(self) -> Optional[PlaybackState]:
        """Transport state from the device, or None when it could not be read.

        A failed read (SOAP timeout, Wi-Fi blip) is unknown, not STOPPED:
        treating it as a stop advanced the queue on a renderer that was still
        playing (GitHub #51).
        """
        if not self._client:
            return PlaybackState.STOPPED

        state_str = await self._client.get_transport_info()
        if not state_str:
            return None
        if state_str == "PLAYING":
            return PlaybackState.PLAYING
        elif state_str == "PAUSED_PLAYBACK":
            return PlaybackState.PAUSED
        elif state_str == "TRANSITIONING":
            return PlaybackState.LOADING

        return PlaybackState.STOPPED

    async def get_buffer_status(self) -> BufferStatus:
        """Get buffer status (always OK for DLNA)."""
        return BufferStatus.OK

    # =========================================================================
    # Info
    # =========================================================================

    def get_info(self) -> BackendInfo:
        """Get backend information."""
        info = BackendInfo(
            backend_type="dlna",
            name=self.name,
            device_id=(
                self._client.device_info.udn if self._client and self._client.device_info else ""
            ),
            ip=self._ip,
            port=self._port,
        )
        if self._client and self._client.device_info:
            info.model = self._client.device_info.model_name
            info.manufacturer = self._client.device_info.manufacturer
        return info

    # =========================================================================
    # Capabilities
    # =========================================================================

    def get_capabilities(self) -> Optional[DLNACapabilities]:
        """
        Get discovered device capabilities.

        Returns:
            DLNACapabilities if discovered, None otherwise
        """
        return self._capabilities

    def get_recommended_quality(self) -> Optional[int]:
        """
        Get recommended Qobuz quality level based on device capabilities.

        Returns:
            Qobuz quality level (5, 6, 7, or 27), or None if not available
        """
        if self._capabilities:
            return self._capabilities.max_quality
        return None

    @property
    def quality_detection_confirmed(self) -> bool:
        """Whether the recommended quality came from explicit device format info.

        False means the device advertised FLAC without stating sample rates or
        bit depths, so the recommendation is just a conservative CD default.
        """
        return self._capabilities is not None and self._capabilities.format_info_confirmed

    # =========================================================================
    # Gapless Playback
    # =========================================================================

    @property
    def supports_gapless(self) -> bool:
        """Whether this backend supports gapless playback."""
        return self._gapless_supported

    async def set_next_track(
        self, url: str, metadata: BackendTrackMetadata, queue_item_id: int = 0
    ) -> bool:
        """Prepare the next track for gapless transition."""
        if not self._client or not self._gapless_supported or not await self._owns_transport():
            return False

        # Determine content type
        content_type = "audio/flac"
        if ".mp3" in url.lower() or "format=5" in url.lower():
            content_type = "audio/mpeg"

        # Register with proxy server using unique key
        actual_url = url
        if self._proxy_server:
            proxy_key = f"{metadata.track_id}_{queue_item_id}"
            actual_url = self._proxy_server.register_track(
                track_id=metadata.track_id,
                qobuz_url=url,
                content_type=content_type,
                proxy_key=proxy_key,
            )
            logger.debug(f"Gapless: registered next track proxy URL: {actual_url}")
        self._delivery_failures.pop(_proxy_key(actual_url), None)

        # Build DIDL-Lite metadata
        didl = self._build_didl(actual_url, metadata, content_type)

        # Send to device — Sonos uses queue, others use SetNextAVTransportURI
        if self._is_sonos:
            # Already armed with this URL — appending again would queue a
            # duplicate entry and make the song play twice
            if self._next_track_proxy_url == actual_url and self._next_track_queue_nr is not None:
                logger.debug("Gapless: next track already armed, skipping duplicate")
                return True
            queue_nr = await self._client.add_uri_to_queue(actual_url, didl)
            if queue_nr is not None:
                self._next_track_proxy_url = actual_url
                self._next_track_metadata = metadata
                self._next_track_queue_nr = queue_nr
                logger.info(f"Gapless: armed next track: {metadata.artist} - {metadata.title}")
                return True
            logger.warning("Gapless: failed to add next track to queue")
            return False

        result: SoapResult = await self._client.set_next_av_transport_uri(actual_url, didl)

        if result.success:
            self._next_track_proxy_url = actual_url
            self._next_track_metadata = metadata
            logger.info(f"Gapless: armed next track: {metadata.artist} - {metadata.title}")
            return True

        if result.is_permanent_failure:
            self._gapless_supported = False
            logger.warning(
                f"Gapless: disabled — device does not support SetNextAVTransportURI "
                f"(error {result.error_code}: {result.error_description})"
            )
        else:
            logger.warning(
                "Gapless: failed to arm next track (transient error), will retry on next poll cycle"
            )
        return False

    async def clear_next_track(self) -> None:
        """Clear prepared next track.

        On Sonos the armed track was appended to the device queue, so it must
        be removed there too — otherwise it still plays after the current track.
        """
        if (
            self._is_sonos
            and self._client
            and self._next_track_queue_nr is not None
            and await self._owns_transport()
        ):
            await self._client.remove_track_from_queue(self._next_track_queue_nr)
        self._next_track_proxy_url = None
        self._next_track_metadata = None
        self._next_track_queue_nr = None

    # =========================================================================
    # Internal
    # =========================================================================

    async def _poll_state_loop(self) -> None:
        """Poll device state periodically."""
        while self._is_connected:
            try:
                await asyncio.sleep(self._next_poll_delay())

                if not self._is_connected:
                    break

                # Spotify/AirPlay/other controllers own their transport and queue.
                # Their state changes must never trigger Qobuz auto-advance.
                if (
                    self._starting_playback
                    or self._stopping_playback
                    or not self._current_proxy_url
                    or await self.check_external_playback()
                ):
                    continue

                # Get state from device; on a failed read keep the last one
                read_started_at = time.monotonic()
                new_state = await self._read_state()
                if new_state is None:
                    # A track the proxy could not stream is skipped whether or
                    # not the renderer answers.
                    if not self._skip_undelivered_track():
                        self._handle_unreadable_state(read_started_at)
                    continue
                self._state_unreadable_since = None

                # Check if we're in the grace period after starting playback
                in_grace_period = (
                    time.monotonic() - self._playback_started_at
                    < PLAYBACK_START_GRACE_PERIOD_SECONDS
                )

                # Gapless transition detection: check if device has moved to next track
                if (
                    new_state == PlaybackState.PLAYING
                    and self._next_track_proxy_url
                    and self._client
                ):
                    current_uri = await self._read_source_uri()
                    if current_uri and current_uri == self._next_track_proxy_url:
                        logger.info("Gapless: transition detected — device moved to next track")
                        # Update state to reflect the new track
                        self._current_metadata = self._next_track_metadata
                        self._current_proxy_url = self._next_track_proxy_url
                        if self._next_track_metadata:
                            self._duration_ms = self._next_track_metadata.duration_ms
                        self._position_ms = 0
                        self._furthest_position_ms = 0
                        self._playback_started_at = time.monotonic()
                        self._loading_after_playing = False
                        # Clear gapless state — the armed entry is now the
                        # playing one, so don't remove it from the queue
                        self._next_track_proxy_url = None
                        self._next_track_metadata = None
                        self._next_track_queue_nr = None
                        # The renderer is playing the new track, even if the last
                        # poll caught it in TRANSITIONING: record PLAYING so its
                        # own end is detected.
                        self._notify_state_change(PlaybackState.PLAYING)
                        # Notify player
                        self._notify_next_track_started()
                        self._notify_position_update(0)
                        continue

                # The proxy could not get any audio for the current track from
                # Qobuz (e.g. the CDN edge failed before the first byte). Some
                # renderers then sit in PLAYING or TRANSITIONING forever, so
                # don't wait for a stop that may never come: skip it.
                if self._skip_undelivered_track():
                    continue

                # Detect state changes
                if new_state != self._state:
                    logger.debug(f"State changed: {self._state} -> {new_state}")
                    was_playing = self._state == PlaybackState.PLAYING or (
                        self._state == PlaybackState.LOADING and self._loading_after_playing
                    )
                    # The renderer may report PLAYING and then STOPPED again for a
                    # track whose end was already reported: not a second end.
                    if self._end_reported_for == self._current_proxy_url:
                        was_playing = False

                    # Check for track end before updating state
                    if was_playing and new_state == PlaybackState.STOPPED:
                        if in_grace_period:
                            # During grace period, ignore STOPPED state entirely
                            # This prevents false track-ended events while device is
                            # loading. Checked before touching the armed gapless
                            # track, which a short track may still move on to.
                            logger.debug(
                                f"Ignoring STOPPED state during grace period "
                                f"(started {time.monotonic() - self._playback_started_at:.1f}s ago)"
                            )
                            continue  # Skip state update entirely

                        # If gapless was armed but device stopped, clear and fall through
                        if self._next_track_proxy_url:
                            logger.debug(
                                "Gapless: device stopped despite armed next track, "
                                "falling through to normal track-ended"
                            )
                            self._next_track_proxy_url = None
                            self._next_track_metadata = None

                        if self._stopped_before_track_end():
                            logger.info(
                                "[%s] Renderer stopped at %s of %s without a Qobuz command; "
                                "not a track end, so not advancing",
                                self.name,
                                _format_ms(self._furthest_position_ms),
                                _format_ms(self._duration_ms),
                            )
                            self._notify_playback_interrupted(self._furthest_position_ms)
                        else:
                            self._end_reported_for = self._current_proxy_url
                            self._notify_track_ended()

                    self._loading_after_playing = was_playing and new_state == PlaybackState.LOADING
                    self._notify_state_change(new_state)

                # Update position while playing
                if new_state == PlaybackState.PLAYING:
                    pos = await self.get_position()
                    self._notify_position_update(pos)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"State poll error: {e}")

    def _skip_undelivered_track(self) -> bool:
        """End the current track if the proxy could not stream any of it.

        Returns True when the track was skipped.
        """
        current_key = _proxy_key(self._current_proxy_url or "")
        if self._delivery_failures.get(current_key) is not True:
            return False
        del self._delivery_failures[current_key]
        logger.warning(
            "[%s] Could not stream the current track to the renderer; skipping to the next track",
            self.name,
        )
        # Mark stopped so the renderer's own stop is not a second end.
        self._state = PlaybackState.STOPPED
        self._end_reported_for = self._current_proxy_url
        self._notify_track_ended()
        return True

    def _handle_unreadable_state(self, read_started_at: float) -> None:
        """Keep the last state through a blip; give up on a renderer that stays gone."""
        if self._state_unreadable_since is None:
            self._state_unreadable_since = read_started_at
        unreadable_for = time.monotonic() - self._state_unreadable_since
        if unreadable_for < STATE_UNREADABLE_LIMIT_SECONDS or self._state == PlaybackState.STOPPED:
            logger.debug("[%s] Transport state unreadable; keeping %s", self.name, self._state)
            return
        logger.warning(
            "[%s] Renderer unreachable for %.0fs; treating playback as stopped",
            self.name,
            unreadable_for,
        )
        was_playing = self._state == PlaybackState.PLAYING or (
            self._state == PlaybackState.LOADING and self._loading_after_playing
        )
        # If the renderer comes back and stops this URL, that is not a track end.
        self._end_reported_for = self._current_proxy_url
        self._loading_after_playing = False
        if was_playing:
            self._notify_playback_interrupted(self._furthest_position_ms)
        self._notify_state_change(PlaybackState.STOPPED)

    def _next_poll_delay(self) -> float:
        """Seconds to wait before the next state poll."""
        near_end = (
            self._state == PlaybackState.PLAYING
            and self._duration_ms > 0
            and self._duration_ms - self._furthest_position_ms <= NEAR_END_WINDOW_MS
        )
        return NEAR_END_POLL_INTERVAL_SECONDS if near_end else STATE_POLL_INTERVAL_SECONDS

    def _stopped_before_track_end(self) -> bool:
        """Whether a stop landed well before the end of a track that streamed fine.

        A stream the proxy cut short ends early on the renderer too; that is
        still the end of what could be played, so it counts as a track end.
        """
        if self._current_proxy_url and (
            self._delivery_failures.pop(_proxy_key(self._current_proxy_url), None) is not None
        ):
            return False
        # Unknown duration or a renderer that never reported a position: keep
        # treating the stop as a track end rather than stall the queue.
        return (
            self._duration_ms > 0
            and self._furthest_position_ms > 0
            and self._duration_ms - self._furthest_position_ms > EARLY_STOP_MARGIN_MS
        )

    def _build_didl(
        self,
        url: str,
        metadata: BackendTrackMetadata,
        content_type: str = "audio/flac",
    ) -> str:
        """Build DIDL-Lite metadata XML."""

        def escape(s: str) -> str:
            return (
                s.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;")
                .replace('"', "&quot;")
            )

        # Build protocol info string based on capabilities
        protocol_info = build_protocol_info(self._capabilities, content_type)

        # Format duration as H:MM:SS for the res element
        duration_attr = ""
        if metadata.duration_ms > 0:
            total_s = metadata.duration_ms // 1000
            h = total_s // 3600
            m = (total_s % 3600) // 60
            s = total_s % 60
            duration_attr = f' duration="{h}:{m:02d}:{s:02d}"'

        didl = f"""<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/"
                   xmlns:dc="http://purl.org/dc/elements/1.1/"
                   xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">
    <item id="1" parentID="0" restricted="1">
        <dc:title>{escape(metadata.title)}</dc:title>
        <dc:creator>{escape(metadata.artist)}</dc:creator>
        <upnp:artist>{escape(metadata.artist)}</upnp:artist>
        <upnp:album>{escape(metadata.album)}</upnp:album>
        <upnp:class>object.item.audioItem.musicTrack</upnp:class>"""

        if metadata.artwork_url:
            didl += f"\n        <upnp:albumArtURI>{escape(metadata.artwork_url)}</upnp:albumArtURI>"

        audio_attrs = ""
        if metadata.sample_rate:
            audio_attrs += f' sampleFrequency="{metadata.sample_rate}"'
        if metadata.bit_depth:
            audio_attrs += f' bitsPerSample="{metadata.bit_depth}"'

        didl += f"""
        <res protocolInfo="{escape(protocol_info)}"{duration_attr}{audio_attrs}>{escape(url)}</res>
    </item>
</DIDL-Lite>"""

        return didl
