"""Konke 集成配置流程（Config Flow + Options Flow）
负责：
- 在“添加集成”时提供菜单：选择“自动发现”或“手动添加”。
- 自动发现：零输入，按本机网段（如 `192.168.x.0/24`）自动扫描并识别设备型号；若仅发现一个设备则直接创建，多设备则提供选择。
- 手动添加：通过 UI 引导输入 host、model；在表单阶段进行 IP 格式与设备连通性校验（不可达则阻止提交并提示错误）。
- 提供后续“配置”入口（Options Flow），用于调整非关键行为参数，保存后自动重载。

说明：
- model 字段用于确定底层设备类型，便于各平台（light/switch/remote）创建合适的实体与控制逻辑。
- 唯一 ID 使用 host，确保避免重复添加并保持稳定。
"""
from __future__ import annotations

from typing import Any
import asyncio
import ipaddress
import socket

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN, CONF_HOST, DEFAULT_SCAN_INTERVAL, MIN_SCAN_INTERVAL
from pykonkeio.manager import get_device
from pykonkeio.error import DeviceOffline
from pykonkeio.utils import logger

from .konke_searcher import AsyncKonkeSearcher

# 统一支持的设备型号（平台汇总，全部小写）
SUPPORTED_MODELS: list[str] = [
    # switch/outlet 平台优先尝试，避免默认走 light 导致误识别
    # 优先尝试 minik 系列，再尝试 k1，避免候选回退把 minik 识别成 k1
    "minik", "minik pro", "k1", "k2", "k2 pro", "mul", "micmul",
    # light 平台
    "klight", "kbulb", "k2_light",
]

# 模型到 update 类型的映射，用于更精准的探测
MODEL_UPDATE_TYPE: dict[str, str | None] = {
    "klight": "light",
    "kbulb": "light",
    "k2_light": "light",
    "k1": "relay",
    "k2": "relay",
    "k2 pro": "relay",
    "minik": "relay",
    "minik pro": "relay",
    "mul": "relay",
    "micmul": "relay",
}

def _normalize_model(model: str | None) -> str | None:
    """将设备自报型号或库内部型号统一到 SUPPORTED_MODELS 值。
    例如："smart plugin" -> "k1"；"k2 pro" 保持原样。
    """
    if not model:
        return None
    m = model.strip().lower()
    if m in ("smart plugin", "k1"):
        return "k1"
    if m in ("k2", "k2 pro"):
        return m
    if m in ("minik", "minik pro"):
        return m
    if m in ("mul",):
        return "mul"
    if m in ("micmul",):
        return "micmul"
    if m in ("klight",):
        return "klight"
    if m in ("kbulb",):
        return "kbulb"
    if m in ("k2_light",):
        return "k2_light"
    # 未知时返回 None，让上层使用尝试型号或进入确认
    return m if m in SUPPORTED_MODELS else None

