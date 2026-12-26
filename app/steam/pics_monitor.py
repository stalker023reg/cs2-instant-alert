"""
CS2 Instant Alert — PICS Monitor.

Primary monitoring source using Steam's Product Information
Catalog Service (PICS) via the Steam Client connection.
"""

from __future__ import annotations

from datetime import UTC, datetime
import time

from app.core.logging import get_logger
from app.steam.client import AsyncSteamClient, SteamConnectionError
from app.steam.monitor import SteamMonitor
from app.steam.types import AppUpdateData, BranchInfo, DepotInfo, SteamSource
from app.utils.retry import async_retry

logger = get_logger("steam")

# Full sanity refresh interval when ClientPICSChangesSinceRequest reports no changes
_FULL_REFRESH_INTERVAL_SECONDS = 60.0


class PICSMonitor(SteamMonitor):
    """
    Monitors Steam updates using the PICS network.
    This is the fastest and most reliable source of updates.
    """

    def __init__(self, steam_client: AsyncSteamClient) -> None:
        self.client = steam_client
        self._hidden_fail_count: int = 0
        self._last_data: dict[int, AppUpdateData] = {}
        self._last_change_number: dict[int, int] = {}
        self._last_full_fetch_at: dict[int, float] = {}

    @property
    def source_name(self) -> SteamSource:
        return SteamSource.PICS

    @async_retry(
        max_attempts=3,
        base_delay=1.0,
        retryable_exceptions=(SteamConnectionError,),
    )
    async def get_app_data(self, app_id: int) -> AppUpdateData | None:
        """
        Fetch app info from PICS and parse it into standardized format.

        Uses lightweight ClientPICSChangesSinceRequest when cached data is available
        and only performs a full ~33 KB ClientPICSProductInfoRequest when Steam reports
        a change for `app_id` or when the periodic sanity refresh interval elapses.
        """
        cached = self._last_data.get(app_id)
        last_cn = self._last_change_number.get(app_id)
        last_fetch = self._last_full_fetch_at.get(app_id, 0.0)
        needs_full_fetch = (
            cached is None
            or last_cn is None
            or (time.monotonic() - last_fetch) >= _FULL_REFRESH_INTERVAL_SECONDS
        )

        pending_global_cn: int | None = None
        if not needs_full_fetch and hasattr(self.client, "get_changes_since"):
            try:
                changes = await self.client.get_changes_since(last_cn)
            except SteamConnectionError as e:
                await logger.awarning("pics_changes_check_failed", app_id=app_id, error=str(e))
                raise
            if changes is not None:
                current_cn, changed_apps, force_full = changes
                if not force_full and app_id not in changed_apps:
                    if current_cn > last_cn:
                        self._last_change_number[app_id] = current_cn
                    return cached.model_copy(update={"checked_at": datetime.now(UTC)})
                if current_cn > last_cn:
                    pending_global_cn = current_cn

        try:
            info = await self.client.get_product_info(apps=[app_id])
        except SteamConnectionError as e:
            await logger.awarning("pics_fetch_failed", app_id=app_id, error=str(e))
            raise  # Retry will catch this

        if not info or "apps" not in info or app_id not in info["apps"]:
            await logger.awarning("pics_app_not_found", app_id=app_id)
            return None

        app_data = info["apps"][app_id]

        # The steam library may return the data directly or wrapped in 'appinfo'
        appinfo = app_data.get("appinfo", app_data)

        # Distinguish genuine missing access token from transient empty PICS buffer
        is_meta_only = not appinfo or (
            len(app_data) <= 5 and all(k.startswith("_") for k in app_data)
        )
        if is_meta_only:
            self._hidden_fail_count += 1
            is_missing_token = bool(app_data.get("_missing_token"))
            # Log sparingly: 1st, then every 500th to avoid log spam
            if self._hidden_fail_count == 1 or self._hidden_fail_count % 500 == 0:
                await logger.awarning(
                    "pics_app_missing_token" if is_missing_token else "pics_app_empty_response",
                    app_id=app_id,
                    consecutive=self._hidden_fail_count,
                    missing_token=is_missing_token,
                    change_number=app_data.get("_change_number"),
                )
            return None

        # PICS is working again — reset counter
        if self._hidden_fail_count > 0:
            await logger.ainfo(
                "pics_app_access_restored",
                app_id=app_id,
                after_failures=self._hidden_fail_count,
            )
            self._hidden_fail_count = 0

        change_number = app_data.get("changenumber", app_data.get("_change_number"))

        depots_data = appinfo.get("depots", {})
        branches_data = appinfo.get("branches", depots_data.get("branches", {}))

        result = AppUpdateData(
            app_id=app_id,
            source=self.source_name,
            checked_at=datetime.now(UTC),
            change_number=change_number,
            raw_payload=appinfo,
        )

        # Parse branches
        for branch_name, branch_info in branches_data.items():
            if not isinstance(branch_info, dict):
                continue

            build_id = branch_info.get("buildid")
            if not build_id:
                continue

            time_updated_raw = branch_info.get("timeupdated")
            time_updated = (
                datetime.fromtimestamp(int(time_updated_raw), tz=UTC)
                if time_updated_raw
                else None
            )

            result.branches[branch_name] = BranchInfo(
                name=branch_name,
                build_id=str(build_id),
                time_updated=time_updated,
                pwd_required=bool(int(branch_info.get("pwdrequired", 0))),
                description=branch_info.get("description"),
            )

        # Parse depots
        for depot_id_str, depot_info in depots_data.items():
            # Skip non-numeric keys like 'branches'
            if not depot_id_str.isdigit() or not isinstance(depot_info, dict):
                continue

            depot_id = int(depot_id_str)
            manifests = depot_info.get("manifests", {})

            # Usually we care about the public branch manifest
            public_manifest = manifests.get("public", {})
            if isinstance(public_manifest, dict):
                manifest_id = public_manifest.get("gid")
                size_bytes = public_manifest.get("size")

                result.depots[depot_id] = DepotInfo(
                    depot_id=depot_id,
                    name=depot_info.get("name"),
                    manifest_id=str(manifest_id) if manifest_id else None,
                    size_bytes=int(size_bytes) if size_bytes else None,
                )

        self._last_data[app_id] = result
        next_cn = max(
            int(change_number) if change_number is not None else 0,
            pending_global_cn or 0,
            self._last_change_number.get(app_id, 0),
        )
        if next_cn > 0:
            self._last_change_number[app_id] = next_cn
        self._last_full_fetch_at[app_id] = time.monotonic()

        return result
