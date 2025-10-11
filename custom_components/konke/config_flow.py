"""Konke 集成配置流程（Config Flow + Options Flow）
负责：
- 在“添加集成”时通过 UI 引导用户输入设备连接信息（host、token、model）
- 提供后续“配置”入口（Options Flow），用于调整非关键行为参数，并自动重载

说明：
- model 字段用于确定底层设备类型，便于各平台（light/switch/remote）创建合适的实体与控制逻辑。
- 在表单阶段进行 IP 格式与设备连通性校验，不可达则阻止提交并提示错误。
"""
from __future__ import annotations

from typing import Any
import ipaddress

import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult

from .const import DOMAIN, CONF_HOST, CONF_TOKEN
from pykonkeio.manager import get_device
from pykonkeio.error import DeviceOffline

# 统一支持的设备型号（根据老版本平台汇总，全部小写）
SUPPORTED_MODELS: list[str] = [
    # light 平台
    "klight", "kbulb", "k2_light",
    # switch/outlet 平台
    "k1", "k2", "k2 pro", "minik", "minik pro", "mul", "micmul",
]

# 配置流程的“用户步骤”输入表单
USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_HOST): str,
        vol.Optional(CONF_TOKEN, default=""): str,
        vol.Required("model"): vol.In(SUPPORTED_MODELS),
        vol.Optional("name", default="konke"): str,
    }
)

# Options Flow 的输入表单（示例：可扩展更多可调项）
OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Optional("scan_interval", default=30): int,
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

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """用户触发的首次配置步骤。
        实现逻辑：
        1. 若用户提交了数据，先进行 IP 格式校验与设备连通性验证；不可达则阻止提交并在表单提示错误。
        2. 校验通过后创建 config entry（保存到 entry.data）。
        3. 若尚未提交，则展示表单。
        4. 使用 host 作为唯一 ID，避免重复添加。
        """
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST]
            model = user_input["model"].lower()
            name = user_input.get("name") or host

            # 1) 基本 IP 格式校验（阻止明显错误的主机地址）
            try:
                ipaddress.ip_address(host)
            except ValueError:
                errors["host"] = "invalid_host"

            # 2) 连通性校验：尝试创建设备并主动更新一次
            if not errors:
                try:
                    device = get_device(host, model)
                    # 尝试与设备通信；若不可达或拒绝，抛出异常并阻止提交
                    await device.update()
                except DeviceOffline:
                    errors["base"] = "cannot_connect"
                except Exception:  # noqa: BLE001
                    errors["base"] = "cannot_connect"

            if errors:
                # 带建议值重新展示表单，阻止创建条目
                return self.async_show_form(
                    step_id="user",
                    data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, user_input),
                    errors=errors,
                )

            # 3) 校验通过：创建配置条目
            # 唯一 ID 使用 host（如设备唯一性不够，后续可扩展为 MAC）
            await self.async_set_unique_id(host)
            self._abort_if_unique_id_configured()

            data = {
                CONF_HOST: host,
                CONF_TOKEN: user_input.get(CONF_TOKEN, ""),
                "model": model,
                # 默认的 options 可在 Options Flow 中覆盖
                "scan_interval": 30,
            }
            return self.async_create_entry(title=name, data=data)

        return self.async_show_form(step_id="user", data_schema=USER_SCHEMA, errors={})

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
            # 读取原始 data（用于保留首次配置的关键字段，例如 host/model/token）
            base_data = dict(self.config_entry.data)
            # 更新可调项（示例：扫描间隔）
            base_data["scan_interval"] = user_input.get("scan_interval", 30)

            # 将变更写回到 config_entry.data，保持 options 为空，避免重复数据来源
            self.hass.config_entries.async_update_entry(
                self.config_entry,
                data=base_data,
                options=self.config_entry.options,
            )
            # 返回空数据创建 entry，表示本次 options 不写入 options 字段（保持统一来源）
            return self.async_create_entry(title="", data={})

        # 建议值优先使用 options，其次使用 data
        suggested = {
            "scan_interval": self.config_entry.options.get(
                "scan_interval", self.config_entry.data.get("scan_interval", 30)
            ),
        }
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(OPTIONS_SCHEMA, suggested),
        )
