# BotBod 本地伴侣守护桥接插件（Unix 套接字）

本插件为 **BotBod** 的可选个人自用本地伴侣适配器（成熟度声明为 `companion-sdk`，**不进入默认发行配置**）。用户在本机自行部署并启动遵循单行 NDJSON 协议的本地伴侣守护进程后，可通过本插件经由本机 Unix 域套接字完成任务派发、事件订阅、物理审批与健康探测。

## 一、零绑定与本地安全隔离原则

1. **零默认凭据与零硬编码域名**：插件包内不包含任何默认令牌、私钥或外部服务端域名，也不读取任意第三方私有凭据目录。
2. **物理零外网连接**：本插件仅依赖 Python 标准库 `asyncio` Unix 域套接字接口与 `pydantic`，不引入任何 HTTP 或 WebSocket 网络库；所有协议交互仅限本机文件系统绝对路径对应的 Unix 域套接字。
3. **违禁凭据与远程地址主动拦截**：若配置项或环境变量中传入敏感凭据字段、裸露令牌前缀或任何非 `unix://` 协议网络地址（如 `http://`、`https://`、`ws://`、`wss://`、`tcp://` 等），适配器将立即脱敏拒绝加载，绝不向外部网络发起回退连接。
4. **能力边界清晰**：本插件面向本地伴侣消息与事件桥接，实时语音流能力在当前版本声明为关闭（`realtime_voice: false`）。

## 二、用户本机自部署伴侣守护进程指引

使用本插件前，请先在您的本机自行部署并启动支持单行 NDJSON Unix 套接字协议的个人伴侣守护进程：

1. **启动本机伴侣守护进程**：确保守护进程已在本机监听 Unix 域套接字（默认路径为 `/run/botbod-companion/companion.sock`，推荐文件权限为 `0660`）。
2. **核验套接字读写权限**：运行 BotBod 中枢的系统用户必须对该 Unix 域套接字及其父目录具备读写权限（如加入对应属组）。若权限不足，健康检查将安全降级为不可用状态，且绝不影响同中枢上的其它适配器运行。
3. **支持的单行协议操作**：
   - 健康查询：`{"op":"companion_info"}` -> `{"ok":true,"companion_name":"..."}` 或 `{"ok":false,"error":"..."}`；
   - 心跳探测：`{"op":"heartbeat"}` -> `{"ok":true}` 或订阅流中的 `{"type":"heartbeat"}` / `{"type":"pong"}`；
   - 对话与图文派发：`{"message":"...","session_id":"...","image":{...},"wait":...}` -> `{"ok":true,...}`；
   - 事件订阅流：`{"op":"subscribe_chat","session_id":"..."}` -> 首帧 `{"type":"ready"}`，后续 `{"type":"chat_event",...}`、`{"type":"heartbeat"}` 或 `{"type":"error","error":"..."}`。

## 三、套接字路径配置与优先级

插件按以下优先级解析本机 Unix 域套接字路径：

1. 显式传入的构造函数参数 `socket_path`；
2. 插件配置字典中的 `socket_path` 键（仅接受本机绝对路径或 `unix:///` 开头的绝对路径）；
3. 环境变量 `BOTBOD_LOCAL_COMPANION_SOCKET_PATH`；
4. 默认回退路径 `/run/botbod-companion/companion.sock`。

### 常用配置示例

```bash
export BOTBOD_LOCAL_COMPANION_SOCKET_PATH="/run/botbod-companion/companion.sock"
```

或在 BotBod 插件配置中指定：

```json
{
  "adapters": {
    "local-companion": {
      "socket_path": "/run/botbod-companion/companion.sock",
      "max_line_bytes": 4194304,
      "request_timeout_s": 5.0,
      "heartbeat_interval_s": 15.0
    }
  }
}
```

## 四、协议约束与本地安全边界

- **会话标识白名单**：`session_id` 必须严格匹配 `^[A-Za-z0-9-]{1,64}$`，任何路径穿越字符（如 `../etc`）均在写入套接字前被本地拦截。
- **单行长度上限**：每条单行 JSON 请求与响应含末尾换行符不得超过 `max_line_bytes`（上限 `4 MiB`，即 `4194304` 字节）。
- **图片附件限制**：仅支持 `image/jpeg`、`image/png`、`image/gif`、`image/webp` 四种格式，且严格 Base64 解码后的字节长度不得超过 `2 MiB`（`2097152` 字节）。
- **流中断与单次报错保障**：当事件订阅流收到 `type: "error"` 帧、心跳超时或发生意外断开时，适配器立即向每个活跃任务精准发射一次 `task_error` 并关闭句柄退出，绝不阻塞死等或重复报错。
