"""
QobuzProxy Application.

Orchestrates authentication, the web UI, and per-speaker lifecycle.
The HTTP server starts first so users can submit credentials through the
web UI even before a valid Qobuz token is available.
"""

import asyncio
import contextlib
import logging
import os
import signal
from typing import Any, Optional

from aiohttp import web

from qobuz_proxy import __commit__, __version__
from qobuz_proxy.auth import (
    QobuzAPIClient,
    TransientAuthError,
    clear_user_token,
    load_user_token,
    save_user_token,
)
from qobuz_proxy.auth.oauth import OAUTH_APP_ID, OAUTH_APP_SECRET
from qobuz_proxy.config import (
    AUTO_QUALITY,
    Config,
    ConfigError,
    SpeakerConfig,
    _assign_ports,
    _generate_uuids,
    parse_device_type,
    slugify_name,
)
from qobuz_proxy.speaker import Speaker
from qobuz_proxy.webui.config_writer import ConfigSaveError, persist_speaker_uuids, save_config
from qobuz_proxy.webui.routes import register_routes

logger = logging.getLogger(__name__)


def _configured_speaker_status(sc: SpeakerConfig, status: str) -> dict:
    """API status for a config entry that is not currently running."""
    config_dict: dict = {
        "max_quality": "auto" if sc.max_quality == AUTO_QUALITY else sc.max_quality,
        "device_type": sc.device_type,
    }
    if sc.backend_type == "dlna":
        config_dict["dlna_ip"] = sc.dlna_ip
        config_dict["dlna_port"] = sc.dlna_port
        config_dict["description_url"] = sc.dlna_description_url
        config_dict["fixed_volume"] = sc.dlna_fixed_volume
    elif sc.backend_type == "local":
        config_dict["audio_device"] = sc.audio_device
        config_dict["buffer_size"] = sc.audio_buffer_size
        config_dict["fixed_volume"] = sc.audio_fixed_volume
    return {
        "id": slugify_name(sc.name),
        "name": sc.name,
        "backend": sc.backend_type,
        "status": status,
        "config": config_dict,
        "now_playing": None,
    }


def _parse_body_device_type(value: Any) -> str:
    """Parse a device type from a web UI request body (ValueError -> HTTP 400)."""
    try:
        return parse_device_type(value)
    except ConfigError as e:
        raise ValueError(str(e)) from e


# Backoff schedule for speakers that fail to start (renderer offline, boot
# races between containers). After the ramp, keep trying at a steady pace.
SPEAKER_RETRY_DELAYS_SECONDS: tuple[float, ...] = (5.0, 10.0, 20.0, 40.0, 60.0)
SPEAKER_RETRY_STEADY_DELAY_SECONDS: float = 300.0

# Backoff for validating the saved token at startup. Qobuz's login endpoint
# can be slow or unreachable while the network is still coming up (Docker
# starting before DNS on a NAS/Pi). Retries run in the background so the
# proxy recovers on its own instead of waiting for a manual re-login.
AUTH_RETRY_DELAYS_SECONDS: tuple[float, ...] = (3.0, 8.0, 20.0, 40.0, 60.0)
AUTH_RETRY_STEADY_DELAY_SECONDS: float = 300.0


