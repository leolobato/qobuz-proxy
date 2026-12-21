# Debian arm64/amd64 test VM for the local audio backend: PortAudio -> ALSA -> PulseAudio null sink.
# Built and run by run.sh; see README.md.
FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg libportaudio2 libsndfile1 pulseaudio pulseaudio-utils libasound2-plugins \
      iproute2 iptables procps ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
RUN printf 'pcm.!default { type pulse }\nctl.!default { type pulse }\n' > /etc/asound.conf
ENV UV_PROJECT_ENVIRONMENT=/venv UV_LINK_MODE=copy
COPY entry.sh /entry.sh
RUN chmod +x /entry.sh
ENTRYPOINT ["/entry.sh"]
