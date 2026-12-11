"""Tests for multi-speaker orchestration and auth lifecycle in QobuzProxy."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from qobuz_proxy.app import QobuzProxy
from qobuz_proxy.config import Config, QobuzConfig, SpeakerConfig, load_config


def _make_mock_speaker(name: str, starts: bool) -> MagicMock:
    speaker = MagicMock()
    speaker.start = AsyncMock(return_value=starts)
    speaker.stop = AsyncMock()
    speaker.name = name
    return speaker


def _make_speaker_config(
    name: str = "Test Speaker", http_port: int = 8689, **kwargs
) -> SpeakerConfig:
    """Return a minimal SpeakerConfig for tests."""
    defaults = dict(
        name=name,
        uuid=f"uuid-{name.lower().replace(' ', '-')}",
        backend_type="dlna",
        max_quality=27,
        http_port=http_port,
        bind_address="0.0.0.0",
        dlna_ip="192.168.1.100",
        dlna_port=1400,
        dlna_fixed_volume=False,
        proxy_port=7120,
        audio_device="default",
        audio_buffer_size=2048,
    )
    defaults.update(kwargs)
    return SpeakerConfig(**defaults)


def _make_config(*speaker_configs: SpeakerConfig) -> Config:
    """Return a Config with the given speakers and auth credentials."""
    config = Config()
    config.qobuz = QobuzConfig(email="test@example.com", auth_token="secret", user_id="12345")
    config.speakers = list(speaker_configs)
    return config


class TestStartupPersistsSpeakerUuids:
    @pytest.mark.parametrize("missing_uuid", [None, ""])
    async def test_existing_config_survives_hostname_change(self, tmp_path, missing_uuid):
        path = tmp_path / "config.yaml"
        original = {
            "qobuz": {"auth_token": "saved-token", "user_id": "12345"},
            "server": {"http_port": 9000, "bind_address": "127.0.0.1"},
            "custom_setting": "keep-me",
            "speakers": [
                {
                    "name": "Kitchen",
                    "backend": "dlna",
                    "dlna_ip": "192.0.2.1",
                    "http_port": 9001,
                    "proxy_port": 7200,
                    "bind_address": "127.0.0.1",
                },
                {"name": "Office", "backend": "local", "uuid": "existing-uuid"},
            ],
        }
        if missing_uuid is not None:
            original["speakers"][0]["uuid"] = missing_uuid
        path.write_text(yaml.safe_dump(original))
        with patch("qobuz_proxy.config.platform.node", return_value="container-a"):
            config = load_config(path)
        generated_uuid = config.speakers[0].uuid
        app = QobuzProxy(config)
        with (
            patch.object(app, "_start_web_server", new_callable=AsyncMock),
            patch.object(app, "_stop_web_server", new_callable=AsyncMock),
            patch.object(app, "_authenticate", new_callable=AsyncMock, return_value=False),
        ):
            try:
                await app.start()
                # Persist even when authentication fails and speakers never start.
                assert app._speakers == []
            finally:
                await app.stop()

        original["speakers"][0]["uuid"] = generated_uuid
        assert yaml.safe_load(path.read_text()) == original
        with patch("qobuz_proxy.config.platform.node", return_value="container-b"):
            restarted = load_config(path)
        assert [sc.uuid for sc in restarted.speakers] == [generated_uuid, "existing-uuid"]

    async def test_existing_uuid_does_not_rewrite_file(self, tmp_path):
        path = tmp_path / "config.yaml"
        content = (
            "# Keep this comment and formatting on subsequent starts\n"
            "speakers:\n  - name: Office\n    backend: local\n    uuid: existing-uuid\n"
        )
        path.write_text(content)
        app = QobuzProxy(load_config(path))
        with (
            patch.object(app, "_start_web_server", new_callable=AsyncMock),
            patch.object(app, "_stop_web_server", new_callable=AsyncMock),
            patch.object(app, "_get_token_from_config_or_cache", return_value=None),
            patch("qobuz_proxy.webui.config_writer.os.replace") as replace,
        ):
            try:
                await app.start()
            finally:
                await app.stop()
        replace.assert_not_called()
        assert path.read_text() == content

    async def test_failed_write_leaves_config_intact_and_startup_available(self, tmp_path, caplog):
        path = tmp_path / "config.yaml"
        content = "speakers:\n  - name: Office\n    backend: local\n"
        path.write_text(content)
        app = QobuzProxy(load_config(path))
        with (
            patch.object(app, "_start_web_server", new_callable=AsyncMock),
            patch.object(app, "_stop_web_server", new_callable=AsyncMock),
            patch.object(app, "_get_token_from_config_or_cache", return_value=None),
            patch("qobuz_proxy.webui.config_writer.os.replace", side_effect=PermissionError),
        ):
            try:
                await app.start()
                assert app.is_running
            finally:
                await app.stop()
        assert path.read_text() == content
        assert list(tmp_path.glob("*.tmp")) == []
        assert "Failed to persist speaker UUIDs" in caplog.text


class TestMultiSpeakerOrchestration:
    async def test_starts_multiple_speakers(self):
        """Two speakers constructed, both start() called, app is running."""
        sc1 = _make_speaker_config("Living Room", http_port=8689)
        sc2 = _make_speaker_config("Bedroom", http_port=8690)
        config = _make_config(sc1, sc2)

        mock_speaker_instances = [MagicMock(), MagicMock()]
        for m in mock_speaker_instances:
            m.start = AsyncMock(return_value=True)
            m.stop = AsyncMock()
            m.name = "mock"

        with (
            patch.object(QobuzProxy, "_start_web_server", new_callable=AsyncMock),
            patch.object(QobuzProxy, "_stop_web_server", new_callable=AsyncMock),
            patch("qobuz_proxy.app.QobuzAPIClient") as MockAPIClient,
            patch("qobuz_proxy.app.Speaker", side_effect=mock_speaker_instances) as MockSpeaker,
        ):
            MockAPIClient.return_value.login_with_token = AsyncMock(return_value=True)

            app = QobuzProxy(config)
            await app.start()

            assert MockSpeaker.call_count == 2
            for instance in mock_speaker_instances:
                instance.start.assert_called_once()
            assert app.is_running

    async def test_continues_when_one_speaker_fails(self):
        """One speaker succeeds, one returns False -> app still running with one speaker."""
        sc1 = _make_speaker_config("Living Room", http_port=8689)
        sc2 = _make_speaker_config("Bedroom", http_port=8690)
        config = _make_config(sc1, sc2)

        good = MagicMock()
        good.start = AsyncMock(return_value=True)
        good.stop = AsyncMock()
        good.name = "Living Room"

        bad = MagicMock()
        bad.start = AsyncMock(return_value=False)
        bad.stop = AsyncMock()
        bad.name = "Bedroom"

        with (
            patch.object(QobuzProxy, "_start_web_server", new_callable=AsyncMock),
            patch.object(QobuzProxy, "_stop_web_server", new_callable=AsyncMock),
            patch("qobuz_proxy.app.QobuzAPIClient") as MockAPIClient,
            patch("qobuz_proxy.app.Speaker", side_effect=[good, bad]),
        ):
            MockAPIClient.return_value.login_with_token = AsyncMock(return_value=True)

            app = QobuzProxy(config)
            await app.start()

            assert app.is_running
            assert len(app._speakers) == 1
            assert app._speakers[0] is good

    async def test_no_speakers_started_still_running(self):
        """All speakers fail -> app stays running (waiting for auth or retry)."""
        sc1 = _make_speaker_config("Living Room", http_port=8689)
        config = _make_config(sc1)

        bad = MagicMock()
        bad.start = AsyncMock(return_value=False)
        bad.stop = AsyncMock()
        bad.name = "Living Room"

        with (
            patch.object(QobuzProxy, "_start_web_server", new_callable=AsyncMock),
            patch.object(QobuzProxy, "_stop_web_server", new_callable=AsyncMock),
            patch("qobuz_proxy.app.QobuzAPIClient") as MockAPIClient,
            patch("qobuz_proxy.app.Speaker", side_effect=[bad]),
        ):
            MockAPIClient.return_value.login_with_token = AsyncMock(return_value=True)

            app = QobuzProxy(config)
            await app.start()

            # App stays running even if speakers failed (no RuntimeError)
            assert app.is_running
            assert len(app._speakers) == 0

    async def test_failed_speaker_retries_in_background(self):
        """A speaker that fails at boot is retried and eventually joins the running list."""
        sc1 = _make_speaker_config("Living Room")
        config = _make_config(sc1)

        bad = _make_mock_speaker("Living Room", starts=False)
        still_bad = _make_mock_speaker("Living Room", starts=False)
        good = _make_mock_speaker("Living Room", starts=True)

        with (
            patch.object(QobuzProxy, "_start_web_server", new_callable=AsyncMock),
            patch.object(QobuzProxy, "_stop_web_server", new_callable=AsyncMock),
            patch("qobuz_proxy.app.QobuzAPIClient") as MockAPIClient,
            patch("qobuz_proxy.app.Speaker", side_effect=[bad, still_bad, good]),
            patch("qobuz_proxy.app.SPEAKER_RETRY_DELAYS_SECONDS", (0.01,)),
            patch("qobuz_proxy.app.SPEAKER_RETRY_STEADY_DELAY_SECONDS", 0.01),
        ):
            MockAPIClient.return_value.login_with_token = AsyncMock(return_value=True)

            app = QobuzProxy(config)
            await app.start()

            assert app._speakers == []
            retry_task = app._speaker_retry_tasks["living-room"]

            await asyncio.wait_for(retry_task, timeout=2.0)

            assert app._speakers == [good]
            assert app._speaker_retry_tasks == {}
            still_bad.start.assert_awaited_once()
            good.start.assert_awaited_once()

    async def test_retry_stops_once_speaker_is_running(self):
        """A retry finding its speaker already running (started by another path,
        e.g. a second login) ends instead of starting a duplicate whose port
        bind can never succeed."""
        sc1 = _make_speaker_config("Living Room")
        config = _make_config(sc1)

        bad = _make_mock_speaker("Living Room", starts=False)
        running = _make_mock_speaker("Living Room", starts=True)
        duplicate = _make_mock_speaker("Living Room", starts=True)

        with (
            patch.object(QobuzProxy, "_start_web_server", new_callable=AsyncMock),
            patch.object(QobuzProxy, "_stop_web_server", new_callable=AsyncMock),
            patch("qobuz_proxy.app.QobuzAPIClient") as MockAPIClient,
            patch("qobuz_proxy.app.Speaker", side_effect=[bad, duplicate]),
            patch("qobuz_proxy.app.SPEAKER_RETRY_DELAYS_SECONDS", (0.01,)),
            patch("qobuz_proxy.app.SPEAKER_RETRY_STEADY_DELAY_SECONDS", 0.01),
        ):
            MockAPIClient.return_value.login_with_token = AsyncMock(return_value=True)

            app = QobuzProxy(config)
            await app.start()
            retry_task = app._speaker_retry_tasks["living-room"]

            app._speakers.append(running)
            await asyncio.wait_for(retry_task, timeout=2.0)

            assert app._speakers == [running]
            assert app._speaker_retry_tasks == {}
            duplicate.start.assert_not_awaited()

    async def test_stop_cancels_pending_retries(self):
        """Shutting down cancels background speaker retries."""
        sc1 = _make_speaker_config("Living Room")
        config = _make_config(sc1)

        bad = _make_mock_speaker("Living Room", starts=False)

        with (
            patch.object(QobuzProxy, "_start_web_server", new_callable=AsyncMock),
            patch.object(QobuzProxy, "_stop_web_server", new_callable=AsyncMock),
            patch("qobuz_proxy.app.QobuzAPIClient") as MockAPIClient,
            patch("qobuz_proxy.app.Speaker", side_effect=[bad]),
        ):
            MockAPIClient.return_value.login_with_token = AsyncMock(return_value=True)

            app = QobuzProxy(config)
            await app.start()

            retry_task = app._speaker_retry_tasks["living-room"]
            await app.stop()

            assert app._speaker_retry_tasks == {}
            await asyncio.sleep(0)
            assert retry_task.cancelled()

    async def test_stop_stops_all_speakers(self):
        """After a successful start, stop() calls stop() on all started speakers."""
        sc1 = _make_speaker_config("Living Room", http_port=8689)
        sc2 = _make_speaker_config("Bedroom", http_port=8690)
        config = _make_config(sc1, sc2)

        mock_instances = []
        for name in ("Living Room", "Bedroom"):
            m = MagicMock()
            m.start = AsyncMock(return_value=True)
            m.stop = AsyncMock()
            m.name = name
            mock_instances.append(m)

        with (
            patch.object(QobuzProxy, "_start_web_server", new_callable=AsyncMock),
            patch.object(QobuzProxy, "_stop_web_server", new_callable=AsyncMock),
            patch("qobuz_proxy.app.QobuzAPIClient") as MockAPIClient,
            patch("qobuz_proxy.app.Speaker", side_effect=mock_instances),
        ):
            MockAPIClient.return_value.login_with_token = AsyncMock(return_value=True)

            app = QobuzProxy(config)
            await app.start()
            await app.stop()

            for instance in mock_instances:
                instance.stop.assert_called_once()
            assert not app.is_running


class TestGracefulStartup:
    """Tests for the new graceful startup behavior."""

    async def test_starts_without_credentials(self):
        """App starts in waiting-for-auth state when no credentials in config or cache."""
        config = Config()  # No qobuz credentials
        config.speakers = [_make_speaker_config()]

        with (
            patch.object(QobuzProxy, "_start_web_server", new_callable=AsyncMock),
            patch.object(QobuzProxy, "_stop_web_server", new_callable=AsyncMock),
            patch("qobuz_proxy.app.load_user_token", return_value=None),
        ):
            app = QobuzProxy(config)
            await app.start()

            assert app.is_running
            assert app._auth_state["authenticated"] is False
            assert len(app._speakers) == 0

    async def test_starts_with_cached_token(self):
        """App picks up cached token and authenticates automatically."""
        config = Config()  # No config credentials
        config.speakers = [_make_speaker_config()]

        mock_speaker = MagicMock()
        mock_speaker.start = AsyncMock(return_value=True)
        mock_speaker.stop = AsyncMock()
        mock_speaker.name = "mock"

        with (
            patch.object(QobuzProxy, "_start_web_server", new_callable=AsyncMock),
            patch.object(QobuzProxy, "_stop_web_server", new_callable=AsyncMock),
            patch(
                "qobuz_proxy.app.load_user_token",
                return_value={
                    "user_id": "99",
                    "user_auth_token": "cached_tok",
                    "email": "cached@example.com",
                },
            ),
            patch("qobuz_proxy.app.QobuzAPIClient") as MockAPIClient,
            patch("qobuz_proxy.app.Speaker", return_value=mock_speaker),
        ):
            MockAPIClient.return_value.login_with_token = AsyncMock(return_value=True)

            app = QobuzProxy(config)
            await app.start()

            assert app._auth_state["authenticated"] is True
            assert app._auth_state["user_id"] == "99"
            assert len(app._speakers) == 1

    async def test_config_token_takes_priority_over_cache(self):
        """Config credentials are used even if cache exists."""
        config = _make_config(_make_speaker_config())

        mock_speaker = MagicMock()
        mock_speaker.start = AsyncMock(return_value=True)
        mock_speaker.stop = AsyncMock()
        mock_speaker.name = "mock"

        with (
            patch.object(QobuzProxy, "_start_web_server", new_callable=AsyncMock),
            patch.object(QobuzProxy, "_stop_web_server", new_callable=AsyncMock),
            patch("qobuz_proxy.app.load_user_token") as mock_load_cache,
            patch("qobuz_proxy.app.QobuzAPIClient") as MockAPIClient,
            patch("qobuz_proxy.app.Speaker", return_value=mock_speaker),
        ):
            MockAPIClient.return_value.login_with_token = AsyncMock(return_value=True)

            app = QobuzProxy(config)
            await app.start()

            # Cache should not have been consulted
            mock_load_cache.assert_not_called()
            assert app._auth_state["authenticated"] is True
            assert app._auth_state["user_id"] == "12345"

    async def test_invalid_cached_token_enters_waiting(self):
        """When cached token is invalid, app enters waiting-for-auth state."""
        config = Config()
        config.speakers = [_make_speaker_config()]

        with (
            patch.object(QobuzProxy, "_start_web_server", new_callable=AsyncMock),
            patch.object(QobuzProxy, "_stop_web_server", new_callable=AsyncMock),
            patch(
                "qobuz_proxy.app.load_user_token",
                return_value={
                    "user_id": "99",
                    "user_auth_token": "bad_tok",
                    "email": "",
                },
            ),
            patch("qobuz_proxy.app.QobuzAPIClient") as MockAPIClient,
        ):
            MockAPIClient.return_value.login_with_token = AsyncMock(return_value=False)

            app = QobuzProxy(config)
            await app.start()

            assert app.is_running
            assert app._auth_state["authenticated"] is False
            assert len(app._speakers) == 0


class TestWebUICallbacks:
    """Tests for auth token submission and logout callbacks."""

    async def test_on_auth_token_success(self):
        """Successful token submission sets up client and starts speakers."""
        config = Config()
        config.speakers = [_make_speaker_config()]

        mock_speaker = MagicMock()
        mock_speaker.start = AsyncMock(return_value=True)
        mock_speaker.stop = AsyncMock()
        mock_speaker.name = "mock"

        with (
            patch.object(QobuzProxy, "_start_web_server", new_callable=AsyncMock),
            patch.object(QobuzProxy, "_stop_web_server", new_callable=AsyncMock),
            patch("qobuz_proxy.app.load_user_token", return_value=None),
            patch("qobuz_proxy.app.QobuzAPIClient"),
            patch("qobuz_proxy.app.Speaker", return_value=mock_speaker),
            patch("qobuz_proxy.app.save_user_token", return_value=True),
        ):
            app = QobuzProxy(config)
            await app.start()
            assert not app._auth_state["authenticated"]

            result = await app._on_auth_token("42", "valid_token")

            assert result is True
            assert app._auth_state["authenticated"] is True
            assert app._auth_state["user_id"] == "42"
            assert len(app._speakers) == 1

    async def test_concurrent_logins_start_speaker_once(self):
        """A second OAuth callback landing while the first login is still
        starting the speaker must not start it again: the duplicate would fail
        to bind the discovery port and leave a retry loop behind."""
        config = Config()
        config.speakers = [_make_speaker_config()]

        async def slow_start() -> bool:
            await asyncio.sleep(0.05)  # mDNS registration takes ~1-2 s for real
            return True

        first = _make_mock_speaker("Test Speaker", starts=True)
        first.start = AsyncMock(side_effect=slow_start)
        duplicate = _make_mock_speaker("Test Speaker", starts=False)

        with (
            patch.object(QobuzProxy, "_start_web_server", new_callable=AsyncMock),
            patch.object(QobuzProxy, "_stop_web_server", new_callable=AsyncMock),
            patch("qobuz_proxy.app.load_user_token", return_value=None),
            patch("qobuz_proxy.app.QobuzAPIClient"),
            patch("qobuz_proxy.app.Speaker", side_effect=[first, duplicate]),
            patch("qobuz_proxy.app.save_user_token", return_value=True),
        ):
            app = QobuzProxy(config)
            await app.start()

            await asyncio.gather(
                app._on_auth_token("42", "valid_token"),
                app._on_auth_token("42", "valid_token"),
            )

            assert app._speakers == [first]
            assert app._speaker_retry_tasks == {}
            duplicate.start.assert_not_awaited()

    async def test_on_logout_stops_speakers_and_clears_state(self):
        """Logout stops speakers and resets auth state."""
        config = _make_config(_make_speaker_config())

        mock_speaker = MagicMock()
        mock_speaker.start = AsyncMock(return_value=True)
        mock_speaker.stop = AsyncMock()
        mock_speaker.name = "mock"

        with (
            patch.object(QobuzProxy, "_start_web_server", new_callable=AsyncMock),
            patch.object(QobuzProxy, "_stop_web_server", new_callable=AsyncMock),
            patch("qobuz_proxy.app.QobuzAPIClient") as MockAPIClient,
            patch("qobuz_proxy.app.Speaker", return_value=mock_speaker),
            patch("qobuz_proxy.app.clear_user_token") as mock_clear,
        ):
            MockAPIClient.return_value.login_with_token = AsyncMock(return_value=True)

            app = QobuzProxy(config)
            await app.start()
            assert app._auth_state["authenticated"] is True
            assert len(app._speakers) == 1

            await app._on_logout()

            assert app._auth_state["authenticated"] is False
            assert app._auth_state["user_id"] == ""
            assert len(app._speakers) == 0
            mock_speaker.stop.assert_called_once()
            mock_clear.assert_called_once()


class TestSpeakerStartRaces:
    """Starts racing logout, retries and edits."""

    async def test_logout_during_start_releases_speaker(self):
        """A speaker that finishes starting after a logout must be released,
        not kept running with no logged-in user."""
        config = _make_config(_make_speaker_config())
        app = QobuzProxy(config)
        app._api_client = MagicMock()

        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_start() -> bool:
            started.set()
            await release.wait()
            return True

        speaker = _make_mock_speaker("Test Speaker", starts=True)
        speaker.start = AsyncMock(side_effect=slow_start)

        with (
            patch("qobuz_proxy.app.Speaker", return_value=speaker),
            patch("qobuz_proxy.app.clear_user_token"),
        ):
            task = asyncio.create_task(app._start_speakers())
            await started.wait()
            await app._on_logout()
            release.set()
            await task

        assert app._speakers == []
        speaker.stop.assert_awaited_once()
        assert app._starting_speaker_ids == set()

    async def test_slow_retry_does_not_block_other_speakers(self):
        """A retry stuck waiting on an unreachable renderer must not delay a
        login from starting the other speakers."""
        config = _make_config(
            _make_speaker_config("Kitchen", http_port=8689),
            _make_speaker_config("Office", http_port=8690),
        )
        app = QobuzProxy(config)
        app._api_client = MagicMock()

        retry_started = asyncio.Event()

        async def hanging_start() -> bool:
            retry_started.set()
            await asyncio.Event().wait()
            return False

        hanging = _make_mock_speaker("Kitchen", starts=False)
        hanging.start = AsyncMock(side_effect=hanging_start)
        office = _make_mock_speaker("Office", starts=True)

        with (
            patch("qobuz_proxy.app.Speaker", side_effect=[hanging, office]),
            patch("qobuz_proxy.app.SPEAKER_RETRY_DELAYS_SECONDS", (0,)),
        ):
            app._schedule_speaker_retry(config.speakers[0])
            await retry_started.wait()

            await asyncio.wait_for(app._start_speakers(), timeout=1.0)

            assert app._speakers == [office]
            await app._stop_speakers()

        hanging.stop.assert_awaited()

    async def test_relogin_during_stale_start_restarts_speaker(self):
        """Start, logout, login again, then the first start finishes: the new
        login skipped the speaker because of the old reservation, so it must be
        retried rather than left stopped until the next login."""
        config = _make_config(_make_speaker_config())
        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._is_running = True

        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_start() -> bool:
            started.set()
            await release.wait()
            return True

        stale = _make_mock_speaker("Test Speaker", starts=True)
        stale.start = AsyncMock(side_effect=slow_start)
        fresh = _make_mock_speaker("Test Speaker", starts=True)

        with (
            patch("qobuz_proxy.app.Speaker", side_effect=[stale, fresh]),
            patch("qobuz_proxy.app.clear_user_token"),
            patch("qobuz_proxy.app.save_user_token", return_value=True),
            patch("qobuz_proxy.app.QobuzAPIClient"),
            patch("qobuz_proxy.app.SPEAKER_RETRY_DELAYS_SECONDS", (0,)),
        ):
            first = asyncio.create_task(app._start_speakers())
            await started.wait()
            await app._on_logout()
            await app._on_auth_token("42", "valid_token")
            release.set()
            await first

            retry = app._speaker_retry_tasks["test-speaker"]
            await asyncio.wait_for(retry, timeout=1.0)

        stale.stop.assert_awaited_once()
        assert app._speakers == [fresh]

    async def test_edit_cancels_in_flight_retry(self):
        """Editing a speaker whose renderer is unreachable is the usual fix, and
        must not be refused because a retry attempt happens to be running."""
        config = _make_config(_make_speaker_config(name="Wyse"))
        app = QobuzProxy(config)
        app._api_client = MagicMock()

        retry_started = asyncio.Event()

        async def hanging_start() -> bool:
            retry_started.set()
            await asyncio.Event().wait()
            return False

        hanging = _make_mock_speaker("Wyse", starts=False)
        hanging.start = AsyncMock(side_effect=hanging_start)
        edited = _make_mock_speaker("Wyse", starts=True)
        edited.get_status = MagicMock(return_value={"name": "Wyse"})

        with (
            patch("qobuz_proxy.app.Speaker", side_effect=[hanging, edited]),
            patch("qobuz_proxy.app.SPEAKER_RETRY_DELAYS_SECONDS", (0,)),
            patch.object(QobuzProxy, "_save_config"),
        ):
            app._schedule_speaker_retry(config.speakers[0])
            await retry_started.wait()

            await app._on_edit_speaker("wyse", {"dlna_ip": "192.168.1.200"})

        hanging.stop.assert_awaited()
        assert app._speakers == [edited]
        assert app._config.speakers[0].dlna_ip == "192.168.1.200"

    async def test_login_right_after_logout_starts_retrying_speaker(self):
        """Logout cancels a retry attempt in flight; a login right after must
        not skip the speaker because the attempt still held its reservation."""
        config = _make_config(_make_speaker_config())
        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._is_running = True

        retry_started = asyncio.Event()

        async def hanging_start() -> bool:
            retry_started.set()
            await asyncio.Event().wait()
            return False

        hanging = _make_mock_speaker("Test Speaker", starts=False)
        hanging.start = AsyncMock(side_effect=hanging_start)
        fresh = _make_mock_speaker("Test Speaker", starts=True)

        with (
            patch("qobuz_proxy.app.Speaker", side_effect=[hanging, fresh]),
            patch("qobuz_proxy.app.SPEAKER_RETRY_DELAYS_SECONDS", (0,)),
            patch("qobuz_proxy.app.clear_user_token"),
            patch("qobuz_proxy.app.save_user_token", return_value=True),
            patch("qobuz_proxy.app.QobuzAPIClient"),
        ):
            app._schedule_speaker_retry(config.speakers[0])
            await retry_started.wait()
            await app._on_logout()
            await app._on_auth_token("42", "valid_token")

        hanging.stop.assert_awaited()
        assert app._speakers == [fresh]

    async def test_speaker_removed_while_starting_is_released(self):
        """Deleting a speaker while it starts must not leave it running with
        no config entry."""
        config = _make_config(_make_speaker_config())
        app = QobuzProxy(config)
        app._api_client = MagicMock()

        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_start() -> bool:
            started.set()
            await release.wait()
            return True

        speaker = _make_mock_speaker("Test Speaker", starts=True)
        speaker.start = AsyncMock(side_effect=slow_start)

        with (
            patch("qobuz_proxy.app.Speaker", return_value=speaker),
            patch.object(QobuzProxy, "_save_config"),
        ):
            task = asyncio.create_task(app._start_speakers())
            await started.wait()
            await app._on_remove_speaker("test-speaker")
            release.set()
            await task

        assert app._speakers == []
        speaker.stop.assert_awaited_once()

    async def test_edit_after_waiting_for_retry_finds_its_entry_again(self):
        """While an edit waits for a retry to unwind, another speaker can be
        removed and shift the config list; the edit must not overwrite a
        different speaker."""
        config = _make_config(
            _make_speaker_config("Kitchen", http_port=8689),
            _make_speaker_config("Office", http_port=8690),
            _make_speaker_config("Den", http_port=8691),
        )
        app = QobuzProxy(config)
        app._api_client = MagicMock()

        retry_started = asyncio.Event()
        removed = False

        async def hanging_start() -> bool:
            retry_started.set()
            await asyncio.Event().wait()
            return False

        async def stop_and_remove_kitchen() -> None:
            nonlocal removed
            if not removed:
                removed = True
                await app._on_remove_speaker("kitchen")

        hanging = _make_mock_speaker("Office", starts=False)
        hanging.start = AsyncMock(side_effect=hanging_start)
        hanging.stop = AsyncMock(side_effect=stop_and_remove_kitchen)
        edited = _make_mock_speaker("Office", starts=True)
        edited.get_status = MagicMock(return_value={"name": "Office"})

        with (
            patch("qobuz_proxy.app.Speaker", side_effect=[hanging, edited]),
            patch("qobuz_proxy.app.SPEAKER_RETRY_DELAYS_SECONDS", (0,)),
            patch.object(QobuzProxy, "_save_config"),
        ):
            app._schedule_speaker_retry(config.speakers[1])
            await retry_started.wait()
            await app._on_edit_speaker("office", {"dlna_ip": "192.168.1.200"})

        assert [sc.name for sc in app._config.speakers] == ["Office", "Den"]
        assert app._config.speakers[0].dlna_ip == "192.168.1.200"
        assert app._config.speakers[1].dlna_ip == "192.168.1.100"

    async def test_edit_refuses_speaker_that_is_starting(self):
        """Editing a speaker while another path starts it would run two
        instances on the same ports."""
        config = _make_config(_make_speaker_config(name="Wyse"))
        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._starting_speaker_ids.add("wyse")

        with (
            patch("qobuz_proxy.app.Speaker") as MockSpeaker,
            pytest.raises(ValueError, match="starting"),
        ):
            await app._on_edit_speaker("wyse", {"name": "Wyse"})

        MockSpeaker.assert_not_called()


class TestSpeakerEditCallbacks:
    """Tests for runtime add/edit speaker callbacks from the web UI."""

    async def test_start_speakers_cancelled_mid_start_releases_speakers(self):
        """Cancellation (shutdown, or a login racing the background token validation)
        must not leave half-started speakers holding their ports."""
        config = _make_config(
            _make_speaker_config("Fast", http_port=8689),
            _make_speaker_config("Slow", http_port=8690),
        )
        app = QobuzProxy(config)
        app._api_client = MagicMock()

        slow_started = asyncio.Event()

        async def slow_start():
            slow_started.set()
            await asyncio.Event().wait()  # never finishes on its own

        fast = _make_mock_speaker("Fast", starts=True)
        slow = _make_mock_speaker("Slow", starts=True)
        slow.start = AsyncMock(side_effect=slow_start)

        with patch("qobuz_proxy.app.Speaker", side_effect=[fast, slow]):
            task = asyncio.create_task(app._start_speakers())
            await slow_started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        fast.stop.assert_awaited_once()
        slow.stop.assert_awaited_once()
        assert app._speakers == []

    async def test_edit_persists_config_when_restart_fails(self):
        """Edits are saved even if the speaker can't start (e.g. device offline).

        GitHub #53: the failed instance must not count as running, and the
        speaker keeps retrying so it comes up once the renderer is back.
        """
        config = _make_config(_make_speaker_config(name="Wyse", max_quality=6))
        old_speaker = MagicMock()
        old_speaker.name = "Wyse"
        old_speaker.stop = AsyncMock()
        old_speaker.start = AsyncMock(return_value=True)

        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._speakers = [old_speaker]

        new_speaker = MagicMock()
        new_speaker.name = "Wyse"
        new_speaker.start = AsyncMock(return_value=False)  # device unreachable

        with (
            patch("qobuz_proxy.app.Speaker", return_value=new_speaker),
            patch.object(app, "_save_config") as mock_save,
        ):
            result = await app._on_edit_speaker(
                "wyse", {"max_quality": 27, "dlna_ip": "192.168.1.60"}
            )

        assert config.speakers[0].max_quality == 27
        assert config.speakers[0].dlna_ip == "192.168.1.60"
        mock_save.assert_called_once()
        assert app._speakers == []
        assert result["status"] == "starting"
        assert "warning" in result
        retry = app._speaker_retry_tasks.get("wyse")
        assert retry is not None and not retry.done()
        assert {s["status"] for s in app._speakers_for_api()} == {"starting"}
        await app._stop_speakers()

    async def test_failed_edit_restart_comes_up_when_renderer_is_back(self):
        """GitHub #53: the background retry starts the edited speaker later."""
        config = _make_config(_make_speaker_config(name="Wyse"))
        app = QobuzProxy(config)
        app._api_client = MagicMock()

        offline = _make_mock_speaker("Wyse", starts=False)
        back = _make_mock_speaker("Wyse", starts=True)

        with (
            patch("qobuz_proxy.app.Speaker", side_effect=[offline, back]),
            patch("qobuz_proxy.app.SPEAKER_RETRY_DELAYS_SECONDS", (0,)),
            patch.object(app, "_save_config"),
        ):
            await app._on_edit_speaker("wyse", {"dlna_ip": "192.168.1.60"})
            retry = app._speaker_retry_tasks["wyse"]
            await asyncio.wait_for(retry, timeout=1)

        assert app._speakers == [back]
        back.start.assert_awaited_once()
        assert app._speaker_retry_tasks == {}

    async def test_failed_edit_restart_not_retried_after_logout(self):
        """Speakers stopped while the edit was starting stay stopped."""
        config = _make_config(_make_speaker_config(name="Wyse"))
        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._is_running = True

        offline = _make_mock_speaker("Wyse", starts=False)

        async def start_during_logout() -> bool:
            # What a logout does: stop speakers (epoch bump) and drop the client.
            app._speakers_epoch += 1
            app._api_client = None
            return False

        offline.start = AsyncMock(side_effect=start_during_logout)

        with (
            patch("qobuz_proxy.app.Speaker", return_value=offline),
            patch.object(app, "_save_config"),
        ):
            result = await app._on_edit_speaker("wyse", {"dlna_ip": "192.168.1.60"})

        assert app._speakers == []
        assert app._speaker_retry_tasks == {}
        assert "warning" in result

    async def test_failed_edit_restart_not_retried_once_removed(self):
        """A speaker removed while its edit was starting is not retried."""
        config = _make_config(_make_speaker_config(name="Wyse"))
        app = QobuzProxy(config)
        app._api_client = MagicMock()

        offline = _make_mock_speaker("Wyse", starts=False)

        async def start_while_removed() -> bool:
            await app._on_remove_speaker("wyse")
            return False

        offline.start = AsyncMock(side_effect=start_while_removed)

        with (
            patch("qobuz_proxy.app.Speaker", return_value=offline),
            patch.object(app, "_save_config"),
        ):
            await app._on_edit_speaker("wyse", {"dlna_ip": "192.168.1.60"})

        assert config.speakers == []
        assert app._speaker_retry_tasks == {}

    async def test_failed_edit_restart_retried_after_relogin(self):
        """A login during the edit skipped the reserved speaker, so retry it."""
        config = _make_config(_make_speaker_config(name="Wyse"))
        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._is_running = True

        offline = _make_mock_speaker("Wyse", starts=False)

        async def start_during_relogin() -> bool:
            app._speakers_epoch += 1  # logout; the login that follows skips "wyse"
            return False

        offline.start = AsyncMock(side_effect=start_during_relogin)

        with (
            patch("qobuz_proxy.app.Speaker", return_value=offline),
            patch.object(app, "_save_config"),
        ):
            await app._on_edit_speaker("wyse", {"dlna_ip": "192.168.1.60"})

        retry = app._speaker_retry_tasks.get("wyse")
        assert retry is not None and not retry.done()
        await app._stop_speakers()

    async def test_edit_toggles_fixed_volume(self):
        """The edit form exposes Fixed volume; the flag must round-trip and survive
        edits that don't mention it."""
        config = _make_config(_make_speaker_config(name="Moode", dlna_fixed_volume=False))
        old_speaker = MagicMock()
        old_speaker.name = "Moode"
        old_speaker.stop = AsyncMock()

        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._speakers = [old_speaker]

        new_speaker = MagicMock()
        new_speaker.name = "Moode"
        new_speaker.start = AsyncMock(return_value=True)
        new_speaker.stop = AsyncMock()
        new_speaker.get_status.return_value = {"id": "moode", "status": "idle"}

        with (
            patch("qobuz_proxy.app.Speaker", return_value=new_speaker) as mock_speaker_cls,
            patch.object(app, "_save_config"),
        ):
            await app._on_edit_speaker("moode", {"fixed_volume": True})
            assert config.speakers[0].dlna_fixed_volume is True
            assert mock_speaker_cls.call_args.kwargs["config"].dlna_fixed_volume is True

            # An edit that doesn't mention the flag keeps the current value
            await app._on_edit_speaker("moode", {"max_quality": 6})
            assert config.speakers[0].dlna_fixed_volume is True

            await app._on_edit_speaker("moode", {"fixed_volume": False})
            assert config.speakers[0].dlna_fixed_volume is False

    async def test_local_speaker_fixed_volume_from_web_ui(self):
        """GitHub #32: the web UI's Fixed volume checkbox works for local speakers."""
        config = _make_config()
        app = QobuzProxy(config)
        app._api_client = MagicMock()

        new_speaker = MagicMock()
        new_speaker.name = "Desk"
        new_speaker.start = AsyncMock(return_value=True)
        new_speaker.stop = AsyncMock()

        with (
            patch("qobuz_proxy.app.Speaker", return_value=new_speaker),
            patch.object(app, "_save_config"),
        ):
            await app._on_add_speaker({"name": "Desk", "backend": "local", "fixed_volume": True})
            assert config.speakers[0].fixed_volume is True

            # An edit that doesn't mention the flag keeps the current value
            await app._on_edit_speaker("desk", {"max_quality": 6})
            assert config.speakers[0].fixed_volume is True

            await app._on_edit_speaker("desk", {"fixed_volume": False})
            assert config.speakers[0].fixed_volume is False

        app._speakers = []
        status = app._speakers_for_api()[0]
        assert status["config"]["fixed_volume"] is False

    async def test_edit_sets_device_type(self):
        """The edit form's device type must round-trip and survive edits that omit it."""
        import pytest

        config = _make_config(_make_speaker_config(name="Moode"))
        old_speaker = MagicMock()
        old_speaker.name = "Moode"
        old_speaker.stop = AsyncMock()

        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._speakers = [old_speaker]

        new_speaker = MagicMock()
        new_speaker.name = "Moode"
        new_speaker.start = AsyncMock(return_value=True)
        new_speaker.stop = AsyncMock()
        new_speaker.get_status.return_value = {"id": "moode", "status": "idle"}

        with (
            patch("qobuz_proxy.app.Speaker", return_value=new_speaker) as mock_speaker_cls,
            patch.object(app, "_save_config"),
        ):
            await app._on_edit_speaker("moode", {"device_type": "headphones"})
            assert config.speakers[0].device_type == "headphones"
            assert mock_speaker_cls.call_args.kwargs["config"].device_type == "headphones"

            await app._on_edit_speaker("moode", {"max_quality": 6})
            assert config.speakers[0].device_type == "headphones"

            with pytest.raises(ValueError, match="Invalid device_type"):
                await app._on_edit_speaker("moode", {"device_type": "toaster"})
            assert config.speakers[0].device_type == "headphones"

    async def test_add_sets_device_type(self):
        config = _make_config()
        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._speakers = []

        new_speaker = MagicMock()
        new_speaker.start = AsyncMock(return_value=True)

        with (
            patch("qobuz_proxy.app.Speaker", return_value=new_speaker),
            patch.object(app, "_save_config"),
        ):
            await app._on_add_speaker(
                {"name": "Phones", "backend": "local", "device_type": "headphones"}
            )
        assert config.speakers[0].device_type == "headphones"

    async def test_add_rejects_duplicate_name_from_config(self):
        """A config entry whose speaker isn't running must still block the name."""
        import pytest

        config = _make_config(_make_speaker_config(name="Living Room"))
        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._speakers = []  # speaker failed to start, so it's not running

        with pytest.raises(ValueError, match="already exists"):
            await app._on_add_speaker(
                {"name": "Living Room", "backend": "dlna", "dlna_ip": "1.2.3.4"}
            )

    async def test_edit_rejects_rename_to_existing_name(self):
        import pytest

        config = _make_config(
            _make_speaker_config(name="Speaker A", http_port=8689),
            _make_speaker_config(name="Speaker B", http_port=8690),
        )
        speaker_a = MagicMock()
        speaker_a.name = "Speaker A"
        speaker_b = MagicMock()
        speaker_b.name = "Speaker B"

        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._speakers = [speaker_a, speaker_b]

        with pytest.raises(ValueError, match="already exists"):
            await app._on_edit_speaker("speaker-b", {"name": "Speaker A"})

    async def test_edit_uses_config_entry_matched_by_name(self):
        """Config entry must be matched by name, not by running-list index."""
        config = _make_config(
            _make_speaker_config(name="Speaker A", http_port=8689, max_quality=6),
            _make_speaker_config(name="Speaker B", http_port=8690, max_quality=6),
        )
        # Speaker A failed to start, so only B is running (index misalignment)
        speaker_b = MagicMock()
        speaker_b.name = "Speaker B"
        speaker_b.stop = AsyncMock()

        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._speakers = [speaker_b]

        new_speaker = MagicMock()
        new_speaker.name = "Speaker B"
        new_speaker.start = AsyncMock(return_value=True)
        new_speaker.get_status.return_value = {"id": "speaker-b", "status": "idle"}

        with (
            patch("qobuz_proxy.app.Speaker", return_value=new_speaker),
            patch.object(app, "_save_config"),
        ):
            await app._on_edit_speaker("speaker-b", {"max_quality": 27})

        assert config.speakers[1].max_quality == 27  # B updated
        assert config.speakers[0].max_quality == 6  # A untouched

    async def test_remove_deletes_config_entry_matched_by_name(self):
        """Config entry must be removed by name, not by running-list index.

        When an earlier speaker failed to start, the running list and the
        config list are misaligned; popping the config by the running index
        would delete the wrong speaker.
        """
        config = _make_config(
            _make_speaker_config(name="Speaker A", http_port=8689),
            _make_speaker_config(name="Speaker B", http_port=8690),
        )
        # Speaker A failed to start, so only B is running (index misalignment):
        # B is at running index 0 but config index 1.
        speaker_b = MagicMock()
        speaker_b.name = "Speaker B"
        speaker_b.stop = AsyncMock()

        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._speakers = [speaker_b]

        with patch.object(app, "_save_config"):
            await app._on_remove_speaker("speaker-b")

        # Only B removed; A's config must survive.
        assert [sc.name for sc in config.speakers] == ["Speaker A"]
        assert app._speakers == []
        speaker_b.stop.assert_called_once()

    async def test_remove_non_running_speaker(self):
        """A configured speaker that failed to start can still be removed."""
        config = _make_config(
            _make_speaker_config(name="Speaker A", http_port=8689),
            _make_speaker_config(name="Speaker B", http_port=8690),
        )
        # A failed to start; only B is running.
        speaker_b = MagicMock()
        speaker_b.name = "Speaker B"
        speaker_b.stop = AsyncMock()

        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._speakers = [speaker_b]

        with patch.object(app, "_save_config"):
            await app._on_remove_speaker("speaker-a")

        # A removed from config; B left untouched and still running.
        assert [sc.name for sc in config.speakers] == ["Speaker B"]
        assert app._speakers == [speaker_b]
        speaker_b.stop.assert_not_called()

    async def test_remove_unknown_speaker_raises(self):
        """Removing a speaker that isn't configured raises KeyError."""
        import pytest

        config = _make_config(_make_speaker_config(name="Speaker A"))
        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._speakers = []

        with pytest.raises(KeyError):
            await app._on_remove_speaker("nope")


