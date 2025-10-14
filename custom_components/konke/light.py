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

from .const import DOMAIN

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

    # 创建设备对象（依据型号）
    device = None
    if model == MODEL_KLIGHT:
        from pykonkeio.device import KLight

        device = KLight(host)
    elif model == MODEL_KBULB:
        from pykonkeio.device import KBulb

        device = KBulb(host)
    else:
        from pykonkeio.device import K2

        device = K2(host)

    # 预拉取一次状态，尽量拿到 MAC；不可达则延迟加载由 HA 重试
    try:
        await device.update()
    except Exception as err:  # noqa: BLE001
        raise ConfigEntryNotReady(f"Konke light device not reachable: {host}") from err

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

    entity = KonkeLight(device, name, model, uid)
    async_add_entities([entity])
    _LOGGER.debug("Init %s %s %s", model, host, entity.unique_id)


class KonkeLight(LightEntity):
    """Konke 灯光实体。

    说明：
    - 支持能力根据型号不同而异：
      - kbulb：亮度 + 色温
      - klight：亮度 + 颜色（HS）
      - k2_light：仅开关
    - 设备状态获取与控制通过 pykonkeio 提供的设备对象完成。
    """

    def __init__(self, device: Any, name: str, model: str, uid: str) -> None:
        """初始化实体。
        参数：
        - device: pykonkeio 创建设备实例
        - name: 实体显示名称
        - model: 设备型号（小写）
        - uid: 预先计算好的稳定唯一ID
        实现：
        - 将唯一ID固定到 _uid，避免后续因设备属性刷新导致唯一ID变化。
        """
        self._device = device
        self._name = name
        self._model = model
        self._uid = uid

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
        """实体是否可用。
        逻辑：直接返回底层设备在线状态。
        """
        return self._device.is_online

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
        if self._model == MODEL_K2_LIGHT:
            return self._device.light_status == "open"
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
            return int(self._device.brightness / 100 * 255)
        return None

    @property
    def hs_color(self) -> tuple[float, float] | None:
        """HS 颜色值。"""
        if self._model == MODEL_KLIGHT:
            from homeassistant.util.color import color_RGB_to_hs as RGB_to_hs

            return RGB_to_hs(*self._device.color)
        return None

    @property
    def color_temp_kelvin(self) -> int | None:
        """当前色温（开尔文）。"""
        if self._model == MODEL_KBULB:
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

        if ATTR_BRIGHTNESS in kwargs and self._model in (MODEL_KBULB, MODEL_KLIGHT):
            target = int(round(kwargs[ATTR_BRIGHTNESS] * 100 / 255))
            if int(self._device.brightness) != target:
                await self._device.set_brightness(target)

        # 优先使用新属性：开尔文值
        if ATTR_COLOR_TEMP_KELVIN in kwargs and self._model == MODEL_KBULB:
            kelvin = int(kwargs[ATTR_COLOR_TEMP_KELVIN])
            if int(self._device.ct) != kelvin:
                await self._device.set_ct(kelvin)
        # 兼容旧属性：mired 值（无需导入废弃常量，直接按键名判断）
        elif "color_temp" in kwargs and self._model == MODEL_KBULB:
            from homeassistant.util.color import color_temperature_mired_to_kelvin as mired_to_kelvin

            kelvin = int(mired_to_kelvin(kwargs["color_temp"]))
            if int(self._device.ct) != kelvin:
                await self._device.set_ct(kelvin)

        if ATTR_HS_COLOR in kwargs and self._model == MODEL_KLIGHT:
            from homeassistant.util.color import color_hs_to_RGB as hs_to_RGB

            hs_color = kwargs[ATTR_HS_COLOR]
            rgb_color = hs_to_RGB(*hs_color)
            if tuple(self._device.color) != tuple(rgb_color):
                await self._device.set_color(*rgb_color)

        # 发送后校验：短暂等待，主动刷新并确认状态与关键参数
        from pykonkeio.error import DeviceOffline
        await asyncio.sleep(0.2)
        try:
            await self._device.update(type="light")
        except DeviceOffline:
            _LOGGER.warning("Verification skipped, device offline %s", self.entity_id)
            return
        if not self.is_on:
            _LOGGER.warning("Turn on verification failed for %s", self.entity_id)
        if ATTR_BRIGHTNESS in kwargs and self._model in (MODEL_KBULB, MODEL_KLIGHT):
            target = int(round(kwargs[ATTR_BRIGHTNESS] * 100 / 255))
            if int(getattr(self._device, "brightness", 0)) != target:
                _LOGGER.warning("Brightness verification failed for %s: %s!=%s", self.entity_id, getattr(self._device, "brightness", None), target)
        if (ATTR_COLOR_TEMP_KELVIN in kwargs or "color_temp" in kwargs) and self._model == MODEL_KBULB:
            # 验证 ct（开尔文），若用户传 mired 已转换
            expected_kelvin = None
            if ATTR_COLOR_TEMP_KELVIN in kwargs:
                expected_kelvin = int(kwargs[ATTR_COLOR_TEMP_KELVIN])
            elif "color_temp" in kwargs:
                from homeassistant.util.color import color_temperature_mired_to_kelvin as mired_to_kelvin
                expected_kelvin = int(mired_to_kelvin(kwargs["color_temp"]))
            if expected_kelvin is not None and int(getattr(self._device, "ct", 0)) != expected_kelvin:
                _LOGGER.warning("Color temperature verification failed for %s: %s!=%s", self.entity_id, getattr(self._device, "ct", None), expected_kelvin)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """关闭灯。"""
        if self._model == MODEL_K2_LIGHT:
            await self._device.turn_off_light()
        else:
            await self._device.turn_off()
        _LOGGER.debug("Turn off light %s", getattr(self._device, "ip", ""))

        # 发送后校验：短暂等待，主动刷新并确认状态
        from pykonkeio.error import DeviceOffline
        await asyncio.sleep(0.2)
        try:
            await self._device.update(type="light")
        except DeviceOffline:
            _LOGGER.warning("Verification skipped, device offline %s", self.entity_id)
            return
        if self.is_on:
            _LOGGER.warning("Turn off verification failed for %s", self.entity_id)

    async def async_update(self) -> None:
        """主动拉取一次设备状态。
        说明：
- 直接调用设备 update 接口，确保状态及时更新。
        - 若后续改用 DataUpdateCoordinator，可删除 should_poll 并继承 CoordinatorEntity。
        """
        from pykonkeio.error import DeviceOffline

        prev_available = self.available
        try:
            await self._device.update(type="light")
        except DeviceOffline:
            if prev_available:
                _LOGGER.warning("Device is offline %s", self.entity_id)

    @property
    def should_poll(self) -> bool:
        """启用轮询更新。"""
        return True
