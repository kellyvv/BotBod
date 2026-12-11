# BotBod Meta MUSE 独立北向适配器（`adapters/muse-gadget/`）

本插件是严格遵循 `Adapter-ABI/1.0` 与 [ADR-0006](../../docs/adr/ADR-0006-muse-northbound-adapter-and-r5-boundary.md) 的独立北向适配器，在独立插件边界内基于仓库既有开源依赖（`cryptography`、`websockets`、`httpx`、`pydantic`、`pillow`）与 Python 标准库净室实现 Meta MUSE 官方公开协议，实现与 BotBod 南向唯一协议（`BBP-Lite/1.0` + `BBP-BLE/1.0`）的南北向打通。

## 核心架构边界

- **南向唯一一套**：不改动、不绕过 BotBod 自主南向协议与硬件固件，所有物理终端均可无差别接入。
- **北向唯一一套**：所有通信进出中枢均 100% 归一化为标准 `Adapter-ABI/1.0` 接口与 8 类标准生命周期事件。
- **零默认自启**：插件成熟度锁定为 `companion-sdk`，未由用户在控制台显式配置个人凭证前绝不自动加载，也不发起任何外网连接。
- **可配置默认端点**：默认账号控制面端点为 `https://api.muse.ai`，默认 Noise 网关主机为 `hatch.metaaivm.com`，均可通过高级配置项覆写以支持离线仿真或受控代理。

## 快速上手（首次取令与启用）

### 方式一：控制台凭证包一键粘贴（推荐，全平台免蓝牙）

1. 在 BotBod 控制台「我的 Bot」页面找到 **Meta MUSE**（`muse-gadget`）卡片；
2. 将已配对的凭证 JSON 直接粘贴到 **凭证包 JSON 一键粘贴**（`credentials_json`）密码框（支持自动剥离 Markdown 代码围栏，兼容蛇形与驼峰键名，若缺 `node_id` 可由 `device_id` 自动推导）；
3. 或者分别填写 **访问令牌**（`access_token`）、**刷新令牌**（`refresh_token`）与 **设备节点标识**（`node_id`）；
4. 开启启用开关并保存，点击「自检」确认连通与虚拟机在线状态。

### 方式二：宿主机一次性 Link v5 蓝牙配对工具（可选）

在具备蓝牙外设能力的 Linux（安装可选组 `ble-linux`）或 macOS（安装可选组 `ble-macos`）宿主机上运行：

```bash
botbod-muse-pair --output ~/.botbod/adapters/muse-gadget/credentials.json
```

使用手机端官方 Meta MUSE App 扫描并确认配对后，工具将校验 `/fetch_vms` 有效并以 `0600` 权限原子落盘，随后立即退出并关闭蓝牙广播。无蓝牙宿主机（Docker / NAS / 云服务器）请直接使用方式一。

## 令牌安全与防热重载覆写

- 刷新令牌采用一次性轮转机制：插件内置进程内单飞刷新锁、跨进程 `fcntl.flock` 文件锁、`0600` 原子替换落盘与最近 8 代历史指纹仲裁，防止控制台热重载回灌旧快照覆写最新轮转凭证；
- 严禁在仓库代码、日志或配置文件中提交真实个人令牌；本插件对所有错误文本与诊断字段执行实例级字面替换与正则双重脱敏。

## 运行离线单元测试

```bash
.venv/bin/python -m pytest adapters/muse-gadget/tests -v
```
