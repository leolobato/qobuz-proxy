"""Live scenarios for the streaming local backend, run inside the test VM.

Real PortAudio -> PulseAudio null sink (recorded via parec), real Qobuz CDN.
Prints one PASS/FAIL/INFO line per check and a JSON summary at the end.
See README.md in this folder for how to run it.
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import time
from typing import Any, Optional

import numpy as np

from qobuz_proxy.auth.api_client import QobuzAPIClient
from qobuz_proxy.auth.credentials import load_user_token
from qobuz_proxy.auth.oauth import OAUTH_APP_ID, OAUTH_APP_SECRET
from qobuz_proxy.backends.local import backend as backend_mod
from qobuz_proxy.backends.local.backend import LocalAudioBackend
from qobuz_proxy.backends.local.progressive import ProgressiveAudio
from qobuz_proxy.backends.types import BackendTrackMetadata, PlaybackState
from qobuz_proxy.backends.local.ring_buffer import RingBuffer
from qobuz_proxy.backends.local.stream import AudioOutputStream

OUT_DIR = os.environ.get("OUT_DIR", "/out")
os.makedirs(OUT_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s.%(msecs)03d %(name)s %(levelname)s %(message)s",
    datefmt="%H:%M:%S",
    stream=open(os.path.join(OUT_DIR, "backend.log"), "w"),
)

REC_RATE = 44100
RESULTS: list[dict[str, Any]] = []
EVENTS: list[tuple[float, str]] = []
WINDOWS: list[tuple[float, float, str]] = []  # (start, end, label): audio must be continuous
T0 = time.monotonic()

# Instrumentation on the same clock as the events: every callback that got
# fewer frames than it asked for (zeros were played) and every PortAudio
# output underflow (the callback ran too late).
STARVED: list[tuple[float, int]] = []
UNDERFLOWS: list[float] = []
_orig_read = RingBuffer.read
_orig_cb = AudioOutputStream._audio_callback


def _read(self: RingBuffer, frames: int):  # type: ignore[no-untyped-def]
    short = frames - self.available()
    out = _orig_read(self, frames)
    if short > 0:
        STARVED.append((time.monotonic() - T0, short))
    return out


def _cb(self, outdata, frames, time_info, status):  # type: ignore[no-untyped-def]
    if status and status.output_underflow:
        UNDERFLOWS.append(time.monotonic() - T0)
    return _orig_cb(self, outdata, frames, time_info, status)


RingBuffer.read = _read  # type: ignore[method-assign]
AudioOutputStream._audio_callback = _cb  # type: ignore[method-assign]


def now() -> float:
    return time.monotonic() - T0


def event(label: str) -> None:
    EVENTS.append((now(), label))
    print(f"  [{now():7.2f}] {label}", flush=True)


def check(name: str, ok: Optional[bool], detail: str = "") -> None:
    status = "INFO" if ok is None else ("PASS" if ok else "FAIL")
    RESULTS.append({"check": name, "status": status, "detail": detail})
    print(f"{status:4s}  {name}: {detail}", flush=True)


def expect_audio(start: float, end: float, label: str) -> None:
    WINDOWS.append((start, end, label))


def ffmpeg_count() -> int:
    out = subprocess.run(["pgrep", "-c", "-x", "ffmpeg"], capture_output=True, text=True)
    return int(out.stdout.strip() or 0)


def cpu_throttle() -> tuple[int, float]:
    """cgroup CFS throttling so far: (periods throttled, ms throttled)."""
    try:
        st = dict(line.split() for line in open("/sys/fs/cgroup/cpu.stat"))
        return int(st.get("nr_throttled", 0)), int(st.get("throttled_usec", 0)) / 1000
    except OSError:
        return 0, 0.0


def rss_mb() -> float:
    with open("/proc/self/status") as f:
        for line in f:
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024
    return 0.0


class Sampler:
    """Peak RSS and ffmpeg count, sampled every 0.25 s."""

    def __init__(self) -> None:
        self.peak_rss = 0.0
        self.peak_ffmpeg = 0
        self._task: Optional[asyncio.Task[None]] = None

    def reset(self) -> None:
        self.peak_rss = rss_mb()
        self.peak_ffmpeg = ffmpeg_count()

    async def _run(self) -> None:
        last = 0.0
        while True:
            if os.environ.get("ONLY") and now() - last > 5:
                last = now()
                print(f"  rss {rss_mb():.0f} MB (peak {self.peak_rss:.0f})", flush=True)
            self.peak_rss = max(self.peak_rss, rss_mb())
            self.peak_ffmpeg = max(self.peak_ffmpeg, ffmpeg_count())
            await asyncio.sleep(0.25)

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())


SAMPLER = Sampler()


class Qobuz:
    def __init__(self) -> None:
        self.c = QobuzAPIClient(OAUTH_APP_ID, OAUTH_APP_SECRET)

    async def login(self) -> None:
        cr = load_user_token()
        assert cr, "no credentials"
        await self.c.login_with_token(cr["user_id"], cr["user_auth_token"])

    async def album_tracks(self, query: str) -> list[dict[str, Any]]:
        res = await self.c._request_signed("album", "search", {"query": query, "limit": 1})
        album_id = res["albums"]["items"][0]["id"]
        album = await self.c._request_signed("album", "get", {"album_id": album_id})
        print(f"album: {album['artist']['name']} - {album['title']} ({album_id})")
        return album["tracks"]["items"]

    async def resolve(self, t: dict[str, Any], quality: int) -> tuple[str, BackendTrackMetadata]:
        info = await self.c.get_track_url(str(t["id"]), quality)
        assert info and info.get("url"), f"no url for {t['id']}"
        meta = BackendTrackMetadata(
            track_id=str(t["id"]),
            title=t["title"],
            artist=t.get("performer", {}).get("name", ""),
            album="",
            duration_ms=t["duration"] * 1000,
            sample_rate=int(float(info.get("sampling_rate", 44.1)) * 1000),
            bit_depth=int(info.get("bit_depth", 16)),
        )
        return info["url"], meta


class Harness:
    def __init__(self, backend: LocalAudioBackend) -> None:
        self.b = backend
        self.next_started = asyncio.Event()
        self.ended = asyncio.Event()
        self.errors: list[str] = []
        backend.on_next_track_started(self._on_next)
        backend.on_track_ended(lambda: (event("track ended"), self.ended.set()))
        backend.on_playback_error(lambda m: (event(f"ERROR {m}"), self.errors.append(m)))

    def _on_next(self, *a: Any, **k: Any) -> None:
        event("next track started (gapless)")
        self.next_started.set()

    @property
    def underruns(self) -> int:
        return self.b._stream._underrun_count if self.b._stream else 0

    async def play(self, url: str, meta: BackendTrackMetadata) -> float:
        t = time.monotonic()
        self.ended.clear()
        await self.b.play(url, meta)
        dt = time.monotonic() - t
        event(f"play {meta.title[:30]} -> {self.b._state.name} in {dt:.2f}s")
        return dt

    async def wait_downloaded(self, timeout: float = 120) -> None:
        pa = self.b._audio_data
        if isinstance(pa, ProgressiveAudio):
            await asyncio.wait_for(pa.wait_done(), timeout)


def net(cmd: str) -> None:
    subprocess.run(cmd, shell=True, check=False, capture_output=True)


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


async def s1_start_latency(q: Qobuz, tracks: list[dict[str, Any]]) -> None:
    print("\n== S1 start latency (CD), streaming vs whole-file")
    for streaming in (True, False):
        b = LocalAudioBackend(streaming=streaming)
        await b.connect()
        h = Harness(b)
        times = []
        for t in tracks[2:5]:
            url, meta = await q.resolve(t, 6)
            times.append(await h.play(url, meta))
            start = now()
            await asyncio.sleep(3)
            if streaming:
                expect_audio(start + 0.5, now() - 0.1, f"S1 {meta.title[:20]}")
        await b.disconnect()
        label = "streaming" if streaming else "whole-file"
        check(f"S1 start time ({label})", None, " / ".join(f"{x:.2f}s" for x in times))
        if streaming:
            check("S1 streaming starts in < 1 s", max(times) < 1.0, f"max {max(times):.2f}s")
    await asyncio.sleep(0.5)


async def s2_gapless(h: Harness, q: Qobuz, tracks: list[dict[str, Any]]) -> None:
    print("\n== S2 gapless chain: t1 -> t2 -> t3 (seek near each end)")
    u1, m1 = await q.resolve(tracks[0], 6)
    u2, m2 = await q.resolve(tracks[1], 6)
    u3, m3 = await q.resolve(tracks[2], 6)
    under0 = h.underruns
    await h.play(u1, m1)
    await h.b.set_next_track(u2, m2)  # the player arms the next track right away
    await h.wait_downloaded()
    await h.b.seek(m1.duration_ms - 8000)
    s1 = now()
    h.next_started.clear()
    await asyncio.wait_for(h.next_started.wait(), 30)
    t_trans1 = now()
    await asyncio.sleep(3)
    await h.wait_downloaded()
    await h.b.set_next_track(u3, m3)
    await h.b.seek(m2.duration_ms - 8000)
    s2 = now()
    expect_audio(s1 + 0.5, s2 - 0.05, "S2 t1 end -> t2 (gapless)")
    h.next_started.clear()
    await asyncio.wait_for(h.next_started.wait(), 30)
    t_trans2 = now()
    await asyncio.sleep(3)
    expect_audio(s2 + 0.5, now() - 0.1, "S2 t2 end -> t3 (gapless)")
    check("S2 handover 1 timing", None, f"{t_trans1 - s1:.1f}s after seeking to end-8s (expect ~8)")
    check("S2 handover 2 timing", None, f"{t_trans2 - s2:.1f}s after seeking to end-8s (expect ~8)")
    pos = await h.b.get_position()
    check("S2 position after handover is in t3", pos < 6000, f"{pos} ms")
    check("S2 no playback errors", not h.errors, str(h.errors))
    check("S2 underruns during chain", None, f"{h.underruns - under0}")


async def s3_rapid_skips(h: Harness, q: Qobuz, tracks: list[dict[str, Any]]) -> None:
    print("\n== S3 rapid skips (5 tracks, 0.3-1 s apart)")
    resolved = [await q.resolve(t, 6) for t in tracks[3:8]]
    for i, (u, m) in enumerate(resolved):
        await h.play(u, m)
        if i + 1 < len(resolved):
            await h.b.set_next_track(*resolved[i + 1])
            await asyncio.sleep(1.0 if i == 0 else 0.3)
    start = now()
    await asyncio.sleep(4)
    expect_audio(start + 0.5, now() - 0.1, "S3 after last skip")
    last = resolved[-1][1]
    ok = h.b._state == PlaybackState.PLAYING and isinstance(h.b._audio_data, ProgressiveAudio)
    check("S3 last track is playing", ok, f"state={h.b._state.name}")
    key = (last.track_id, last.sample_rate, last.bit_depth)
    check(
        "S3 playing the right track",
        ok and h.b._cache.get(key) is h.b._audio_data,
        f"label={getattr(h.b._audio_data, 'label', None)!r} want {last.title!r}",
    )
    # Skipped tracks stay cached and keep downloading; the cache bounds them.
    check(
        "S3 ffmpeg processes now (at most the cache size)",
        ffmpeg_count() <= backend_mod.CACHE_MAX_TRACKS,
        f"{ffmpeg_count()} (cache {len(h.b._cache)})",
    )


async def s4_seek(h: Harness) -> None:
    print("\n== S4 seek within the playing track")
    for target in (60_000, 20_000, 90_000):
        await h.b.seek(target)
        start = now()
        await asyncio.sleep(1.5)
        pos = await h.b.get_position()
        check(
            f"S4 seek {target // 1000}s lands",
            abs(pos - target - 1500) < 1200,
            f"position {pos} ms",
        )
        expect_audio(start + 0.5, now() - 0.1, f"S4 after seek {target // 1000}s")


async def s5_network(h: Harness, q: Qobuz, tracks: list[dict[str, Any]]) -> None:
    print("\n== S5 network: 3 Mbit/s link, connection resets mid-download")
    net("tc qdisc add dev eth0 root tbf rate 3mbit burst 32kbit latency 400ms")
    longest = sorted(tracks, key=lambda t: -t["duration"])
    for drop_s, t in ((3, longest[0]), (8, longest[1])):
        url, meta = await q.resolve(t, 6)
        err0 = len(h.errors)
        await h.play(url, meta)
        pa = h.b._audio_data
        await asyncio.sleep(5)
        start = now()
        event(f"network: reject HTTPS for {drop_s}s")
        net("iptables -A OUTPUT -p tcp --dport 443 -j REJECT --reject-with tcp-reset")
        await asyncio.sleep(drop_s)
        net("iptables -D OUTPUT -p tcp --dport 443 -j REJECT --reject-with tcp-reset")
        event("network: restored")
        await asyncio.sleep(8)
        end = now()
        failed = isinstance(pa, ProgressiveAudio) and pa.error is not None
        if drop_s <= 3:
            expect_audio(start, end, f"S5 {drop_s}s network reset")
            check(
                f"S5 download survives a {drop_s}s outage",
                not failed,
                f"error={getattr(pa, 'error', None)}",
            )
        else:
            check(
                f"S5 download after an {drop_s}s outage",
                None,
                "FAILED (gave up)" if failed else "survived",
            )
        check(f"S5 no playback error ({drop_s}s)", len(h.errors) == err0, str(h.errors[err0:]))
    net("tc qdisc del dev eth0 root")


async def s6_end_of_queue(h: Harness, q: Qobuz, tracks: list[dict[str, Any]]) -> None:
    print("\n== S6 end of queue: no next track, then idle")
    url, meta = await q.resolve(tracks[-1], 6)
    await h.play(url, meta)
    await h.wait_downloaded()
    await h.b.seek(meta.duration_ms - 4000)
    await asyncio.wait_for(h.ended.wait(), 20)
    under0 = h.underruns
    await asyncio.sleep(5)
    check("S6 no underruns counted while idle", h.underruns == under0, f"+{h.underruns - under0}")


async def s7_hires_memory(h: Harness, q: Qobuz) -> None:
    print("\n== S7 Hi-Res 24/192: two long tracks, hold-back and memory")
    tr = await q.album_tracks("Miles Davis Kind of Blue")
    tr = sorted(tr, key=lambda t: -t["duration"])[:2]
    ua, ma = await q.resolve(tr[0], 27)
    ub, mb = await q.resolve(tr[1], 27)
    check(
        "S7 format",
        None,
        f"{ma.sample_rate} Hz / {ma.bit_depth} bit, {tr[0]['duration']}s + {tr[1]['duration']}s",
    )
    SAMPLER.reset()
    thr0 = cpu_throttle()
    under0 = h.underruns
    await h.play(ua, ma)
    p0 = now()
    await h.b.set_next_track(ub, mb)
    await asyncio.sleep(3)
    keys_b = (mb.track_id, mb.sample_rate, mb.bit_depth)
    if h.b._streaming:
        check(
            "S7 next track held back at start", keys_b not in h.b._cache, f"cache={len(h.b._cache)}"
        )
    await h.wait_downloaded(timeout=300)
    cur = h.b._audio_data
    if isinstance(cur, ProgressiveAudio):
        check(
            "S7 current track download",
            None,
            f"{cur.bytes_downloaded / 1e6:.0f} MB in {now() - p0:.1f}s",
        )
    expect_audio(p0 + 0.5, now(), "S7 current track downloads")
    check("S7 RSS with one track decoded", None, f"{rss_mb():.0f} MB")
    await h.b.seek(ma.duration_ms - 75_000)
    s = now()
    nxt_done: list[float] = []
    if h.b._streaming:
        while keys_b not in h.b._cache and now() - s < 40:
            await asyncio.sleep(0.5)
        started_at = now() - s
        check(
            "S7 next track starts ~60 s before the end",
            10 < started_at < 25,
            f"after {started_at:.1f}s (expect ~15)",
        )
        nxt = h.b._cache.get(keys_b)
        if nxt is not None:
            t_start = now()

            async def _watch() -> None:
                await nxt.wait_done()
                nxt_done.append(now())
                event(
                    f"next track downloaded: {nxt.bytes_downloaded / 1e6:.0f} MB in {now() - t_start:.1f}s"
                )

            asyncio.create_task(_watch())
    h.next_started.clear()
    await asyncio.wait_for(h.next_started.wait(), 120)
    handover = now()
    await asyncio.sleep(3)
    expect_audio(s + 0.5, handover - 1.0, "S7 next track downloads (before swap)")
    expect_audio(handover - 1.0, now() - 0.1, "S7 hi-res handover (swap +/- 1 s)")
    expect_audio(p0 + 0.5, now() - 0.1, "S7 whole scenario (play to swap + 3 s)")
    if nxt_done:
        check(
            "S7 next track download finished", None, f"{nxt_done[0] - handover:+.1f}s from the swap"
        )
    thr = cpu_throttle()
    check(
        "S7 cgroup CPU throttling", None, f"{thr[0] - thr0[0]} periods, {thr[1] - thr0[1]:.0f} ms"
    )
    check("S7 peak RSS (old path: 2.57 GB, OOM at 2 GB)", None, f"{SAMPLER.peak_rss:.0f} MB")
    keys_a = (ma.track_id, ma.sample_rate, ma.bit_depth)
    if h.b._streaming:
        check(
            "S7 finished hi-res track evicted", keys_a not in h.b._cache, f"cache={len(h.b._cache)}"
        )
    check("S7 underruns", None, f"+{h.underruns - under0}")
    check("S7 no playback errors", not h.errors, str(h.errors))


async def s7b_hires_gapless(h: Harness, q: Qobuz, tracks: list[dict[str, Any]]) -> None:
    print("\n== S7b Hi-Res gapless pair (Breathe -> On the Run), next track held back")
    ua, ma = await q.resolve(tracks[1], 27)
    ub, mb = await q.resolve(tracks[2], 27)
    if os.environ.get("HOLDBACK") == "1":
        backend_mod.NEXT_STREAM_EARLY_MAX_BYTES = 0  # force the hold-back path
    check(
        "S7b format", None, f"{ma.sample_rate} Hz / {ma.bit_depth} bit, {ma.duration_ms // 1000}s"
    )
    under0 = h.underruns
    await h.play(ua, ma)
    start = now()
    await h.b.set_next_track(ub, mb)
    await h.wait_downloaded(timeout=300)
    expect_audio(start + 0.5, now(), "S7b while the current track downloads")
    await h.b.seek(ma.duration_ms - 70_000)
    s = now()
    keys_b = (mb.track_id, mb.sample_rate, mb.bit_depth)
    if os.environ.get("HOLDBACK") == "1":
        while keys_b not in h.b._cache and now() - s < 40:
            await asyncio.sleep(0.25)
        check(
            "S7b held-back next track started",
            None,
            f"{now() - s:.1f}s after seeking to end-70s (expect ~10)",
        )
    h.next_started.clear()
    await asyncio.wait_for(h.next_started.wait(), 120)
    await asyncio.sleep(4)
    expect_audio(s + 0.5, now() - 0.1, "S7b hold-back download + gapless handover")
    check("S7b underruns", None, f"+{h.underruns - under0}")
    check("S7b no playback errors", not h.errors, str(h.errors))


# ---------------------------------------------------------------------------


def analyse_recording(path: str, rec_start: float) -> None:
    print("\n== Recording analysis")
    data = np.fromfile(path, dtype=np.float32)
    data = data[: len(data) - len(data) % 2].reshape(-1, 2)
    silent = np.all(np.abs(data) < 1e-6, axis=1)
    # runs of digital silence >= 20 ms
    runs = []
    edges = np.diff(np.concatenate([[0], silent.astype(np.int8), [0]]))
    starts, ends = np.where(edges == 1)[0], np.where(edges == -1)[0]
    for a, b in zip(starts, ends):
        if b - a >= REC_RATE * 0.02:
            runs.append((rec_start + a / REC_RATE, rec_start + b / REC_RATE))
    check(
        "REC length",
        None,
        f"{len(data) / REC_RATE:.0f}s recorded (wall {now() - rec_start:.0f}s), {len(runs)} silent runs >= 20 ms",
    )
    print("\n== Dropouts (instrumented: starved callbacks + PortAudio underflows)")
    for ws, we, label in WINDOWS:
        starved = [(t, n) for t, n in STARVED if ws <= t <= we]
        late = [t for t in UNDERFLOWS if ws <= t <= we]
        detail = (
            f"{len(starved)} starved callbacks ({sum(n for _, n in starved)} frames of zeros), "
            f"{len(late)} late callbacks"
            + (
                f" at {', '.join(f'{t:.2f}s' for t in sorted([t for t, _ in starved] + late)[:6])}"
                if starved or late
                else ""
            )
        )
        check(f"AUDIO {label}", not starved and not late, detail)
    # Informational: the recording lags the event clock by ~1-2 s and quiet
    # passages in the music (e.g. the silent end of a track) show up as gaps.
    print("\n== Recording (cross-check, informational)")
    for ws, we, label in WINDOWS:
        bad = [(a, b) for a, b in runs if a < we and b > ws]
        detail = (
            ", ".join(f"{a:.2f}-{b:.2f}s ({(b - a) * 1000:.0f} ms)" for a, b in bad) or "continuous"
        )
        check(f"REC {label}", None, detail)


async def main() -> None:
    q = Qobuz()
    await q.login()
    tracks = await q.album_tracks(os.environ.get("ALBUM", "Pink Floyd The Dark Side of the Moon"))
    rec_path = "/tmp/rec.raw"
    rec = subprocess.Popen(
        f"parec -d nullsink.monitor --format=float32le --rate={REC_RATE} --channels=2 "
        f"--latency-msec=20 > {rec_path}",
        shell=True,
    )
    rec_start = now()
    SAMPLER.start()
    print(f"VM: {os.cpu_count()} cpu visible, limit via cgroup; RSS {rss_mb():.0f} MB")

    only = os.environ.get("ONLY", "")
    streaming = os.environ.get("STREAMING", "1") == "1"
    if only == "s7b":
        b = LocalAudioBackend(streaming=streaming)
        await b.connect()
        await s7b_hires_gapless(Harness(b), q, tracks)
    elif only == "s7":
        b = LocalAudioBackend(streaming=streaming)
        await b.connect()
        await s7_hires_memory(Harness(b), q)
        check("S7 mode", None, "streaming" if streaming else "whole-file")
    else:
        await s1_start_latency(q, tracks)
        b = LocalAudioBackend(streaming=True)
        await b.connect()
        h = Harness(b)
        await s2_gapless(h, q, tracks)
        await s3_rapid_skips(h, q, tracks)
        await s4_seek(h)
        await s5_network(h, q, tracks)
        await s6_end_of_queue(h, q, tracks)
        await s7_hires_memory(h, q)
    await b.stop()
    await asyncio.sleep(1)
    check("END ffmpeg after stop", None, f"{ffmpeg_count()} running (cache {len(b._cache)})")
    await b.disconnect()
    await asyncio.sleep(1)
    check("END ffmpeg after disconnect", ffmpeg_count() == 0, f"{ffmpeg_count()}")
    check("END peak ffmpeg processes", SAMPLER.peak_ffmpeg <= 3, f"{SAMPLER.peak_ffmpeg}")

    rec.terminate()
    subprocess.run("pkill parec", shell=True)
    await asyncio.sleep(0.5)
    analyse_recording(rec_path, rec_start)

    fails = [r for r in RESULTS if r["status"] == "FAIL"]
    print(f"\nSUMMARY: {sum(r['status'] == 'PASS' for r in RESULTS)} pass, {len(fails)} fail")
    with open(os.path.join(OUT_DIR, "results.json"), "w") as f:
        json.dump({"results": RESULTS, "events": EVENTS, "windows": WINDOWS}, f, indent=1)
    sys.exit(1 if fails else 0)


asyncio.run(main())
