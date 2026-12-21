"""
Local audio backend.

Downloads FLAC audio from Qobuz, decodes to float32 samples,
and plays through the local audio device via PortAudio.

Streaming mode (default when ffmpeg is installed; QOBUZPROXY_LOCAL_STREAMING=0
turns it off) starts playing after the first second is decoded instead of
after the whole download, resumes interrupted downloads, and keeps recent
tracks decoded so a re-armed or skipped-to track does not download again.
"""

import asyncio
import io
import logging
import os
import time
from collections import OrderedDict
from typing import Optional, Union

import aiohttp
import numpy as np

from qobuz_proxy.backends.base import AudioBackend
from qobuz_proxy.backends.types import (
    BackendInfo,
    BackendTrackMetadata,
    BufferStatus,
    PlaybackState,
)
from .device import AudioDeviceInfo, resolve_device
from .progressive import ProgressiveAudio, ffmpeg_path, new_session
from .ring_buffer import RingBuffer
from .stream import AudioOutputStream

logger = logging.getLogger(__name__)

CHUNK_SIZE = 8192  # Frames per feed iteration
BUFFER_SECONDS = 10  # Ring buffer capacity in seconds
BUFFER_HIGH_WATER = 0.8  # Pause feeding when buffer above this level
# How long to keep waiting for the next track's download after the ring buffer
# has fully drained before abandoning the gapless transition.
NEXT_TRACK_GRACE_SECONDS = 10.0
# Streaming mode: decoded tracks kept for instant reuse (manual skip back and
# forth, re-armed next track). Bounded by memory, not by count.
CACHE_MAX_BYTES = 400 * 1024 * 1024
CACHE_MAX_TRACKS = 4
# Streaming mode: a next track whose decoded size (float32 PCM) would exceed
# this is not decoded while the current one has more than the lead time left,
# so two long hi-res tracks are not held decoded side by side for a whole
# track. Decoded audio takes 1.5 MB/s at 24/192 and 0.35 MB/s at CD quality,
# so this holds back tracks over about 2 min at 24/192, 4.5 min at 24/96 and
# 10 min at CD quality. Shorter tracks start downloading when armed.
NEXT_STREAM_EARLY_MAX_BYTES = 200 * 1024 * 1024
NEXT_STREAM_LEAD_SECONDS = 60.0

AudioData = Union[np.ndarray, ProgressiveAudio]
CacheKey = tuple[str, int, int]


def _streaming_default() -> bool:
    """Streaming is on unless QOBUZPROXY_LOCAL_STREAMING=0, and needs ffmpeg."""
    if os.environ.get("QOBUZPROXY_LOCAL_STREAMING", "1").lower() in ("0", "false", "no"):
        return False
    return ffmpeg_path() is not None


