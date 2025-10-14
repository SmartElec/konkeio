"""Konke 数据协调器
负责：
- 定期从设备或云端拉取数据
- 将数据分发给各实体（实体可继承 CoordinatorEntity）

说明：
- 当设备需要周期性刷新状态时，建议采用 DataUpdateCoordinator 统一管理刷新逻辑。
- 在 Windows11 编码，最终在 Linux 环境运行兼容。
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any
from copy import deepcopy
import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed


_LOGGER = logging.getLogger(__name__)

class KonkeCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Konke 集成的数据协调器。
    - 接管统一轮询，避免多实体重复请求。
    - 将设备对象作为数据源，每次刷新后返回简要状态。
    """

    def __init__(self, hass: HomeAssistant, device: Any, name: str, update_interval_seconds: int) -> None:
        """初始化协调器。
        参数：
        - hass: Home Assistant 核心对象
        - device: pykonkeio 设备对象（共享给各平台实体）
        - name: 协调器名称
        - update_interval_seconds: 刷新间隔（秒）
        """
        self._device = device
        super().__init__(
            hass=hass,
            logger=_LOGGER,
            name=name,
            update_interval=timedelta(seconds=update_interval_seconds),
        )

    async def _async_update_data(self) -> dict[str, Any]:
        """执行一次数据刷新并返回简要状态。"""
        # 统一刷新设备状态（内部会刷新各子能力：light/switch/remote）
        try:
            await self._device.update()
            data: dict[str, Any] = {
                "online": getattr(self._device, "is_online", True),
                "mac": getattr(self._device, "mac", None),
            }
            # 捕获常见状态字段，作为实体读取的唯一真源
            for attr in ("status", "usb_status", "light_status", "brightness", "ct", "color"):
                if hasattr(self._device, attr):
                    val = getattr(self._device, attr)
                    # 列表/元组做浅拷贝，避免后续被设备对象突变影响
                    if isinstance(val, (list, tuple)):
                        data[attr] = list(val)
                    else:
                        data[attr] = val
            return data
        except Exception as exc:
            raise UpdateFailed(f"Konke device update failed: {exc}") from exc