class TestSpeakersApiListsConfig:
    def test_lists_configured_speakers_that_are_not_running(self):
        """After a restart, config-backed speakers must still appear in the API."""
        config = _make_config(
            _make_speaker_config(name="Living Room", http_port=8689),
            _make_speaker_config(name="Kitchen", http_port=8690),
        )
        running = MagicMock()
        running.name = "Kitchen"
        running.get_status.return_value = {
            "id": "kitchen",
            "name": "Kitchen",
            "backend": "dlna",
            "status": "idle",
            "config": {},
            "now_playing": None,
        }

        app = QobuzProxy(config)
        app._speakers = [running]

        speakers = app._speakers_for_api()
        by_id = {s["id"]: s for s in speakers}
        assert set(by_id) == {"living-room", "kitchen"}
        assert by_id["living-room"]["status"] == "disconnected"
        assert by_id["living-room"]["name"] == "Living Room"
        assert by_id["kitchen"]["status"] == "idle"

    def test_retrying_speaker_is_listed_as_starting(self):
        config = _make_config(_make_speaker_config(name="Office"))
        app = QobuzProxy(config)
        app._speakers = []
        app._speaker_retry_tasks["office"] = MagicMock()
        app._speaker_retry_tasks["office"].done.return_value = False

        speakers = app._speakers_for_api()
        assert speakers[0]["id"] == "office"
        assert speakers[0]["status"] == "starting"

    async def test_add_persists_when_start_fails(self):
        """A failed start must still write the speaker so a reboot can retry it."""
        config = _make_config()
        app = QobuzProxy(config)
        app._api_client = MagicMock()

        speaker = MagicMock()
        speaker.start = AsyncMock(return_value=False)
        speaker.get_status.return_value = {"id": "patio", "status": "disconnected"}

        with (
            patch("qobuz_proxy.app.Speaker", return_value=speaker),
            patch.object(app, "_save_config") as mock_save,
            patch.object(app, "_schedule_speaker_retry") as mock_retry,
        ):
            result = await app._on_add_speaker(
                {"name": "Patio", "backend": "dlna", "dlna_ip": "192.168.1.80"}
            )

        assert [sc.name for sc in config.speakers] == ["Patio"]
        assert config.speakers[0].uuid
        mock_save.assert_called_once()
        mock_retry.assert_called_once()
        assert app._speakers == []
        assert result["status"] == "starting"
        assert "warning" in result


