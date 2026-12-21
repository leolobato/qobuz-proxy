"""
Progressive (streaming) download and decode of a Qobuz FLAC track.

The original local backend downloads the whole file, then decodes it, and
only then starts playing: on a Raspberry Pi over Wi-Fi a track start took a
median 6 s, and up to 40 s when the CDN was slow.

ProgressiveAudio starts decoding with the first kilobytes: the HTTP body is
piped into an ``ffmpeg`` process that writes raw float32 PCM, which is
appended to a pre-allocated array as it arrives. Playback can start as soon
as a fraction of a second is decoded, and the rest keeps arriving faster
than real time.

The object duck-types the decoded numpy array the backend used before
(``len()``, ``shape``, ``ndim``, slicing), so the feeding loop is unchanged:
a slice past the decoded part is simply shorter, and the loop waits with
``wait_for()``.

Downloads use a shared keep-alive session, a stall timeout, and resume with an
HTTP Range request after a network error, feeding the same decoder.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import struct
import time
from typing import Optional

import aiohttp
import numpy as np

logger = logging.getLogger(__name__)

HTTP_CHUNK = 64 * 1024
STALL_TIMEOUT = 15.0  # seconds without a byte before a retry
CONNECT_TIMEOUT = 10.0
MAX_RETRIES = 5
# Frames decoded before play may start (also enough to cover a slow restart)
PREBUFFER_SECONDS = 1.0

_session: Optional[aiohttp.ClientSession] = None


def ffmpeg_path() -> Optional[str]:
    return shutil.which("ffmpeg")


def _get_session() -> aiohttp.ClientSession:
    """One keep-alive session for every download (bound to the running loop)."""
    global _session
    loop = asyncio.get_running_loop()
    if _session is None or _session.closed or getattr(_session, "_loop", loop) is not loop:
        _session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(
                total=None, connect=CONNECT_TIMEOUT, sock_read=STALL_TIMEOUT
            )
        )
    return _session


def parse_streaminfo(head: bytes) -> Optional[tuple[int, int, int]]:
    """Return (sample_rate, channels, total_frames) from a FLAC header.

    ``head`` must start with ``fLaC`` followed by the STREAMINFO block
    (always the first metadata block). total_frames is 0 when unknown.
    """
    if len(head) < 42 or head[:4] != b"fLaC" or (head[4] & 0x7F) != 0:
        return None
    info = head[8:42]
    # bytes 10..17 of STREAMINFO: 20 bits rate, 3 bits channels-1,
    # 5 bits bps-1, 36 bits total samples
    (packed,) = struct.unpack(">Q", info[10:18])
    sample_rate = packed >> 44
    channels = ((packed >> 41) & 0x7) + 1
    total = packed & 0xFFFFFFFFF
    if sample_rate == 0:
        return None
    return sample_rate, channels, total


class ProgressiveAudio:
    """A track being downloaded and decoded, readable while it grows."""

    def __init__(self, url: str, label: str = "") -> None:
        self.url = url
        self.label = label or url[:40]
        self.sample_rate = 0
        self.channels = 2
        self._expected = 0  # total frames from STREAMINFO (0 = unknown)
        self._data = np.zeros((0, 2), dtype=np.float32)
        self._decoded = 0
        self.done = False
        self.error: Optional[BaseException] = None
        self.bytes_downloaded = 0
        self._header = asyncio.Event()
        self._progress = asyncio.Event()
        self._task: Optional[asyncio.Task[None]] = None
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._started = time.monotonic()
        self.first_audio_s: Optional[float] = None

    # ------------------------------------------------------------------
    # Array-like view used by the feeding loop
    # ------------------------------------------------------------------
    def __len__(self) -> int:
        if self.done:
            return self._decoded
        return max(self._expected, self._decoded)

    @property
    def ndim(self) -> int:
        return 2

    @property
    def shape(self) -> tuple[int, int]:
        return (len(self), self.channels)

    @property
    def frames_available(self) -> int:
        return self._decoded

    @property
    def nbytes(self) -> int:
        return int(self._data.nbytes)

    def __getitem__(self, key):  # type: ignore[no-untyped-def]
        if isinstance(key, slice):
            start, stop, step = key.indices(self._decoded)
            return self._data[start:stop:step]
        raise TypeError("ProgressiveAudio only supports slicing")

    # ------------------------------------------------------------------
    def start(self) -> "ProgressiveAudio":
        self._task = asyncio.create_task(self._run())
        return self

    async def wait_header(self) -> None:
        """Wait until the format is known (raises on failure)."""
        while not self._header.is_set():
            if self.error is not None:
                raise self.error
            if self.done:
                raise RuntimeError("stream ended before the FLAC header")
            self._progress.clear()
            await self._progress.wait()

    async def wait_for(self, frames: int, timeout: Optional[float] = None) -> bool:
        """Wait until ``frames`` frames are decoded or the track is complete.

        Returns True when the frames are there (or the track ended).
        """
        deadline = None if timeout is None else time.monotonic() + timeout
        while self._decoded < frames and not self.done:
            self._progress.clear()
            if deadline is None:
                await self._progress.wait()
            else:
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                try:
                    await asyncio.wait_for(self._progress.wait(), left)
                except asyncio.TimeoutError:
                    return False
        return self._decoded >= frames or self.done

    async def wait_done(self) -> None:
        """Wait until the download and decode are finished (or failed)."""
        if self._task is not None:
            await asyncio.shield(self._task)

    async def wait_prebuffer(self) -> None:
        await self.wait_header()
        await self.wait_for(int(self.sample_rate * PREBUFFER_SECONDS))
        if self._decoded == 0 and self.error is not None:
            raise self.error

    async def close(self) -> None:
        """Stop downloading and decoding (keeps what is already decoded)."""
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._kill()

    def _kill(self) -> None:
        if self._proc is not None and self._proc.returncode is None:
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass

    def _signal(self) -> None:
        self._progress.set()

    # ------------------------------------------------------------------
    async def _run(self) -> None:
        try:
            await self._download_and_decode()
        except asyncio.CancelledError:
            self._kill()
            raise
        except Exception as e:  # noqa: BLE001
            self.error = e
            logger.warning(f"Streaming download failed ({self.label}): {e}")
        finally:
            self.done = True
            if self._decoded and self._decoded < len(self._data):
                self._data = self._data[: self._decoded]
            self._signal()
            elapsed = time.monotonic() - self._started
            if self.error is None:
                logger.info(
                    f"Download complete ({self.label}): "
                    f"{self.bytes_downloaded / 1e6:.1f} MB in {elapsed:.1f} s, "
                    f"{self._decoded} frames"
                )

    async def _download_and_decode(self) -> None:
        head = b""
        reader_task: Optional[asyncio.Task[None]] = None
        retries = 0
        while True:
            headers = {}
            if self.bytes_downloaded:
                headers["Range"] = f"bytes={self.bytes_downloaded}-"
            try:
                session = _get_session()
                async with session.get(self.url, headers=headers) as resp:
                    if self.bytes_downloaded and resp.status != 206:
                        raise RuntimeError(f"resume refused (HTTP {resp.status})")
                    resp.raise_for_status()
                    async for chunk in resp.content.iter_chunked(HTTP_CHUNK):
                        self.bytes_downloaded += len(chunk)
                        if self._proc is None:
                            head += chunk
                            if len(head) < 42:
                                continue
                            info = parse_streaminfo(head)
                            if info is None:
                                raise RuntimeError("not a FLAC stream")
                            self._configure(*info)
                            await self._spawn_decoder()
                            reader_task = asyncio.create_task(self._read_pcm())
                            chunk, head = head, b""
                        assert self._proc is not None and self._proc.stdin is not None
                        self._proc.stdin.write(chunk)
                        await self._proc.stdin.drain()
                break  # body complete
            except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionError) as e:
                retries += 1
                if retries > MAX_RETRIES:
                    raise RuntimeError(f"download failed after {MAX_RETRIES} retries: {e}")
                logger.warning(
                    f"Download interrupted ({self.label}) at "
                    f"{self.bytes_downloaded / 1e6:.1f} MB: {e!r}; resuming ({retries})"
                )
                await asyncio.sleep(min(2.0, 0.3 * retries))

        if self._proc is None:
            raise RuntimeError("empty stream")
        assert self._proc.stdin is not None
        self._proc.stdin.close()
        if reader_task is not None:
            await reader_task
        rc = await self._proc.wait()
        if rc != 0 and self._decoded == 0:
            raise RuntimeError(f"ffmpeg exited with {rc}")

    def _configure(self, sample_rate: int, channels: int, total: int) -> None:
        self.sample_rate = sample_rate
        self.channels = channels
        self._expected = total
        size = total if total else sample_rate * 60
        self._data = np.zeros((size, channels), dtype=np.float32)
        self._header.set()
        self._signal()

    async def _spawn_decoder(self) -> None:
        exe = ffmpeg_path()
        if exe is None:
            raise RuntimeError("ffmpeg not found")
        self._proc = await asyncio.create_subprocess_exec(
            exe, "-nostdin", "-hide_banner", "-loglevel", "error",
            "-f", "flac", "-i", "pipe:0",
            "-f", "f32le", "-acodec", "pcm_f32le", "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )

    async def _read_pcm(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        frame_bytes = 4 * self.channels
        pending = b""
        while True:
            block = await self._proc.stdout.read(256 * 1024)
            if not block:
                break
            pending += block
            usable = len(pending) - len(pending) % frame_bytes
            if usable == 0:
                continue
            frames = np.frombuffer(pending[:usable], dtype=np.float32).reshape(
                -1, self.channels
            )
            pending = pending[usable:]
            self._append(frames)

    def _append(self, frames: np.ndarray) -> None:
        end = self._decoded + len(frames)
        if end > len(self._data):
            grow = max(end, len(self._data) * 2)
            new = np.zeros((grow, self.channels), dtype=np.float32)
            new[: self._decoded] = self._data[: self._decoded]
            self._data = new
        self._data[self._decoded : end] = frames
        if self._decoded == 0:
            self.first_audio_s = time.monotonic() - self._started
        self._decoded = end
        self._signal()
