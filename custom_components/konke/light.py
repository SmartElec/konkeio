"""Konke 灯光平台（基于 Config Entry）
实现要点：
- 从 Config Entry 中读取 host / model
- 使用 pykonkeio 创建设备对象
- 提供开关、亮度、色温、颜色等能力（视具体型号支持）

说明：
- 新版 Home Assistant 建议使用 LightEntity 与 ColorMode 表达能力。
"""
from __future__ import annotations

import logging
from typing import Any, Iterable
import time
import asyncio

from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_HS_COLOR,
    ColorMode,
    LightEntity,
)
from homeassistant.core import HomeAssistant
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, get_device_ip

_LOGGER = logging.getLogger(__name__)

# 统一的型号常量（统一小写）
MODEL_KLIGHT = "klight"
MODEL_KBULB = "kbulb"
MODEL_K2_LIGHT = "k2_light"

# KBulb 色温范围（开尔文）
KBLUB_MIN_KELVIN = 2700
KBLUB_MAX_KELVIN = 6493


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """基于 Config Entry 加载灯光实体。
    实现逻辑：
    1. 读取用户在 Config Flow 中保存的 host / model。
    2. 基于不同型号构建设备对象（通过 pykonkeio）。
    3. 创建并添加对应的实体。
    """
    data = hass.data[DOMAIN][entry.entry_id]
    host: str = data.get("host")
    model: str = (entry.data.get("model") or "").lower()
    name: str = entry.title or host

    # --- 仅在灯光型号时加载本平台，避免非灯光型号误创建实体 ---
    if model not in (MODEL_KLIGHT, MODEL_KBULB, MODEL_K2_LIGHT):
        _LOGGER.debug("Skip light platform for model=%s host=%s", model, host)
        return

    # 从入口共享设备与协调器
    device = data.get("device")
    coordinator = data.get("coordinator")
    if device is None or coordinator is None:
        raise ConfigEntryNotReady("Konke shared device/coordinator not ready")

    # 计算唯一ID（优先 MAC；K2_Light 追加 :light；若无则回退 host:light），并将其持久化到 ConfigEntry
    # 目的：
    # - 防止因设备短暂离线导致获取不到 MAC，从而在后续重载时生成不同的 unique_id，出现重复实体（例如 light.xxx 与 light.xxx_2）
    # - 一旦生成并持久化 uid，后续重载使用持久化的 uid，确保稳定不变
    persisted_uid: str | None = entry.data.get("uid")
    if persisted_uid:
        uid = persisted_uid
        _LOGGER.debug("Use persisted uid for light: %s (%s %s)", uid, model, host)
    else:
        mac = getattr(device, "mac", None)
        if model == MODEL_K2_LIGHT and mac:
            uid = f"{mac}:light"
        elif mac:
            uid = mac
        else:
            uid = f"{host}:light"
        # 将 uid 写入 ConfigEntry.data，保持 options 不变
        new_data = dict(entry.data)
        new_data["uid"] = uid
        hass.config_entries.async_update_entry(entry, data=new_data, options=entry.options)
        _LOGGER.debug("Persist new uid for light: %s (%s %s)", uid, model, host)

    entity = KonkeLight(coordinator, device, name, model, uid)
    async_add_entities([entity])
    _LOGGER.debug("Init %s %s %s", model, host, entity.unique_id)
    # 由 DataUpdateCoordinator 接管刷新，无需设备级或系统级定时器