def _infer_model_by_features(device: Any, candidate: str) -> str:
    """基于设备只读特征推断更准确的型号，并结合自报型号归一化。
    规则（按优先级）：
    - 排插：`status` 为列表或 `usb_status` 为列表/元组 -> mul/micmul（优先自报归一化）
    - 灯区分：
        - 若存在 `ct`（色温）-> kbulb（优先自报归一化）
        - 否则若存在 `color`（RGB）-> klight（优先自报归一化）
        - 否则若存在 `light_status` 且无 `brightness` -> k2_light
    - K2（带功耗）：存在 `get_power` 方法 -> k2/k2 pro（优先自报归一化）
    - 单口插座区分：
        - 若存在标量 `usb_status`（且不是列表）-> k1（优先自报归一化）
        - 否则优先自报为 minik/minik pro；若缺失则回退候选型号
    - 其它：优先用自报型号归一化，否则回退候选型号
    """
    real_attr = getattr(device, "model", None)
    normalized = _normalize_model(real_attr)

    status = getattr(device, "status", None)
    usb_status = getattr(device, "usb_status", None)
    brightness = getattr(device, "brightness", None)
    light_status = getattr(device, "light_status", None)
    ct = getattr(device, "ct", None)
    color = getattr(device, "color", None)
    supports_ir = bool(getattr(device, "is_support_ir", False))
    supports_rf = bool(getattr(device, "is_support_rf", False))
    usb_count = int(getattr(device, "usb_count", 0) or 0)
    socket_count = int(getattr(device, "socket_count", 0) or 0)
    has_usb_methods = any(
        hasattr(device, name) for name in ("turn_on_usb", "turn_off_usb")
    )

    # Power strip detection: prefer micmul if USB ports present
    if isinstance(status, (list, tuple)) or isinstance(usb_status, (list, tuple)) or socket_count > 1:
        if normalized in ("mul", "micmul"):
            return normalized
        return "micmul" if (usb_count > 0 or isinstance(usb_status, (list, tuple))) else "mul"

    # Light detection: prefer explicit capabilities
    if ct is not None:
        if normalized == "kbulb":
            return normalized
        return "kbulb"
    if color is not None:
        if normalized == "klight":
            return normalized
        return "klight"

    # K2 light (no brightness)
    if light_status is not None and brightness is None:
        return "k2_light"

    # Remote capability (IR/RF) implies Pro variants or K2 family
    if supports_ir or supports_rf:
        # K2 typically exposes power reading
        if hasattr(device, "get_power"):
            if normalized in ("k2", "k2 pro"):
                return normalized
            return "k2"
        # Otherwise prefer MiniK Pro when device reports or fallback
        if normalized == "minik pro":
            return normalized
        return "minik pro"

    # K2 (power reading capability)
    if hasattr(device, "get_power"):
        if normalized in ("k2", "k2 pro"):
            return normalized
        return "k2"

    # Single outlet classification
    # k1: explicit USB capability via attribute/methods/count
    if (
        hasattr(device, "usb_status")
        or (usb_status is not None and not isinstance(usb_status, (list, tuple)))
        or has_usb_methods
        or usb_count > 0
    ):
        if normalized == "k1":
            return normalized
        return "k1"

    # minik/minik pro: no USB capability on single outlet
    if normalized in ("minik", "minik pro"):
        return normalized
    # 如果候选是 k1 但缺乏 USB 能力，回退为 minik，以避免误判
    if candidate == "k1":
        return "minik"

    # Fallback to normalized or candidate
    return normalized or candidate

def _candidate_models_by_features(device: Any, candidate: str) -> list[str]:
    """根据设备能力返回候选型号列表，首项为首选。
    用于在低置信度时为同一 IP 提供多模型候选，交由用户确认。
    """
    normalized = _normalize_model(getattr(device, "model", None))

    status = getattr(device, "status", None)
    usb_status = getattr(device, "usb_status", None)
    brightness = getattr(device, "brightness", None)
    light_status = getattr(device, "light_status", None)
    ct = getattr(device, "ct", None)
    color = getattr(device, "color", None)
    supports_ir = bool(getattr(device, "is_support_ir", False))
    supports_rf = bool(getattr(device, "is_support_rf", False))
    usb_count = int(getattr(device, "usb_count", 0) or 0)
    has_usb_methods = any(
        hasattr(device, name) for name in ("turn_on_usb", "turn_off_usb")
    )

    # Lights
    if ct is not None:
        return ["kbulb"]
    if color is not None:
        return ["klight"]
    if light_status is not None and brightness is None:
        return ["k2_light"]
    # If only brightness present, offer both klight and kbulb as ambiguous
    if brightness is not None:
        return ["klight", "kbulb"]

    # Power strip
    if isinstance(status, (list, tuple)) or isinstance(usb_status, (list, tuple)) or int(getattr(device, "socket_count", 0) or 0) > 1:
        usb_count = int(getattr(device, "usb_count", 0) or 0)
        if normalized in ("mul", "micmul"):
            return [normalized]
        return ["micmul"] if (usb_count > 0 or isinstance(usb_status, (list, tuple))) else ["mul"]

    # Remote-capable outlets
    if supports_ir or supports_rf:
        if hasattr(device, "get_power"):
            return [normalized] if normalized in ("k2", "k2 pro") else ["k2"]
        return ["minik pro"]

    # K2 (power reading capability)
    if hasattr(device, "get_power"):
        return [normalized] if normalized in ("k2", "k2 pro") else ["k2"]

    # Single outlet classification
    if (
        (usb_status is not None and not isinstance(usb_status, (list, tuple)))
        or has_usb_methods
        or usb_count > 0
    ):
        return ["k1"]

    if normalized in ("minik", "minik pro"):
        return [normalized]

    # Single outlet without USB capability: default to minik
    if candidate in ("k1", "minik", "minik pro"):
        return ["minik"]

    return [normalized or candidate]