class LocalAudioBackend(AudioBackend):
    """Local audio output backend using sounddevice/PortAudio."""

    def __init__(
        self,
        device: str = "default",
        buffer_size: int = 2048,
        name: str = "Local Audio",
        streaming: Optional[bool] = None,
    ):
        super().__init__(name)
        self._device_config = device
        self._buffer_size = buffer_size
        self._streaming = _streaming_default() if streaming is None else streaming
        # Streaming mode: track cache, key (track_id, sample_rate, bit_depth)
        self._cache: "OrderedDict[CacheKey, ProgressiveAudio]" = OrderedDict()
        self._http: Optional[aiohttp.ClientSession] = None
        self._closing: set["asyncio.Task[None]"] = set()
        # Stream play() is waiting on (not yet _audio_data): never evicted
        self._opening: Optional[ProgressiveAudio] = None

        # Device and audio components (initialized in connect())
        self._device_info: Optional[AudioDeviceInfo] = None
        self._ring_buffer: Optional[RingBuffer] = None
        self._stream: Optional[AudioOutputStream] = None

        # Playback state
        self._audio_data: Optional[AudioData] = None
        self._sample_rate: int = 0
        self._frames_fed: int = 0
        self._total_frames: int = 0
        self._feeding_task: Optional[asyncio.Task] = None

        # Seek support
        self._seek_target: Optional[int] = None

        # Buffer status tracking
        self._last_buffer_status: BufferStatus = BufferStatus.OK

        # Gapless: prefetched next track (compressed bytes; decoded at transition)
        self._next_track_meta: Optional[BackendTrackMetadata] = None
        self._next_prefetch_task: Optional["asyncio.Task[Union[bytes, ProgressiveAudio]]"] = None
        self._next_decode_task: Optional["asyncio.Task[tuple[AudioData, int]]"] = None

        # Gapless: audio data has been swapped to the next track but the old
        # track's tail is still draining from the ring buffer
        self._transition_pending: bool = False
        self._prev_total_frames: int = 0
        self._next_stream: Optional[ProgressiveAudio] = None

    async def play(self, url: str, metadata: BackendTrackMetadata) -> None:
        """Download FLAC, decode, and start playback."""
        await self._cancel_feeding()

        # A manual skip can use the download (or decode) already in progress.
        self._transition_pending = False
        next_meta = self._next_track_meta
        # Signed URLs may change, but a different requested audio format
        # must never reuse the old quality's bytes.
        reuse_next = (
            next_meta is not None
            and next_meta.track_id == metadata.track_id
            and (next_meta.sample_rate, next_meta.bit_depth)
            == (metadata.sample_rate, metadata.bit_depth)
        )
        if not reuse_next:
            await self.clear_next_track()

        # Silence the previous track immediately. Without this the callback
        # keeps draining up to BUFFER_SECONDS of old audio through the whole
        # download/decode, then cuts mid-note when the buffers are swapped.
        if self._ring_buffer:
            self._ring_buffer.clear()
            if self._stream:
                self._stream.pause()  # stream.start() below unpauses for the new track

        self._notify_state_change(PlaybackState.LOADING)

        try:
            next_audio = await self._take_next_track_audio() if reuse_next else None
            await self.clear_next_track()
            audio_data: AudioData
            if next_audio is not None:
                audio_data, sample_rate = next_audio
                logger.info(f"Reusing prefetched audio for track {metadata.track_id}")
            else:
                t0 = time.monotonic()
                audio_data, sample_rate = await self._open_audio(url, metadata)
                logger.info(
                    f"Track {metadata.track_id} ready to play in "
                    f"{time.monotonic() - t0:.1f} s"
                    + (" (streaming)" if isinstance(audio_data, ProgressiveAudio) else "")
                )
            self._audio_data = audio_data
            self._sample_rate = sample_rate
            self._total_frames = len(audio_data)
            self._frames_fed = 0
            self._seek_target = None

            # Create ring buffer for this track's sample rate
            buffer_frames = int(sample_rate * BUFFER_SECONDS)
            channels = audio_data.shape[1] if audio_data.ndim > 1 else 1
            self._ring_buffer = RingBuffer(buffer_frames, channels)

            # Update stream's ring buffer and open/reconfigure
            self._stream.set_ring_buffer(self._ring_buffer)
            self._stream.open(sample_rate, channels)
            self._stream.start()

            # Start feeding loop
            self._feeding_task = asyncio.create_task(self._feeding_loop())
            self._notify_state_change(PlaybackState.PLAYING)

            logger.info(
                f"Playing: {metadata.artist} - {metadata.title} "
                f"({sample_rate}Hz, {self._total_frames} frames)"
            )

        except Exception as e:
            logger.error(f"Playback error: {e}")
            self._notify_state_change(PlaybackState.ERROR)
            self._notify_playback_error(str(e))

    # ------------------------------------------------------------------
    # Streaming mode helpers
    # ------------------------------------------------------------------
    @staticmethod
    def _cache_key(metadata: BackendTrackMetadata) -> CacheKey:
        return (metadata.track_id, metadata.sample_rate, metadata.bit_depth)

    def _session(self) -> aiohttp.ClientSession:
        """This backend's keep-alive session for streaming downloads."""
        if self._http is None or self._http.closed:
            self._http = new_session()
        return self._http

    def _close_later(self, pa: ProgressiveAudio) -> None:
        """Stop a dropped stream in the background, keeping a task reference."""
        task = asyncio.create_task(pa.close())
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)

    def _cache_get_or_start(self, url: str, metadata: BackendTrackMetadata) -> ProgressiveAudio:
        """Return the cached stream for this track, or start downloading it.

        A stream that is complete or still running is reused as is, so
        re-arming the same next track never restarts it. A stream that failed
        (expired URL, refused resume, decoder error) is started again with the
        fresh URL: reusing it would replay the track cut short.
        """
        key = self._cache_key(metadata)
        pa = self._cache.get(key)
        if pa is not None and pa.error is not None:
            self._cache.pop(key, None)
            self._close_later(pa)
            pa = None
        if pa is None:
            label = f"{metadata.artist} - {metadata.title}".strip(" -") or str(metadata.track_id)
            pa = ProgressiveAudio(
                url, label, session=self._session, on_change=self._evict_cache
            ).start()
            self._cache[key] = pa
        self._cache.move_to_end(key)
        self._evict_cache(keep=key)
        return pa

    def _evict_cache(self, keep: Optional[CacheKey] = None) -> None:
        """Drop the oldest cached tracks beyond the memory / count limits.

        The playing track and the armed next track are never evicted.
        """
        protected = {id(self._audio_data), id(self._next_stream), id(self._opening)}
        while True:
            total = sum(pa.nbytes for pa in self._cache.values())
            if total <= CACHE_MAX_BYTES and len(self._cache) <= CACHE_MAX_TRACKS:
                return
            victim = next(
                (k for k, pa in self._cache.items() if id(pa) not in protected and k != keep),
                None,
            )
            if victim is None:
                return
            pa = self._cache.pop(victim)
            self._close_later(pa)
            logger.debug(f"Cache: dropped track {victim[0]}")

    async def _open_audio(self, url: str, metadata: BackendTrackMetadata) -> tuple[AudioData, int]:
        """Start a track: streaming when available, whole-file otherwise."""
        if self._streaming:
            pa = self._cache_get_or_start(url, metadata)
            self._opening = pa
            try:
                await pa.wait_prebuffer()
                return pa, pa.sample_rate
            except Exception as e:  # noqa: BLE001
                logger.warning(f"Streaming start failed, downloading whole file: {e}")
                self._cache.pop(self._cache_key(metadata), None)
                await pa.close()
            finally:
                self._opening = None
        return await self._download_and_decode(url)

    async def _prefetch_stream(self, url: str, metadata: BackendTrackMetadata) -> ProgressiveAudio:
        """Next-track prefetch in streaming mode: done once the format is known.

        Cancelling this wrapper leaves the stream itself running in the cache.
        """
        key = self._cache_key(metadata)
        cached = self._cache.get(key)
        if (cached is None or cached.error is not None) and (
            self._estimated_decoded_bytes(metadata) > NEXT_STREAM_EARLY_MAX_BYTES
        ):
            await self._wait_for_next_stream_lead(metadata)
        pa = self._cache_get_or_start(url, metadata)
        self._next_stream = pa
        try:
            await pa.wait_header()
        except Exception as e:  # noqa: BLE001
            # Not streamable (e.g. Qobuz served an MP3 fallback): prefetch the
            # whole file instead; _decode() then decodes it as before.
            logger.info(f"Gapless: next track not streamable ({e}), downloading whole file")
            self._cache.pop(self._cache_key(metadata), None)
            if self._next_stream is pa:
                self._next_stream = None
            await pa.close()
            return await self._download(url)  # type: ignore[return-value]
        return pa

    @staticmethod
    def _estimated_decoded_bytes(metadata: BackendTrackMetadata) -> int:
        """Decoded float32 stereo size of a track, 0 when the format is unknown."""
        return int(metadata.duration_ms / 1000 * metadata.sample_rate * 2 * 4)

    def _remaining_play_seconds(self) -> Optional[float]:
        """Audio left in the current track, None when nothing is feeding."""
        if (
            self._feeding_task is None
            or self._feeding_task.done()
            or self._audio_data is None
            or self._sample_rate == 0
        ):
            return None
        buffered = self._ring_buffer.available() if self._ring_buffer else 0
        return (self._total_frames - self._frames_fed + buffered) / self._sample_rate

    async def _wait_for_next_stream_lead(self, metadata: BackendTrackMetadata) -> None:
        """Hold back a large next track until the current one nears its end.

        Returns at once when nothing is playing, e.g. on a manual skip to the
        armed track (play() cancels the feeder before taking the prefetch).
        """
        logged = False
        while True:
            remaining = self._remaining_play_seconds()
            if remaining is None or remaining <= NEXT_STREAM_LEAD_SECONDS:
                return
            if not logged:
                logger.info(
                    f"Gapless: next track {metadata.track_id} is large; streaming it "
                    f"{NEXT_STREAM_LEAD_SECONDS:.0f} s before the current track ends"
                )
                logged = True
            await asyncio.sleep(0.5)

    async def _download(self, url: str) -> bytes:
        """Download the audio file bytes."""
        logger.debug("Downloading audio from URL...")
        async with aiohttp.ClientSession() as session:
            async with session.get(url) as response:
                response.raise_for_status()
                data = await response.read()

        logger.debug(f"Downloaded {len(data)} bytes")
        return data

    async def _decode(self, data: Union[bytes, ProgressiveAudio]) -> tuple[AudioData, int]:
        """Decode audio bytes to a float32 numpy array in a worker thread.

        Decoding a full track blocks long enough to starve the feeding loop
        (and thus the ring buffer) if run on the event loop. A streaming
        prefetch is already decoding: it is returned as is.
        """
        if isinstance(data, ProgressiveAudio):
            if data.error is not None:
                # The prefetch failed after its header arrived. Refuse it, so
                # the caller downloads the track again with a fresh URL
                # instead of playing the part that arrived.
                raise RuntimeError(f"prefetched stream failed: {data.error}")
            return data, data.sample_rate
        import soundfile as sf

        audio_data, sample_rate = await asyncio.to_thread(
            sf.read, io.BytesIO(data), dtype="float32"
        )

        # Ensure 2D array (frames, channels)
        if audio_data.ndim == 1:
            audio_data = audio_data.reshape(-1, 1)

        logger.debug(f"Decoded: {len(audio_data)} frames, {audio_data.shape[1]}ch, {sample_rate}Hz")
        return audio_data, sample_rate

    async def _download_and_decode(self, url: str) -> tuple[AudioData, int]:
        """Download audio file and decode to float32 numpy array."""
        return await self._decode(await self._download(url))

    async def _feeding_loop(self) -> None:
        """Feed decoded audio to the ring buffer, transitioning gaplessly into
        the prefetched next track when one is armed."""
        try:
            while True:
                await self._feed_current_track()

                if await self._transition_to_next_track():
                    continue

                # No next track. Drain the tail, watching for a transition that
                # completes mid-drain (next track shorter than the buffer) and
                # for a late arm from the player after that callback fires.
                while self._ring_buffer.available() > 0:
                    if self._state == PlaybackState.STOPPED:
                        return
                    self._maybe_complete_transition()
                    if self._next_track_armed():
                        break
                    await asyncio.sleep(0.1)
                if self._next_track_armed():
                    continue
                self._maybe_complete_transition()

                # Track ended naturally. Pause the output: the callback then
                # writes silence without counting idle time as underruns.
                if self._stream:
                    self._stream.pause()
                self._notify_state_change(PlaybackState.STOPPED)
                self._notify_track_ended()
                return

        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"Feeding loop error: {e}")
            self._notify_state_change(PlaybackState.ERROR)
            self._notify_playback_error(str(e))

    async def _feed_current_track(self) -> None:
        """Feed the current track's remaining frames into the ring buffer."""
        assert self._ring_buffer is not None and self._audio_data is not None
        while True:
            source = self._audio_data if isinstance(self._audio_data, ProgressiveAudio) else None
            if source is not None:
                # The length is final once the download is complete
                self._total_frames = len(source)
            # A stream still decoding may be longer than it looks when its
            # header gave no length: only a finished one is over.
            still_growing = source is not None and not source.done
            if self._frames_fed >= self._total_frames and not still_growing:
                break
            # Handle seek
            if self._seek_target is not None:
                target = self._seek_target
                self._seek_target = None
                self._ring_buffer.clear()
                # Without a known length the target may not be decoded yet:
                # keep it, and the wait below holds until it arrives
                if source is not None and not source.length_known:
                    self._frames_fed = target
                else:
                    self._frames_fed = min(target, self._total_frames)
                logger.debug(f"Seek applied: jumping to frame {self._frames_fed}")
                if self._frames_fed >= self._total_frames and not still_growing:
                    break
                # Notify position immediately after seek
                position_ms = int(self._frames_fed / self._sample_rate * 1000)
                self._notify_position_update(position_ms)
                continue

            self._maybe_complete_transition()

            # Pace: wait if buffer is full enough
            if self._ring_buffer.fill_level() > BUFFER_HIGH_WATER:
                await asyncio.sleep(0.05)
                continue

            # Feed next chunk
            end = min(self._frames_fed + CHUNK_SIZE, self._total_frames)
            chunk = self._audio_data[self._frames_fed : end]
            if source is not None and len(chunk) == 0:
                # Decoding is behind playback: wait for more frames
                if source.done:
                    if source.error is not None:
                        logger.warning(
                            f"Track cut short: download failed at frame "
                            f"{self._frames_fed} ({source.error})"
                        )
                    self._total_frames = self._frames_fed
                    break
                await source.wait_for(self._frames_fed + 1, timeout=0.5)
                continue
            written = self._ring_buffer.write(chunk)
            self._frames_fed += written

            # Check buffer health
            self._check_buffer_status()

            # Notify position update (with buffer latency correction)
            self._notify_position_update(self._playback_position_ms())

            await asyncio.sleep(0)  # Yield to event loop

    async def _cancel_feeding(self) -> None:
        """Cancel the current feeding task if running."""
        if self._feeding_task and not self._feeding_task.done():
            self._feeding_task.cancel()
            try:
                await self._feeding_task
            except asyncio.CancelledError:
                pass
        self._feeding_task = None

    # =========================================================================
    # Gapless Playback
    # =========================================================================

    @property
    def supports_gapless(self) -> bool:
        """Gapless is supported by prefetching the next track."""
        return True

    async def set_next_track(
        self, url: str, metadata: BackendTrackMetadata, queue_item_id: int = 0
    ) -> bool:
        """Prefetch the next track so the feeding loop can transition without a gap.

        Only the compressed bytes are downloaded up front; decoding happens at
        transition time (in a worker thread, with the buffered tail of the
        current track as cushion) to avoid holding two fully decoded tracks in
        memory for the whole duration of the current one.
        """
        await self.clear_next_track()
        self._next_track_meta = metadata
        if self._streaming:
            cached = self._cache.get(self._cache_key(metadata))
            self._next_prefetch_task = asyncio.create_task(self._prefetch_stream(url, metadata))
            if cached is not None and cached.error is None:
                state = "complete" if cached.done else "in progress"
                logger.debug(f"Gapless: next track {metadata.track_id} already cached ({state})")
            else:
                logger.info(f"Gapless: streaming next track {metadata.track_id} in advance")
        else:
            self._next_prefetch_task = asyncio.create_task(self._download(url))
            logger.debug(f"Gapless: prefetching next track {metadata.track_id}")
        return True

    async def clear_next_track(self) -> None:
        """Cancel and discard the prefetched next track."""
        tasks = (self._next_prefetch_task, self._next_decode_task)
        self._next_prefetch_task = None
        self._next_decode_task = None
        self._next_track_meta = None
        # Streaming: the stream itself stays in the cache for a later re-arm,
        # unless that puts the cache over budget
        self._next_stream = None
        self._evict_cache()
        for task in tasks:
            if task is None:
                continue
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as e:
                logger.warning(f"Gapless: discarding failed next-track prefetch: {e}")

    def _next_track_armed(self) -> bool:
        """Whether a next track is currently prefetching or prefetched."""
        return self._next_prefetch_task is not None

    async def _take_next_track_audio(self) -> Optional[tuple[AudioData, int]]:
        """Wait for the armed next track's download, then decode it.

        Returns None when no next track is armed, the prefetch was cancelled,
        the download stalled past the drained buffer's grace period, or the
        download/decode failed — the caller then falls back to the normal
        (gapped) track-end path.
        """
        loop = asyncio.get_running_loop()
        empty_since: Optional[float] = None

        # Poll instead of awaiting the task directly: clear_next_track()
        # cancelling the prefetch must not cancel the feeding loop with it,
        # and a re-arm mid-wait should be picked up seamlessly.
        while True:
            if self._next_decode_task is not None:
                # Cancelling the old feeder on a manual skip must not discard
                # a decode running in a worker thread. The new play awaits it.
                decode_task = self._next_decode_task
                try:
                    audio = await asyncio.shield(decode_task)
                except asyncio.CancelledError:
                    if decode_task.cancelled():
                        if self._next_decode_task is not decode_task:
                            continue  # clear_next_track() may have armed a replacement.
                        await self.clear_next_track()
                        return None
                    raise
                except Exception as e:
                    if self._next_decode_task is not decode_task:
                        continue
                    logger.warning(f"Gapless: next track decode failed: {e}")
                    await self.clear_next_track()
                    return None
                if self._next_decode_task is not decode_task:
                    continue  # A queue edit replaced this prefetch during decoding.
                self._next_prefetch_task = None
                return audio

            task = self._next_prefetch_task
            if task is None:
                return None

            if task.done():
                if task.cancelled():
                    await self.clear_next_track()
                    return None
                exc = task.exception()
                if exc is not None:
                    logger.warning(f"Gapless: next track download failed: {exc}")
                    await self.clear_next_track()
                    return None
                self._next_decode_task = asyncio.create_task(self._decode(task.result()))
                continue

            # Still downloading. The unplayed buffer tail is the time cushion;
            # give up shortly after it runs dry so playback doesn't hang silent.
            if self._ring_buffer is None or self._ring_buffer.available() == 0:
                now = loop.time()
                if empty_since is None:
                    empty_since = now
                elif now - empty_since > NEXT_TRACK_GRACE_SECONDS:
                    logger.warning(
                        "Gapless: next track still downloading after buffer "
                        "drained; falling back to normal track advance"
                    )
                    await self.clear_next_track()
                    return None
            else:
                empty_since = None

            await asyncio.sleep(0.05)

    async def _transition_to_next_track(self) -> bool:
        """Switch feeding to the prefetched next track, if one is armed.

        Returns True when the swap happened and feeding should continue.
        """
        if not self._next_track_armed():
            return False
        next_audio = await self._take_next_track_audio()
        if next_audio is None:
            return False

        old_buffer = self._ring_buffer
        if old_buffer is None:
            return False

        audio_data, sample_rate = next_audio
        channels = audio_data.shape[1] if audio_data.ndim > 1 else 1

        same_format = sample_rate == self._sample_rate and channels == old_buffer.channels

        if same_format:
            # Keep feeding the same ring buffer: the old track's tail drains
            # ahead of the new track's first frames — a true zero-gap.
            self._prev_total_frames = self._total_frames
            self._transition_pending = True
        else:
            # Format change: the stream must be reopened, so let the old track
            # finish draining first. The gap is just the reconfiguration time.
            logger.debug(
                f"Gapless: format change ({self._sample_rate}Hz/"
                f"{old_buffer.channels}ch -> {sample_rate}Hz/{channels}ch), "
                f"draining before reconfigure"
            )
            while old_buffer.available() > 0:
                if self._state == PlaybackState.STOPPED:
                    return False
                await asyncio.sleep(0.05)

            buffer_frames = int(sample_rate * BUFFER_SECONDS)
            self._ring_buffer = RingBuffer(buffer_frames, channels)
            self._sample_rate = sample_rate
            if self._stream:
                self._stream.set_ring_buffer(self._ring_buffer)
                self._stream.open(sample_rate, channels)
                self._stream.start()
            self._transition_pending = False
            self._forget_consumed_next_track()
            logger.info("Gapless: transitioned to next track (format change)")
            self._notify_next_track_started()

        self._audio_data = audio_data
        self._total_frames = len(audio_data)
        self._frames_fed = 0
        self._seek_target = None
        # The finished track is no longer protected: drop it if over budget
        self._evict_cache()
        return True

    def _maybe_complete_transition(self) -> None:
        """Fire the next-track-started callback once the old track's tail has
        fully left the ring buffer (everything still buffered is new audio)."""
        if not self._transition_pending:
            return
        available = self._ring_buffer.available() if self._ring_buffer else 0
        if self._frames_fed >= available:
            self._transition_pending = False
            self._forget_consumed_next_track()
            logger.info("Gapless: transitioned to next track")
            self._notify_next_track_started()

    def _forget_consumed_next_track(self) -> None:
        """Release retained decoding once the audible track boundary is crossed."""
        if self._next_prefetch_task is None:
            self._next_decode_task = None
            self._next_track_meta = None

    def _playback_position_ms(self) -> int:
        """Current position accounting for buffer latency and, mid-transition,
        for the old track's tail still draining from the buffer."""
        if self._sample_rate == 0:
            return 0

        available = self._ring_buffer.available() if self._ring_buffer else 0

        if self._transition_pending and available > self._frames_fed:
            # Buffer still holds old-track frames: report the old track's position
            old_remaining = available - self._frames_fed
            position_frames = max(0, self._prev_total_frames - old_remaining)
        else:
            position_frames = max(0, self._frames_fed - available)

        return int(position_frames / self._sample_rate * 1000)

    async def pause(self) -> None:
        if self._stream:
            self._stream.pause()
        self._notify_state_change(PlaybackState.PAUSED)

    async def resume(self) -> bool:
        # Resume only makes sense with a track loaded (paused mid-play). The
        # stream object survives stop(), so checking it alone would report a
        # phantom PLAYING state with nothing to play.
        if not self._stream or self._audio_data is None:
            return False
        self._stream.resume()
        self._notify_state_change(PlaybackState.PLAYING)
        return True

    async def stop(self, *, next_track_id: Optional[str] = None) -> None:
        await self._cancel_feeding()
        self._transition_pending = False
        if self._next_track_meta is None or self._next_track_meta.track_id != next_track_id:
            await self.clear_next_track()
        if self._ring_buffer:
            self._ring_buffer.clear()
        if self._stream:
            self._stream.stop()
        self._frames_fed = 0
        self._audio_data = None
        # A stopped track is no longer protected: release it if over budget
        self._evict_cache()
        self._notify_state_change(PlaybackState.STOPPED)

    async def seek(self, position_ms: int) -> None:
        """Seek to position in current track."""
        if self._sample_rate == 0 or self._audio_data is None:
            return

        target_frame = int(position_ms / 1000 * self._sample_rate)

        # Edge case: seek beyond duration → trigger track end. A stream whose
        # header gave no length is only known to end once it is downloaded.
        length_known = (
            not isinstance(self._audio_data, ProgressiveAudio) or self._audio_data.length_known
        )
        if length_known and target_frame >= self._total_frames:
            logger.debug(f"Seek beyond duration ({position_ms}ms), ending track")
            await self._cancel_feeding()
            if self._ring_buffer:
                self._ring_buffer.clear()
            self._frames_fed = self._total_frames
            self._notify_state_change(PlaybackState.STOPPED)
            self._notify_track_ended()
            return

        # Edge case: seek to negative → clamp to 0
        target_frame = max(0, target_frame)

        logger.debug(f"Seek to {position_ms}ms (frame {target_frame})")
        self._seek_target = target_frame

        # If no feeding loop is running (e.g., paused after track end),
        # update position directly
        if self._feeding_task is None or self._feeding_task.done():
            if self._ring_buffer:
                self._ring_buffer.clear()
            self._frames_fed = target_frame

    async def get_position(self) -> int:
        """Get current playback position accounting for buffer latency."""
        return self._playback_position_ms()

    async def set_volume(self, level: int) -> None:
        self._volume = max(0, min(100, level))
        if self._stream:
            self._stream.set_volume(level)

    async def get_volume(self) -> int:
        return self._volume

    async def get_state(self) -> PlaybackState:
        return self._state

    async def get_buffer_status(self) -> BufferStatus:
        """Get buffer health based on ring buffer fill level."""
        if not self._ring_buffer:
            return BufferStatus.OK

        level = self._ring_buffer.fill_level()

        if level == 0.0:
            return BufferStatus.EMPTY
        elif level < 0.10:
            return BufferStatus.LOW
        elif level >= 1.0:
            return BufferStatus.FULL
        else:
            return BufferStatus.OK

    def _check_buffer_status(self) -> None:
        """Check and notify buffer status changes."""
        if not self._ring_buffer:
            return

        level = self._ring_buffer.fill_level()

        if level == 0.0:
            status = BufferStatus.EMPTY
        elif level < 0.10:
            status = BufferStatus.LOW
        elif level >= 1.0:
            status = BufferStatus.FULL
        else:
            status = BufferStatus.OK

        if status != self._last_buffer_status:
            self._last_buffer_status = status
            self._notify_buffer_status(status)

            if status == BufferStatus.EMPTY:
                logger.warning("Audio buffer underrun — audio may glitch")

    async def connect(self) -> bool:
        """Initialize connection — resolve device and create audio stream."""
        try:
            self._device_info = resolve_device(self._device_config)
            self.name = f"Local: {self._device_info.name}"

            # Create audio output stream (not opened until play)
            self._stream = AudioOutputStream(
                device_index=self._device_info.index,
                ring_buffer=RingBuffer(1, 2),  # Placeholder, replaced per-track
                blocksize=self._buffer_size,
            )

            self._is_connected = True
            logger.info(
                f"Audio output device: {self._device_info.name} "
                f"({int(self._device_info.default_samplerate)} Hz, "
                f"{self._device_info.channels}ch)"
            )
            return True
        except (ValueError, ImportError) as e:
            logger.error(f"Failed to initialize audio device: {e}")
            return False

    async def disconnect(self) -> None:
        await self.stop()
        cached, self._cache = list(self._cache.values()), OrderedDict()
        for pa in cached:
            await pa.close()
        if self._closing:
            await asyncio.gather(*self._closing, return_exceptions=True)
        if self._http is not None:
            await self._http.close()
            self._http = None
        if self._stream:
            self._stream.close()
            self._stream = None
        self._is_connected = False

    def get_info(self) -> BackendInfo:
        return BackendInfo(
            backend_type="local",
            name=self.name,
            device_id=f"local-{self._device_config}",
        )
