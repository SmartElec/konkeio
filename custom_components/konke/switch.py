"""Konke 插座/电源排插平台（基于 Config Entry）
实现要点：
- 支持单口插座/多口电源排插，包含 USB 控制与功率读取
- 通过入口共享的设备与 DataUpdateCoordinator 统一刷新
- 禁用实体轮询（should_poll=False），避免重复网络请求
"""
from __future__ import annotations

import logging
from typing import Any
import time
import asyncio

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, get_device_ip

_LOGGER = logging.getLogger(__name__)

# 型号集合（统一小写）
MODEL_K1 = ["smart plugin", "k1"]
MODEL_K2 = ["k2", "k2 pro"]
MODEL_MINIK = ["minik", "minik pro"]
MODEL_MUL = ["mul"]
MODEL_MICMUL = ["micmul"]

MODEL_SWITCH = MODEL_K1 + MODEL_K2 + MODEL_MINIK
MODEL_POWER_STRIP = MODEL_MUL + MODEL_MICMUL

UPDATE_DEBONCE = 0.0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """基于 Config Entry 加载开关实体。
    实现逻辑（加固 unique_id 稳定性）：
    1. 仅在 K1/K2/MiniK 与电源排插型号上加载本平台。
    2. 首次加载时尝试更新设备以获取 MAC；计算“唯一ID基准”uid_switch_base（优先 MAC，回退入口标题/host），并持久化到 ConfigEntry.data。
    3. 各实体的 unique_id 全部基于 uid_switch_base 生成，防止设备短暂离线或属性变化导致 unique_id 改变，从而避免重复实体。
    """
    data = hass.data[DOMAIN][entry.entry_id]
    host: str = data.get("host")
    model: str = (entry.data.get("model") or "").lower()
    name: str = entry.title or host
    device = data.get("device")
    coordinator = data.get("coordinator")

    # --- 仅在开关/排插型号时加载本平台，避免灯泡等型号创建开关实体 ---
    if model not in (MODEL_SWITCH + MODEL_POWER_STRIP):
        _LOGGER.debug("Skip switch platform for model=%s host=%s", model, host)
        return
    if device is None or coordinator is None:
        raise ConfigEntryNotReady("Konke shared device/coordinator not ready")

    # 计算并持久化唯一ID基准（优先 MAC，否则回退入口标题/host）
    uid_base = getattr(device, "mac", None) or name
    new_data = dict(entry.data)
    if "uid_switch_base" not in new_data:
        new_data["uid_switch_base"] = uid_base
        hass.config_entries.async_update_entry(entry, data=new_data, options=entry.options)

    entities: list[SwitchEntity] = []

    if hasattr(device, "socket_count"):
        powerstrip = KonkePowerStrip(device, name, new_data["uid_switch_base"])
        for i in range(device.socket_count):
            entities.append(KonkePowerStripOutlet(coordinator, powerstrip, name, i))
        for i in range(getattr(device, "usb_count", 0) or 0):
            entities.append(KonkePowerStripUSB(coordinator, powerstrip, name, i))
    else:
        entities.append(KonkeOutlet(coordinator, name, device, new_data["uid_switch_base"], model))
        if hasattr(device, "usb_status"):
            entities.append(KonkeUsbSwitch(coordinator, name, device, new_data["uid_switch_base"]))

    async_add_entities(entities)
    # 刷新统一由 DataUpdateCoordinator 接管，无需设备级或系统轮询


