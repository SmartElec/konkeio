# 控客 Konke （小K）Home assistant 自定义集成组件（Config Entries + Options Flow）

本仓库包含新版 Home Assistant Konke 自定义集成，采用 Config Entries（UI 配置）与 Options Flow（可选项）实现，无需在 configuration.yaml 中编写 YAML。

- 适配设备：light、switch、remote（根据设备型号自动创建）
- 安装位置：/custom_components/konke/
- 仓库地址：<https://github.com/SmartElec/konkeio>
- 基于社区上游 [5high/konke](https://github.com/5high/konke) 与 [parkonha/konke](https://github.com/parkonha/konke) 维护，来源与致谢见文末

## 功能特性
- UI 配置新增设备（host、型号）
- 自动按型号创建实体：
  - 灯光：KLight（亮度+颜色）、KBulb（亮度+色温）、K2_Light（开关）
  - 开关/排插：K1/K2/K2 Pro/MiniK/MiniK Pro/MUL/MicMUL 等
  - 遥控器：IR/RF（仅设备支持时创建）
- 选项（Options）提供 scan_interval（设备内部轮询间隔），首次添加设备时按此值下发到设备；后续可在选项中修改（非系统级定时器）。
- 配置表单阶段进行 IP 格式与设备连通性校验（不可达则阻止提交并提示错误）
- 配置条目的唯一 ID 使用 host，避免重复添加同一设备
- 首次轮询放到后台执行：设备离线时实体立即创建（先显示不可用），不拖慢 HA 启动，设备上线后自动恢复
- 支持自动发现：无需填写，默认按本机网段（如 `192.168.x.0/24`）自动扫描局域网并识别型号；启用集成时可选择“自动发现”或“手动添加”
- 兼容与修复：
  行为与兼容性：
  - 灯光实体稳定 unique_id（优先使用 MAC，K2_Light 追加 :light，若无 MAC 回退为 host:light），并提供 device_info 聚合
  - 避免为不支持 IR/RF 的设备创建“遥控”占位实体
  - 仅为开关/排插型号创建开关实体，避免灯泡被误创建开关实体
  - 遥控命令格式兼容与容错（num_repeats、delay_secs 默认值；学习命令校验 command_type；兼容仅槽位编号等旧格式）

## 兼容性与版本支持
- 已验证版本：Home Assistant 2026.12.4、2025.10
- 最低支持版本：Home Assistant 2025.9（由于使用 OptionsFlowWithReload 自动重载）
- 不支持版本：Home Assistant 2025.8 及以下

### 2026 版本适配说明
- 灯光参数使用 `color_temp_kelvin`（Kelvin），不再使用 `color_temp`（mired），与 Home Assistant 2026.1 的弃用计划对齐。
- 服务助手（service helpers）不传递 `hass` 参数，遵循官方弃用路线，兼容 2026.10 的移除计划。
- 以上改动已完成，并在 Home Assistant 2026.12.4 上实测可用，无需用户侧额外操作。

## 安装步骤
1. 将仓库中的 `custom_components/konke/` 整个文件夹复制到 Home Assistant 配置目录的 `custom_components/konke/` 下（Docker 路径通常为 `/config/custom_components/konke/`）。
2. 重启 Home Assistant。
3. 前往“设置 → 设备与服务 → 添加集成”，搜索 Konke，按向导输入：
   - Host（必填）
   - Model（必选：klight、kbulb、k2_light、k1、k2、k2 pro、minik、minik pro、mul、micmul）
4. 添加完成后，系统会根据型号仅加载对应的平台与实体。

## 选项（Options）
- 在“设备与服务 → 已添加的 Konke 集成 → 配置”中调整 scan_interval（默认 30 秒，下限 15 秒）。
- 各实体共用同一个 DataUpdateCoordinator 轮询，不会叠加请求。
- 保存后自动重载集成。

## 稳定性与状态抖动（2026.11 修订）

Konke 设备走 **Wi-Fi + UDP + AES**，底层 `pykonkeio` 的每次请求是「1 秒超时、重试 2 次」，任意一个包丢失就抛 `DeviceOffline` 并把 `is_online` 置 False。原实现把这个瞬时标记直接当成实体可用性，于是：

| 现象 | 触发机制 |
| --- | --- |
| 实体频繁“不可用” | 单次 UDP 丢包 → `UpdateFailed` → `last_update_success=False` → 所有实体同时不可用 |
| 状态反复跳变 | `fetch_info()` 命中库内缓存后直接置 `is_online=True`，随后 check 超时又置 False，一个轮询周期内真假交替 |
| 关 USB 后遥控变不可用 | `K2.turn_off_usb()` 会把 `ir_module/rf_module` 误清零，`remote` 实体以它作为可用性判据 |
| 开关操作后状态回跳 | 控制后 150 ms 就刷新，设备尚未执行完，读回旧值覆盖乐观状态 |
| **设备在线但开关点了没反应 / 状态乱跳** | 设备密码轮换后回 `retry`；`pykonkeio` 把 `retry` 当普通状态值（不抛错、不刷新密码缓存），HA 侧“操作成功”但设备没动，直到重启 HA |

当前版本的处理：

1. **失败容忍（滞回）**：连续失败 3 次才标记不可用（`const.MAX_CONSECUTIVE_FAILURES`），容忍期内沿用快照并打 `degraded` 标记。**失败后不干等一个间隔**：下次刷新临时缩到 5 秒，再失败缩到 15 秒，之后回到正常间隔；恢复一次立刻复位。瞬时丢包一般在 5 秒内就自愈，不需要等满 30 秒。
2. **启动不等设备（不再拖慢 HA）**：`async_setup_entry` 不再 `await async_config_entry_first_refresh()`，改为后台任务首刷。离线设备只会让实体先显示“不可用”，不会让前端停在「正在启动 Home Assistant。部分功能暂不可用」。
3. **部分成功也算成功**：`update()` 抛错后仍抓一次属性快照，单个子请求失败不再丢掉整轮状态。
4. **轮询串行化**：库内所有设备共用一个 UDP socket 且每次请求都 `add_reader/remove_reader`，用模块级锁把轮询排队，减少响应包被吞。
5. **能力标记固化**：遥控实体在创建时锁定 IR/RF 能力，发射/学习前用 `fetch_info()` 兜底恢复被清零的标记。
6. **控制后延迟 1 秒再刷新**，乐观状态窗口 4 秒，消除开关回跳。
7. **口令失配自愈**：状态位出现 `retry` 或刷新失败时，先 `manager.clear_device_info(ip)` 清掉永久缓存，再重新心跳取回轮换后的密码，重试一次。日志会打「设备密码已轮换，已自动重新获取」。
8. **可达性双判据**：失败后用心跳（`hack` 通道，与 relay/usb/light 无关）复核。心跳通 = 设备在线，此时日志给的是「型号/通道不匹配」提示而不是「离线」；心跳不通才按真离线计。
9. **日志收敛（2026.12）**：持续离线不再每轮刷 ERROR。只在「刚进入不可用」时记一条 `连续 N 次轮询失败，标记为不可用…`，之后到恢复前降为 DEBUG；恢复时记一条 `通信恢复（此前连续失败 N 次）`。可用性改由 `coordinator.available` 独立判定（`_has_valid_data` + 失败计数），**不再向 HA 抛 `UpdateFailed`**——否则 `DataUpdateCoordinator` 会再补一条 `Error fetching <name> data`，和本集成的日志叠加。实体状态表现不变（仍是 `unavailable`）。

排查时看日志关键字：`本次轮询失败`（容忍期内第一次失败）/ `通信恢复` / `密码已轮换` / `控制通道无响应` / `连续 N 次轮询失败`（仅在刚进入不可用时记一条）。


## 使用说明
- 灯光
  - KBulb：亮度 + 色温（UI 有色温滑条）
  - KLight：亮度 + 颜色（UI 有颜色选择器）
  - K2_Light：仅开关
- 开关/排插
  - 单口插座与多口排插（含 USB 口）均可控；多口排插会创建多个 Outlet 实体
- 遥控器（仅支持设备）
  - 发送命令服务：remote.send_command（支持 num_repeats、delay_secs，默认值容错；命令使用槽位编号，如 "1001"，或前缀格式 "IR_1001"/"RF_1001"）
  - 学习命令服务：remote.learn_command（严格校验 command_type，兼容旧格式槽位编号）

## 常见问题（FAQ）
- 添加灯泡后出现多余实体？
- 说明：本集成不会为灯泡创建“遥控”和“开关”实体；如看到非预期实体，可在“实体”中删除不可用实体或重新加载集成。
- 灯泡没有唯一标识符？
- 说明：添加时会预拉取设备状态获取 MAC，并固定 unique_id；若设备不提供 MAC，则回退为 host:light。

## 目录结构
```
/config/
  └── custom_components/
      └── konke/
          ├── __init__.py
          ├── manifest.json
          ├── const.py
          ├── config_flow.py
          ├── light.py
          ├── switch.py
          ├── remote.py
          ├── strings.json
          └── translations/
              ├── en.json
              └── zh-Hans.json
```

## 开发者说明
- 遵循 Home Assistant 最佳实践：Config Entries + Options Flow
 - 使用 LightEntity/ColorMode 声明能力；实体继承 CoordinatorEntity 并使用 DataUpdateCoordinator，should_poll=False，统一从协调器读取状态
- 安全实践：不记录敏感信息，不提交密钥

## 例子：遥控服务调用（YAML）
```yaml
service: remote.send_command
data:
  entity_id: remote.konke_ir
  command: ["1001"]   # 槽位编号；或使用前缀 ["IR_1001"]
  num_repeats: 2       # 可选，默认容错
  delay_secs: 0.4      # 可选，默认容错
```

```yaml
service: remote.learn_command
data:
  entity_id: remote.konke_ir
  command_type: ir      # 保持严格校验
  command: ["1001"]    # 学习的槽位编号列表
  timeout: 30           # 可选，默认容错
```

## 来源与致谢

本仓库是社区上游工作的延续，历史提交（含原作者署名）原样保留，来源如下：

| 阶段 | 上游仓库 | 贡献 |
| --- | --- | --- |
| 原始版本（2020–2022） | [5high/konke](https://github.com/5high/konke)（5high、yww、MemeLin1213 等） | 最初的 YAML 平台版开关 / 灯 / 遥控实现，Apache-2.0 许可 |
| Config Entry 重写（2025-09/10） | [parkonha/konke](https://github.com/parkonha/konke)（Fork 自 5high/konke） | 改为 UI 配置（Config Entries + Options Flow），新增 `coordinator.py` / `config_flow.py`、局域网自动发现、新版 light / switch / remote 实体 |
| 本仓库维护（2025-11 起） | SmartElec/konkeio | 稳定性加固（失败容忍、UDP 轮询串行化、口令轮换自愈、首轮刷新后台化、日志收敛）、实体 `ip` 属性等 |
| 底层通信库 | [jedmeng/python-konkeio](https://github.com/jedmeng/python-konkeio)（`pykonkeio==2.1.7`） | 设备局域网 UDP + AES 协议实现 |

许可：沿用上游 Apache License 2.0，见 [LICENSE](LICENSE)。

## 控客小K mini/mini Pro不拆机刷机

控客官方 App 已关闭。可以把 **控客小K mini / mini pro** 刷成自研固件，继续本地使用。**支持不拆机刷机**，不必开盖、不必接串口。

**刷机后大致能做什么：**

| 能力 | 说明 |
| --- | --- |
| 兼容原协议 | 本集成等现有本地控制方式可继续使用 |
| 设备端 HTTP API | 浏览器 / curl 直接看状态、控继电器、改定时与 MQTT |
| MQTT + HA 自动发现 | 接入 MQTT（不带 TLS）后，Home Assistant 可自动发现开关（mini pro 另有红外） |
| 离线定时任务 | 设备侧最多 8 条定时，支持时间自同步，到点自动执行，不依赖手机在线 |
| mini pro 红外 | 学习 / 发射 / 码表；支持 raw 直发（不写 flash） |

需要代刷可搜闲鱼：**此生不换5310**

> 刷机有变砖风险，请先确认机型与救砖流程；与控客官方无关。
