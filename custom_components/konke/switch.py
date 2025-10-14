"""Konke 插座/电源排插平台（基于 Config Entry）
实现要点：
- 支持单口插座/多口电源排插，包含 USB 控制与功率读取
- 通过 pykonkeio.manager.get_device 获取设备实例
- 使用主动轮询（should_poll=True）
"""
from __future__ import annotations

import logging
import time
from typing import Any
import asyncio

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.exceptions import ConfigEntryNotReady

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

# 型号集合（统一小写）
MODEL_K1 = ["smart plugin", "k1"]
MODEL_K2 = ["k2", "k2 pro"]
MODEL_MINIK = ["minik", "minik pro"]
MODEL_MUL = ["mul"]
MODEL_MICMUL = ["micmul"]

MODEL_SWITCH = MODEL_K1 + MODEL_K2 + MODEL_MINIK
MODEL_POWER_STRIP = MODEL_MUL + MODEL_MICMUL

UPDATE_DEBONCE = 0.3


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
    from pykonkeio.manager import get_device

    data = hass.data[DOMAIN][entry.entry_id]
    host: str = data.get("host")
    model: str = (entry.data.get("model") or "").lower()
    name: str = entry.title or host

    # --- 仅在开关/排插型号时加载本平台，避免灯泡等型号创建开关实体 ---
    if model not in (MODEL_SWITCH + MODEL_POWER_STRIP):
        _LOGGER.debug("Skip switch platform for model=%s host=%s", model, host)
        return

    device = get_device(host, model)
    # 预拉取一次状态，尽量拿到 MAC；不可达则延迟加载由 HA 重试
    try:
        await device.update()
    except Exception as err:  # noqa: BLE001
        raise ConfigEntryNotReady(f"Konke switch device not reachable: {host}") from err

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
            entities.append(KonkePowerStripOutlet(powerstrip, name, i))
        for i in range(getattr(device, "usb_count", 0) or 0):
            entities.append(KonkePowerStripUSB(powerstrip, name, i))
    else:
        entities.append(KonkeOutlet(name, device, new_data["uid_switch_base"], model))
        if hasattr(device, "usb_status"):
            entities.append(KonkeUsbSwitch(name, device, new_data["uid_switch_base"]))

    async_add_entities(entities)


class KonkeOutlet(SwitchEntity):
    """Konke 单口插座。"""

    def __init__(self, name: str, device: Any, uid_base: str, model: str | None = None) -> None:
        """初始化单口插座实体。
        参数：
        - name: 实体名称
        - device: pykonkeio 设备实例
        - uid_base: 唯一ID基准（优先 MAC，回退入口标题/host，已持久化）
        - model: 设备型号标识
        说明：
        - 将 uid_base 固定存储，unique_id 直接使用它，确保稳定。
        """
        self._name = name
        self._device = device
        self._uid_base = uid_base
        self._model = model
        self._current_power_w: float | None = None

    @property
    def should_poll(self) -> bool:
        """启用轮询。"""
        return True

    @property
    def available(self) -> bool:
        """是否可用。"""
        return self._device.is_online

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
        return self._device.status == "open"

    @property
    def current_power_w(self) -> float | None:
        """当前功率（W）。"""
        return self._current_power_w

    async def async_turn_on(self, **kwargs: Any) -> None:
        """打开插座。"""
        await self._device.turn_on()
        _LOGGER.debug("Turn on outlet %s", self.unique_id)
        # 发送后校验：短暂等待，主动刷新并确认状态
        from pykonkeio.error import DeviceOffline
        await asyncio.sleep(0.2)
        try:
            await self._device.update(type="relay")
        except DeviceOffline:
            _LOGGER.warning("Verification skipped, device offline %s", self.entity_id)
            return
        if getattr(self._device, "status", None) != "open":
            _LOGGER.warning(
                "Turn on verification failed for %s: status=%s",
                self.entity_id,
                getattr(self._device, "status", None),
            )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """关闭插座。"""
        await self._device.turn_off()
        _LOGGER.debug("Turn off outlet %s", self.unique_id)
        # 发送后校验：短暂等待，主动刷新并确认状态
        from pykonkeio.error import DeviceOffline
        await asyncio.sleep(0.2)
        try:
            await self._device.update(type="relay")
        except DeviceOffline:
            _LOGGER.warning("Verification skipped, device offline %s", self.entity_id)
            return
        if getattr(self._device, "status", None) == "open":
            _LOGGER.warning(
                "Turn off verification failed for %s: status=%s",
                self.entity_id,
                getattr(self._device, "status", None),
            )

    async def async_update(self) -> None:
        """同步插座状态。"""
        from pykonkeio.error import DeviceOffline

        prev_available = self.available
        try:
            await self._device.update(type="relay")
            if self._model and self._model in MODEL_K2:
                self._current_power_w = await self._device.get_power()
        except DeviceOffline:
            if prev_available:
                _LOGGER.warning("Device is offline %s", self.entity_id)


