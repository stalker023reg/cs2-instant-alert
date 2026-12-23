"""
CS2 Instant Alert — Async Steam Client (WebSocket CM).

Connects directly to Valve's modern WebSocket Connection Managers
(wss://<cm>/cmsocket/) using native asyncio, avoiding legacy TCP CM
ServiceUnavailable errors and gevent thread-hub issues.
"""

from __future__ import annotations

import asyncio
import gzip
import struct
from binascii import hexlify
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import vdf
import websockets
from steam.core.msg import MsgProto
from steam.enums import EResult
from steam.enums.emsg import EMsg
from steam.steamid import SteamID

from app.core.config import AppSettings
from app.core.exceptions import AppError
from app.core.logging import get_logger

logger = get_logger("steam")

_FALLBACK_WS_SERVERS = [
    "cmp1-fra2.steamserver.net:27019",
    "cmp2-fra1.steamserver.net:27018",
    "cmp1-vie1.steamserver.net:443",
    "cmp2-vie1.steamserver.net:443",
]


class SteamConnectionError(AppError):
    """Raised when Steam connection fails."""


@dataclass
class _WSClientState:
    """Lightweight connection state exposed for HealthService & Watchdog."""

    connected: bool = False
    logged_on: bool = False


def _unpack_messages(raw: bytes) -> list[tuple[int, bytes, int]]:
    """Unpack one Steam protobuf message (or recursively unpack EMsg.Multi)."""
    if len(raw) < 8:
        return []
    emsg_id = struct.unpack_from("<I", raw, 0)[0] & ~0x80000000
    hlen = struct.unpack_from("<I", raw, 4)[0]
    payload = raw[8 + hlen :]
    if emsg_id == EMsg.Multi:
        multi = MsgProto(EMsg.Multi)
        multi.body.ParseFromString(payload)
        data = (
            gzip.decompress(multi.body.message_body)
            if multi.body.size_unzipped
            else multi.body.message_body
        )
        out: list[tuple[int, bytes, int]] = []
        off = 0
        while off + 4 <= len(data):
            sz = struct.unpack_from("<I", data, off)[0]
            sub = data[off + 4 : off + 4 + sz]
            off += 4 + sz
            out.extend(_unpack_messages(sub))
        return out
    return [(emsg_id, raw, hlen)]


