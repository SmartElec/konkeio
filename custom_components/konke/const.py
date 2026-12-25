"""Konke 集成常量定义

说明：
- 统一管理集成域名与常量，避免在各模块中硬编码。
- 与 manifest.json 中的 "domain" 保持一致。
"""

from typing import Any

# 集成域名（需与 manifest.json 的 "domain" 保持一致）
DOMAIN = "konke"

# 默认的状态刷新间隔（秒）
# 说明：
# - pykonkeio 单次请求超时为 1 秒、重试 2 次（最坏约 3 秒）；
#   K2/K2 Pro 这类设备一次 update() 要连发 relay/usb/light 三个请求，
#   最坏耗时可接近 9 秒。间隔过短会导致轮询请求互相追尾，丢包率明显上升。
DEFAULT_SCAN_INTERVAL = 30

# 允许的最小刷新间隔（秒），用于修正历史配置里过小的 scan_interval
MIN_SCAN_INTERVAL = 15

# 连续失败多少次才把实体标记为“不可用”
# 说明：Konke 设备走 Wi-Fi + UDP，单包丢失很常见。若 1 次失败就置为不可用，
# 实体会在“可用/不可用”之间反复横跳。这里做失败容忍（滞回）。
MAX_CONSECUTIVE_FAILURES = 3

# 配置字段常量（用于 Config Flow）
CONF_HOST = "host"


def get_device_ip(device: Any, data: dict[str, Any] | None = None) -> str | None:
    """返回设备当前 IP。

    优先使用协调器快照里的 ip（每次刷新同步设备对象），
    快照还没有数据时回退读取底层设备对象自身的 ip 属性。
    """
    if isinstance(data, dict):
        ip = data.get("ip")
        if ip:
            return str(ip)
    ip = getattr(device, "ip", None)
    return str(ip) if ip else None