class KonkeLight(CoordinatorEntity, LightEntity):
    """Konke 灯光实体。

    说明：
    - 支持能力根据型号不同而异：
      - kbulb：亮度 + 色温
      - klight：亮度 + 颜色（HS）
      - k2_light：仅开关
    - 设备状态获取与控制通过 pykonkeio 提供的设备对象完成。
    """

    def __init__(self, coordinator, device: Any, name: str, model: str, uid: str) -> None:
        """初始化实体。
        参数：
        - device: pykonkeio 创建设备实例
        - name: 实体显示名称
        - model: 设备型号（小写）
        - uid: 预先计算好的稳定唯一ID
        实现：
        - 将唯一ID固定到 _uid，避免后续因设备属性刷新导致唯一ID变化。
        """
        super().__init__(coordinator)
        self._device = device
        self._name = name
        self._model = model
        self._uid = uid
        self._optimistic_state: bool | None = None
        self._optimistic_until: float = 0.0

    @property
    def device_info(self) -> DeviceInfo:
        """提供设备信息，便于设备聚合到同一“设备”页面。
        - identifiers：使用 DOMAIN + MAC（若无 MAC 则使用 uid）
        - manufacturer / model：用于设备展示
        """
        identifier = getattr(self._device, "mac", None) or self._uid
        mac = getattr(self._device, "mac", None)
        return DeviceInfo(
            identifiers={(DOMAIN, identifier)},
            manufacturer="Konke",
            name=self._name,
            model=self._model,
            connections={("mac", mac)} if mac else None,
        )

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
        """返回实体唯一 ID（固定值）。"""
        return self._uid

    @property
    def name(self) -> str:
        """实体名称。"""
        return self._name

    @property
    def is_on(self) -> bool:
        """灯是否开启。"""
        if self._optimistic_state is not None and time.monotonic() < self._optimistic_until:
            return self._optimistic_state
        self._optimistic_state = None
        data = self.coordinator.data or {}
        if self._model == MODEL_K2_LIGHT:
            val = data.get("light_status")
            if isinstance(val, str):
                return val == "open"
            return self._device.light_status == "open"
        val = data.get("status")
        if isinstance(val, str):
            return val == "open"
        return self._device.status == "open"

    # ==================== 颜色模式与能力声明（新版接口） ====================
    @property
    def supported_color_modes(self) -> set[ColorMode] | None:
        """声明支持的颜色模式集合。"""
        if self._model == MODEL_KBULB:
            # 色温模式隐含亮度能力，无需同时声明 BRIGHTNESS
            return {ColorMode.COLOR_TEMP}
        if self._model == MODEL_KLIGHT:
            # HS 模式隐含亮度能力，无需同时声明 BRIGHTNESS
            return {ColorMode.HS}
        if self._model == MODEL_K2_LIGHT:
            return {ColorMode.ONOFF}
        return {ColorMode.ONOFF}

    @property
    def color_mode(self) -> ColorMode | None:
        """当前颜色模式（用于前端展示）。
        简化处理：根据型号返回主模式。
        """
        if self._model == MODEL_KBULB:
            return ColorMode.COLOR_TEMP
        if self._model == MODEL_KLIGHT:
            return ColorMode.HS
        if self._model == MODEL_K2_LIGHT:
            return ColorMode.ONOFF
        return ColorMode.ONOFF

    # ==================== 状态属性（亮度/色温/颜色） ====================
    @property
    def brightness(self) -> int | None:
        """亮度，0-255。"""
        if self._model in (MODEL_KBULB, MODEL_KLIGHT):
            data = self.coordinator.data or {}
            b = data.get("brightness")
            src = b if isinstance(b, (int, float)) else getattr(self._device, "brightness", None)
            if src is None:
                return None
            return int(int(src) / 100 * 255)
        return None

    @property
    def hs_color(self) -> tuple[float, float] | None:
        """HS 颜色值。"""
        if self._model == MODEL_KLIGHT:
            from homeassistant.util.color import color_RGB_to_hs as RGB_to_hs
            data = self.coordinator.data or {}
            rgb = data.get("color")
            if isinstance(rgb, (list, tuple)) and len(rgb) == 3:
                return RGB_to_hs(*rgb)
            return RGB_to_hs(*self._device.color)
        return None

    @property
    def color_temp_kelvin(self) -> int | None:
        """当前色温（开尔文）。"""
        if self._model == MODEL_KBULB:
            data = self.coordinator.data or {}
            ct = data.get("ct")
            if isinstance(ct, (int, float)):
                return int(ct)
            return int(self._device.ct)
        return None

    @property
    def min_color_temp_kelvin(self) -> int | None:
        """最小支持色温（开尔文）。"""
        if self._model == MODEL_KBULB:
            return KBLUB_MIN_KELVIN
        return None

    @property
    def max_color_temp_kelvin(self) -> int | None:
        """最大支持色温（开尔文）。"""
        if self._model == MODEL_KBULB:
            return KBLUB_MAX_KELVIN
        return None

    # ==================== 控制动作 ====================
    async def async_turn_on(self, **kwargs: Any) -> None:
        """打开灯并按需设置亮度/色温/颜色。
        实现逻辑：
        1. 如当前为关闭则先发送开灯指令（不同型号方法不同）。
        2. 根据参数设置亮度、色温或颜色。
        """
        _LOGGER.debug("Turn on light %s %s", getattr(self._device, "ip", ""), kwargs)
        if not self.is_on:
            if self._model == MODEL_K2_LIGHT:
                await self._device.turn_on_light()
            else:
                await self._device.turn_on()

        new_data = dict(self.coordinator.data or {})

        if ATTR_BRIGHTNESS in kwargs and self._model in (MODEL_KBULB, MODEL_KLIGHT):
            target = int(round(kwargs[ATTR_BRIGHTNESS] * 100 / 255))
            if int(self._device.brightness) != target:
                await self._device.set_brightness(target)
            new_data["brightness"] = target

        # 优先使用新属性：开尔文值
        if ATTR_COLOR_TEMP_KELVIN in kwargs and self._model == MODEL_KBULB:
            kelvin = int(kwargs[ATTR_COLOR_TEMP_KELVIN])
            if int(self._device.ct) != kelvin:
                await self._device.set_ct(kelvin)
            new_data["ct"] = kelvin
        # 兼容旧属性：mired 值（无需导入废弃常量，直接按键名判断）
        elif "color_temp" in kwargs and self._model == MODEL_KBULB:
            from homeassistant.util.color import color_temperature_mired_to_kelvin as mired_to_kelvin

            kelvin = int(mired_to_kelvin(kwargs["color_temp"]))
            if int(self._device.ct) != kelvin:
                await self._device.set_ct(kelvin)
            new_data["ct"] = kelvin

        if ATTR_HS_COLOR in kwargs and self._model == MODEL_KLIGHT:
            from homeassistant.util.color import color_hs_to_RGB as hs_to_RGB

            hs_color = kwargs[ATTR_HS_COLOR]
            rgb_color = hs_to_RGB(*hs_color)
            if tuple(self._device.color) != tuple(rgb_color):
                await self._device.set_color(*rgb_color)
            new_data["color"] = list(rgb_color)

        # 写入开关状态到协调器数据
        if self._model == MODEL_K2_LIGHT:
            new_data["light_status"] = "open"
        else:
            new_data["status"] = "open"
        self.coordinator.async_set_updated_data(new_data)

        # 乐观更新开关状态，避免 UI 回弹
        self._optimistic_state = True
        self._optimistic_until = time.monotonic() + 4.0
        self.async_write_ha_state()
        # 控制后交由协调器统一刷新，避免各实体各自刷新
        await asyncio.sleep(1.0)  # 等设备端真正生效后再刷新，否则会读到旧值造成状态回跳
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """关闭灯。"""
        if self._model == MODEL_K2_LIGHT:
            await self._device.turn_off_light()
        else:
            await self._device.turn_off()
        _LOGGER.debug("Turn off light %s", getattr(self._device, "ip", ""))

        # 写入关闭状态到协调器数据
        new_data = dict(self.coordinator.data or {})
        if self._model == MODEL_K2_LIGHT:
            new_data["light_status"] = "close"
        else:
            new_data["status"] = "close"
        self.coordinator.async_set_updated_data(new_data)

        # 乐观更新开关状态，避免 UI 回弹
        self._optimistic_state = False
        self._optimistic_until = time.monotonic() + 4.0
        self.async_write_ha_state()
        # 控制后交由协调器统一刷新
        await asyncio.sleep(1.0)  # 等设备端真正生效后再刷新，否则会读到旧值造成状态回跳
        await self.coordinator.async_request_refresh()

    async def async_update(self) -> None:
        """由协调器统一刷新，无需实体主动更新。"""
        return

    @property
    def should_poll(self) -> bool:
        """禁用系统轮询，改用协调器统一刷新。"""
        return False


async def _apply_device_interval(device: Any, interval: int) -> None:
    """尽力将扫描间隔下发到设备层，避免使用系统定时器。
    兼容不同 SDK 的方法命名：优先调用 set_scan_interval / set_update_interval / set_poll_interval；
    若不存在这些方法，尝试设置属性 scan_interval。
    """
    try_methods = ("set_scan_interval", "set_update_interval", "set_poll_interval")
    for m in try_methods:
        if hasattr(device, m):
            func = getattr(device, m)
            try:
                if asyncio.iscoroutinefunction(func):
                    await func(interval)
                else:
                    func(interval)
                _LOGGER.debug("Applied device interval via %s=%s", m, interval)
                return
            except Exception:  # noqa: BLE001
                continue
    # 属性降级方案
    if hasattr(device, "scan_interval"):
        try:
            setattr(device, "scan_interval", interval)
            _LOGGER.debug("Applied device scan_interval attribute=%s", interval)
        except Exception:  # noqa: BLE001
            pass
