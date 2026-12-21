# Local audio backend: VM test harness

Runs the `local` backend for real in a Debian container (OrbStack or Docker Desktop): real ffmpeg, real PortAudio, the real Qobuz
CDN, playing into a PulseAudio null sink. Use it before a release that touches `qobuz_proxy/backends/local/`, or to check a
Raspberry Pi report on a constrained CPU or memory budget.

## Run

You need Docker and a logged-in proxy (`~/.qobuz-proxy/credentials.json`, or set `CREDS=`).

```bash
contrib/local-audio-vm/run.sh --cpuset-cpus=0          # full suite on one core, about 10 min
contrib/local-audio-vm/run.sh --cpuset-cpus=0,1 -e ONLY=s7               # only the 24/192 scenario
contrib/local-audio-vm/run.sh -e ONLY=s7 -e STREAMING=0                   # same, old whole-file path
contrib/local-audio-vm/run.sh -e ONLY=s7b -e HOLDBACK=1                   # 24/96 gapless pair, next track held back
MEMORY=2g contrib/local-audio-vm/run.sh -e ONLY=s7                        # memory ceiling of a 2 GB Pi
contrib/local-audio-vm/run.sh -e RATE=20mbit                              # slow link (Pi on Wi-Fi)
```

The exit code is 1 if any check fails. `out/` gets `results.json` and `backend.log` (the log holds signed stream URLs: don't
share it).

## Scenarios

| | What it checks |
|---|---|
| S1 | Time to start a CD track, streaming vs whole-file |
| S2 | Gapless chain over two handovers, position reported after each |
| S3 | Five rapid skips: the last one plays, at most one ffmpeg left |
| S4 | Seeks land within 0.1 s |
| S5 | 3 Mbit/s link with 3 s and 8 s HTTPS resets: the download resumes with no gap |
| S6 | No underruns counted while idle after the end of the queue |
| S7 | Two long 24/192 tracks: hold-back of the next track, peak memory, eviction, dropouts in each download phase |
| S7b | 24/96 gapless pair (Dark Side of the Moon), only with `ONLY=s7b` |

## Reading the results

- `AUDIO` lines are the real dropout check. The harness wraps the PortAudio callback: a *starved* callback got fewer frames than
  it asked for (zeros were played), a *late* callback is a PortAudio output underflow. Both must be 0.
- `REC` lines come from recording the null sink. They are informational: the recording lags the event clock by 1–2 s, and
  quiet passages show up as gaps (All Blues ends with 3.1 s of digital silence).
- Prefer `--cpuset-cpus` over `--cpus`. `--cpus` is a CFS quota: once the container uses its share, every thread, the audio
  callback included, is frozen until the next 100 ms period, which a Pi never does. `S7 cgroup CPU throttling` shows how
  often that happened.
- Keep the host idle while it runs. With `--cpus=1`, running the test suite on the host at the same time caused late callbacks
  that four idle-host runs never showed.
