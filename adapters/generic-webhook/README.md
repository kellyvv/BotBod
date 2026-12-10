# BotBod 通用双向 Webhook 适配器（`generic-webhook`）

面向任意支持 HTTP Webhook 的云端或本地智能体（如 **n8n**、**Dify**、**FastGPT**、**OpenClaw**、**Zapier / Make** 或自建脚本），提供零代码填表接入能力：

- **出站派活**：硬件语音经中枢转文字后，自动向 `webhook_url` 发起 `POST` JSON 请求；
- **多模式鉴权**：支持 `none`、`bearer`、`custom_header` 与 `hmac_sha256`（`sha256=<hex>` 防篡改签名）；
- **同步与异步双通**：
  - 同步模式（`auto` / `sync`）：上游 HTTP 2xx 响应体中的 `reply` / `text` / `answer` / `message` / `output` 或自定义 `reply_json_path` 会立即回流给硬件朗读与显示；
  - 异步模式（`auto` / `async_callback`）：上游可先返回 `202 Accepted`，后续再通过 `POST /adapters/<bot_id>/webhook` 回调中枢或直接调用中枢 `/mcp` 物理工具。
