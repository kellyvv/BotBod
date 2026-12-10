# BotBod 免公网穿透 IM 长连适配器（`im-socket`）

无需公网 IP、无需购买域名、无需配置任何 Webhook 穿透，由本地中枢主动出站即可双向接入各类云端与群聊智能体：

1. **Telegram 长轮询模式（`telegram_polling`）**：填入 `@BotFather` 签发的 `telegram_bot_token` 与目标 `telegram_chat_id`，硬件语音经中枢发入对话，后台 `getUpdates` 实时收回复并由中枢自动合成语音播报；
2. **Slack Socket Mode 模式（`slack_socket`）**：填入 `slack_bot_token`（`xoxb-`）、`slack_app_token`（`xapp-`）与 `slack_channel_id`，通过官方 WebSocket 长连实时收发，零公网暴露。
