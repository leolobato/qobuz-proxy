"""Shared test setup."""

import pytest


@pytest.fixture(autouse=True)
def _whole_file_local_backend(monkeypatch):
    """The legacy local-backend tests mock the whole-file download/decode path.

    Streaming mode (ffmpeg) is tested explicitly in test_local_streaming.py.
    """
    monkeypatch.setenv("QOBUZPROXY_LOCAL_STREAMING", "0")