class KonkeUsbSwitch(SwitchEntity):
    """Konke 单口插座的 USB 口控制。"""

    def __init__(self, name: str, device: Any, uid_base: str) -> None:
        """初始化 USB 控制实体。
        - uid_base: 唯一ID基准（来自 ConfigEntry.data 的持久化值）
        """
        self._name = name
        self._device = device
        self._uid_base = uid_base

    @property
    def should_poll(self) -> bool:
        return True

    @property
    def available(self) -> bool:
        return self._device.is_online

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
        return self._device.usb_status == "open"

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._device.turn_on_usb()
        _LOGGER.debug("Turn on usb %s", self.unique_id)
        # 发送后校验：短暂等待，主动刷新并确认状态
        from pykonkeio.error import DeviceOffline
        await asyncio.sleep(0.2)
        try:
            await self._device.update(type="usb")
        except DeviceOffline:
            _LOGGER.warning("Verification skipped, device offline %s", self.entity_id)
            return
        if getattr(self._device, "usb_status", None) != "open":
            _LOGGER.warning(
                "USB turn on verification failed for %s: status=%s",
                self.entity_id,
                getattr(self._device, "usb_status", None),
            )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._device.turn_off_usb()
        _LOGGER.debug("Turn off usb %s", self.unique_id)
        # 发送后校验：短暂等待，主动刷新并确认状态
        from pykonkeio.error import DeviceOffline
        await asyncio.sleep(0.2)
        try:
            await self._device.update(type="usb")
        except DeviceOffline:
            _LOGGER.warning("Verification skipped, device offline %s", self.entity_id)
            return
        if getattr(self._device, "usb_status", None) == "open":
            _LOGGER.warning(
                "USB turn off verification failed for %s: status=%s",
                self.entity_id,
                getattr(self._device, "usb_status", None),
            )

    async def async_update(self) -> None:
        from pykonkeio.error import DeviceOffline

        prev_available = self.available
        try:
            await self._device.update(type="usb")
        except DeviceOffline:
            if prev_available:
                _LOGGER.warning("Device is offline %s", self.entity_id)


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
        # 发送后校验：短暂等待，主动刷新并确认该插口状态
        from pykonkeio.error import DeviceOffline
        await asyncio.sleep(0.2)
        try:
            await self._device.update()
        except DeviceOffline:
            _LOGGER.warning("Verification skipped, device offline %s", self.unique_id)
            return
        if not self.get_status(index):
            _LOGGER.warning(
                "Power strip turn on verification failed for %s outlet %s",
                self.unique_id,
                index + 1,
            )

    async def async_turn_off(self, index: int) -> None:
        await self._device.turn_off(index)
        # 发送后校验：短暂等待，主动刷新并确认该插口状态
        from pykonkeio.error import DeviceOffline
        await asyncio.sleep(0.2)
        try:
            await self._device.update()
        except DeviceOffline:
            _LOGGER.warning("Verification skipped, device offline %s", self.unique_id)
            return
        if self.get_status(index):
            _LOGGER.warning(
                "Power strip turn off verification failed for %s outlet %s",
                self.unique_id,
                index + 1,
            )

    async def async_turn_on_usb(self, index: int) -> None:
        await self._device.turn_on_usb(index)
        # 发送后校验：短暂等待，主动刷新并确认该 USB 状态
        from pykonkeio.error import DeviceOffline
        await asyncio.sleep(0.2)
        try:
            await self._device.update()
        except DeviceOffline:
            _LOGGER.warning("Verification skipped, device offline %s", self.unique_id)
            return
        if not self.get_usb_status(index):
            _LOGGER.warning(
                "Power strip USB turn on verification failed for %s usb %s",
                self.unique_id,
                index + 1,
            )

    async def async_turn_off_usb(self, index: int) -> None:
        await self._device.turn_off_usb(index)
        # 发送后校验：短暂等待，主动刷新并确认该 USB 状态
        from pykonkeio.error import DeviceOffline
        await asyncio.sleep(0.2)
        try:
            await self._device.update()
        except DeviceOffline:
            _LOGGER.warning("Verification skipped, device offline %s", self.unique_id)
            return
        if self.get_usb_status(index):
            _LOGGER.warning(
                "Power strip USB turn off verification failed for %s usb %s",
                self.unique_id,
                index + 1,
            )

    async def async_update(self) -> None:
        from pykonkeio.error import DeviceOffline

        prev_available = self.available
        if time.time() - self._last_update >= UPDATE_DEBONCE:
            self._last_update = time.time()
            try:
                await self._device.update()
            except DeviceOffline:
                if prev_available:
                    _LOGGER.warning("Device is offline %s", self.unique_id)


class KonkePowerStripOutlet(SwitchEntity):
    """Konke 电源排插中的单个插口。"""

    def __init__(self, powerstrip: KonkePowerStrip, name: str, index: int) -> None:
        self._powerstrip = powerstrip
        self._name = name
        self._index = index

    @property
    def should_poll(self) -> bool:
        return True

    @property
    def available(self) -> bool:
        return self._powerstrip.available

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
        return self._powerstrip.get_status(self._index)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._powerstrip.async_turn_on(self._index)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._powerstrip.async_turn_off(self._index)

    async def async_update(self) -> None:
        await self._powerstrip.async_update()


class KonkePowerStripUSB(SwitchEntity):
    """Konke 电源排插中的单个 USB 口。"""

    # 保持实现不变，unique_id 依赖聚合对象的 uid_base，从而保持稳定
    def __init__(self, powerstrip: KonkePowerStrip, name: str, index: int) -> None:
        self._powerstrip = powerstrip
        self._name = name
        self._index = index

    @property
    def should_poll(self) -> bool:
        return True

    @property
    def available(self) -> bool:
        return self._powerstrip.available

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
        return self._powerstrip.get_usb_status(self._index)

    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._powerstrip.async_turn_on_usb(self._index)

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._powerstrip.async_turn_off_usb(self._index)

    async def async_update(self) -> None:
        await self._powerstrip.async_update()