class TestSpeakerEditValidationAndSaveErrors:
    """GitHub #54: edits are validated like adds, and a failed save is reported."""

    def _app_with_running(self, name: str = "Desk") -> tuple[QobuzProxy, MagicMock]:
        config = _make_config(_make_speaker_config(name=name))
        running = _make_mock_speaker(name, starts=True)
        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._speakers = [running]
        return app, running

    @pytest.mark.parametrize("body", [{"dlna_ip": ""}, {"dlna_ip": "  "}, {"name": " "}])
    async def test_invalid_edit_changes_nothing(self, body):
        app, running = self._app_with_running()
        old_config = app._config.speakers[0]

        with (
            patch("qobuz_proxy.app.Speaker") as MockSpeaker,
            patch.object(app, "_save_config") as mock_save,
            pytest.raises(ValueError),
        ):
            await app._on_edit_speaker("desk", body)

        mock_save.assert_not_called()
        MockSpeaker.assert_not_called()
        assert app._config.speakers == [old_config]
        assert app._speakers == [running]
        running.stop.assert_not_called()

    def test_save_config_raises_when_the_file_cannot_be_written(self, tmp_path):
        from qobuz_proxy.webui.config_writer import ConfigSaveError

        app = QobuzProxy(_make_config(_make_speaker_config(name="Desk")))
        app._config.config_path = tmp_path / "config.yaml"
        with (
            patch("qobuz_proxy.app.save_config", side_effect=OSError("read-only")),
            pytest.raises(ConfigSaveError, match="read-only"),
        ):
            app._save_config()

    async def test_failed_save_rolls_an_edit_back(self):
        from qobuz_proxy.webui.config_writer import ConfigSaveError

        app, running = self._app_with_running()
        old_config = app._config.speakers[0]

        with (
            patch("qobuz_proxy.app.Speaker") as MockSpeaker,
            patch.object(app, "_save_config", side_effect=ConfigSaveError("read-only")),
            pytest.raises(ConfigSaveError),
        ):
            await app._on_edit_speaker("desk", {"max_quality": 6})

        assert app._config.speakers == [old_config]
        assert app._speakers == [running]
        running.stop.assert_not_called()
        MockSpeaker.assert_not_called()

    async def test_failed_save_keeps_retrying_the_old_config(self):
        """An edit cancels the boot retry; a failed save must not leave it dead."""
        from qobuz_proxy.webui.config_writer import ConfigSaveError

        config = _make_config(_make_speaker_config(name="Desk"))
        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._is_running = True
        app._schedule_speaker_retry(config.speakers[0])

        with (
            patch.object(app, "_save_config", side_effect=ConfigSaveError("read-only")),
            pytest.raises(ConfigSaveError),
        ):
            await app._on_edit_speaker("desk", {"max_quality": 6})

        retry = app._speaker_retry_tasks.get("desk")
        assert retry is not None and not retry.done()
        await app._stop_speakers()

    @pytest.mark.parametrize("logged_in, running", [(False, True), (True, False)])
    async def test_failed_save_does_not_retry_after_logout_or_shutdown(self, logged_in, running):
        """A logout or shutdown while the old retry unwound: no retry is left behind."""
        from qobuz_proxy.webui.config_writer import ConfigSaveError

        config = _make_config(_make_speaker_config(name="Desk"))
        app = QobuzProxy(config)
        app._api_client = MagicMock()
        app._is_running = True
        app._schedule_speaker_retry(config.speakers[0])
        app._api_client = MagicMock() if logged_in else None
        app._is_running = running

        with (
            patch.object(app, "_save_config", side_effect=ConfigSaveError("read-only")),
            pytest.raises(ConfigSaveError),
        ):
            await app._on_edit_speaker("desk", {"max_quality": 6})

        assert "desk" not in app._speaker_retry_tasks

    async def test_failed_save_rolls_an_add_back(self):
        from qobuz_proxy.webui.config_writer import ConfigSaveError

        app = QobuzProxy(_make_config())
        app._api_client = MagicMock()

        with (
            patch("qobuz_proxy.app.Speaker") as MockSpeaker,
            patch.object(app, "_save_config", side_effect=ConfigSaveError("read-only")),
            pytest.raises(ConfigSaveError),
        ):
            await app._on_add_speaker({"name": "Patio", "backend": "dlna", "dlna_ip": "10.0.0.1"})

        assert app._config.speakers == []
        MockSpeaker.assert_not_called()

    async def test_failed_save_keeps_a_removed_speaker(self):
        from qobuz_proxy.webui.config_writer import ConfigSaveError

        app, running = self._app_with_running()
        old_config = app._config.speakers[0]

        with (
            patch.object(app, "_save_config", side_effect=ConfigSaveError("read-only")),
            pytest.raises(ConfigSaveError),
        ):
            await app._on_remove_speaker("desk")

        assert app._config.speakers == [old_config]
        assert app._speakers == [running]
        running.stop.assert_not_called()
