# 控客 Konke （小K）Home assistant 自定义集成组件（Config Entries + Options Flow）

本仓库包含新版 Home Assistant Konke 自定义集成，采用 Config Entries（UI 配置）与 Options Flow（可选项）实现，无需在 configuration.yaml 中编写 YAML。

- 适配设备：light、switch、remote（根据设备型号自动创建）
- 安装位置：/custom_components/konke/

## 功能特性
- UI 配置新增设备（host、型号，可选 token）
- 自动按型号创建实体：
  - 灯光：KLight（亮度+颜色）、KBulb（亮度+色温）、K2_Light（开关）
  - 开关/排插：K1/K2/K2 Pro/MiniK/MiniK Pro/MUL/MicMUL 等
  - 遥控器：IR/RF（仅设备支持时创建）
- 选项（Options）支持调整 scan_interval（刷新间隔）
- 配置表单阶段进行 IP 格式与设备连通性校验（不可达则阻止提交并提示错误）
- 配置条目的唯一 ID 使用 host，避免重复添加同一设备
- 首次加载设备不可达时延迟实体创建（由系统自动重试），避免产生空实体
- 兼容与修复：
+ 行为与兼容性：
  - 灯光实体稳定 unique_id（优先使用 MAC，K2_Light 追加 :light，若无 MAC 回退为 host:light），并提供 device_info 聚合
  - 避免为不支持 IR/RF 的设备创建“遥控”占位实体
  - 仅为开关/排插型号创建开关实体，避免灯泡被误创建开关实体
  - 遥控命令格式兼容与容错（num_repeats、delay_secs 默认值；学习命令校验 command_type；兼容仅槽位编号等旧格式）

## 兼容性与版本支持
- 已验证版本：Home Assistant 2025.10
- 最低支持版本：Home Assistant 2025.9（由于使用 OptionsFlowWithReload 自动重载）
- 不支持版本：Home Assistant 2025.8 及以下

### 面向 2026 版本的兼容性准备
- 灯光参数将过渡到以 Kelvin 表示色温，避免使用 `color_temp`（mired），改用 `color_temp_kelvin`，与 Home Assistant 2026.1 的弃用计划对齐。
- 服务助手（service helpers）不再传递 `hass` 参数，遵循官方弃用路线，兼容 2026.10 的移除计划。
- 以上为面向未来版本的兼容性说明，便于用户提前调整自动化与脚本。
- 当前代码已适配上述改动，无需用户侧额外操作。

## 安装步骤
1. 将 /custom_components/konke/ 整个文件夹复制到 Home Assistant 配置目录的 custom_components/konke/ 下。
2. 重启 Home Assistant。
3. 前往“设置 → 设备与服务 → 添加集成”，搜索 Konke，按向导输入：
   - Host（必填）
   - Model（必选：klight、kbulb、k2_light、k1、k2、k2 pro、minik、minik pro、mul、micmul）
   - Token（可选，目前平台未使用，留空即可）
4. 添加完成后，系统会根据型号仅加载对应的平台与实体。

## 选项（Options）
- 在“设备与服务 → 已添加的 Konke 集成 → 配置”中调整 scan_interval（默认 30 秒）。
- 保存后自动重载集成。

## 使用说明
- 灯光
  - KBulb：亮度 + 色温（UI 有色温滑条）
  - KLight：亮度 + 颜色（UI 有颜色选择器）
  - K2_Light：仅开关
- 开关/排插
  - 单口插座与多口排插（含 USB 口）均可控；多口排插会创建多个 Outlet 实体
- 遥控器（仅支持设备）
  - 发送命令服务：remote.send_command（支持 num_repeats、delay_secs，默认值容错）
  - 学习命令服务：remote.learn_command（严格校验 command_type，兼容旧格式槽位编号）

## 常见问题（FAQ）
- 添加灯泡后出现多余实体？
- 说明：本集成不会为灯泡创建“遥控”和“开关”实体；如仍看到旧实体，可能是旧版本遗留，请在“实体”中删除不可用的遗留实体或重新加载集成。
- 灯泡没有唯一标识符？
- 说明：添加时会预拉取设备状态获取 MAC，并固定 unique_id；若设备不提供 MAC，则回退为 host:light。
- Token 是否必须？
  - 不是。目前平台未使用 token，可留空；保留该字段是为后续可能的鉴权做准备。

## 目录结构
```
config/
  └── custom_components/
      └── konke/
          ├── __init__.py
          ├── manifest.json
          ├── const.py
          ├── config_flow.py
          ├── light.py
          ├── switch.py
          └── remote.py
```

## 开发者说明
- 遵循 Home Assistant 最佳实践：Config Entries + Options Flow
- 使用 LightEntity/ColorMode 声明能力；主动轮询 should_poll=True（可后续切换 DataUpdateCoordinator）
- 安全实践：不记录敏感信息，不提交密钥

## 变更摘要（相对旧版）
- remote.py：移除不支持 IR/RF 的占位实体；命令格式兼容与容错
- switch.py：仅为开关/排插型号创建实体，避免灯泡误创建
- light.py：unique_id 稳定化，按型号限制亮度/色温/颜色属性返回
- manifest.json：iot_class 与元数据对齐

## 例子：遥控服务调用（YAML）
```yaml
service: remote.send_command
data:
  entity_id: remote.konke_ir
  command: "power"
  num_repeats: 2      # 可选，默认容错
  delay_secs: 0.4     # 可选，默认容错
```

```yaml
service: remote.learn_command
data:
  entity_id: remote.konke_ir
  command_type: ir     # 保持严格校验
  slot: 1              # 兼容仅传槽位编号的旧格式
  timeout: 30          # 可选，默认容错
```
