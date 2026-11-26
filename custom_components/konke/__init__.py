"""Konke 集成入口（基于 Config Entry）
负责：
- 在 UI 配置完成后，按平台（light/switch/remote）加载实体
- 在集成卸载时，卸载各平台并清理数据
- 响应配置项变更（Options Flow），进行自动重载或自定义处理
"""
from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import DEFAULT_SCAN_INTERVAL, DOMAIN, MIN_SCAN_INTERVAL
from .coordinator import KonkeCoordinator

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
    # 保存运行时数据供平台使用
    host = entry.data.get("host")
    model = (entry.data.get("model") or "").lower()
    # 优先使用 options 中的 scan_interval，其次回退到 data，最后使用默认值
    # 同时做下限保护：历史条目里可能存着 10 秒甚至更小的间隔，
    # 而 K2 一轮 update() 最坏要 9 秒左右，间隔过小会造成请求追尾、丢包和状态抖动。
    raw_interval = entry.options.get("scan_interval", entry.data.get("scan_interval", DEFAULT_SCAN_INTERVAL))
    try:
        scan_interval = int(raw_interval)
    except (TypeError, ValueError):
        scan_interval = DEFAULT_SCAN_INTERVAL
    if scan_interval < MIN_SCAN_INTERVAL:
        scan_interval = MIN_SCAN_INTERVAL

    # 统一创建设备对象
    from pykonkeio.manager import get_device
    device = get_device(host, model)

    # 创建协调器
    coordinator = KonkeCoordinator(hass, device, name=entry.title or host, update_interval_seconds=scan_interval)

    # ------------------------------------------------------------------
    # 首轮刷新放到后台，**不要** await。
    #
    # 原实现用 async_config_entry_first_refresh()：它会阻塞条目加载直到拿到数据，
    # 失败还抛 ConfigEntryNotReady 让 HA 反复重试。只要有插座离线，HA 启动就会卡在
    # 这个条目上，前端一直显示「正在启动 Home Assistant。部分功能暂不可用」。
    # 耗时量级：K2 一轮 update() 要连查 relay/usb/light 三个通道，UDP 超时 1s×3 次，
    # 离线设备约 9 秒；后续加固还加了一次心跳复核（约 2 秒）。多台设备离线时串行叠加。
    #
    # 改为后台任务：实体立即建立（此时 available=False，显示为不可用），
    # 协调器按 scan_interval 自行重试，设备上线后自动恢复，不拖累 HA 启动。
    # 注意用 entry.async_create_background_task：它绑定条目，卸载/停止时会被取消。
    # ------------------------------------------------------------------
    entry.async_create_background_task(
        hass,
        coordinator.async_refresh(),
        f"konke initial refresh {host}",
    )

    hass.data[DOMAIN][entry.entry_id] = {
        "host": host,
        "model": model,
        "scan_interval": scan_interval,
        "device": device,
        "coordinator": coordinator,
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