class KonkeOutlet(CoordinatorEntity, SwitchEntity):
    """Konke 单口插座。"""

    def __init__(self, coordinator, name: str, device: Any, uid_base: str, model: str | None = None) -> None:
        """初始化单口插座实体。
        参数：
        - name: 实体名称
        - device: pykonkeio 设备实例
        - uid_base: 唯一ID基准（优先 MAC，回退入口标题/host，已持久化）
        - model: 设备型号标识
        说明：
        - 将 uid_base 固定存储，unique_id 直接使用它，确保稳定。
        """
        super().__init__(coordinator)
        self._name = name
        self._device = device
        self._uid_base = uid_base
        self._model = model
        self._current_power_w: float | None = None
        self._optimistic_state: bool | None = None
        self._optimistic_until: float = 0.0

    @property
    def should_poll(self) -> bool:
        """禁用系统轮询，改用设备内部轮询。"""
        return False

    @property
    def available(self) -> bool:
        """可用性统一由协调器判定（含失败容忍，避免单次丢包就闪成不可用）。"""
        return self.coordinator.available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """附加属性：暴露设备当前 IP，方便在实体属性里直接查看。"""
        return {"ip": get_device_ip(self._device, self.coordinator.data)}

    @property
    def unique_id(self) -> str:
        """唯一 ID（固定为持久化的 uid_base）。"""
        return self._uid_base

    @property
    def device_info(self) -> dict[str, Any]:
        """设备信息：用于设备注册表归属与展示。
        标准字段：identifiers/ manufacturer/ model/ name。
        - identifiers 采用 (DOMAIN, uid_base) 以保证跨重载稳定并可聚合实体。
        - name 使用入口标题（实体名称基），避免带有 _usb/_1 后缀影响设备展示名。
        """
        return {
            "identifiers": {(DOMAIN, self._uid_base)},
            "manufacturer": "Konke",
            "model": self._model or getattr(self._device, "model", None),
            "name": self._name,
            **({"connections": {("mac", getattr(self._device, "mac", None))}} if getattr(self._device, "mac", None) else {}),
        }

    @property
    def name(self) -> str:
        """名称。"""
        return self._name

    @property
    def is_on(self) -> bool:
        """是否开启。"""
        if self._optimistic_state is not None and time.monotonic() < self._optimistic_until:
            return self._optimistic_state
        # 过期后清理乐观态
        self._optimistic_state = None
        data = self.coordinator.data or {}
        val = data.get("status")
        if isinstance(val, str):
            return val == "open"
        return self._device.status == "open"

    @property
    def current_power_w(self) -> float | None:
        """当前功率（W）。"""
        return self._current_power_w

    async def async_turn_on(self, **kwargs: Any) -> None:
        """打开插座。"""
        await self._device.turn_on()
        _LOGGER.debug("Turn on outlet %s", self.unique_id)
        # 更新协调器快照，作为唯一真源
        new_data = dict(self.coordinator.data or {})
        new_data["status"] = "open"
        self.coordinator.async_set_updated_data(new_data)
        self._optimistic_state = True
        self._optimistic_until = time.monotonic() + 4.0
        self.async_write_ha_state()
        await asyncio.sleep(1.0)  # 等设备端真正生效后再刷新，否则会读到旧值造成状态回跳
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """关闭插座。"""
        await self._device.turn_off()
        _LOGGER.debug("Turn off outlet %s", self.unique_id)
        new_data = dict(self.coordinator.data or {})
        new_data["status"] = "close"
        self.coordinator.async_set_updated_data(new_data)
        self._optimistic_state = False
        self._optimistic_until = time.monotonic() + 4.0
        self.async_write_ha_state()
        await asyncio.sleep(1.0)  # 等设备端真正生效后再刷新，否则会读到旧值造成状态回跳
        await self.coordinator.async_request_refresh()

    async def async_update(self) -> None:
        """由协调器统一刷新，无需实体主动更新。"""
        return


class KonkeUsbSwitch(CoordinatorEntity, SwitchEntity):
    """Konke 单口插座的 USB 口控制。"""

    def __init__(self, coordinator, name: str, device: Any, uid_base: str) -> None:
        """初始化 USB 控制实体。
        - uid_base: 唯一ID基准（来自 ConfigEntry.data 的持久化值）
        """
        super().__init__(coordinator)
        self._name = name
        self._device = device
        self._uid_base = uid_base
        self._optimistic_state: bool | None = None
        self._optimistic_until: float = 0.0

    @property
    def should_poll(self) -> bool:
        return False

    @property
    def available(self) -> bool:
        """可用性统一由协调器判定（含失败容忍，避免单次丢包就闪成不可用）。"""
        return self.coordinator.available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """附加属性：暴露设备当前 IP，方便在实体属性里直接查看。"""
        return {"ip": get_device_ip(self._device, self.coordinator.data)}

    @property
    def unique_id(self) -> str:
        return f"{self._uid_base}:usb"

    @property
    def device_info(self) -> dict[str, Any]:
        """设备信息：USB 口归属同一物理设备。"""
        return {
            "identifiers": {(DOMAIN, self._uid_base)},
            "manufacturer": "Konke",
            "model": getattr(self._device, "model", None),
            "name": self._name,
            **({"connections": {("mac", getattr(self._device, "mac", None))}} if getattr(self._device, "mac", None) else {}),
        }

    @property
    def name(self) -> str:
        return f"{self._name}_usb"

    @property
    def is_on(self) -> bool:
        if self._optimistic_state is not None and time.monotonic() < self._optimistic_until:
            return self._optimistic_state
        self._optimistic_state = None
        data = self.coordinator.data or {}
        val = data.get("usb_status")
        if isinstance(val, str):
            return val == "open"
        return self._device.usb_status == "open"

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._device.turn_on_usb()
        _LOGGER.debug("Turn on usb %s", self.unique_id)
        new_data = dict(self.coordinator.data or {})
        new_data["usb_status"] = "open"
        self.coordinator.async_set_updated_data(new_data)
        self._optimistic_state = True
        self._optimistic_until = time.monotonic() + 4.0
        self.async_write_ha_state()
        await asyncio.sleep(1.0)  # 等设备端真正生效后再刷新，否则会读到旧值造成状态回跳
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._device.turn_off_usb()
        _LOGGER.debug("Turn off usb %s", self.unique_id)
        new_data = dict(self.coordinator.data or {})
        new_data["usb_status"] = "close"
        self.coordinator.async_set_updated_data(new_data)
        self._optimistic_state = False
        self._optimistic_until = time.monotonic() + 4.0
        self.async_write_ha_state()
        await asyncio.sleep(1.0)  # 等设备端真正生效后再刷新，否则会读到旧值造成状态回跳
        await self.coordinator.async_request_refresh()

    async def async_update(self) -> None:
        """由协调器统一刷新，无需实体主动更新。"""
        return