class QobuzProxy:
    """
    Main QobuzProxy application.

    Starts the shared HTTP server (web UI + discovery routes) first, then
    attempts automatic authentication from config or cached tokens. If no
    valid credentials are available the app stays running in a
    "waiting-for-auth" state so the user can provide a token through the
    web UI.
    """

    def __init__(self, config: Config) -> None:
        self._config = config
        self._is_running = False
        self._shutdown_event = asyncio.Event()

        # Auth / API
        self._api_client: Optional[QobuzAPIClient] = None
        self._app_id: str = ""
        self._app_secret: str = ""
        # Task validating the saved token at startup (first attempt and any
        # retries). Also keeps a strong reference to the task.
        self._auth_retry_task: Optional[asyncio.Task[None]] = None

        # Auth state — shared with the web UI status endpoint via _web_app["auth_state"].
        # Always the *same* dict object so route handlers see live updates.
        self._auth_state: dict[str, object] = {
            "authenticated": False,
            "user_id": "",
            "email": "",
            "name": "",
            "avatar": "",
        }

        # Shared aiohttp application (web UI + per-speaker discovery routes)
        self._web_app: Optional[web.Application] = None
        self._web_runner: Optional[web.AppRunner] = None
        self._web_site: Optional[web.TCPSite] = None

        # Speakers
        self._speakers: list[Speaker] = []
        # Background retry tasks for speakers that failed to start, keyed by
        # slugified speaker name. Also keeps strong references to the tasks.
        self._speaker_retry_tasks: dict[str, asyncio.Task[None]] = {}
        # Speakers whose start is in progress, keyed by slugified name. Two web
        # UI logins, or a login and a background retry, would otherwise start
        # the same speaker twice and the second start would fail to bind its
        # discovery port. Checking and reserving happen without an await in
        # between, so no lock is needed and one slow renderer never holds up
        # the others.
        self._starting_speaker_ids: set[str] = set()
        # Bumped by _stop_speakers (logout, shutdown). A start that was in
        # flight when it changed releases its speaker instead of keeping it.
        self._speakers_epoch = 0

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start web server, fetch app credentials, attempt auto-auth."""
        logger.info("Starting qobuz-proxy...")

        # 1. Start the HTTP server so the web UI is reachable immediately
        await self._start_web_server()

        # Persist identities before authentication or speaker startup, so an
        # offline renderer still keeps its UUID after a container recreation.
        if self._config.config_path:
            try:
                persist_speaker_uuids(self._config, self._config.config_path)
            except Exception as e:
                logger.warning(f"Failed to persist speaker UUIDs: {e}")

        # 2. Set Qobuz app credentials (desktop app OAuth + signing secret)
        self._app_id = OAUTH_APP_ID
        self._app_secret = OAUTH_APP_SECRET

        # 3. Attempt auto-auth from config or cache
        token_info = self._get_token_from_config_or_cache()
        if token_info:
            user_id = token_info["user_id"]
            auth_token = token_info["user_auth_token"]
            email = token_info.get("email", "")

            # Validation runs in a tracked task from the very first attempt so a
            # web UI login can supersede it at any point (see _cancel_auth_retry).
            # start() only waits for that first attempt to be handled.
            first_attempt_done = asyncio.Event()
            self._auth_retry_task = asyncio.create_task(
                self._validate_saved_token(user_id, auth_token, email, first_attempt_done)
            )
            await first_attempt_done.wait()

        if not self._auth_state["authenticated"]:
            port = self._config.server.http_port
            if self._auth_retry_task is not None:
                logger.info(
                    f"Saved token not validated yet — will keep trying; "
                    f"or re-authenticate at http://localhost:{port}"
                )
            else:
                logger.info(f"No valid credentials — visit http://localhost:{port} to authenticate")

        self._is_running = True

    async def stop(self) -> None:
        """Stop speakers, then the web server."""
        if not self._is_running:
            return

        self._is_running = False
        await self._cancel_auth_retry()
        await self._stop_speakers()
        await self._stop_web_server()
        logger.info("qobuz-proxy stopped")

    async def run(self) -> None:
        """Run until SIGINT / SIGTERM."""
        loop = asyncio.get_running_loop()

        def handle_signal() -> None:
            logger.info("Shutdown signal received")
            self._shutdown_event.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, handle_signal)

        try:
            await self.start()
            await self._shutdown_event.wait()
        finally:
            await self.stop()

    @property
    def is_running(self) -> bool:
        """Return True if the application event loop is active."""
        return self._is_running

    # ------------------------------------------------------------------
    # Token helpers
    # ------------------------------------------------------------------

    def _get_token_from_config_or_cache(self) -> Optional[dict[str, str]]:
        """Return user credentials from config (highest priority) or cache."""
        # Config values take precedence
        if self._config.qobuz.auth_token and self._config.qobuz.user_id:
            return {
                "user_id": self._config.qobuz.user_id,
                "user_auth_token": self._config.qobuz.auth_token,
                "email": self._config.qobuz.email,
            }

        # Fall back to cached token
        cached = load_user_token()
        if cached:
            logger.info("Found cached user token")
            return cached

        return None

    # ------------------------------------------------------------------
    # Authentication
    # ------------------------------------------------------------------

    async def _authenticate(self, user_id: str, auth_token: str) -> bool:
        """Validate credentials against the Qobuz API.

        Returns True when Qobuz accepted the token (the API client is installed),
        False when Qobuz rejected it. Raises TransientAuthError when Qobuz could
        not be reached, so callers can retry instead of treating the token as bad.
        """
        if not self._app_id:
            logger.error("Cannot authenticate — app credentials not available")
            return False

        # Install the client only on success so an in-flight validation can't
        # clobber a client set up by a concurrent web UI login.
        client = QobuzAPIClient(self._app_id, self._app_secret)
        logger.info(f"Authenticating user {user_id}...")
        if await client.login_with_token(user_id=user_id, auth_token=auth_token):
            logger.info("Authentication successful")
            self._api_client = client
            return True

        logger.warning("Authentication failed — Qobuz rejected the saved token")
        return False

    async def _activate_auth(self, user_id: str, email: str) -> None:
        """Publish the validated identity to the web UI and bring the speakers up."""
        self._auth_state["user_id"] = user_id
        self._auth_state["email"] = email
        self._auth_state["authenticated"] = True
        await self._start_speakers()

    async def _validate_saved_token(
        self,
        user_id: str,
        auth_token: str,
        email: str,
        first_attempt_done: asyncio.Event,
    ) -> None:
        """Validate the saved token, retrying with backoff while Qobuz is unreachable.

        The first attempt runs immediately and `first_attempt_done` is set once
        its outcome has been handled, so `start()` can return without waiting on
        retries. Those continue in the background so the proxy comes up on its
        own once the network is reachable. Stops on the first definitive answer
        from Qobuz, or when the user authenticates via the web UI (or logs out)
        in the meantime.
        """

        def retry_delay(attempt: int) -> float:
            if attempt < len(AUTH_RETRY_DELAYS_SECONDS):
                return AUTH_RETRY_DELAYS_SECONDS[attempt]
            return AUTH_RETRY_STEADY_DELAY_SECONDS

        attempt = 0
        try:
            while True:
                if self._auth_state["authenticated"]:
                    return  # Web UI login happened in the meantime

                try:
                    valid = await self._authenticate(user_id, auth_token)
                except TransientAuthError as e:
                    delay = retry_delay(attempt)
                    if attempt == 0:
                        logger.warning(
                            f"Could not reach Qobuz to validate the saved token ({e}) — "
                            f"retrying in background, next attempt in {delay:.0f}s"
                        )
                    else:
                        logger.warning(
                            f"Still unable to reach Qobuz to validate the saved token "
                            f"(attempt {attempt + 1}: {e}) — next attempt in {delay:.0f}s"
                        )
                    first_attempt_done.set()
                    await asyncio.sleep(delay)
                    attempt += 1
                    continue

                if valid:
                    if attempt:
                        logger.info(f"Saved token validated after {attempt} retry attempt(s)")
                    await self._activate_auth(user_id, email)
                else:
                    logger.warning("Cached/config token is invalid — waiting for auth via web UI")
                return
        finally:
            first_attempt_done.set()
            if self._auth_retry_task is asyncio.current_task():
                self._auth_retry_task = None

    async def _cancel_auth_retry(self) -> None:
        """Stop the background token validation (web UI login, logout, shutdown)."""
        task = self._auth_retry_task
        self._auth_retry_task = None
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    # ------------------------------------------------------------------
    # Web UI callbacks
    # ------------------------------------------------------------------

    async def _on_auth_token(
        self,
        user_id: str,
        auth_token: str,
        profile: dict[str, str] | None = None,
        **_kwargs: object,
    ) -> bool:
        """Called by the web UI when the user submits a token.

        Validates credentials, persists them to cache, and starts speakers
        if they are not already running.
        """
        if profile is None:
            profile = {}

        # A fresh login supersedes any pending validation of the old saved token
        await self._cancel_auth_retry()

        # Set up API client directly — token is pre-validated by OAuth
        # and scoped to OAUTH_APP_ID which we use for all requests.
        self._api_client = QobuzAPIClient(self._app_id, self._app_secret)
        self._api_client.user_auth_token = auth_token
        self._api_client.user_id = user_id

        email = profile.get("email", "")
        name = profile.get("name", "")
        avatar = profile.get("avatar", "")

        # Persist to cache
        save_user_token(user_id=user_id, auth_token=auth_token, email=email)

        # Update shared auth state
        self._auth_state["authenticated"] = True
        self._auth_state["user_id"] = user_id
        self._auth_state["email"] = email
        self._auth_state["name"] = name
        self._auth_state["avatar"] = avatar

        # Start speakers if not already running
        if not self._speakers:
            await self._start_speakers()

        return True

    async def _on_logout(self) -> None:
        """Called by the web UI when the user requests logout."""
        logger.info("Logout requested — stopping speakers and clearing token")
        await self._cancel_auth_retry()
        await self._stop_speakers()

        self._auth_state["authenticated"] = False
        self._auth_state["user_id"] = ""
        self._auth_state["email"] = ""
        self._api_client = None

        clear_user_token()

    # ------------------------------------------------------------------
    # Speaker management (hot add / edit / remove)
    # ------------------------------------------------------------------

    async def _on_add_speaker(self, body: dict) -> dict:
        """Add a new speaker at runtime."""
        name = body["name"].strip()
        backend_type = body.get("backend", "dlna")

        # Check for duplicate names against the config — a speaker can exist in
        # config without running (e.g. its device is offline), and a duplicate
        # name in the saved config prevents the app from booting.
        new_id = slugify_name(name)
        for sc_existing in self._config.speakers:
            if slugify_name(sc_existing.name) == new_id:
                raise ValueError(f"Speaker '{name}' already exists")

        # Build SpeakerConfig
        quality_raw = body.get("max_quality", "auto")
        if isinstance(quality_raw, str) and quality_raw.lower() == "auto":
            max_quality = AUTO_QUALITY
        else:
            max_quality = int(quality_raw)

        sc = SpeakerConfig(
            name=name,
            device_type=_parse_body_device_type(body.get("device_type")),
            backend_type=backend_type,
            max_quality=max_quality,
            dlna_ip=body.get("dlna_ip", ""),
            dlna_port=int(body.get("dlna_port", 1400)),
            dlna_fixed_volume=bool(body.get("fixed_volume", False)),
            dlna_description_url=body.get("description_url", ""),
            audio_device=body.get("audio_device", "default"),
            audio_buffer_size=int(body.get("buffer_size", 2048)),
            audio_fixed_volume=backend_type == "local" and bool(body.get("fixed_volume", False)),
        )

        assert self._api_client is not None

        # Assign ports against every configured speaker, including ones that
        # failed to start — otherwise a hot-add can collide with their ports.
        all_configs = list(self._config.speakers) + [sc]
        _assign_ports(all_configs, webui_port=self._config.server.http_port)
        _generate_uuids([sc])

        # Persist first so a restart still has this speaker even if start fails.
        self._config.speakers.append(sc)
        try:
            self._save_config()
        except ConfigSaveError:
            self._config.speakers.remove(sc)
            raise

        speaker = Speaker(config=sc, api_client=self._api_client, app_id=self._app_id)
        epoch = self._speakers_epoch
        self._starting_speaker_ids.add(new_id)
        try:
            started = await speaker.start()
        finally:
            self._starting_speaker_ids.discard(new_id)
        if started and await self._adopt_started_speaker(speaker, sc, epoch):
            return speaker.get_status()

        logger.warning(f"Speaker '{name}' saved but failed to start — retrying in background")
        self._schedule_speaker_retry(sc)
        status = _configured_speaker_status(sc, "starting")
        status["warning"] = "Configuration saved, but the speaker failed to start"
        return status

    async def _on_edit_speaker(self, speaker_id: str, body: dict) -> dict:
        """Edit a speaker at runtime (stop, reconfigure, restart).

        The new config is persisted even when the speaker fails to restart —
        edits are often the fix for connectivity (e.g. a changed device IP),
        so refusing to save them would lock the user out of recovering.
        """
        # Match the config entry by name: the running list and the config list
        # can be misaligned when some speakers failed to start.
        config_idx = None
        for i, sc in enumerate(self._config.speakers):
            if slugify_name(sc.name) == speaker_id:
                config_idx = i
                break
        if config_idx is None:
            raise KeyError(speaker_id)

        speaker_idx = None
        for i, s in enumerate(self._speakers):
            if slugify_name(s.name) == speaker_id:
                speaker_idx = i
                break

        old_config = self._config.speakers[config_idx]

        new_name = body.get("name", old_config.name).strip()
        if not new_name:
            raise ValueError("name is required")
        new_id = slugify_name(new_name)
        if new_id != speaker_id:
            for i, sc in enumerate(self._config.speakers):
                if i != config_idx and slugify_name(sc.name) == slugify_name(new_name):
                    raise ValueError(f"Speaker '{new_name}' already exists")

        quality_raw = body.get("max_quality", old_config.max_quality)
        if isinstance(quality_raw, str) and quality_raw.lower() == "auto":
            max_quality = AUTO_QUALITY
        else:
            max_quality = int(quality_raw)

        new_config = SpeakerConfig(
            name=new_name,
            uuid=old_config.uuid,
            device_type=_parse_body_device_type(body.get("device_type", old_config.device_type)),
            backend_type=old_config.backend_type,  # Immutable
            max_quality=max_quality,
            http_port=old_config.http_port,
            bind_address=old_config.bind_address,
            dlna_ip=body.get("dlna_ip", old_config.dlna_ip),
            dlna_port=int(body.get("dlna_port", old_config.dlna_port)),
            dlna_fixed_volume=bool(body.get("fixed_volume", old_config.dlna_fixed_volume)),
            dlna_description_url=body.get("description_url", old_config.dlna_description_url),
            proxy_port=old_config.proxy_port,
            audio_device=body.get("audio_device", old_config.audio_device),
            audio_buffer_size=int(body.get("buffer_size", old_config.audio_buffer_size)),
            audio_fixed_volume=(
                bool(body.get("fixed_volume", old_config.audio_fixed_volume))
                if old_config.backend_type == "local"
                else old_config.audio_fixed_volume
            ),
        )
        # Same check as adding a speaker: a DLNA speaker saved without an IP
        # makes the config invalid, and the app then refuses to start.
        if new_config.backend_type == "dlna" and not str(new_config.dlna_ip or "").strip():
            raise ValueError("dlna_ip is required for DLNA backend")

        # The edited speaker replaces any pending boot retry of the old config.
        # Wait for an attempt in flight to unwind so its reservation is gone:
        # editing a speaker whose renderer is unreachable is the usual fix.
        retry_task = self._speaker_retry_tasks.pop(speaker_id, None)
        if retry_task is not None and not retry_task.done():
            retry_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await retry_task
            # Speakers may have been removed or renamed while waiting: find the
            # entries again so the edit doesn't overwrite another speaker.
            config_idx = next(
                (
                    i
                    for i, sc in enumerate(self._config.speakers)
                    if slugify_name(sc.name) == speaker_id
                ),
                None,
            )
            if config_idx is None:
                raise KeyError(speaker_id)
            if new_id != speaker_id and any(
                i != config_idx and slugify_name(sc.name) == new_id
                for i, sc in enumerate(self._config.speakers)
            ):
                raise ValueError(f"Speaker '{new_name}' already exists")
            speaker_idx = next(
                (i for i, s in enumerate(self._speakers) if slugify_name(s.name) == speaker_id),
                None,
            )
        if {speaker_id, new_id} & self._starting_speaker_ids:
            # A login is starting it right now; a second instance would fight
            # it for the same ports.
            raise ValueError(f"Speaker '{old_config.name}' is starting; try again in a moment")

        # Persist first: the edit is saved even if the restart below fails
        self._config.speakers[config_idx] = new_config
        try:
            self._save_config()
        except ConfigSaveError:
            self._config.speakers[config_idx] = old_config
            # The old config was waiting for its renderer: keep retrying it,
            # unless a logout or shutdown came while the old retry unwound.
            if (
                retry_task is not None
                and speaker_idx is None
                and self._api_client is not None
                and self._is_running
            ):
                self._schedule_speaker_retry(old_config)
            raise

        epoch = self._speakers_epoch
        reserved = {speaker_id, new_id}
        self._starting_speaker_ids |= reserved
        try:
            if speaker_idx is not None:
                old_speaker = self._speakers.pop(speaker_idx)
                await old_speaker.stop()

            assert self._api_client is not None
            new_speaker = Speaker(
                config=new_config, api_client=self._api_client, app_id=self._app_id
            )
            started = await new_speaker.start()
        finally:
            self._starting_speaker_ids -= reserved
        if started:
            await self._adopt_started_speaker(new_speaker, new_config, epoch)
            return new_speaker.get_status()

        # Don't keep the failed instance as running: nothing would ever retry
        # it. Retry in the background instead, like a speaker that failed at boot.
        logger.warning(
            f"Speaker '{new_config.name}' failed to start with new config "
            "(configuration saved; retrying in background)"
        )
        if epoch != self._speakers_epoch:
            self._retry_after_stale_start(new_config)  # Only if logged in again
        elif any(sc is new_config for sc in self._config.speakers):  # Not removed meanwhile
            self._schedule_speaker_retry(new_config)
        status = _configured_speaker_status(new_config, "starting")
        status["warning"] = "Configuration saved, but the speaker failed to start"
        return status

    async def _on_remove_speaker(self, speaker_id: str) -> None:
        """Remove a speaker at runtime."""
        # Match the config entry by name: the running list and the config list
        # can be misaligned when some speakers failed to start, so the running
        # index must not be used to pop from the config list.
        config_idx = None
        for i, sc in enumerate(self._config.speakers):
            if slugify_name(sc.name) == speaker_id:
                config_idx = i
                break
        if config_idx is None:
            raise KeyError(speaker_id)

        speaker_idx = None
        for i, s in enumerate(self._speakers):
            if slugify_name(s.name) == speaker_id:
                speaker_idx = i
                break

        removed = self._config.speakers.pop(config_idx)
        try:
            self._save_config()
        except ConfigSaveError:
            self._config.speakers.insert(config_idx, removed)
            raise

        self._cancel_speaker_retry(speaker_id)
        if speaker_idx is not None:
            speaker = self._speakers.pop(speaker_idx)
            await speaker.stop()

    def _save_config(self) -> None:
        """Persist current config to YAML file.

        Raises:
            ConfigSaveError: The file could not be written. The web UI reports
                it, instead of showing a change that would be lost on restart.
        """
        if self._config.config_path:
            try:
                save_config(self._config, self._config.config_path)
            except Exception as e:
                logger.error(f"Failed to save config: {e}")
                raise ConfigSaveError(f"Could not save the configuration: {e}") from e

    def _speakers_for_api(self) -> list[dict]:
        """Return every configured speaker, with live status when running.

        The web UI used to list only ``_speakers`` (successfully started
        instances). After a restart, config-backed speakers that had not yet
        come up looked deleted — while re-adding the same name failed because
        they were still in ``_config.speakers``.
        """
        running = {slugify_name(s.name): s.get_status() for s in self._speakers}
        retrying = {
            sid for sid, task in self._speaker_retry_tasks.items() if task and not task.done()
        }
        result: list[dict] = []
        for sc in self._config.speakers:
            sid = slugify_name(sc.name)
            if sid in running:
                result.append(running[sid])
            elif sid in retrying:
                result.append(_configured_speaker_status(sc, "starting"))
            else:
                result.append(_configured_speaker_status(sc, "disconnected"))
        return result

    # ------------------------------------------------------------------
    # Web server
    # ------------------------------------------------------------------

    async def _start_web_server(self) -> None:
        """Create the shared aiohttp app and start listening."""
        self._web_app = web.Application()

        # Expose state for route handlers
        self._web_app["auth_state"] = self._auth_state
        self._web_app["get_speakers"] = self._speakers_for_api
        self._web_app["version"] = __version__
        self._web_app["commit"] = __commit__
        self._web_app["http_port"] = self._config.server.http_port
        self._web_app["on_auth_token"] = self._on_auth_token
        self._web_app["on_logout"] = self._on_logout
        self._web_app["on_add_speaker"] = self._on_add_speaker
        self._web_app["on_edit_speaker"] = self._on_edit_speaker
        self._web_app["on_remove_speaker"] = self._on_remove_speaker
        self._web_app["local_audio_enabled"] = os.environ.get(
            "QOBUZPROXY_LOCAL_AUDIO_UI", ""
        ).lower() in ("true", "1", "yes")

        register_routes(self._web_app)

        self._web_runner = web.AppRunner(self._web_app, access_log=None)
        await self._web_runner.setup()
        self._web_site = web.TCPSite(
            self._web_runner,
            self._config.server.bind_address,
            self._config.server.http_port,
        )
        await self._web_site.start()
        logger.info(
            f"Web server listening on "
            f"{self._config.server.bind_address}:{self._config.server.http_port}"
        )

    async def _stop_web_server(self) -> None:
        """Shut down the shared aiohttp app."""
        if self._web_site:
            await self._web_site.stop()
        if self._web_runner:
            await self._web_runner.cleanup()

    # ------------------------------------------------------------------
    # Speaker lifecycle
    # ------------------------------------------------------------------

    async def _start_speakers(self) -> None:
        """Create and start Speaker instances from config.

        Speakers that fail to start (e.g. the renderer is still booting or
        temporarily unreachable) are retried in the background instead of
        being dropped until the next restart.
        """
        assert self._api_client is not None

        if not self._config.speakers:
            port = self._config.server.http_port
            logger.info(f"No speakers configured — add speakers at http://localhost:{port}")
            return

        configs = [sc for sc in self._config.speakers if not self._speaker_active(sc.name)]
        if not configs:
            return  # All running, or being started by another login or retry

        speakers = [
            Speaker(
                config=sc,
                api_client=self._api_client,
                app_id=self._app_id,
            )
            for sc in configs
        ]

        epoch = self._speakers_epoch
        reserved = {slugify_name(sc.name) for sc in configs}
        self._starting_speaker_ids |= reserved
        tasks = [asyncio.ensure_future(s.start()) for s in speakers]
        try:
            results = await asyncio.gather(*tasks, return_exceptions=True)
        except asyncio.CancelledError:
            # Cancelled mid-start (shutdown, or a web UI login/logout racing the
            # background token validation): let the starts unwind, then release
            # whatever came up so a later start doesn't find the ports taken.
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.gather(*[s.stop() for s in speakers], return_exceptions=True)
            raise
        finally:
            self._starting_speaker_ids -= reserved

        for sc, speaker, result in zip(configs, speakers, results):
            if isinstance(result, BaseException) or result is False:
                reason = f": {result}" if isinstance(result, BaseException) else ""
                if epoch != self._speakers_epoch:
                    self._retry_after_stale_start(sc)  # Only if logged in again
                    continue
                logger.warning(
                    f"Speaker '{speaker.name}' failed to start{reason} — retrying in background"
                )
                self._schedule_speaker_retry(sc)
            else:
                await self._adopt_started_speaker(speaker, sc, epoch)

        if epoch != self._speakers_epoch:
            return  # Stopped while starting (logout or shutdown)

        if not self._speakers:
            logger.error(
                "No speakers started successfully — retrying in background; "
                "check configuration and logs"
            )
            return

        names = ", ".join(s.name for s in self._speakers)
        port = self._config.server.http_port
        logger.info(f"qobuz-proxy ready — {len(self._speakers)} speaker(s): {names}")
        logger.info(f"Web UI: http://localhost:{port}")

    def _schedule_speaker_retry(self, config: SpeakerConfig) -> None:
        """Start (or keep) a background task retrying a failed speaker."""
        speaker_id = slugify_name(config.name)
        existing = self._speaker_retry_tasks.get(speaker_id)
        if existing and not existing.done():
            return
        self._speaker_retry_tasks[speaker_id] = asyncio.create_task(self._retry_speaker(config))

    def _cancel_speaker_retry(self, speaker_id: str) -> None:
        """Stop retrying a speaker (it was edited, removed, or is shutting down)."""
        task = self._speaker_retry_tasks.pop(speaker_id, None)
        if task:
            task.cancel()

    async def _retry_speaker(self, config: SpeakerConfig) -> None:
        """Retry starting a speaker with backoff until it comes up.

        Renderers routinely boot slower than qobuz-proxy (sibling Docker
        containers, powered-off devices), so a failed start must not drop
        the speaker until the next restart.
        """

        def retry_delay(attempt: int) -> float:
            if attempt < len(SPEAKER_RETRY_DELAYS_SECONDS):
                return SPEAKER_RETRY_DELAYS_SECONDS[attempt]
            return SPEAKER_RETRY_STEADY_DELAY_SECONDS

        speaker_id = slugify_name(config.name)
        attempt = 0
        try:
            while True:
                await asyncio.sleep(retry_delay(attempt))
                attempt += 1

                if self._api_client is None:
                    return  # Logged out — speakers restart on the next login

                if any(slugify_name(s.name) == speaker_id for s in self._speakers):
                    return  # Started meanwhile by another path (e.g. a second login)
                if speaker_id in self._starting_speaker_ids:
                    continue  # Another path is starting it; check again next round

                speaker = Speaker(config=config, api_client=self._api_client, app_id=self._app_id)
                epoch = self._speakers_epoch
                self._starting_speaker_ids.add(speaker_id)
                try:
                    started = await speaker.start()
                except asyncio.CancelledError:
                    await speaker.stop()
                    raise
                except Exception as e:
                    logger.debug(f"Speaker '{config.name}' retry raised: {e}")
                    started = False
                finally:
                    self._starting_speaker_ids.discard(speaker_id)

                if started:
                    if await self._adopt_started_speaker(speaker, config, epoch):
                        logger.info(
                            f"Speaker '{config.name}' started after {attempt} retry attempt(s)"
                        )
                    return

                logger.info(
                    f"Speaker '{config.name}' still failing to start "
                    f"(attempt {attempt}) — next retry in {retry_delay(attempt):.0f}s"
                )
        finally:
            self._speaker_retry_tasks.pop(speaker_id, None)

    def _speaker_active(self, name: str) -> bool:
        """Whether a speaker is running or has a start in progress."""
        speaker_id = slugify_name(name)
        return speaker_id in self._starting_speaker_ids or any(
            slugify_name(s.name) == speaker_id for s in self._speakers
        )

    async def _adopt_started_speaker(
        self, speaker: Speaker, config: SpeakerConfig, epoch: int
    ) -> bool:
        """Add a just-started speaker to the running list.

        If the speakers were stopped while it was starting (logout, shutdown),
        or its config entry was removed or replaced meanwhile, it is stopped
        instead, so no speaker outlives a logout or its own config.
        """
        if not any(sc is config for sc in self._config.speakers):
            logger.info(f"Speaker '{speaker.name}' was removed or edited while starting; releasing")
            await speaker.stop()
            return False
        if epoch != self._speakers_epoch:
            logger.info(f"Speaker '{speaker.name}' came up after speakers were stopped; releasing")
            await speaker.stop()
            self._retry_after_stale_start(config)
            return False
        self._speakers.append(speaker)
        return True

    def _retry_after_stale_start(self, config: SpeakerConfig) -> None:
        """Restart a speaker whose start straddled a logout and a new login.

        The new login skipped it because this start still held its reservation,
        so without a retry it would stay stopped until the next login.
        """
        if self._api_client is None or not self._is_running:
            return  # Logged out or shutting down; the next login starts it
        if any(sc is config for sc in self._config.speakers):
            self._schedule_speaker_retry(config)

    async def _stop_speakers(self) -> None:
        """Stop all running speakers and any pending start retries.

        Starts still in flight (a login or a speaker edit) release their speaker
        when they finish, because the epoch changes here.
        """
        self._speakers_epoch += 1
        retries = list(self._speaker_retry_tasks.values())
        for task in retries:
            task.cancel()
        self._speaker_retry_tasks.clear()
        # Let cancelled attempts unwind (stop their half-started speaker and drop
        # their reservation) before returning, so a login right after a logout
        # doesn't skip a speaker whose old attempt still looks like it's starting.
        await asyncio.gather(*retries, return_exceptions=True)

        if self._speakers:
            await asyncio.gather(*[s.stop() for s in self._speakers], return_exceptions=True)
            self._speakers = []