# 手动添加设备的输入表单
MANUAL_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Required("model"): vol.In(SUPPORTED_MODELS),
        vol.Optional("name", default="konke"): str,
    }
)

# 发现确认步骤的输入表单（不包含 host，host 由已发现的设备确定）
CONFIRM_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Optional("name", default="konke"): str,
        vol.Required("model"): vol.In(SUPPORTED_MODELS),
    }
)

# 发现结果选择表单（运行时生成）
def build_discover_pick_schema(candidates: dict[str, str]) -> vol.Schema:
    return vol.Schema({vol.Required("pick"): vol.In(candidates)})


def _guess_subnet_cidr() -> str:
    """基于本机出网 IP 猜测子网，优先选择 /24 以控制扫描成本。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            local_ip = s.getsockname()[0]
    except Exception:
        # 回退常见私网网段
        return "192.168.1.0/24"

    if local_ip.startswith("192.168."):
        octets = local_ip.split(".")
        return f"192.168.{octets[2]}.0/24"
    if local_ip.startswith("10."):
        octets = local_ip.split(".")
        return f"{octets[0]}.{octets[1]}.{octets[2]}.0/24"
    # 172.16.0.0 - 172.31.255.255
    try:
        parts = local_ip.split(".")
        second = int(parts[1])
        if local_ip.startswith("172.") and 16 <= second <= 31:
            return f"172.{second}.{parts[2]}.0/24"
    except Exception:
        pass
    return "192.168.1.0/24"

# Options Flow 的输入表单（示例：可扩展更多可调项）
# 说明：scan_interval 设下限，避免间隔小于一轮 update() 的最坏耗时（K2 约 9 秒），
# 造成请求追尾、丢包，进而表现为实体频繁“不可用”和状态抖动。
OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Optional("scan_interval", default=DEFAULT_SCAN_INTERVAL): vol.All(
            vol.Coerce(int), vol.Range(min=MIN_SCAN_INTERVAL, max=600)
        ),
    }
)


class KonkeConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Konke 集成的配置流程类。
    说明：
    - Config Entries 需要在 manifest.json 中设置 config_flow: true
    - 此类定义了各个步骤（async_step_xxx）以收集用户输入数据
    """

    VERSION = 1
    MINOR_VERSION = 0
    
    _logger = logger()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """首次步骤：提供“手动添加”或“自动发现”的菜单。"""
        return self.async_show_menu(step_id="user", menu_options=["manual", "discover"])

    async def async_step_manual(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """手动添加设备：与原有流程一致。"""
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST]
            model = user_input["model"].lower()
            # 默认名称改为“型号-IP最后一段”
            last_octet = host.split(".")[-1] if "." in host else host
            name = user_input.get("name") or f"{model}-{last_octet}"

            try:
                ipaddress.ip_address(host)
            except ValueError:
                errors["host"] = "invalid_host"

            if not errors:
                try:
                    device = get_device(host, model)
                    await device.update()
                except DeviceOffline:
                    errors["base"] = "cannot_connect"
                except Exception:  # noqa: BLE001
                    errors["base"] = "cannot_connect"

            if errors:
                return self.async_show_form(
                    step_id="manual",
                    data_schema=self.add_suggested_values_to_schema(MANUAL_SCHEMA, user_input),
                    errors=errors,
                )

            await self.async_set_unique_id(host)
            self._abort_if_unique_id_configured()

            data = {
                CONF_HOST: host,
                "model": model,
                "scan_interval": DEFAULT_SCAN_INTERVAL,
            }
            return self.async_create_entry(title=name, data=data)

        return self.async_show_form(step_id="manual", data_schema=MANUAL_SCHEMA, errors={})
        
    async def _search_devices(self) -> list:
        """搜索设备并返回IP列表"""
        try:
            # 初始化搜索器
            searcher = AsyncKonkeSearcher()
            
            # 定义要搜索的网段（根据你的网络环境调整）
            subnets = [
                '255.255.255.255',  # 全局广播
                '192.168.1.255',    # 常见网段1
                '192.168.3.255',    # 常见网段2
                '10.0.0.255'        # 常见网段3
            ]
            
            # 执行搜索，设置合理的超时和重试次数
            hosts = await searcher.search(
                ips=subnets,
                retry=2,        # 重试3次
                timeout=2      # 总超时10秒
            )
            
            return hosts
            
        except Exception as e:
            # 记录错误日志
            self._logger.error(f"设备搜索失败: {str(e)}")
            return []


    async def async_step_discover(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """自动发现：无需输入，自动根据本机网段扫描并识别设备型号。"""
        # 自动猜测子网 CIDR
        #subnet_cidr = _guess_subnet_cidr()
        #network = ipaddress.ip_network(subnet_cidr, strict=False)

        # 扫描实现：针对每个 IP 逐个尝试各型号，首个成功即判定发现
        # hosts = [str(ip) for ip in network.hosts()]
        hosts = await self._search_devices()
        # 限制最大扫描数量以避免过慢
        max_hosts = 1024
        if len(hosts) > max_hosts:
            hosts = hosts[:max_hosts]

        discovered: list[tuple[str, str]] = []
        sem = asyncio.Semaphore(32)

        async def probe_ip(ip: str) -> None:
            async with sem:
                for model in SUPPORTED_MODELS:
                    try:
                        device = get_device(ip, model)
                        update_type = MODEL_UPDATE_TYPE.get(model)
                        if update_type:
                            await device.update(type=update_type)
                        else:
                            await device.update()
                        # 基于设备特征和自报型号生成候选列表，低置信度时为同一 IP 提供多候选
                        candidates = _candidate_models_by_features(device, model)
                        for m in candidates:
                            discovered.append((ip, m))
                        return
                    except DeviceOffline:
                        # 设备离线或不是该型号，继续尝试下一个型号
                        continue
                    except Exception:
                        continue

        await asyncio.gather(*(probe_ip(h) for h in hosts))

        if not discovered:
            # 无结果时回退到手动添加
            return self.async_show_menu(step_id="user", menu_options=["manual", "discover"])

        # 构建选择表单（仅添加一个；可重复运行进行多设备添加）
        candidates = {f"{ip}|{model}": f"{ip} ({model})" for ip, model in discovered}
        self._discover_candidates = candidates  # 缓存供下步使用

        # 若仅发现一个设备，进入确认表单，允许用户编辑名称与型号
        if len(candidates) == 1:
            only_key = next(iter(candidates))
            ip, model = only_key.split("|", 1)
            self._confirm_ip = ip
            self._confirm_model = model
            last_octet = ip.split(".")[-1] if "." in ip else ip
            suggested = {CONF_HOST: ip, "name": f"{model}-{last_octet}", "model": model}
            return self.async_show_form(
                step_id="discover_confirm",
                data_schema=self.add_suggested_values_to_schema(CONFIRM_SCHEMA, suggested),
                errors={},
                description_placeholders={"host": ip},
            )

        return self.async_show_form(step_id="discover_pick", data_schema=build_discover_pick_schema(candidates), errors={})

    async def async_step_discover_pick(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """从发现结果中选择一个设备，并进入确认表单。"""
        assert hasattr(self, "_discover_candidates")
        if not user_input:
            return self.async_show_form(
                step_id="discover_pick",
                data_schema=build_discover_pick_schema(self._discover_candidates),
                errors={},
            )
        pick = user_input["pick"]
        ip, model = pick.split("|", 1)
        self._confirm_ip = ip
        self._confirm_model = model
        last_octet = ip.split(".")[-1] if "." in ip else ip
        suggested = {CONF_HOST: ip, "name": f"{model}-{last_octet}", "model": model}
        return self.async_show_form(
            step_id="discover_confirm",
            data_schema=self.add_suggested_values_to_schema(CONFIRM_SCHEMA, suggested),
            errors={},
            description_placeholders={"host": ip},
        )

    async def async_step_discover_confirm(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """确认并编辑已发现设备的信息后再创建配置条目。"""
        assert hasattr(self, "_confirm_ip")
        original_ip: str = self._confirm_ip
        default_model: str = getattr(self, "_confirm_model", SUPPORTED_MODELS[0])

        if user_input is None:
            last_octet = original_ip.split(".")[-1] if "." in original_ip else original_ip
            suggested = {CONF_HOST: original_ip, "name": f"{default_model}-{last_octet}", "model": default_model}
            return self.async_show_form(
                step_id="discover_confirm",
                data_schema=self.add_suggested_values_to_schema(CONFIRM_SCHEMA, suggested),
                errors={},
                description_placeholders={"host": original_ip},
            )

        errors: dict[str, str] = {}
        # 校验 host 格式
        host = user_input[CONF_HOST]
        try:
            ipaddress.ip_address(host)
        except ValueError:
            errors[CONF_HOST] = "invalid_host"

        model = user_input["model"].lower()
        last_octet = host.split(".")[-1] if "." in host else host
        name = user_input.get("name") or f"{model}-{last_octet}"

        if not errors:
            try:
                device = get_device(host, model)
                await device.update()
            except DeviceOffline:
                errors["base"] = "cannot_connect"
            except Exception:
                errors["base"] = "cannot_connect"

        if errors:
            return self.async_show_form(
                step_id="discover_confirm",
                data_schema=self.add_suggested_values_to_schema(CONFIRM_SCHEMA, user_input),
                errors=errors,
                description_placeholders={"host": host},
            )

        await self.async_set_unique_id(host)
        self._abort_if_unique_id_configured()

        data = {
            CONF_HOST: host,
            "model": model,
            "scan_interval": DEFAULT_SCAN_INTERVAL,
        }
        return self.async_create_entry(title=name, data=data)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> config_entries.OptionsFlow:
        """提供 Options Flow（配置项流程）。
        说明：
        - 返回 OptionsFlowWithReload，可在用户保存选项后自动重载集成。
        - 新版本 OptionsFlow 已内置 self.config_entry 属性，直接使用即可。
        """
        return KonkeOptionsFlowWithReload()

class KonkeOptionsFlowWithReload(config_entries.OptionsFlowWithReload):
    """Konke 集成的 Options Flow（变更后自动重载）。
    说明：
    - 使用 OptionsFlowWithReload：保存选项后自动重载集成。
    - 若你更希望手动控制重载，可改为继承 OptionsFlow，并在 __init__.py 注册监听器。
    """

    def __init__(self) -> None:
        """初始化 Options Flow（此处不需要传入 config_entry）。"""
        self._options_cache: dict[str, Any] = {}

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Options Flow 的首个步骤。
        实现逻辑：
        1. 初次展示时，表单建议值来自 config_entry.options 或 config_entry.data。
        2. 保存时，为避免 data/options 重复，演示直接更新 config_entry.data，让 options 为空。
        """
        if user_input is not None:
            # 写入 options：只保存可调项，数据来源统一为 options
            options = {
                "scan_interval": int(user_input.get("scan_interval", DEFAULT_SCAN_INTERVAL)),
            }
            return self.async_create_entry(title="", data=options)

        # 建议值优先使用 options，其次使用 data
        suggested = {
            "scan_interval": self.config_entry.options.get(
                "scan_interval",
                self.config_entry.data.get("scan_interval", DEFAULT_SCAN_INTERVAL),
            ),
        }
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(OPTIONS_SCHEMA, suggested),
        )