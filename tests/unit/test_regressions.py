"""Regression tests for failures observed in the deployed service."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.config import AppSettings
from app.core.logging import SensitiveDataFilter
from app.models.steam_app_state import SteamAppState
from app.services.update_service import UpdateService
from app.steam.client import AsyncSteamClient
from app.steam.types import AppUpdateData, BranchInfo, SteamSource


@pytest.mark.asyncio
async def test_steam_ws_client_get_product_info_unpacks_pics_response() -> None:
    import gzip
    import struct
    from steam.core.msg import MsgProto
    from steam.enums.emsg import EMsg

    settings = AppSettings(_env_file=None, steam_anonymous_login=True)
    wrapper = AsyncSteamClient(settings)
    wrapper._connected.set()
    wrapper._steam_id = 123456
    wrapper._session_id = 789

    # Build a real gzipped EMsg.Multi containing ClientPICSProductInfoResponse for app 730
    inner = MsgProto(EMsg.ClientPICSProductInfoResponse)
    inner.header.jobid_target = 1001
    app_entry = inner.body.apps.add()
    app_entry.appid = 730
    app_entry.change_number = 42270704
    app_entry.missing_token = False
    app_entry.buffer = b'"appinfo"\n{\n\t"depots"\n\t{\n\t\t"branches"\n\t\t{\n\t\t\t"public"\n\t\t\t{\n\t\t\t\t"buildid"\t\t"27215354"\n\t\t\t}\n\t\t}\n\t}\n}\n\x00'
    inner.body.response_pending = False
    inner_bytes = inner.serialize()

    multi = MsgProto(EMsg.Multi)
    payload = struct.pack("<I", len(inner_bytes)) + inner_bytes
    multi.body.size_unzipped = len(payload)
    multi.body.message_body = gzip.compress(payload)

    class FakeWS:
        async def send(self, data: bytes) -> None:
            for eid, full_raw, hlen in __import__("app.steam.client", fromlist=["_unpack_messages"])._unpack_messages(multi.serialize()):
                wrapper._dispatch_message(eid, full_raw, hlen)

    wrapper._ws = FakeWS()
    result = await wrapper.get_product_info([730])

    assert 730 in result["apps"]
    assert result["apps"][730]["_change_number"] == 42270704
    assert result["apps"][730]["depots"]["branches"]["public"]["buildid"] == "27215354"


@pytest.mark.asyncio
async def test_update_service_preserves_previous_build_id() -> None:
    service = UpdateService(AsyncMock(), AsyncMock())
    service._record_build_history = AsyncMock()
    service._handle_new_update = AsyncMock()

    app_state = SteamAppState(game_id=MagicMock(), last_build_id="100")

    async def update_state(state, **values):
        for key, value in values.items():
            setattr(state, key, value)
        return state

    service.state_repo = MagicMock()
    service.state_repo.update_state = AsyncMock(side_effect=update_state)

    data = AppUpdateData(
        app_id=730,
        source=SteamSource.PICS,
        checked_at=datetime.now(UTC),
        branches={"public": BranchInfo(name="public", build_id="200")},
    )

    detected = await service.process_steam_data(MagicMock(), app_state, data)

    assert detected is True
    assert service._handle_new_update.await_args.args[1:3] == ("100", "200")


@pytest.mark.asyncio
async def test_update_service_ignores_stale_lower_build_and_already_seen_build() -> None:
    service = UpdateService(AsyncMock(), AsyncMock())
    service._handle_new_update = AsyncMock()
    service.state_repo = MagicMock()
    service.state_repo.update_state = AsyncMock()

    # 1. Stale lower build_id (e.g. SteamCMD cache 27215354 when PICS already saw 27459479)
    service._record_build_history = AsyncMock(return_value=False)
    app_state = SteamAppState(game_id=MagicMock(), last_build_id="27459479")
    stale_data = AppUpdateData(
        app_id=730,
        source=SteamSource.PICS,
        checked_at=datetime.now(UTC),
        branches={"public": BranchInfo(name="public", build_id="27215354")},
    )
    detected_stale = await service.process_steam_data(MagicMock(), app_state, stale_data)
    assert detected_stale is False
    service._handle_new_update.assert_not_awaited()
    # Must NOT roll back last_build_id in update_state
    assert "build_id" not in service.state_repo.update_state.await_args.kwargs

    # 2. Higher build_id that already exists in build_history (no duplicate alert)
    service._record_build_history = AsyncMock(return_value=False)
    app_state_old = SteamAppState(game_id=MagicMock(), last_build_id="27215354")
    already_seen_data = AppUpdateData(
        app_id=730,
        source=SteamSource.PICS,
        checked_at=datetime.now(UTC),
        branches={"public": BranchInfo(name="public", build_id="27459479")},
    )
    detected_dup = await service.process_steam_data(MagicMock(), app_state_old, already_seen_data)
    assert detected_dup is False
    service._handle_new_update.assert_not_awaited()
    assert service.state_repo.update_state.await_args.kwargs["build_id"] == "27459479"


def test_sensitive_data_filter_redacts_telegram_token() -> None:
    record = logging.LogRecord(
        name="telegram.ext.ExtBot",
        level=logging.DEBUG,
        pathname=__file__,
        lineno=1,
        msg="POST https://api.telegram.org/bot123456:ABC_def-ghi/getMe",
        args=(),
        exc_info=None,
    )

    assert SensitiveDataFilter().filter(record) is True
    assert "123456:ABC_def-ghi" not in record.msg
    assert "<redacted>" in record.msg
