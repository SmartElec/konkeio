"""Konke 集成入口（基于 Config Entry）
负责：
- 在 UI 配置完成后，按平台（light/switch/remote）加载实体
- 在集成卸载时，卸载各平台并清理数据
- 响应配置项变更（Options Flow），进行自动重载或自定义处理

注意：
- 代码在 Windows 上编写，但最终运行在 Linux（Ubuntu/Debian）环境下兼容。
"""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DOMAIN

# 声明本集成涉及的平台
PLATFORMS: list[str] = ["light", "switch", "remote"]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """旧式 YAML 配置入口（通常无需实现）。
    说明：
    - 采用 Config Entries 后，一般不再通过 YAML 配置。
    - 此函数返回 True，表示 Home Assistant 可继续启动。
    """
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """基于 Config Entry 的集成加载入口。
    参数：
    - hass: Home Assistant 核心对象
    - entry: 此集成的配置条目对象（包含用户在配置流程中输入的数据）

    实现逻辑：
    1. 初始化并保存与该 entry 关联的运行时数据（如 API 客户端、coordinator）。
    2. 按平台列表（PLATFORMS）转发加载请求，创建相应的实体。
    3. 如需监听 options 变更，可注册监听器实现自动重载或定制处理。
    """
    hass.data.setdefault(DOMAIN, {})
    # 示例：将 entry.data 中的数据保存以供平台文件读取
    hass.data[DOMAIN][entry.entry_id] = {
        "host": entry.data.get("host"),
        "token": entry.data.get("token"),
        # 如果你有 API 客户端或 DataUpdateCoordinator，可在此初始化并保存
        # "api": api_client,
        # "coordinator": coordinator,
    }

    # 自动重载方式（当 options 变更时触发）：与 OptionsFlowWithReload 二选一即可
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    # 转发加载平台（light/switch/remote）
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """卸载集成入口（在用户移除或禁用集成时调用）。
    参数：
    - hass: Home Assistant 核心对象
    - entry: 此集成的配置条目对象

    实现逻辑：
    1. 卸载各平台实体。
    2. 清理保存的运行时数据（如 API 客户端、coordinator）。
    """
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unload_ok


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """配置项（Options）更新监听器。
    说明：
    - 当用户在“配置”对话框中修改选项并保存后触发。
    - 最常见处理是重载该配置条目，以便新选项生效。
    """
    await hass.config_entries.async_reload(entry.entry_id)