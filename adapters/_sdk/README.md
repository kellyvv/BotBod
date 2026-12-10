# BotBod 北向适配器公共底座（`adapters/_sdk`）

`botbod-adapter-sdk` 是 BotBod 平台所有北向云端智能体适配器插件共享的公共基础库，严格实现并冻结对齐 `spec/adapter-abi/v1/` 契约。

## 1. 双路径无缝导入与实例一致性

本目录同时支持以下两种导入方式，且通过权威包 `sys.modules` 别名绑定机制保证所有类、枚举与异常对象在内存中为同一实例：

- 作为已安装或源码路径包导入：`from botbod_adapter_sdk import BotAdapter, AdapterError`
- 在工作区根目录下直接导入：`from adapters._sdk import BotAdapter, AdapterError`

所有权威实现均位于 `adapters/_sdk/src/botbod_adapter_sdk/` 下，`adapters/_sdk/__init__.py` 自动将 `src` 注入路径并绑定子模块别名。

## 2. 核心模块概览

| 模块 | 职责说明 |
|---|---|
| `botbod_adapter_sdk.errors` | 13 项标准错误码 `AdapterErrorCode`、`ErrorEnvelope`、`AdapterError` 异常及凭据脱敏工具 `redact_text` / `redact_mapping` / `mask_secret` |
| `botbod_adapter_sdk.models` | 11 项 ABI 接口数据模型、8 类标准出站事件 `OutboundEvent`、`EventSink` 接收槽与 `BotAdapter` 六大异步接口基类 |
| `botbod_adapter_sdk.manifest` | `manifest.json` 双重校验、纯标准库 `compatible_hub` 版本区间解析、插件发现与故障隔离加载器 |
| `botbod_adapter_sdk.webhooks` | Standard Webhooks HMAC-SHA256 签发、双密钥轮转验签、时间容差窗与线程/协程安全 `ReplayGuard` 防重放 |
| `botbod_adapter_sdk.im_bridge` | IM 开放平台 URL `challenge` 挑战校验、`EventDeduplicator` 幂等去重、十六进制 HMAC 比对与 UTF-8 字节安全截断 |
| `botbod_adapter_sdk.http_client` | 基于 `httpx.AsyncClient` 的流式有界截断防 OOM 客户端、`Retry-After` 退避与标准错误映射 |

## 3. 离线测试与检查

在仓库根目录执行：

```bash
.venv/bin/pytest adapters/_sdk -v
.venv/bin/ruff check adapters/_sdk
.venv/bin/python scripts/check_compliance.py --root . --format json
```
