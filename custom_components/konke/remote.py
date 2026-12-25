"""Konke 遥控器平台（基于 Config Entry）
实现要点：
- 依据设备能力自动创建 IR/RF 两个 Remote 实体（若设备支持）
- 复用入口共享的设备与 DataUpdateCoordinator 统一刷新
- 发送/学习命令后请求协调器刷新，保持状态一致
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Iterable

from homeassistant.components.remote import RemoteEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, get_device_ip

_LOGGER = logging.getLogger(__name__)

TYPE_IR = "ir"
TYPE_RF = "rf"
DEFAULT_TIMEOUT = 10


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """基于 Config Entry 加载遥控器实体。
    实现逻辑：
    1. 读取 host/model，并从入口数据复用设备与协调器；
    2. 为 IR/RF 分别计算并“持久化一次”的唯一ID（优先使用 MAC；若无则回退入口标题/host）；
    3. 创建实体时使用持久化的唯一ID，确保重载后 unique_id 不变，避免重复实体。
    """
    data = hass.data[DOMAIN][entry.entry_id]
    host: str = data.get("host")
    model: str = (entry.data.get("model") or "").lower()
    name: str = entry.title or host
    device = data.get("device")
    coordinator = data.get("coordinator")

    if device is None or coordinator is None:
        raise ConfigEntryNotReady("Konke shared device/coordinator not ready")

    # 计算并持久化 IR/RF 的唯一ID（优先 MAC，否则回退入口标题/host）
    base_id = getattr(device, "mac", None) or name
    new_data = dict(entry.data)
    changed = False

    # 能力判定：已持久化过 uid 就代表该设备确实支持对应能力。
    # 原因：pykonkeio 的 K2.turn_off_usb() 会把 ir_module/rf_module 误置为 False，
    # 若只信实时标记，关过一次 USB 口后重载集成，遥控实体就会凭空消失。
    support_ir = bool(getattr(device, "is_support_ir", False)) or "uid_remote_ir" in new_data
    support_rf = bool(getattr(device, "is_support_rf", False)) or "uid_remote_rf" in new_data

    if support_ir and "uid_remote_ir" not in new_data:
        new_data["uid_remote_ir"] = f"{base_id}:IR"
        changed = True
    if support_rf and "uid_remote_rf" not in new_data:
        new_data["uid_remote_rf"] = f"{base_id}:RF"
        changed = True

    if changed:
        # 只在首次生成时写入，后续保持不变，确保稳定
        hass.config_entries.async_update_entry(entry, data=new_data, options=entry.options)

    entities: list[RemoteEntity] = []
    if support_ir:
        uid_ir = new_data.get("uid_remote_ir") or f"{base_id}:IR"
        entities.append(KonkeRemote(coordinator, device, f"{name} IR", TYPE_IR, uid_ir))
    if support_rf:
        uid_rf = new_data.get("uid_remote_rf") or f"{base_id}:RF"
        entities.append(KonkeRemote(coordinator, device, f"{name} RF", TYPE_RF, uid_rf))

    # --- 不为不支持 IR/RF 的设备创建占位实体，避免灯泡等设备出现多余遥控实体 ---
    if not entities:
        _LOGGER.debug("Device %s (model=%s) has no IR/RF capability, skip remote platform", host, model)
        return

    async_add_entities(entities)
    # 刷新由 DataUpdateCoordinator 接管，无需设备级/系统轮询


class KonkeRemote(CoordinatorEntity, RemoteEntity):
    """Konke IR/RF 遥控器实体。

    说明：
    - 一个物理设备（如 K2/MiniK Pro）可能同时支持 IR 与 RF，本类用 type 区分一个实体代表何种能力。
    - 通过实现 async_send_command/async_learn_command，配合 Home Assistant 内置服务调用。
    - 本类的 unique_id 采用“在加载时持久化一次”的策略，由 async_setup_entry 计算并传入，后续不再改变，确保不会出现重复实体。
    """

    def __init__(self, coordinator, device: Any, name: str, remote_type: str, uid: str) -> None:
        """初始化实体。
        参数：
        - device: pykonkeio 设备实例
        - name: 实体显示名称
        - remote_type: "ir" 或 "rf"
        - uid: 持久化唯一ID（如 "AA:BB:CC:DD:EE:FF:IR" 或 "192.168.1.50:RF"），由 async_setup_entry 决定
        行为说明：
        - 将唯一ID固定到 _uid，避免后续因设备属性刷新/MAC 获取变化导致唯一ID改变。
        - 将能力标记固定到 _supported：不随 device.is_support_ir/rf 的瞬时变化而改变，
          否则关一次 USB 口就会让遥控实体变“不可用”。
        """
        super().__init__(coordinator)
        self._name = name
        self._device = device
        self._type = remote_type
        self._uid = uid
        self._state = False
        self._supported = True

    # -------------------- 标识与可用性 --------------------
    @property
    def unique_id(self) -> str:
        """返回唯一 ID（固定为持久化 uid）。"""
        return self._uid

    @property
    def device_info(self) -> dict[str, Any]:
        """设备信息：将 IR/RF 实体归属同一物理设备并展示信息。
        - identifiers 采用 (DOMAIN, uid_base)，其中 uid_base 为去掉末尾 ":IR"/":RF" 的基准。
        - name 采用不带 IR/RF 后缀的设备名，避免设备页显示重复后缀。
        """
        uid_base = self._uid.rsplit(":", 1)[0]
        mac = getattr(self._device, "mac", None)
        id_base = mac or uid_base
        name_base = (
            self._name.rsplit(" ", 1)[0]
            if self._name.endswith((" IR", " RF"))
            else self._name
        )
        return {
            "identifiers": {(DOMAIN, id_base)},
            "manufacturer": "Konke",
            "model": getattr(self._device, "model", None),
            "name": name_base,
            **({"connections": {("mac", mac)}} if mac else {}),
        }

    @property
    def name(self) -> str:
        return self._name

    @property
    def should_poll(self) -> bool:
        return False

    @property
    def available(self) -> bool:
        """可用性 = 协调器健康度 + 创建时确定的设备能力。
        注意：不再实时读 device.is_support_ir / is_support_rf —— pykonkeio 的
        K2.turn_off_usb() 会把这两个标记清零，导致关掉 USB 口后遥控实体立刻
        变成“不可用”，直到下一次重连才恢复。
        """
        return self.coordinator.available and self._supported

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """附加属性：暴露设备当前 IP，方便在实体属性里直接查看。"""
        return {"ip": get_device_ip(self._device, self.coordinator.data)}

    @property
    def is_on(self) -> bool:
        """是否开启：遥控器实体以设备在线与否表示。"""
        data = self.coordinator.data or {}
        val = data.get("online")
        if isinstance(val, bool):
            return val
        return getattr(self._device, "is_online", False)

    # -------------------- 状态刷新 --------------------
    async def async_update(self) -> None:
        """由协调器统一刷新，无需实体主动更新。"""
        return

    # -------------------- 发送命令 --------------------
    async def async_send_command(self, command: Iterable[str], **kwargs: Any) -> None:
        """发送命令到设备。
        参数：
        - command: 命令名称列表。此集成采用“槽位编号”字符串（如 "1001"），同时支持 "IR_1001"/"RF_1001" 格式。
        - kwargs: 可能包含 num_repeats/delay_secs 等（由 HA 标准服务传入）。
        实现逻辑：
        1. 针对每个命令项解析出槽位编号（若带类型前缀且与本实体不符，将忽略并告警）。
        2. 根据实体类型调用设备发射接口（ir_emit / rf_emit）。
        3. 发射完成后请求一次协调器刷新。
        """
        num_repeats_raw = kwargs.get("num_repeats", 1)
        num_repeats = int(num_repeats_raw or 1)
        delay_raw = kwargs.get("delay_secs", 0.4)
        delay = float(delay_raw or 0.4)

        # 设备离线则直接跳过，避免误判（以协调器为准，兼容短暂丢包的容忍期）
        data = self.coordinator.data or {}
        online = data.get("online")
        if not isinstance(online, bool):
            online = bool(getattr(self._device, "is_online", False))
        if not online:
            _LOGGER.warning("Device offline, skip sending command for %s", self.entity_id)
            return

        for _ in range(max(1, num_repeats)):
            for item in command:
                parsed = self._parse_command_item(item)
                if not parsed:
                    _LOGGER.warning("Illegal command format: %s", item)
                    continue
                ctype, slot = parsed
                if ctype and ctype != self._type:
                    _LOGGER.warning("Command type mismatch for %s: %s", self.entity_id, item)
                    continue
                # 发射命令，捕获离线异常并避免误判
                from pykonkeio.error import DeviceOffline
                try:
                    await self._emit(slot)
                except DeviceOffline:
                    _LOGGER.warning("Emit failed (device offline) for %s slot %s", self.entity_id, slot)
                    continue
                await asyncio.sleep(delay)

        await self.coordinator.async_request_refresh()

    # -------------------- 学习命令 --------------------
    async def async_learn_command(self, **kwargs: Any) -> None:
        """进入学习模式学习命令。
        参数（与内置服务 remote.learn_command 对齐）：
        - command: 期望学习的命令名称列表。此集成约定填写“槽位编号”的字符串（如 "1001"）。
        - command_type: 可选，若提供且与实体类型不符则直接报错；通常无需提供，由选择实体决定类型。
        - timeout: 可选，学习超时时间秒，默认 10。
        实现逻辑：
        1. 解析 command 列表为槽位整数；
        2. 依次调用设备学习接口（ir_learn / rf_learn）；
        3. 学习完成后请求一次协调器刷新。
        """
        commands: Iterable[str] | None = kwargs.get("command")
        command_type: str | None = kwargs.get("command_type")
        timeout_raw = kwargs.get("timeout", DEFAULT_TIMEOUT)
        timeout: int = int(timeout_raw or DEFAULT_TIMEOUT)

        if command_type and command_type.lower() != self._type:
            raise ValueError(f"command_type {command_type} mismatched with entity type {self._type}")

        if not commands:
            _LOGGER.warning("No command given for learn_command")
            return

        for item in commands:
            parsed = self._parse_command_item(item)
            if not parsed:
                _LOGGER.warning("Illegal command for learning: %s", item)
                continue
            ctype, slot = parsed
            if ctype and ctype != self._type:
                _LOGGER.warning("Command type mismatch for learning: %s", item)
                continue
            ok = await self._learn(slot, timeout)
            if not ok:
                _LOGGER.warning("Learn command failed on slot %s", slot)

        await self.coordinator.async_request_refresh()

    # -------------------- 工具方法 --------------------
    def _parse_command_item(self, item: str) -> tuple[str | None, int] | None:
        """解析命令项，返回 (ctype, slot)。
        支持格式：
        - "1001" -> (None, 1001)
        - "IR_1001" / "RF_1001"（大小写不敏感）-> ("ir"/"rf", 1001)
        """
        try:
            if "_" in item:
                ctype, slot = item.split("_", 1)
                return ctype.lower(), int(slot)
            return None, int(item)
        except Exception:  # noqa: BLE001
            return None

    async def _ensure_capability(self) -> None:
        """修复能力标记被误清零的问题。

        pykonkeio 的 K2.turn_off_usb() 里会把 ir_module / rf_module 置为 False，
        而 ir_emit()/rf_emit() 内部又以 is_support_ir/rf 作为开关 —— 也就是说
        关掉 USB 口之后，遥控就成了“静默失效”（不报错、也不发码）。
        fetch_info() 会从库内缓存重新推导这两个标记，代价极低，这里在发射/学习前兜底。
        """
        attr = "is_support_ir" if self._type == TYPE_IR else "is_support_rf"
        if self._supported and not getattr(self._device, attr, False):
            try:
                await self._device.fetch_info()
            except Exception:  # noqa: BLE001 - 兜底失败不阻断主流程
                pass

    async def _emit(self, slot: int) -> bool:
        """根据实体类型发射一次命令。"""
        await self._ensure_capability()
        if self._type == TYPE_IR:
            return await self._device.ir_emit(slot)
        if self._type == TYPE_RF:
            return await self._device.rf_emit(slot)
        return False

    async def _learn(self, slot: int, timeout: int) -> bool:
        """根据实体类型学习一次命令。"""
        await self._ensure_capability()
        if self._type == TYPE_IR:
            return await self._device.ir_learn(slot, timeout=timeout)
        if self._type == TYPE_RF:
            return await self._device.rf_learn(slot, timeout=timeout)
        return False