class AsyncSteamClient:
    """Native asyncio Steam WebSocket CM client for PICS monitoring."""

    def __init__(self, settings: AppSettings) -> None:
        self.settings = settings
        self.client: Any = _WSClientState()

        self._connected = asyncio.Event()
        self._startup_failed = asyncio.Event()
        self._stop_requested = False

        self._ws: Any = None
        self._steam_id: int = 0
        self._session_id: int = 0
        self._job_counter: int = 1000
        self._pending_jobs: dict[int, asyncio.Queue[tuple[int, bytes, int]]] = {}

        self._main_task: asyncio.Task | None = None
        self._servers: list[str] = []
        self._server_idx: int = 0

        # Metrics
        self.last_successful_connection: datetime | None = None
        self.disconnect_reason: str | None = None
        self.disconnect_time: datetime | None = None
        self.reconnect_time: datetime | None = None
        self.downtime_duration: float = 0.0
        self.consecutive_failed_attempts: int = 0

    async def initialize(self) -> None:
        """Start the WebSocket CM connection loop and wait for initial login."""
        self._connected.clear()
        self._startup_failed.clear()
        self._stop_requested = False

        self._main_task = asyncio.create_task(
            self._ws_connection_loop(),
            name="SteamWebSocketCM",
        )

        connected_waiter = asyncio.create_task(self._connected.wait())
        try:
            await asyncio.wait_for(connected_waiter, timeout=15.0)
            await logger.ainfo(
                "steam_client_initialized",
                transport="websocket",
                anonymous=self.settings.steam_anonymous_login,
            )
        except TimeoutError as exc:
            self.consecutive_failed_attempts += 1
            raise SteamConnectionError(
                "Timeout waiting for Steam WebSocket CM to connect",
                code="STEAM_TIMEOUT",
            ) from exc
        finally:
            if not connected_waiter.done():
                connected_waiter.cancel()

    async def _fetch_ws_servers(self) -> list[str]:
        """Fetch live WebSocket CM endpoints from Steam Directory API."""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.get(
                    "https://api.steampowered.com/ISteamDirectory/GetCMListForConnect/v1/?cellid=0"
                )
                if resp.status_code == 200:
                    serverlist = resp.json().get("response", {}).get("serverlist", [])
                    ws_endpoints = [
                        s["endpoint"]
                        for s in serverlist
                        if s.get("type") == "websockets" and s.get("endpoint")
                    ]
                    if ws_endpoints:
                        return ws_endpoints
        except Exception as exc:
            await logger.awarning("steam_cm_list_fetch_failed", error=str(exc))

        return list(_FALLBACK_WS_SERVERS)

    def _build_logon_message(self) -> MsgProto:
        """Construct ClientLogon protobuf message."""
        msg = MsgProto(EMsg.ClientLogon)
        msg.body.client_package_version = 1771
        msg.body.protocol_version = 65580

        use_anon = self.settings.steam_anonymous_login or not (
            self.settings.steam_username and self.settings.steam_password
        )
        if use_anon:
            msg.header.steamid = SteamID(type="AnonUser", universe="Public")
        else:
            msg.header.steamid = SteamID(type="Individual", universe="Public")
            msg.body.account_name = self.settings.steam_username
            msg.body.password = self.settings.steam_password.get_secret_value()
            msg.body.eresult_sentryfile = EResult.FileNotFound
            msg.body.supports_rate_limit_response = True

        return msg

    def _mark_disconnected(self, reason: str) -> None:
        """Update metrics and clear connected state."""
        self._connected.clear()
        self._ws = None
        if isinstance(self.client, _WSClientState):
            self.client.connected = False
            self.client.logged_on = False
        now = datetime.now(UTC)
        if not self.disconnect_time:
            self.disconnect_time = now
        self.consecutive_failed_attempts += 1
        self.disconnect_reason = reason

        # Fail any in-flight PICS requests immediately
        for q in list(self._pending_jobs.values()):
            q.put_nowait((-1, b"", 0))

    async def _ws_connection_loop(self) -> None:
        """Maintain persistent WebSocket CM connection with auto-reconnect."""
        backoff = 5.0
        last_heartbeat_log = datetime.now(UTC)

        while not self._stop_requested:
            if not self._servers or self._server_idx >= len(self._servers):
                self._servers = await self._fetch_ws_servers()
                self._server_idx = 0

            endpoint = self._servers[self._server_idx]
            self._server_idx += 1
            ws_url = f"wss://{endpoint}/cmsocket/"

            heartbeat_task: asyncio.Task | None = None
            try:
                async with websockets.connect(
                    ws_url,
                    open_timeout=12.0,
                    ping_interval=30.0,
                    ping_timeout=15.0,
                ) as ws:
                    self._ws = ws
                    await ws.send(self._build_logon_message().serialize())

                    # Wait for ClientLogOnResponse
                    logon_resp = None
                    while not self._stop_requested:
                        raw = await asyncio.wait_for(ws.recv(), timeout=15.0)
                        for eid, full_raw, hlen in _unpack_messages(raw):
                            if eid == EMsg.ClientLogOnResponse:
                                logon_resp = MsgProto(EMsg.ClientLogOnResponse)
                                logon_resp.header.ParseFromString(full_raw[8 : 8 + hlen])
                                logon_resp.body.ParseFromString(full_raw[8 + hlen :])
                                break
                        if logon_resp is not None:
                            break

                    if logon_resp is None:
                        raise SteamConnectionError("No ClientLogOnResponse received", code="STEAM_LOGON_EMPTY")

                    eresult = EResult(logon_resp.body.eresult)
                    if eresult != EResult.OK:
                        raise SteamConnectionError(
                            f"Steam logon rejected: {eresult!r}",
                            code="STEAM_LOGON_REJECTED",
                        )

                    self._steam_id = logon_resp.header.steamid
                    self._session_id = logon_resp.header.client_sessionid
                    hb_interval = max(15, int(getattr(logon_resp.body, "out_of_game_heartbeat_seconds", 25) or 25))

                    if isinstance(self.client, _WSClientState):
                        self.client.connected = True
                        self.client.logged_on = True

                    now = datetime.now(UTC)
                    self.last_successful_connection = now
                    self.reconnect_time = now
                    if self.disconnect_time:
                        self.downtime_duration = (now - self.disconnect_time).total_seconds()
                        self.disconnect_time = None
                    self.consecutive_failed_attempts = 0
                    self.disconnect_reason = None
                    backoff = 5.0
                    self._connected.set()

                    await logger.ainfo(
                        "steam_ws_connected",
                        endpoint=endpoint,
                        steamid=self._steam_id,
                        heartbeat_seconds=hb_interval,
                    )

                    heartbeat_task = asyncio.create_task(
                        self._heartbeat_loop(ws, hb_interval),
                        name="SteamWSHeartbeat",
                    )

                    # Main message reader loop
                    async for raw in ws:
                        if self._stop_requested:
                            break
                        for eid, full_raw, hlen in _unpack_messages(raw):
                            self._dispatch_message(eid, full_raw, hlen)

                        now_hb = datetime.now(UTC)
                        if (now_hb - last_heartbeat_log).total_seconds() >= 300:
                            last_heartbeat_log = now_hb
                            await logger.ainfo("steam_heartbeat", connected=True, transport="websocket")

            except asyncio.CancelledError:
                break
            except Exception as exc:
                reason = str(exc) or type(exc).__name__
                self._mark_disconnected(reason)
                await logger.awarning(
                    "steam_ws_disconnected",
                    endpoint=endpoint,
                    reason=reason,
                    attempts=self.consecutive_failed_attempts,
                    retry_delay=backoff,
                )
            finally:
                if heartbeat_task and not heartbeat_task.done():
                    heartbeat_task.cancel()
                    try:
                        await heartbeat_task
                    except asyncio.CancelledError:
                        pass

            if self._stop_requested:
                break

            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60.0)

    async def _heartbeat_loop(self, ws: Any, interval: int) -> None:
        """Send periodic ClientHeartBeat frames to keep the Steam CM session alive."""
        while not self._stop_requested:
            await asyncio.sleep(interval)
            hb = MsgProto(EMsg.ClientHeartBeat)
            hb.header.steamid = self._steam_id
            hb.header.client_sessionid = self._session_id
            await ws.send(hb.serialize())

    def _dispatch_message(self, eid: int, full_raw: bytes, hlen: int) -> None:
        """Route incoming Steam protobuf responses to waiting job queues."""
        if eid in (
            EMsg.ClientPICSProductInfoResponse,
            EMsg.ClientPICSAccessTokenResponse,
            EMsg.ClientPICSChangesSinceResponse,
        ):
            msg = MsgProto(eid)
            msg.header.ParseFromString(full_raw[8 : 8 + hlen])
            job_id = getattr(msg.header, "jobid_target", 0)
            q = self._pending_jobs.get(job_id)
            if q is not None:
                q.put_nowait((eid, full_raw, hlen))

    def _next_job_id(self) -> int:
        self._job_counter += 1
        return self._job_counter

    async def _get_access_tokens(self, app_ids: list[int]) -> dict[int, int]:
        """Request PICS access tokens for apps that require them."""
        if not self._ws:
            return {}
        job_id = self._next_job_id()
        q: asyncio.Queue[tuple[int, bytes, int]] = asyncio.Queue()
        self._pending_jobs[job_id] = q
        try:
            req = MsgProto(EMsg.ClientPICSAccessTokenRequest)
            req.header.steamid = self._steam_id
            req.header.client_sessionid = self._session_id
            req.header.jobid_source = job_id
            req.body.appids.extend(app_ids)
            await self._ws.send(req.serialize())

            eid, full_raw, hlen = await asyncio.wait_for(q.get(), timeout=10.0)
            if eid != EMsg.ClientPICSAccessTokenResponse:
                return {}
            resp = MsgProto(EMsg.ClientPICSAccessTokenResponse)
            resp.body.ParseFromString(full_raw[8 + hlen :])
            return {t.appid: t.access_token for t in resp.body.app_access_tokens}
        finally:
            self._pending_jobs.pop(job_id, None)

    async def get_changes_since(
        self,
        since_change_number: int,
    ) -> tuple[int, set[int], bool] | None:
        """
        Lightweight PICS check returning (current_change_number, changed_app_ids, force_full_update).
        Returns None when using an injected mock client without WebSocket state.
        """
        if not isinstance(self.client, _WSClientState):
            return None

        if not self._connected.is_set() or not self._ws:
            raise SteamConnectionError("Steam client is not connected", code="STEAM_NOT_CONNECTED")

        job_id = self._next_job_id()
        q: asyncio.Queue[tuple[int, bytes, int]] = asyncio.Queue()
        self._pending_jobs[job_id] = q
        try:
            req = MsgProto(EMsg.ClientPICSChangesSinceRequest)
            req.header.steamid = self._steam_id
            req.header.client_sessionid = self._session_id
            req.header.jobid_source = job_id
            req.body.since_change_number = int(since_change_number)
            req.body.send_app_info_changes = True
            req.body.send_package_info_changes = False
            await self._ws.send(req.serialize())

            while True:
                eid, full_raw, hlen = await asyncio.wait_for(q.get(), timeout=10.0)
                if eid == -1:
                    raise SteamConnectionError(
                        "Steam WebSocket disconnected during PICS changes check",
                        code="STEAM_DISCONNECTED",
                    )
                if eid != EMsg.ClientPICSChangesSinceResponse:
                    continue
                resp = MsgProto(EMsg.ClientPICSChangesSinceResponse)
                resp.body.ParseFromString(full_raw[8 + hlen :])
                changed_apps = {int(a.appid) for a in resp.body.app_changes}
                force_full = bool(resp.body.force_full_update or resp.body.force_full_app_update)
                return int(resp.body.current_change_number), changed_apps, force_full
        except TimeoutError as exc:
            raise SteamConnectionError(
                "Timed out waiting for Steam PICS changes",
                code="STEAM_OPERATION_TIMEOUT",
            ) from exc
        except SteamConnectionError:
            raise
        except Exception as exc:
            raise SteamConnectionError(f"Failed to fetch PICS changes: {exc}", code="PICS_ERROR") from exc
        finally:
            self._pending_jobs.pop(job_id, None)

    async def get_product_info(
        self,
        apps: list[int | dict[str, Any]],
        packages: list[int] | None = None,
    ) -> dict[str, Any]:
        """Fetch product info (PICS) asynchronously over WebSocket CM."""
        # Support injected mock client in unit tests
        if not isinstance(self.client, _WSClientState) and hasattr(self.client, "get_product_info"):
            return self.client.get_product_info(apps=apps, packages=packages or [])

        if not self._connected.is_set() or not self._ws:
            raise SteamConnectionError("Steam client is not connected", code="STEAM_NOT_CONNECTED")

        return await self._fetch_pics_once(apps, retry_with_tokens=True)

    async def _fetch_pics_once(
        self,
        apps: list[int | dict[str, Any]],
        *,
        retry_with_tokens: bool,
    ) -> dict[str, Any]:
        job_id = self._next_job_id()
        q: asyncio.Queue[tuple[int, bytes, int]] = asyncio.Queue()
        self._pending_jobs[job_id] = q
        data: dict[str, Any] = {"apps": {}, "packages": {}}

        try:
            req = MsgProto(EMsg.ClientPICSProductInfoRequest)
            req.header.steamid = self._steam_id
            req.header.client_sessionid = self._session_id
            req.header.jobid_source = job_id
            req.body.meta_data_only = False
            req.body.num_prev_failed = 0
            req.body.supports_package_tokens = 1

            for app in apps:
                app_req = req.body.apps.add()
                if isinstance(app, dict):
                    app_req.appid = int(app["appid"])
                    app_req.access_token = int(app.get("access_token", 0))
                else:
                    app_req.appid = int(app)
                    app_req.access_token = 0

            await self._ws.send(req.serialize())

            missing_token_apps: list[int] = []
            while True:
                eid, full_raw, hlen = await asyncio.wait_for(q.get(), timeout=15.0)
                if eid == -1:
                    raise SteamConnectionError("Steam WebSocket disconnected during PICS fetch", code="STEAM_DISCONNECTED")
                if eid != EMsg.ClientPICSProductInfoResponse:
                    continue

                resp = MsgProto(EMsg.ClientPICSProductInfoResponse)
                resp.body.ParseFromString(full_raw[8 + hlen :])

                for app_item in resp.body.apps:
                    if app_item.buffer:
                        parsed = vdf.loads(app_item.buffer[:-1].decode("utf-8", "replace"))
                        app_dict = parsed.get("appinfo", parsed)
                    else:
                        app_dict = {}

                    app_dict["_missing_token"] = app_item.missing_token
                    app_dict["_change_number"] = app_item.change_number
                    app_dict["_sha"] = hexlify(app_item.sha).decode("ascii")
                    app_dict["_size"] = app_item.size
                    data["apps"][app_item.appid] = app_dict

                    if app_item.missing_token:
                        missing_token_apps.append(app_item.appid)

                if not resp.body.response_pending:
                    break

        except TimeoutError as exc:
            await logger.aerror("pics_fetch_failed", apps=apps, error="Timed out waiting for Steam PICS")
            raise SteamConnectionError("Timed out waiting for Steam PICS", code="STEAM_OPERATION_TIMEOUT") from exc
        except SteamConnectionError:
            raise
        except Exception as exc:
            await logger.aerror("pics_fetch_failed", apps=apps, error=str(exc))
            raise SteamConnectionError(f"Failed to fetch product info: {exc}", code="PICS_ERROR") from exc
        finally:
            self._pending_jobs.pop(job_id, None)

        if retry_with_tokens and missing_token_apps:
            tokens = await self._get_access_tokens(missing_token_apps)
            if tokens:
                retry_apps = [
                    {"appid": aid, "access_token": tokens.get(aid, 0)}
                    for aid in missing_token_apps
                ]
                refreshed = await self._fetch_pics_once(retry_apps, retry_with_tokens=False)
                data["apps"].update(refreshed.get("apps", {}))

        return data

    async def close(self) -> None:
        """Close the WebSocket CM connection and stop the background task."""
        self._stop_requested = True
        self._connected.clear()
        if isinstance(self.client, _WSClientState):
            self.client.connected = False
            self.client.logged_on = False

        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None

        if self._main_task and not self._main_task.done():
            self._main_task.cancel()
            try:
                await self._main_task
            except asyncio.CancelledError:
                pass

        await logger.ainfo("steam_client_closed")

    async def restart(self) -> None:
        """Restart the Steam WebSocket CM connection (used by Watchdog)."""
        await logger.ainfo("steam_client_restart_requested")
        await self.close()
        try:
            await self.initialize()
            await logger.ainfo("steam_client_restarted_successfully")
        except SteamConnectionError:
            await logger.awarning("steam_client_restart_connect_pending")
