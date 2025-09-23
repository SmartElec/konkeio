"""Konke 集成常量定义

说明：
- 统一管理集成域名与常量，避免在各模块中硬编码。
- 与 manifest.json 中的 "domain" 保持一致。
"""

# 集成域名（需与 manifest.json 的 "domain" 保持一致）
DOMAIN = "konke"

# 示例：默认的状态刷新间隔（秒），如使用 DataUpdateCoordinator 可用到
DEFAULT_SCAN_INTERVAL = 30

# 配置字段常量（用于 Config Flow）
CONF_HOST = "host"
CONF_TOKEN = "token"