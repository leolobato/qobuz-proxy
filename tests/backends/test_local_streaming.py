"""Streaming (progressive download + ffmpeg decode) for the local backend."""

import asyncio
import io
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
import soundfile as sf
from aiohttp import web

from qobuz_proxy.backends.local import progressive
from qobuz_proxy.backends.local.backend import LocalAudioBackend
from qobuz_proxy.backends.local.progressive import ProgressiveAudio, parse_streaminfo
from qobuz_proxy.backends.types import BackendTrackMetadata, PlaybackState

pytestmark = pytest.mark.skipif(progressive.ffmpeg_path() is None, reason="needs ffmpeg")

RATE = 44100
SECONDS = 6
_SD_PATCH = "qobuz_proxy.backends.local.device._import_sounddevice"


def _make_flac(seconds: float = SECONDS, rate: int = RATE) -> tuple[bytes, np.ndarray]:
    t = np.arange(int(seconds * rate)) / rate
    left = 0.5 * np.sin(2 * np.pi * 440 * t)
    right = 0.5 * np.sin(2 * np.pi * 660 * t)
    pcm = np.stack([left, right], axis=1).astype(np.float32)
    buf = io.BytesIO()
    sf.write(buf, pcm, rate, format="FLAC", subtype="PCM_16")
    return buf.getvalue(), pcm


FLAC, PCM = _make_flac()


class _Server:
    """Serves FLAC bytes slowly; can drop the first connection mid-way."""

    def __init__(self, data: bytes, rate_bps: float = 400_000, drop_at: int = 0):
        self.data = data
        self.rate_bps = rate_bps
        self.drop_at = drop_at
        self.requests: list[str] = []

    async def handle(self, request: web.Request) -> web.StreamResponse:
        rng = request.headers.get("Range", "")
        self.requests.append(rng)
        start = int(rng.split("=")[1].rstrip("-")) if rng else 0
        resp = web.StreamResponse(status=206 if rng else 200)
        resp.content_length = len(self.data) - start
        await resp.prepare(request)
        pos = start
        step = 8192
        while pos < len(self.data):
            if self.drop_at and len(self.requests) == 1 and pos >= self.drop_at:
                request.transport.close()  # simulate a network cut
                return resp
            await resp.write(self.data[pos : pos + step])
            pos += step
            await asyncio.sleep(step / self.rate_bps)
        await resp.write_eof()
        return resp


@pytest.fixture
async def serve():
    runners = []

    async def _start(server: _Server) -> str:
        app = web.Application()
        app.router.add_get("/t.flac", server.handle)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        runners.append(runner)
        port = site._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}/t.flac"

    yield _start
    for r in runners:
        await r.cleanup()
    if progressive._session is not None:
        await progressive._session.close()
        progressive._session = None


def test_parse_streaminfo():
    rate, channels, total = parse_streaminfo(FLAC[:42])
    assert (rate, channels, total) == (RATE, 2, len(PCM))
    assert parse_streaminfo(b"ID3" + FLAC[:60]) is None


async def test_first_audio_long_before_download_ends(serve):
    # ~6 s of FLAC served at ~400 kB/s: whole file takes ~1-2 s
    srv = _Server(FLAC, rate_bps=150_000)
    url = await serve(srv)
    pa = ProgressiveAudio(url, "t").start()
    await pa.wait_prebuffer()
    assert not pa.done
    assert pa.frames_available >= RATE * progressive.PREBUFFER_SECONDS
    assert len(pa) == len(PCM)  # length known from STREAMINFO
    await pa.wait_done()
    assert pa.done and pa.error is None
    decoded = pa[0 : len(pa)]
    assert decoded.shape == PCM.shape
    assert np.max(np.abs(decoded - PCM)) < 1e-3


