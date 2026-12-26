"""
CS2 Instant Alert — Steam Monitor Tests.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.core.config import AppSettings
from app.steam.monitor import SteamMonitor
from app.steam.multi_source_monitor import MultiSourceMonitor
from app.steam.pics_monitor import PICSMonitor
from app.steam.race_mode import RaceModeController
from app.steam.store_monitor import StoreMonitor
from app.steam.types import AppUpdateData, SteamSource
from app.steam.webapi_monitor import WebAPIMonitor


@pytest.fixture
def mock_settings() -> AppSettings:
    settings = AppSettings(
        steam_web_api_key="test-key",
        steam_anonymous_login=True,
    )
    return settings


class TestSteamTypes:
    def test_app_update_data_helper(self) -> None:
        from app.steam.types import BranchInfo

        data = AppUpdateData(
            app_id=730,
            source=SteamSource.PICS,
            checked_at=datetime.now(timezone.utc),
            branches={
                "public": BranchInfo(name="public", build_id="1234"),
                "beta": BranchInfo(name="beta", build_id="5678"),
            },
        )

        assert data.get_public_build_id() == "1234"

    def test_app_update_data_missing_public(self) -> None:
        data = AppUpdateData(
            app_id=730,
            source=SteamSource.PICS,
            checked_at=datetime.now(timezone.utc),
            branches={},
        )
        assert data.get_public_build_id() is None


@pytest.mark.asyncio
class TestWebAPIMonitor:
    async def test_successful_fetch(self, mock_settings: AppSettings, mocker: MagicMock) -> None:
        monitor = WebAPIMonitor(settings=mock_settings)

        # Mock httpx response
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "appnews": {
                "newsitems": [{"gid": "123", "title": "Update"}]
            }
        }
        
        mocker.patch.object(monitor.client, "get", return_value=mock_response)

        data = await monitor.get_app_data(730)
        assert data is not None
        assert data.source == SteamSource.WEB_API
        assert data.raw_payload is not None
        assert "news" in data.raw_payload
        assert len(data.raw_payload["news"]) == 1

        await monitor.close()


@pytest.mark.asyncio
class TestMultiSourceMonitor:
    async def test_concurrent_checks(self, mock_settings: AppSettings, mocker: MagicMock) -> None:
        # Mock monitors
        pics = AsyncMock(spec=PICSMonitor)
        pics.source_name = SteamSource.PICS
        pics.get_app_data.return_value = AppUpdateData(
            app_id=730, source=SteamSource.PICS, checked_at=datetime.now(timezone.utc)
        )

        webapi = AsyncMock(spec=WebAPIMonitor)
        webapi.source_name = SteamSource.WEB_API
        webapi.get_app_data.return_value = AppUpdateData(
            app_id=730, source=SteamSource.WEB_API, checked_at=datetime.now(timezone.utc)
        )

        store = AsyncMock(spec=StoreMonitor)
        store.source_name = SteamSource.STORE
        store.get_app_data.return_value = None  # Simulate failure or no data

        orchestrator = MultiSourceMonitor(pics, webapi, store, mock_settings)

        results = await orchestrator.check_app(730)
        
        assert len(results) == 2
        assert SteamSource.PICS in results
        assert SteamSource.WEB_API in results
        assert SteamSource.STORE not in results

        pics.get_app_data.assert_awaited_once_with(730)
        webapi.get_app_data.assert_awaited_once_with(730)
        store.get_app_data.assert_awaited_once_with(730)


@pytest.mark.asyncio
class TestSteamNewsFetcher:
    async def test_webapi_with_cache_busting_success(self, mocker: MagicMock) -> None:
        from app.services.steam_news_fetcher import SteamNewsFetcher

        fetcher = SteamNewsFetcher()
        detected_at = datetime(2026, 11, 23, 23, 0, 0, tzinfo=timezone.utc)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "appnews": {
                "newsitems": [
                    {
                        "gid": "1849827110444052",
                        "title": "Counter-Strike 2 Update",
                        "feedname": "steam_community_announcements",
                        "tags": ["patchnotes"],
                        "date": int(detected_at.timestamp()) + 120,
                        "contents": "[p]Cobblestone updates[/p]",
                    }
                ]
            }
        }

        mock_get = AsyncMock(return_value=mock_resp)
        mocker.patch("httpx.AsyncClient.get", mock_get)

        item = await fetcher.fetch_latest_patchnotes(detected_at)
        assert item is not None
        assert item.gid == "1849827110444052"
        assert item.title == "Counter-Strike 2 Update"
        assert "[p]Cobblestone updates[/p]" in item.contents

        # Verify cache busting query parameter and no-cache headers were sent
        called_url, called_kwargs = mock_get.call_args[0][0], mock_get.call_args[1]
        assert "_cb=" in called_url
        headers = called_kwargs.get("headers", {})
        assert headers.get("Cache-Control") == "no-cache, no-store, must-revalidate"
        assert headers.get("Pragma") == "no-cache"

    async def test_rss_fallback_when_webapi_is_stale(self, mocker: MagicMock) -> None:
        from app.services.steam_news_fetcher import SteamNewsFetcher

        fetcher = SteamNewsFetcher()
        detected_at = datetime(2026, 11, 23, 23, 0, 0, tzinfo=timezone.utc)

        # 1st call (WebAPI): Stale response with old announcement from 10 hours ago
        mock_webapi_resp = MagicMock()
        mock_webapi_resp.status_code = 200
        mock_webapi_resp.json.return_value = {
            "appnews": {
                "newsitems": [
                    {
                        "gid": "old_post",
                        "title": "Old Post",
                        "feedname": "steam_community_announcements",
                        "date": int(detected_at.timestamp()) - 36000,
                        "contents": "old",
                    }
                ]
            }
        }

        # 2nd call (RSS): Fresh announcement from 2 minutes after detection
        mock_rss_resp = MagicMock()
        mock_rss_resp.status_code = 200
        mock_rss_resp.text = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0">
  <channel>
    <title>Counter-Strike 2 News</title>
    <item>
      <title>Counter-Strike 2 Update</title>
      <description>&lt;p&gt;Cobblestone fixes&lt;/p&gt;</description>
      <link>https://store.steampowered.com/news/app/730/view/694278269818635488</link>
      <pubDate>Mon, 23 Nov 2026 23:02:07 +0000</pubDate>
      <guid isPermaLink="true">https://store.steampowered.com/news/app/730/view/694278269818635488</guid>
    </item>
  </channel>
</rss>"""

        async def fake_get(url: str, **kwargs):
            if "ISteamNews" in url:
                return mock_webapi_resp
            return mock_rss_resp

        mocker.patch("httpx.AsyncClient.get", side_effect=fake_get)

        item = await fetcher.fetch_latest_patchnotes(detected_at)
        assert item is not None
        assert item.gid == "694278269818635488"
        assert item.title == "Counter-Strike 2 Update"
        assert "<p>Cobblestone fixes</p>" in item.contents
        assert item.url == "https://store.steampowered.com/news/app/730/view/694278269818635488"

    async def test_external_news_with_update_in_title_is_rejected(self, mocker: MagicMock) -> None:
        from app.services.steam_news_fetcher import SteamNewsFetcher

        fetcher = SteamNewsFetcher()
        detected_at = datetime(2026, 11, 23, 23, 0, 0, tzinfo=timezone.utc)

        mock_webapi_resp = MagicMock()
        mock_webapi_resp.status_code = 200
        mock_webapi_resp.json.return_value = {
            "appnews": {
                "newsitems": [
                    {
                        "gid": "pcgamer_article",
                        "title": "Massive CS2 update rumors from ESL",
                        "feedname": "pcgamer",
                        "feed_type": 0,
                        "date": int(detected_at.timestamp()) + 30,
                        "contents": "Speculation article",
                    }
                ]
            }
        }

        mock_rss_resp = MagicMock()
        mock_rss_resp.status_code = 200
        mock_rss_resp.text = "<rss version='2.0'><channel></channel></rss>"

        async def fake_get(url: str, **kwargs):
            if "ISteamNews" in url:
                assert "feeds=steam_community_announcements" in url
                return mock_webapi_resp
            return mock_rss_resp

        mocker.patch("httpx.AsyncClient.get", side_effect=fake_get)
        item = await fetcher.fetch_latest_patchnotes(detected_at)
        assert item is None

    async def test_blog_post_is_merged_into_patchnotes_not_replacing_it(
        self, mocker: MagicMock
    ) -> None:
        from app.services.steam_news_fetcher import SteamNewsFetcher

        fetcher = SteamNewsFetcher()
        detected_at = datetime(2026, 12, 16, 23, 8, 0, tzinfo=timezone.utc)

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        # Blog post appears BEFORE patch notes in the API response
        mock_resp.json.return_value = {
            "appnews": {
                "newsitems": [
                    {
                        "gid": "1852363463726825",
                        "title": "Singapore 2026 Major Champions",
                        "feedname": "steam_community_announcements",
                        "tags": [],
                        "date": int(detected_at.timestamp()) + 120,
                        "contents": "FURIA reached the Major Grand Finals...",
                    },
                    {
                        "gid": "1852363463726828",
                        "title": "Counter-Strike 2 Update",
                        "feedname": "steam_community_announcements",
                        "tags": ["patchnotes"],
                        "date": int(detected_at.timestamp()) + 113,
                        "contents": "[p]Mirage: Fixed a pixel gap[/p]",
                    },
                ]
            }
        }

        mocker.patch("httpx.AsyncClient.get", AsyncMock(return_value=mock_resp))
        item = await fetcher.fetch_latest_patchnotes(detected_at)
        assert item is not None
        assert item.is_patchnotes is True
        assert item.gid == "1852363463726828"
        assert item.url.endswith("/1852363463726828")
        assert item.blog_url is not None and item.blog_url.endswith("/1852363463726825")
        assert "Mirage: Fixed a pixel gap" in item.contents
        assert "Singapore 2026 Major Champions" in item.contents
        assert "FURIA reached the Major Grand Finals..." in item.contents