class KonkePowerStrip:
    """Konke 多口电源排插聚合对象。"""

    def __init__(self, device: Any, name: str, uid_base: str) -> None:
        """初始化聚合对象。
        - uid_base: 唯一ID基准（来自 ConfigEntry.data 的持久化值）
        """
        self._name = name
        self._device = device
        self._uid_base = uid_base
        self._last_update = 0.0

    @property
    def available(self) -> bool:
        return self._device.is_online

    @property
    def unique_id(self) -> str:
        return self._uid_base

    @property
    def name(self) -> str:
        return self._name

    def get_status(self, index: int) -> bool:
        return self._device.status[index] == "open"

    def get_usb_status(self, index: int) -> bool:
        return self._device.usb_status[index] == "open"

    async def async_turn_on(self, index: int) -> None:
        await self._device.turn_on(index)

    async def async_turn_off(self, index: int) -> None:
        await self._device.turn_off(index)

    async def async_turn_on_usb(self, index: int) -> None:
        await self._device.turn_on_usb(index)

    async def async_turn_off_usb(self, index: int) -> None:
        await self._device.turn_off_usb(index)

    async def async_update(self) -> None:
        """聚合对象不主动刷新，实体通过协调器刷新。"""
        return


class KonkePowerStripOutlet(CoordinatorEntity, SwitchEntity):
    """Konke 电源排插中的单个插口。"""

    def __init__(self, coordinator, powerstrip: KonkePowerStrip, name: str, index: int) -> None:
        super().__init__(coordinator)
        self._powerstrip = powerstrip
        self._name = name
        self._index = index
        self._optimistic_state: bool | None = None
        self._optimistic_until: float = 0.0

    @property
    def should_poll(self) -> bool:
        return False

    @property
    def available(self) -> bool:
        """可用性统一由协调器判定（含失败容忍）。"""
        return self.coordinator.available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """附加属性：暴露设备当前 IP，方便在实体属性里直接查看。"""
        return {"ip": get_device_ip(self._powerstrip._device, self.coordinator.data)}

    @property
    def unique_id(self) -> str:
        return f"{self._powerstrip.unique_id}:{self._index + 1}"

    @property
    def device_info(self) -> dict[str, Any]:
        """设备信息：插口归属同一物理排插设备。"""
        return {
            "identifiers": {(DOMAIN, self._powerstrip.unique_id)},
            "manufacturer": "Konke",
            "model": getattr(self._powerstrip._device, "model", None),
            "name": self._name,
            **({"connections": {("mac", getattr(self._powerstrip._device, "mac", None))}} if getattr(self._powerstrip._device, "mac", None) else {}),
        }

    @property
    def name(self) -> str:
        return f"{self._name}_{self._index + 1}"

    @property
    def is_on(self) -> bool:
        if self._optimistic_state is not None and time.monotonic() < self._optimistic_until:
            return self._optimistic_state
        self._optimistic_state = None
        data = self.coordinator.data or {}
        lst = data.get("status")
        if isinstance(lst, list) and len(lst) > self._index:
            return lst[self._index] == "open"
        return self._powerstrip.get_status(self._index)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._powerstrip.async_turn_on(self._index)
        # 更新协调器快照中的列表
        new_data = dict(self.coordinator.data or {})
        statuses = list((new_data.get("status") or []))
        if not statuses or len(statuses) <= self._index:
            try:
                statuses = list(self._powerstrip._device.status)
            except Exception:
                statuses = []
            while len(statuses) <= self._index:
                statuses.append("close")
        statuses[self._index] = "open"
        new_data["status"] = statuses
        self.coordinator.async_set_updated_data(new_data)
        self._optimistic_state = True
        self._optimistic_until = time.monotonic() + 4.0
        self.async_write_ha_state()
        await asyncio.sleep(1.0)  # 等设备端真正生效后再刷新，否则会读到旧值造成状态回跳
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._powerstrip.async_turn_off(self._index)
        new_data = dict(self.coordinator.data or {})
        statuses = list((new_data.get("status") or []))
        if not statuses or len(statuses) <= self._index:
            try:
                statuses = list(self._powerstrip._device.status)
            except Exception:
                statuses = []
            while len(statuses) <= self._index:
                statuses.append("close")
        statuses[self._index] = "close"
        new_data["status"] = statuses
        self.coordinator.async_set_updated_data(new_data)
        self._optimistic_state = False
        self._optimistic_until = time.monotonic() + 4.0
        self.async_write_ha_state()
        await asyncio.sleep(1.0)  # 等设备端真正生效后再刷新，否则会读到旧值造成状态回跳
        await self.coordinator.async_request_refresh()

    async def async_update(self) -> None:
        """由协调器统一刷新，无需实体主动更新。"""
        return