async def test_resume_after_network_cut(serve):
    srv = _Server(FLAC, rate_bps=2_000_000, drop_at=len(FLAC) // 2)
    url = await serve(srv)
    pa = ProgressiveAudio(url, "t").start()
    await pa.wait_done()
    assert pa.error is None
    assert len(srv.requests) == 2 and srv.requests[1].startswith("bytes=")
    assert np.max(np.abs(pa[0 : len(pa)] - PCM)) < 1e-3


def _mock_sd():
    sd = MagicMock()
    sd.query_devices.return_value = [
        {"name": "Test Output", "max_output_channels": 2, "max_input_channels": 0,
         "default_samplerate": 44100.0},
    ]
    sd.default.device = (0, 0)
    return sd


def _meta(track_id: str) -> BackendTrackMetadata:
    return BackendTrackMetadata(track_id=track_id, title="T", artist="A", album="B",
                                duration_ms=SECONDS * 1000, sample_rate=RATE, bit_depth=16)


async def _backend() -> LocalAudioBackend:
    backend = LocalAudioBackend(device="default", buffer_size=2048, streaming=True)
    with patch(_SD_PATCH, return_value=_mock_sd()):
        await backend.connect()
    for name in ("set_ring_buffer", "open", "start", "stop", "pause"):
        setattr(backend._stream, name, MagicMock())
    return backend


async def test_play_starts_before_download_complete_and_feeds_all(serve):
    srv = _Server(FLAC, rate_bps=150_000)
    url = await serve(srv)
    backend = await _backend()
    await backend.play(url, _meta("1"))
    assert backend._state == PlaybackState.PLAYING
    assert isinstance(backend._audio_data, ProgressiveAudio)
    assert not backend._audio_data.done
    # Drain the ring buffer like the audio callback would, until the end
    fed = []
    for _ in range(400):
        rb = backend._ring_buffer
        n = rb.available()
        if n:
            fed.append(rb.read(n))
        if backend._feeding_task.done():
            break
        await asyncio.sleep(0.02)
    rb = backend._ring_buffer
    if rb.available():
        fed.append(rb.read(rb.available()))
    out = np.concatenate(fed)
    assert len(out) == len(PCM)
    assert np.max(np.abs(out - PCM)) < 1e-3
    await backend.stop()


async def test_rearming_same_next_track_does_not_restart_download(serve):
    srv = _Server(FLAC, rate_bps=150_000)
    url = await serve(srv)
    backend = await _backend()
    await backend.set_next_track(url, _meta("2"))
    await asyncio.sleep(0.3)
    await backend.clear_next_track()  # what the player does before a re-arm
    await backend.set_next_track(url, _meta("2"))
    await asyncio.sleep(0.3)
    await backend.set_next_track(url, _meta("2"))
    pa = backend._cache[("2", RATE, 16)]
    await pa.wait_done()
    assert len(srv.requests) == 1
    # A manual skip to that track then starts instantly from the cache
    await backend.play(url, _meta("2"))
    assert backend._audio_data is pa
    assert len(srv.requests) == 1
    await backend.stop()


async def test_gapless_transition_into_streaming_next_track(serve):
    flac1, pcm1 = _make_flac(seconds=2)
    url1 = await serve(_Server(flac1, rate_bps=5_000_000))
    url2 = await serve(_Server(FLAC, rate_bps=150_000))  # next track still arriving
    backend = await _backend()
    started = []
    backend.on_next_track_started = lambda *a, **k: started.append(1)
    backend._notify_next_track_started = lambda: started.append(1)
    await backend.play(url1, _meta("1"))
    await backend.set_next_track(url2, _meta("2"))
    fed = []
    for _ in range(600):
        rb = backend._ring_buffer
        n = rb.available()
        if n:
            fed.append(rb.read(n))
        if backend._feeding_task.done():
            break
        await asyncio.sleep(0.02)
    rb = backend._ring_buffer
    if rb.available():
        fed.append(rb.read(rb.available()))
    out = np.concatenate(fed)
    assert started
    assert len(out) == len(pcm1) + len(PCM)
    assert np.max(np.abs(out[len(pcm1):] - PCM)) < 1e-3
    await backend.stop()


async def test_non_flac_next_track_falls_back_to_whole_file(serve):
    buf = io.BytesIO()
    sf.write(buf, PCM[: RATE], RATE, format="WAV")  # stands in for an MP3 fallback
    url = await serve(_Server(buf.getvalue(), rate_bps=5_000_000))
    backend = await _backend()
    await backend.set_next_track(url, _meta("9"))
    audio = await backend._take_next_track_audio()
    assert audio is not None
    data, rate = audio
    assert rate == RATE and len(data) == RATE
    await backend.stop()
