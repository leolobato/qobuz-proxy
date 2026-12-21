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
        {
            "name": "Test Output",
            "max_output_channels": 2,
            "max_input_channels": 0,
            "default_samplerate": 44100.0,
        },
    ]
    sd.default.device = (0, 0)
    return sd


def _meta(track_id: str) -> BackendTrackMetadata:
    return BackendTrackMetadata(
        track_id=track_id,
        title="T",
        artist="A",
        album="B",
        duration_ms=SECONDS * 1000,
        sample_rate=RATE,
        bit_depth=16,
    )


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
    assert np.max(np.abs(out[len(pcm1) :] - PCM)) < 1e-3
    await backend.stop()


async def test_non_flac_next_track_falls_back_to_whole_file(serve):
    buf = io.BytesIO()
    sf.write(buf, PCM[:RATE], RATE, format="WAV")  # stands in for an MP3 fallback
    url = await serve(_Server(buf.getvalue(), rate_bps=5_000_000))
    backend = await _backend()
    await backend.set_next_track(url, _meta("9"))
    audio = await backend._take_next_track_audio()
    assert audio is not None
    data, rate = audio
    assert rate == RATE and len(data) == RATE
    await backend.stop()


# ---------------------------------------------------------------------------
# Review fixes (#67)
# ---------------------------------------------------------------------------


class _NoRangeServer(_Server):
    """Cuts every response halfway and ignores Range: resume is impossible."""

    async def handle(self, request: web.Request) -> web.StreamResponse:
        self.requests.append(request.headers.get("Range", ""))
        resp = web.StreamResponse(status=200)
        resp.content_length = len(self.data)
        await resp.prepare(request)
        if self.drop_at:
            await resp.write(self.data[: self.drop_at])
            request.transport.close()
            return resp
        await resp.write(self.data)
        await resp.write_eof()
        return resp


def _without_length(flac: bytes) -> bytes:
    """Zero STREAMINFO's total-samples field (allowed: "unknown")."""
    data = bytearray(flac)
    data[21] &= 0xF0
    data[22:26] = b"\x00\x00\x00\x00"
    return bytes(data)


async def _drain_until_done(backend: LocalAudioBackend, rounds: int = 600) -> np.ndarray:
    fed = []
    for _ in range(rounds):
        rb = backend._ring_buffer
        if rb.available():
            fed.append(rb.read(rb.available()))
        if backend._feeding_task.done():
            break
        await asyncio.sleep(0.02)
    rb = backend._ring_buffer
    if rb.available():
        fed.append(rb.read(rb.available()))
    return np.concatenate(fed) if fed else np.zeros((0, 2), dtype=np.float32)


