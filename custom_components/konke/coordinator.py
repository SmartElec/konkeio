"""Konke 数据协调器
负责：
- 定期从设备或云端拉取数据
- 将数据分发给各实体（实体继承 CoordinatorEntity）

稳定性设计（对照「小K智能」App 逆向 + 真机结论后加固）：
- pykonkeio 的单次请求是 UDP + 1 秒超时 + 2 次重试，任意一个包丢失都会抛
  DeviceOffline 并把 device.is_online 置为 False。若直接把“一次失败”等同于
  “设备不可用”，实体在 Wi-Fi 环境下会频繁在可用/不可用之间跳变。
- 更要紧的是两种「设备明明在线却不干活」的状态，pykonkeio 处理不了：
  1. 设备回 `retry`：说明收到报文但**设备密码不对**。密码在重新配网/复位后会
     轮换，而 manager 里 `_device_info` 是永久缓存，不会自动失效 —— 于是旧密码
     一直用下去，控制“看起来成功”、设备毫无动作，直到重启 HA。
  2. 通道不存在：设备把报文**原样回显**（`lan_phone%...`），pykonkeio 只认
     `lan_device%` 前缀，直接丢弃 → 3 秒超时 → 误判离线。
     典型触发是型号选错（如实为 MiniK 却选了 K2，usb/light 通道不存在）。

因此这里做五件事：
  1. 失败容忍（滞回）：连续失败达到 MAX_CONSECUTIVE_FAILURES 次才标记不可用，
     此前沿用设备当前快照继续上报，UI 不会闪烁。可用性由 coordinator.available
     独立判定，**不向 HA 抛 UpdateFailed**——否则 DataUpdateCoordinator 会再补
     一条 `Error fetching <name> data`，并且持续离线时每轮都会和我们的日志叠加。
     不可用只在「刚进入不可用」时记一条 ERROR，持续离线期间降为 DEBUG。
  2. 失败后先用**心跳**（`hack` 通道，与具体控制通道无关）复核可达性：
     心跳通 = 设备在线，失败属于通道/口令问题，日志给出可操作的提示。
  3. 复核时清掉 manager 的设备信息缓存并重新心跳，拿到轮换后的新密码并重试一次
     —— 密码失配可以自愈，不必重启 HA。
  4. 部分成功也算成功：即使 update() 中途抛错，也抓一次属性快照，
     避免“一个子请求失败导致整轮状态丢失”。
  5. 失败后快速重试：下次刷新间隔临时缩到 5s / 15s，恢复后回到正常间隔
     —— 瞬时丢包不必等满一个 scan_interval。
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any
import asyncio
import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from pykonkeio import manager as konke_manager

from .const import MAX_CONSECUTIVE_FAILURES

_LOGGER = logging.getLogger(__name__)

# 需要抄进快照的设备属性（作为实体读取的唯一真相源）
_SNAPSHOT_ATTRS = (
    "status",
    "usb_status",
    "light_status",
    "brightness",
    "ct",
    "color",
    "mode",
)

# 设备明确拒绝口令时，状态位回这个值（不是超时，也不是离线）
_PASSWORD_REJECTED = "retry"

# 失败后的快速重试节奏（秒）：失败 1 次 → 5s 后重试，连续 2 次 → 15s，再往后回到正常间隔。
# 理由：pykonkeio 单次请求内部已经重试 3 次，能走到这里说明连丢 3 包；
# 但 Wi-Fi 省电抖动是瞬时的，等满一个 scan_interval（30s）才恢复太迟钝，
# 而每 30s 内连打多次又会加大丢包。5s/15s 是折中。
_RETRY_BACKOFF_SECONDS = (5, 15)

# pykonkeio 内部所有设备共用一个 UDP socket，且每次请求都会 add_reader/remove_reader。
# 多台设备同时轮询时，receiver 的反复注册/注销存在竞态，可能吞掉响应包。
# 用一把模块级锁把刷新串行化，显著降低丢包率（单次刷新耗时远小于轮询间隔）。
_POLL_LOCK = asyncio.Lock()


class KonkeProtocolError(Exception):
    """设备可达、但协议层不认这条命令（区别于网络离线）。

    目前覆盖两种情况：
    - 设备回 `retry`：口令被拒（密码已轮换，缓存里还是旧值）。
    - 心跳通、控制通道无响应：多半是型号/通道不匹配（设备把报文原样回显后被丢弃）。
    """


class KonkeCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Konke 集成的数据协调器。
    - 接管统一轮询，避免多实体重复请求。
    - 将设备对象作为数据源，每次刷新后返回简要状态。
    """

    def __init__(
        self,
        hass: HomeAssistant,
        device: Any,
        name: str,
        update_interval_seconds: int,
        max_failures: int = MAX_CONSECUTIVE_FAILURES,
    ) -> None:
        """初始化协调器。
        参数：
        - hass: Home Assistant 核心对象
        - device: pykonkeio 设备对象（共享给各平台实体）
        - name: 协调器名称
        - update_interval_seconds: 刷新间隔（秒）
        - max_failures: 连续失败多少次后才判定为不可用
        """
        self._device = device
        self._max_failures = max(1, int(max_failures))
        # 正常刷新间隔（秒），失败时的快速重试结束后要回到这个值
        self._base_interval = max(1, int(update_interval_seconds))
        # 失败后下一次刷新实际使用的间隔（秒），仅用于日志
        self._current_delay = self._base_interval
        # 对外诊断用：连续失败次数、最后一次错误、最后一次失败时设备是否可达
        self.consecutive_failures: int = 0
        self.last_error: str | None = None
        self.last_failure_reachable: bool | None = None
        # 是否成功刷新过至少一次：决定「从未成功」时是否已可对外报状态
        self._has_valid_data: bool = False
        # 本次不可用是否已经记过 ERROR：持续离线期间不重复刷同一条错误
        self._unavailable_logged: bool = False
        super().__init__(
            hass=hass,
            logger=_LOGGER,
            name=name,
            update_interval=timedelta(seconds=self._base_interval),
        )

    @property
    def device(self) -> Any:
        """返回底层 pykonkeio 设备对象（供平台做能力判断）。"""
        return self._device

    @property
    def available(self) -> bool:
        """统一可用性判定（供各实体直接使用）。
        - 还没有成功刷新过任何数据时不可用；
        - 短暂通信失败不立即置为不可用，避免实体抖动。
        """
        return self._has_valid_data and self.consecutive_failures < self._max_failures

    # ------------------------------------------------------------------ 快照
    def _snapshot(self) -> dict[str, Any]:
        """抓取设备当前属性快照。
        说明：列表/元组做浅拷贝，避免后续被设备对象突变影响。
        """
        data: dict[str, Any] = {
            "mac": getattr(self._device, "mac", None),
            # 设备当前 IP（配置项变更/重新配网后可能变化，随刷新同步）
            "ip": getattr(self._device, "ip", None),
            "degraded": False,
        }
        for attr in _SNAPSHOT_ATTRS:
            if hasattr(self._device, attr):
                val = getattr(self._device, attr)
                data[attr] = list(val) if isinstance(val, (list, tuple)) else val
        return data

    @staticmethod
    def _is_rejected(data: dict[str, Any]) -> bool:
        """判断快照里是否出现 `retry`（口令被拒）。"""
        for key in ("status", "usb_status", "light_status"):
            val = data.get(key)
            if val == _PASSWORD_REJECTED:
                return True
            if isinstance(val, list) and _PASSWORD_REJECTED in val:
                return True
        return False

    # ------------------------------------------------------------------ 重试节奏
    def _apply_fast_retry(self) -> None:
        """失败后缩短下一次刷新间隔，避免等满一个 scan_interval 才恢复。

        HA 在 `_async_update_data` 返回/抛出后（finally）按 `self.update_interval`
        安排下一次刷新，所以这里改属性就能生效，不需要手动调 `_schedule_refresh`。
        """
        idx = max(0, self.consecutive_failures - 1)
        if idx < len(_RETRY_BACKOFF_SECONDS):
            delay = min(_RETRY_BACKOFF_SECONDS[idx], self._base_interval)
        else:
            delay = self._base_interval
        self._current_delay = delay
        new_interval = timedelta(seconds=delay)
        if new_interval != self.update_interval:
            _LOGGER.debug(
                "Konke %s 下次刷新间隔调整为 %s 秒（连续失败 %s 次）",
                self.name,
                delay,
                self.consecutive_failures,
            )
            self.update_interval = new_interval

    def _restore_interval(self) -> None:
        """恢复成功一次后回到正常刷新间隔。"""
        self._current_delay = self._base_interval
        base = timedelta(seconds=self._base_interval)
        if self.update_interval != base:
            self.update_interval = base

    # ------------------------------------------------------------------ 握手
    async def _rehandshake(self) -> tuple[bool, bool]:
        """强制重新心跳，刷新 mac / 设备密码 / 在线标记。

        pykonkeio 的 manager 会永久缓存 `_device_info`，密码轮换后不会失效，
        所以必须先清缓存再 search，否则会一直拿旧密码发指令（设备回 retry）。
        顺带也会刷新 K2 的 ir_module / rf_module 能力标记。

        返回：(设备是否可达, 密码是否发生变化)
        """
        ip = getattr(self._device, "ip", None)
        if not ip:
            return False, False
        old_password = getattr(self._device, "password", None)
        try:
            konke_manager.clear_device_info(ip)
        except Exception:  # noqa: BLE001 - 缓存不存在时 del 会 KeyError
            pass
        try:
            await self._device.fetch_info()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.debug("Konke %s 心跳复核异常：%s", self.name, exc)
            return False, False
        if not getattr(self._device, "is_online", False):
            return False, False
        new_password = getattr(self._device, "password", None)
        changed = bool(old_password and new_password and old_password != new_password)
        if changed:
            _LOGGER.warning(
                "Konke %s 设备密码已轮换，已自动重新获取（无需重启 HA）", self.name
            )
        return True, changed

    # ------------------------------------------------------------------ 刷新
    async def _update_once(self) -> tuple[Exception | None, bool]:
        """执行一次 device.update()。返回 (错误, 是否被设备拒绝口令)。"""
        try:
            await self._device.update()
        except Exception as exc:  # noqa: BLE001
            return exc, False
        return None, self._is_rejected(self._snapshot())

    async def _refresh_device(self) -> tuple[Exception | None, bool]:
        """刷新一次设备，必要时重新握手后重试。

        返回：(错误, 设备是否可达)
        - 错误为 None 表示状态已刷新成功；
        - 设备是否可达由**心跳**单独判定：心跳走 `hack` 通道，与 relay/usb/light
          无关，所以「心跳通但 update 失败」= 通道/口令问题，不是离线。
        """
        async with _POLL_LOCK:
            error, rejected = await self._update_once()
            if error is None and not rejected:
                return None, True

            if error is None:
                error = KonkeProtocolError("设备返回 retry（口令被拒）")

            reachable, password_changed = await self._rehandshake()
            if not reachable:
                return error, False

            # 只有当「设备明确拒绝口令」或「密码真的变了」时重试才有意义。
            # 若心跳通、密码没变，却仍然超时，说明是通道/型号问题（设备原样回显后被丢弃），
            # 重试只会再白等一个 3 秒超时周期 —— 直接返回，让失败判定尽快落地。
            if not (rejected or password_changed):
                return error, True

            error2, rejected2 = await self._update_once()
            if error2 is None and not rejected2:
                _LOGGER.info("Konke %s 重新握手后已恢复正常", self.name)
                return None, True

            if error2 is None:
                error2 = KonkeProtocolError("设备仍返回 retry（口令被拒）")
            return error2, True

    async def _async_update_data(self) -> dict[str, Any]:
        """执行一次数据刷新并返回简要状态。"""
        error, reachable = await self._refresh_device()
        data = self._snapshot()

        if error is None:
            if self.consecutive_failures:
                _LOGGER.info(
                    "Konke %s 通信恢复（此前连续失败 %s 次）",
                    self.name,
                    self.consecutive_failures,
                )
            self.consecutive_failures = 0
            self.last_error = None
            self.last_failure_reachable = None
            self._has_valid_data = True
            self._unavailable_logged = False
            self._restore_interval()
            data["online"] = True
            return data

        # ---- 失败路径 ----
        # 先取「本次失败前」的可用性：用于识别「刚进入不可用」的切换点（只在那里打一条 ERROR）
        was_available = self.available
        self.consecutive_failures += 1
        self.last_error = f"{type(error).__name__}: {error}"
        self.last_failure_reachable = reachable
        self._apply_fast_retry()

        if reachable:
            hint = (
                "设备心跳正常但控制通道无响应：多半是型号选错（例如实为 MiniK 却选了 K2，"
                "usb/light 通道不存在，设备会原样回显报文后被丢弃），或设备口令被拒"
            )
        else:
            hint = "设备心跳无响应，判定为真离线（检查供电 / Wi-Fi / DHCP 地址是否变化）"

        if self._has_valid_data and self.consecutive_failures < self._max_failures:
            # 容忍期内：保留上一轮数据语义，标记 degraded，不影响实体可用性。
            # 只在本次失败序列的第一次记一条 warning，后续静默。
            if self.consecutive_failures == 1:
                _LOGGER.warning(
                    "Konke %s 本次轮询失败（%s）；%s；%s 秒后自动重试",
                    self.name,
                    self.last_error,
                    hint,
                    self._current_delay,
                )
            data["online"] = True
            data["degraded"] = True
            return data

        # 已判定不可用。这里**不抛 UpdateFailed**：
        # - 抛了 HA 的 DataUpdateCoordinator 会再记一条 `Error fetching <name> data: ...`
        #   （helpers/update_coordinator.py），和本模块的日志重复；
        # - 实体可用性本来就由 coordinator.available 独立判定，不依赖 last_update_success。
        # 直接返回带 online=False 的快照，实体经 available 显示不可用，UI 表现不变。
        data["online"] = False
        data["degraded"] = True
        if was_available or not self._unavailable_logged:
            # 刚进入不可用：记一条 ERROR，本次离线期间不再重复
            self._unavailable_logged = True
            _LOGGER.error(
                "Konke %s 连续 %s 次轮询失败，标记为不可用：%s；%s；%s 秒后继续重试"
                "（离线期间不再重复记录，恢复时会提示）",
                self.name,
                self.consecutive_failures,
                self.last_error,
                hint,
                self._current_delay,
            )
        else:
            _LOGGER.debug(
                "Konke %s 仍不可用（连续失败 %s 次，%s 秒后继续重试）：%s",
                self.name,
                self.consecutive_failures,
                self._current_delay,
                self.last_error,
            )
        return data