def test_formatter_includes_blog_link_when_present() -> None:
    import uuid
    from app.events.types import UpdateDetectedEvent
    from app.notifications.formatter import TelegramFormatter

    event = UpdateDetectedEvent(
        update_id=uuid.uuid4(),
        game_id=uuid.uuid4(),
        game_slug="cs2",
        game_name="Counter-Strike 2",
        build_id="27215354",
        previous_build_id="27425232",
        detected_at=datetime(2026, 12, 16, 23, 8, 48, tzinfo=timezone.utc),
        is_critical=False,
        raw_data={"app_id": 730, "source": "pics", "checked_at": "2026-12-16T23:08:48Z"},
    )
    html = TelegramFormatter.format_update_alert(
        event=event,
        language="ru",
        patch_notes_html="• <b>Патч:</b> детали",
        patch_url="https://steamcommunity.com/games/730/announcements/detail/1852363463726828",
        blog_url="https://steamcommunity.com/games/730/announcements/detail/1852363463726825",
        datamine_url="https://github.com/SteamTracking/GameTracking-CS2/commit/de7907ab",
        ai_analyzed=True,
        patch_version="1.42.0.2",
    )
    assert "Официальный пост в Steam" in html
    assert "Блог Valve" in html
    assert "Датамайн (GitHub)" in html