async def test_replay_after_failed_download_downloads_again(serve):
    srv = _NoRangeServer(FLAC, drop_at=len(FLAC) // 2)
    url = await serve(srv)
    backend = await _backend()
    await backend.play(url, _meta("t"))
    failed = backend._audio_data
    await failed.wait_done()
    assert failed.error is not None
    await backend.stop()
    srv.drop_at = 0  # the CDN works again
    before = len(srv.requests)
    await backend.play(url, _meta("t"))
    assert backend._audio_data is not failed
    assert len(srv.requests) == before + 1
    out = await _drain_until_done(backend)
    assert len(out) == len(PCM)
    await backend.disconnect()


async def test_track_without_length_in_header_plays_to_the_end(serve):
    url = await serve(_Server(_without_length(FLAC), rate_bps=150_000))
    backend = await _backend()
    await backend.play(url, _meta("u"))
    out = await _drain_until_done(backend)
    assert len(out) == len(PCM)
    assert np.max(np.abs(out - PCM)) < 1e-3
    await backend.disconnect()


async def test_seek_past_decoded_part_of_unknown_length_track_waits(serve):
    url = await serve(_Server(_without_length(FLAC), rate_bps=150_000))
    backend = await _backend()
    ended = []
    backend._notify_track_ended = lambda: ended.append(1)
    await backend.play(url, _meta("u"))
    assert not backend._audio_data.done
    await backend.seek(4000)  # well past what is decoded so far
    assert not ended
    await backend.disconnect()


async def test_large_next_track_waits_for_lead_time(serve, monkeypatch):
    from qobuz_proxy.backends.local import backend as backend_mod

    monkeypatch.setattr(backend_mod, "NEXT_STREAM_EARLY_MAX_BYTES", 0)
    monkeypatch.setattr(backend_mod, "NEXT_STREAM_LEAD_SECONDS", 3.0)
    monkeypatch.setattr(backend_mod, "BUFFER_SECONDS", 1)
    url1 = await serve(_Server(FLAC, rate_bps=5_000_000))
    srv2 = _Server(FLAC, rate_bps=5_000_000)
    url2 = await serve(srv2)
    backend = await _backend()
    await backend.play(url1, _meta("1"))
    await backend.set_next_track(url2, _meta("2"))
    await asyncio.sleep(0.3)
    assert srv2.requests == []  # 6 s track, 3 s lead: not yet
    # Consume audio in real time-ish until the transition happened
    out = await _drain_until_done_with_pace(backend, srv2)
    assert len(srv2.requests) == 1
    assert len(out) == 2 * len(PCM)
    await backend.disconnect()


async def _drain_until_done_with_pace(backend: LocalAudioBackend, srv2: _Server) -> np.ndarray:
    fed = []
    for _ in range(2000):
        rb = backend._ring_buffer
        n = min(rb.available(), RATE // 10)  # ~10x real time
        if n:
            fed.append(rb.read(n))
        if backend._feeding_task.done():
            break
        await asyncio.sleep(0.01)
    rb = backend._ring_buffer
    if rb.available():
        fed.append(rb.read(rb.available()))
    return np.concatenate(fed)


async def test_skip_to_held_back_next_track_starts_it_at_once(serve, monkeypatch):
    from qobuz_proxy.backends.local import backend as backend_mod

    monkeypatch.setattr(backend_mod, "NEXT_STREAM_EARLY_MAX_BYTES", 0)
    monkeypatch.setattr(backend_mod, "NEXT_STREAM_LEAD_SECONDS", 3.0)
    url1 = await serve(_Server(FLAC, rate_bps=150_000))
    srv2 = _Server(FLAC, rate_bps=5_000_000)
    url2 = await serve(srv2)
    backend = await _backend()
    await backend.play(url1, _meta("1"))
    await backend.set_next_track(url2, _meta("2"))
    await asyncio.sleep(0.2)
    assert srv2.requests == []
    await asyncio.wait_for(backend.play(url2, _meta("2")), timeout=5)
    assert backend._state == PlaybackState.PLAYING
    assert len(srv2.requests) == 1
    await backend.disconnect()


async def test_stop_releases_track_over_cache_budget(serve, monkeypatch):
    from qobuz_proxy.backends.local import backend as backend_mod

    monkeypatch.setattr(backend_mod, "CACHE_MAX_BYTES", 0)
    url = await serve(_Server(FLAC, rate_bps=5_000_000))
    backend = await _backend()
    await backend.play(url, _meta("1"))
    assert len(backend._cache) == 1
    await backend.stop()
    assert len(backend._cache) == 0
    await backend.disconnect()


async def test_decoder_crash_fails_stream_without_http_retries(serve):
    srv = _Server(FLAC, rate_bps=150_000)
    url = await serve(srv)
    pa = ProgressiveAudio(url, "t").start()
    await pa.wait_prebuffer()
    pa._proc.kill()
    await asyncio.wait_for(pa.wait_done(), timeout=10)
    assert isinstance(pa.error, progressive.DecoderError)
    assert len(srv.requests) == 1


async def test_failed_download_stops_decoder(serve):
    srv = _NoRangeServer(FLAC, drop_at=len(FLAC) // 2)
    pa = ProgressiveAudio(await serve(srv), "t").start()
    await asyncio.wait_for(pa.wait_done(), timeout=10)
    assert pa.error is not None
    assert pa._proc is not None and pa._proc.returncode is not None
    assert pa._reader_task is not None and pa._reader_task.done()


async def _arm_failed_prefetch(serve, backend: LocalAudioBackend) -> tuple[_Server, str]:
    srv = _NoRangeServer(FLAC, drop_at=len(FLAC) // 2)
    url = await serve(srv)
    await backend.set_next_track(url, _meta("2"))
    await asyncio.sleep(0.05)  # let the prefetch task start the stream
    pa = backend._cache[("2", RATE, 16)]
    await asyncio.wait_for(pa.wait_done(), timeout=10)
    assert pa.error is not None and backend._next_prefetch_task.done()
    srv.drop_at = 0  # the CDN works again
    return srv, url


async def test_skip_to_failed_prefetch_downloads_again(serve, monkeypatch):
    from qobuz_proxy.backends.local import backend as backend_mod

    # A buffer shorter than track 1, so the feeder can't switch to track 2 early
    monkeypatch.setattr(backend_mod, "BUFFER_SECONDS", 1)
    backend = await _backend()
    await backend.play(await serve(_Server(FLAC, rate_bps=5_000_000)), _meta("1"))
    srv, url = await _arm_failed_prefetch(serve, backend)
    before = len(srv.requests)
    await backend.play(url, _meta("2"))
    assert srv.requests[before:] == [""]  # one fresh download from the start
    assert backend._audio_data.error is None
    out = await _drain_until_done(backend)
    assert len(out) == len(PCM)
    await backend.disconnect()


async def test_gapless_into_failed_prefetch_ends_track_normally(serve, monkeypatch):
    from qobuz_proxy.backends.local import backend as backend_mod

    # A buffer shorter than track 1, so the feeder can't switch to track 2 early
    monkeypatch.setattr(backend_mod, "BUFFER_SECONDS", 1)
    flac1, pcm1 = _make_flac(seconds=1)
    backend = await _backend()
    ended = []
    backend._notify_track_ended = lambda: ended.append(1)
    await backend.play(await serve(_Server(flac1, rate_bps=5_000_000)), _meta("1"))
    await _arm_failed_prefetch(serve, backend)
    out = await _drain_until_done(backend)
    assert len(out) == len(pcm1)  # the cut-short next track was not played
    assert ended == [1]  # the player advances with a fresh URL
    await backend.disconnect()


async def test_seek_past_decoded_part_of_unknown_length_track_lands_on_target(serve):
    url = await serve(_Server(_without_length(FLAC), rate_bps=150_000))
    backend = await _backend()
    await backend.play(url, _meta("u"))
    assert not backend._audio_data.done
    await backend.seek(4000)
    await asyncio.sleep(0.05)
    out = await _drain_until_done(backend)
    target = 4 * RATE
    assert len(out) == len(PCM) - target
    assert np.max(np.abs(out - PCM[target:])) < 1e-3
    await backend.disconnect()


async def test_disarmed_next_track_is_evicted_when_over_budget(serve, monkeypatch):
    from qobuz_proxy.backends.local import backend as backend_mod

    monkeypatch.setattr(backend_mod, "BUFFER_SECONDS", 1)
    backend = await _backend()
    await backend.play(await serve(_Server(FLAC, rate_bps=5_000_000)), _meta("1"))
    await backend.set_next_track(await serve(_Server(FLAC, rate_bps=150_000)), _meta("2"))
    await asyncio.sleep(0.05)  # let the prefetch task start the stream
    await backend._cache[("2", RATE, 16)].wait_header()
    monkeypatch.setattr(backend_mod, "CACHE_MAX_BYTES", 0)
    await backend.clear_next_track()
    assert ("2", RATE, 16) not in backend._cache
    assert ("1", RATE, 16) in backend._cache  # the playing track stays
    await backend.disconnect()
