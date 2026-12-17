/*
 * Copyright (c) BotBod Contributors
 * 仅用于 espressif__esp_websocket_client 1.2.3 的连接握手锁保护头：
 * 上游 esp_websocket_client_task 在 WEBSOCKET_STATE_INIT 中全程持有递归互斥锁
 * client->lock 执行阻塞式 esp_transport_connect（含 TLS 握手与 X.509 校验）。
 * 当握手期间获取内层短期互斥锁（如加密外设锁或 libc 锁）并与高优先级任务
 * （如 wifi prio=23）竞争时，FreeRTOS 仅在 uxMutexesHeld 归零时才解除优先级继承，
 * 导致本应为 prio=3 的 WebSocket 任务在长达 ~2 秒的软算验签期被粘滞在 prio=23，
 * 进而在核心 1 上饿死 prio=5 的 bb_lvgl 显示渲染线程。
 * 在进入 esp_transport_connect 前临时释放外层 client->lock（此时状态仍为 INIT，
 * 外部发送与 set_headers 均会在持锁后因未连接立即返回），返回后再重新获取，
 * 既完整保留已连接态递归互斥锁与优先级继承语义，又不修改 managed_components/。
 * SPDX-License-Identifier: Apache-2.0
 */

#pragma once

#include "esp_transport.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"

static inline int botbod_ws_connect_unlocked(SemaphoreHandle_t lock,
                                             esp_transport_handle_t transport,
                                             const char *host,
                                             int port,
                                             int timeout_ms) {
    BaseType_t released = lock ? xSemaphoreGiveRecursive(lock) : pdFALSE;
    int result = esp_transport_connect(transport, host, port, timeout_ms);
    if (released == pdTRUE) {
        (void)xSemaphoreTakeRecursive(lock, portMAX_DELAY);
    }
    return result;
}

#define esp_transport_connect(transport, host, port, timeout_ms) \
    botbod_ws_connect_unlocked((client)->lock, (transport), (host), (port), (timeout_ms))