@pytest.mark.asyncio
async def test_pics_monitor_uses_changes_since_to_skip_heavy_fetch() -> None:
    from app.steam.pics_monitor import PICSMonitor

    mock_client = MagicMock()
    first_payload = {
        "apps": {
            730: {
                "_missing_token": False,
                "_change_number": 1000,
                "depots": {"branches": {"public": {"buildid": "27459479"}}},
            }
        }
    }
    second_payload = {
        "apps": {
            730: {
                "_missing_token": False,
                "_change_number": 1005,
                "depots": {"branches": {"public": {"buildid": "27500000"}}},
            }
        }
    }
    mock_client.get_product_info = AsyncMock(side_effect=[first_payload, second_payload])
    mock_client.get_changes_since = AsyncMock(
        side_effect=[
            (1002, {999}, False),   # 730 did NOT change
            (1005, {730}, False),   # 730 DID change
        ]
    )

    monitor = PICSMonitor(mock_client)

    # 1st call: cold cache -> full fetch
    res1 = await monitor.get_app_data(730)
    assert res1 is not None and res1.get_public_build_id() == "27459479"
    assert mock_client.get_product_info.await_count == 1

    # 2nd call: no change for 730 -> returns cached data without heavy fetch
    res2 = await monitor.get_app_data(730)
    assert res2 is not None and res2.get_public_build_id() == "27459479"
    assert mock_client.get_product_info.await_count == 1
    assert monitor._last_change_number[730] == 1002

    # 3rd call: 730 reported changed -> full fetch triggered immediately
    res3 = await monitor.get_app_data(730)
    assert res3 is not None and res3.get_public_build_id() == "27500000"
    assert mock_client.get_product_info.await_count == 2
    assert monitor._last_change_number[730] == 1005


@pytest.mark.asyncio
async def test_pics_monitor_advances_global_change_number_on_force_full() -> None:
    from app.steam.pics_monitor import PICSMonitor

    mock_client = MagicMock()
    stale_app_payload = {
        "apps": {
            730: {
                "_missing_token": False,
                "_change_number": 42320859,
                "depots": {"branches": {"public": {"buildid": "27459479"}}},
            }
        }
    }
    mock_client.get_product_info = AsyncMock(
        side_effect=[stale_app_payload, stale_app_payload]
    )
    mock_client.get_changes_since = AsyncMock(
        side_effect=[
            (42694811, set(), True),   # force_full=True because 42320859 is too old
            (42694813, set(), False),  # next tick must use 42694811 -> no force_full
        ]
    )

    monitor = PICSMonitor(mock_client)
    await monitor.get_app_data(730)
    assert monitor._last_change_number[730] == 42320859

    # force_full triggers full fetch and advances _last_change_number to 42694811
    await monitor.get_app_data(730)
    assert monitor._last_change_number[730] == 42694811
    assert mock_client.get_product_info.await_count == 2

    # Next tick skips heavy fetch using global CN 42694811
    res = await monitor.get_app_data(730)
    assert res is not None and res.get_public_build_id() == "27459479"
    assert mock_client.get_product_info.await_count == 2
    assert monitor._last_change_number[730] == 42694813
    assert mock_client.get_changes_since.await_args_list[1].args == (42694811,)


@pytest.mark.asyncio
async def test_pics_monitor_distinguishes_empty_buffer_from_missing_token() -> None:
    from app.steam.pics_monitor import PICSMonitor

    mock_client = MagicMock()
    mock_client.get_product_info = AsyncMock(
        return_value={
            "apps": {
                730: {
                    "_missing_token": False,
                    "_change_number": 42320859,
                    "_sha": "",
                    "_size": 0,
                }
            }
        }
    )

    monitor = PICSMonitor(mock_client)
    res = await monitor.get_app_data(730)
    assert res is None
    assert monitor._hidden_fail_count == 1



