"""合燃华润燃气数据协调器."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from homeassistant.util import dt as dt_util

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later, async_track_time_change
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import HFCRGasAPI, HFCRGasAPIError, HFCRGasAuthError
from .const import CONF_UPDATE_TIME, DEFAULT_UPDATE_TIME, DOMAIN

_LOGGER = logging.getLogger(__name__)

# 刷新失败后的重试间隔（秒）：5、15、30、60 分钟，之后每 60 分钟一次
RETRY_DELAYS = (300, 900, 1800, 3600)


class HFCRGasCoordinator(DataUpdateCoordinator[dict]):
    """合燃华润燃气数据更新协调器."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: HFCRGasAPI,
        entry: ConfigEntry,
    ) -> None:
        """初始化协调器."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN}_{api.huhao}",
            # 不使用固定间隔，改用定时触发
            update_interval=None,
        )
        self.api = api
        self.config_entry = entry
        self._next_update: datetime | None = None
        self._history_store: Store | None = None
        self._daily_history: dict[str, dict] | None = None
        self._retry_attempt: int = 0
        self._retry_unsub: Callable[[], None] | None = None
        self._daily_unsub: Callable[[], None] | None = None
        self._update_hour, self._update_minute = self._parse_update_time()
        self._schedule_next_update()

    def _parse_update_time(self, options: dict | None = None) -> tuple[int, int]:
        """读取选项中的每日轮询时间."""
        options = self.config_entry.options if options is None else options
        raw = options.get(CONF_UPDATE_TIME, DEFAULT_UPDATE_TIME)
        try:
            hour, minute = raw.split(":")
            return int(hour), int(minute)
        except (AttributeError, ValueError):
            _LOGGER.warning("无效的轮询时间 %s，使用默认 %s", raw, DEFAULT_UPDATE_TIME)
            hour, minute = DEFAULT_UPDATE_TIME.split(":")
            return int(hour), int(minute)

    def _schedule_next_update(self) -> None:
        """计算下次更新时间."""
        now = dt_util.now()
        today_target = now.replace(
            hour=self._update_hour, minute=self._update_minute,
            second=0, microsecond=0,
        )
        if now >= today_target:
            self._next_update = today_target + timedelta(days=1)
        else:
            self._next_update = today_target

    async def async_setup_daily_refresh(self) -> None:
        """注册每日定时刷新."""
        self.config_entry.async_on_unload(self._cancel_daily)
        self.config_entry.async_on_unload(self._cancel_retry)
        self._register_daily_refresh()
        # 启动时如果还没有数据，后台触发一次刷新，避免阻塞集成启动
        if self.data is None:
            self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _register_daily_refresh(self) -> None:
        """按当前轮询时间注册每日定时触发."""
        self._cancel_daily()
        self._daily_unsub = async_track_time_change(
            self.hass,
            self._handle_time_change,
            hour=self._update_hour,
            minute=self._update_minute,
            second=0,
        )

    @callback
    def _cancel_daily(self) -> None:
        """取消每日定时触发."""
        if self._daily_unsub is not None:
            self._daily_unsub()
            self._daily_unsub = None

    @callback
    def apply_options(self, options: dict) -> None:
        """选项变更后就地应用，避免重载集成导致刷新死循环."""
        hour, minute = self._parse_update_time(options)
        if (hour, minute) == (self._update_hour, self._update_minute):
            return
        self._update_hour, self._update_minute = hour, minute
        self._register_daily_refresh()
        self._schedule_next_update()
        _LOGGER.info("轮询时间已更新为 %02d:%02d", hour, minute)
        if self.data is not None:
            data = dict(self.data)
            data["next_update_time"] = self._next_update
            self.data = data
            self.async_update_listeners()

    @callback
    def _handle_time_change(self, now: datetime) -> None:
        """定时触发刷新."""
        _LOGGER.info("定时刷新触发: %s", now)
        self._cancel_retry()
        self.hass.async_create_task(self.async_request_refresh())

    @callback
    def _cancel_retry(self) -> None:
        """取消待执行的重试."""
        if self._retry_unsub is not None:
            self._retry_unsub()
            self._retry_unsub = None

    @callback
    def _schedule_retry(self) -> None:
        """刷新失败后按退避间隔安排重试，而不是等到次日."""
        self._cancel_retry()
        delay = RETRY_DELAYS[min(self._retry_attempt, len(RETRY_DELAYS) - 1)]
        self._retry_attempt += 1
        self._next_update = dt_util.now() + timedelta(seconds=delay)
        _LOGGER.warning(
            "数据更新失败，%d 分钟后重试（第 %d 次）", delay // 60, self._retry_attempt
        )
        self._retry_unsub = async_call_later(self.hass, delay, self._handle_retry)

    @callback
    def _handle_retry(self, _now: datetime) -> None:
        """重试定时器触发."""
        self._retry_unsub = None
        _LOGGER.info("开始重试刷新数据（第 %d 次）", self._retry_attempt)
        self.hass.async_create_task(self.async_request_refresh())

    async def _merge_daily_history(self, data: dict) -> None:
        """把新拉取的日用量并入本地历史，避免旧数据被刷新覆盖."""
        if self._history_store is None:
            self._history_store = Store(
                self.hass, 1, f"{DOMAIN}_{self.api.huhao}_daily_history_v2"
            )
        if self._daily_history is None:
            self._daily_history = await self._history_store.async_load() or {}

        changed = False
        for item in data.get("daily_12m", []):
            day = item.get("day")
            if not day:
                continue
            if self._daily_history.get(day) != item:
                self._daily_history[day] = item
                changed = True

        if changed:
            await self._history_store.async_save(self._daily_history)
            _LOGGER.info("日用量历史已更新: %d 天", len(self._daily_history))

        history = [self._daily_history[d] for d in sorted(self._daily_history)]
        cutoff_3m = (datetime.now() - timedelta(days=90)).strftime("%Y-%m-%d")
        cutoff_12m = (datetime.now() - timedelta(days=365)).strftime("%Y-%m-%d")
        data["daily_3m"] = [d for d in history if d["day"] >= cutoff_3m]
        data["daily_12m"] = [d for d in history if d["day"] >= cutoff_12m]

        total_3m = round(sum(d["gasUsage"] for d in data["daily_3m"]), 2)
        data["total_3m"] = total_3m
        data["avg_3m"] = (
            round(total_3m / len(data["daily_3m"]), 2) if data["daily_3m"] else 0.0
        )
        data["total_12m"] = round(sum(d["gasUsage"] for d in data["daily_12m"]), 2)
        data["avg_12m"] = (
            round(data["total_12m"] / len(data["daily_12m"]), 2)
            if data["daily_12m"]
            else 0.0
        )

    async def _fetch_data(self) -> dict:
        """调用 API 获取数据，失败时抛出 HFCRGasAPIError."""
        try:
            # 确保凭证有效
            if not self.api.encrypted_yhh or not self.api.resource_identifier:
                _LOGGER.info("凭证缺失，执行绑定")
                await self.api.bind()

            data = await self.api.get_all_data()
        except HFCRGasAuthError as err:
            _LOGGER.warning("认证失败，尝试重新绑定: %s", err)
            try:
                await self.api.bind()
                data = await self.api.get_all_data()
            except HFCRGasAPIError as retry_err:
                raise HFCRGasAPIError(f"重新绑定后仍然失败: {retry_err}") from retry_err

        await self._merge_daily_history(data)
        self._update_entry_data()
        return data

    async def _async_update_data(self) -> dict:
        """从 API 获取最新数据."""
        try:
            data = await self._fetch_data()
        except Exception as err:  # noqa: BLE001
            self._schedule_retry()
            if self.data is not None:
                # 保留上次成功的数据，避免写入全 0 或实体变为不可用，等待重试
                _LOGGER.warning("获取数据失败，保留上次数据并稍后重试: %s", err)
                data = dict(self.data)
                data["next_update_time"] = self._next_update
                return data
            raise UpdateFailed(f"获取数据失败: {err}") from err

        # 成功：清除重试状态，恢复正常每日调度
        self._cancel_retry()
        self._retry_attempt = 0
        self._schedule_next_update()
        data["next_update_time"] = self._next_update
        return data

    def _update_entry_data(self) -> None:
        """如果认证信息有变化，更新配置."""
        entry = self.config_entry
        if not entry:
            return

        new_data = dict(entry.data)
        updated = False
        for key in [
            "encrypted_yhh",
            "resource_identifier",
            "rqb_gh",
            "rqb_id",
            "user_name",
            "address",
            "meter_type",
            "is_wlw",
        ]:
            val = getattr(self.api, key, None)
            if val is not None and val != new_data.get(key):
                new_data[key] = val
                updated = True
        if updated:
            self.hass.config_entries.async_update_entry(entry, data=new_data)