class KonkePowerStripUSB(CoordinatorEntity, SwitchEntity):
    """Konke 电源排插中的单个 USB 口。"""

    # 保持实现不变，unique_id 依赖聚合对象的 uid_base，从而保持稳定
    def __init__(self, coordinator, powerstrip: KonkePowerStrip, name: str, index: int) -> None:
        super().__init__(coordinator)
        self._powerstrip = powerstrip
        self._name = name
        self._index = index
        self._optimistic_state: bool | None = None
        self._optimistic_until: float = 0.0

    @property
    def should_poll(self) -> bool:
        return False


    # 其余实体方法保持不变，刷新请求交由协调器

    @property
    def available(self) -> bool:
        """可用性统一由协调器判定（含失败容忍）。"""
        return self.coordinator.available

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """附加属性：暴露设备当前 IP，方便在实体属性里直接查看。"""
        return {"ip": get_device_ip(self._powerstrip._device, self.coordinator.data)}

    @property
    def unique_id(self) -> str:
        return f"{self._powerstrip.unique_id}:usb_{self._index + 1}"

    @property
    def device_info(self) -> dict[str, Any]:
        """设备信息：排插 USB 口归属同一物理设备。"""
        return {
            "identifiers": {(DOMAIN, self._powerstrip.unique_id)},
            "manufacturer": "Konke",
            "model": getattr(self._powerstrip._device, "model", None),
            "name": self._name,
            **({"connections": {("mac", getattr(self._powerstrip._device, "mac", None))}} if getattr(self._powerstrip._device, "mac", None) else {}),
        }

    @property
    def name(self) -> str:
        return f"{self._name}_usb{self._index + 1}"

    @property
    def is_on(self) -> bool:
        if self._optimistic_state is not None and time.monotonic() < self._optimistic_until:
            return self._optimistic_state
        self._optimistic_state = None
        data = self.coordinator.data or {}
        lst = data.get("usb_status")
        if isinstance(lst, list) and len(lst) > self._index:
            return lst[self._index] == "open"
        return self._powerstrip.get_usb_status(self._index)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._powerstrip.async_turn_on_usb(self._index)
        new_data = dict(self.coordinator.data or {})
        statuses = list((new_data.get("usb_status") or []))
        if not statuses or len(statuses) <= self._index:
            try:
                statuses = list(self._powerstrip._device.usb_status)
            except Exception:
                statuses = []
            while len(statuses) <= self._index:
                statuses.append("close")
        statuses[self._index] = "open"
        new_data["usb_status"] = statuses
        self.coordinator.async_set_updated_data(new_data)
        self._optimistic_state = True
        self._optimistic_until = time.monotonic() + 4.0
        self.async_write_ha_state()
        await asyncio.sleep(1.0)  # 等设备端真正生效后再刷新，否则会读到旧值造成状态回跳
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._powerstrip.async_turn_off_usb(self._index)
        new_data = dict(self.coordinator.data or {})
        statuses = list((new_data.get("usb_status") or []))
        if not statuses or len(statuses) <= self._index:
            try:
                statuses = list(self._powerstrip._device.usb_status)
            except Exception:
                statuses = []
            while len(statuses) <= self._index:
                statuses.append("close")
        statuses[self._index] = "close"
        new_data["usb_status"] = statuses
        self.coordinator.async_set_updated_data(new_data)
        self._optimistic_state = False
        self._optimistic_until = time.monotonic() + 4.0
        self.async_write_ha_state()
        await asyncio.sleep(1.0)  # 等设备端真正生效后再刷新，否则会读到旧值造成状态回跳
        await self.coordinator.async_request_refresh()

    async def async_update(self) -> None:
        """由协调器统一刷新，无需实体主动更新。"""
        return
