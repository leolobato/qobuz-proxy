#!/bin/sh
# Container entry point: PulseAudio with a null sink as the "speaker",
# optional bandwidth cap, then a writable copy of the repo at /work.
set -e
pulseaudio -D --exit-idle-time=-1 --disallow-exit 2>/dev/null || true
for i in 1 2 3 4 5 6 7 8 9 10; do pactl info >/dev/null 2>&1 && break; sleep 0.3; done
pactl unload-module module-suspend-on-idle 2>/dev/null || true
pactl load-module module-null-sink sink_name=nullsink rate=44100 channels=2 >/dev/null
pactl set-default-sink nullsink
# Optional bandwidth cap (Pi on Wi-Fi), e.g. RATE=20mbit
if [ -n "$RATE" ]; then tc qdisc add dev eth0 root tbf rate "$RATE" burst 32kbit latency 400ms; fi
mkdir -p /work && tar -C /src --exclude=.venv --exclude=venv --exclude=.git --exclude=./contrib/local-audio-vm/out --exclude="*.egg-info" -cf - . | tar -C /work -xf - && cd /work && uv sync --frozen --all-extras -q
exec "$@"
