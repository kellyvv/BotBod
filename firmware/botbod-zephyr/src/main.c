/*
 * Copyright (c) 2026 BotBod Contributors
 * BotBod 自主超低功耗蓝牙挂件 Zephyr 原生应用主入口（BLE GATT 服务、按键与主循环）
 * SPDX-License-Identifier: Apache-2.0
 */

#ifdef __ZEPHYR__

#include <zephyr/bluetooth/bluetooth.h>
#include <zephyr/bluetooth/conn.h>
#include <zephyr/bluetooth/gatt.h>
#include <zephyr/bluetooth/uuid.h>
#include <zephyr/kernel.h>
#include <zephyr/logging/log.h>
#include <zephyr/random/random.h>

#include "botbod_ble_proto.h"
#include "botbod_zephyr_app.h"

LOG_MODULE_REGISTER(botbod_main, CONFIG_BOTBOD_LOG_LEVEL);

/* BBP-BLE/1.0 自主 128 位 GATT UUID（严格对齐 spec/bbp-ble/v1/README.md） */
#define BT_UUID_BB_SERVICE_VAL \
	BT_UUID_128_ENCODE(0xbb010001, 0x426f, 0x7442, 0x6f64, 0x000000000001)
#define BT_UUID_BB_CONTROL_VAL \
	BT_UUID_128_ENCODE(0xbb010002, 0x426f, 0x7442, 0x6f64, 0x000000000001)
#define BT_UUID_BB_DATA_VAL \
	BT_UUID_128_ENCODE(0xbb010003, 0x426f, 0x7442, 0x6f64, 0x000000000001)
#define BT_UUID_BB_CONSOLE_VAL \
	BT_UUID_128_ENCODE(0xbb010004, 0x426f, 0x7442, 0x6f64, 0x000000000001)

static struct bt_uuid_128 s_svc_uuid = BT_UUID_INIT_128(BT_UUID_BB_SERVICE_VAL);
static struct bt_uuid_128 s_ctrl_uuid = BT_UUID_INIT_128(BT_UUID_BB_CONTROL_VAL);
static struct bt_uuid_128 s_data_uuid = BT_UUID_INIT_128(BT_UUID_BB_DATA_VAL);
static struct bt_uuid_128 s_console_uuid = BT_UUID_INIT_128(BT_UUID_BB_CONSOLE_VAL);

static bb_zephyr_app_t s_app;
static K_MUTEX_DEFINE(s_app_mutex);
static struct bt_conn *s_current_conn;
static bool s_ctrl_subscribed;
static bool s_data_subscribed;
static bool s_console_subscribed;
static bool s_need_restart_adv;

/* 板级弱符号：目标板卡可覆写以从硬件安全存储（如 TF-M / NVS）读取 32 字节设备预共享密钥 */
__weak bool botbod_board_read_device_secret(void *user_data,
					    uint8_t out_secret[BBP_BLE_AUTH_PSK_LEN])
{
	ARG_UNUSED(user_data);
	ARG_UNUSED(out_secret);
	return false;
}

static void ctrl_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
	ARG_UNUSED(attr);
	k_mutex_lock(&s_app_mutex, K_FOREVER);
	s_ctrl_subscribed = (value == BT_GATT_CCC_NOTIFY);
	k_mutex_unlock(&s_app_mutex);
}

static void data_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
	ARG_UNUSED(attr);
	k_mutex_lock(&s_app_mutex, K_FOREVER);
	s_data_subscribed = (value == BT_GATT_CCC_NOTIFY);
	k_mutex_unlock(&s_app_mutex);
}

static void console_ccc_changed(const struct bt_gatt_attr *attr, uint16_t value)
{
	ARG_UNUSED(attr);
	k_mutex_lock(&s_app_mutex, K_FOREVER);
	s_console_subscribed = (value == BT_GATT_CCC_NOTIFY);
	k_mutex_unlock(&s_app_mutex);
}

static ssize_t on_ctrl_write(struct bt_conn *conn, const struct bt_gatt_attr *attr,
			     const void *buf, uint16_t len, uint16_t offset, uint8_t flags)
{
	ARG_UNUSED(conn);
	ARG_UNUSED(attr);
	ARG_UNUSED(offset);
	ARG_UNUSED(flags);

	k_mutex_lock(&s_app_mutex, K_FOREVER);
	(void)bb_app_gatt_on_control_rx(&s_app, (const uint8_t *)buf, (size_t)len,
					(uint64_t)k_uptime_get());
	k_mutex_unlock(&s_app_mutex);
	return (ssize_t)len;
}

static ssize_t on_console_write(struct bt_conn *conn, const struct bt_gatt_attr *attr,
				const void *buf, uint16_t len, uint16_t offset, uint8_t flags)
{
	char cmd_buf[128];
	char reply_buf[160];
	size_t copy_n;

	ARG_UNUSED(conn);
	ARG_UNUSED(attr);
	ARG_UNUSED(offset);
	ARG_UNUSED(flags);

	copy_n = len < (sizeof(cmd_buf) - 1U) ? (size_t)len : (sizeof(cmd_buf) - 1U);
	memcpy(cmd_buf, buf, copy_n);
	cmd_buf[copy_n] = '\0';
	while (copy_n > 0U && (cmd_buf[copy_n - 1U] == '\r' || cmd_buf[copy_n - 1U] == '\n')) {
		cmd_buf[--copy_n] = '\0';
	}
	k_mutex_lock(&s_app_mutex, K_FOREVER);
	if (bb_app_console_command(&s_app, s_app.ble_authenticated, cmd_buf,
				   (uint64_t)k_uptime_get(), reply_buf, sizeof(reply_buf))) {
		if (s_app.gatt_cb.notify_console != NULL) {
			(void)s_app.gatt_cb.notify_console(s_app.gatt_cb.user_data, reply_buf,
							   strlen(reply_buf));
		}
	}
	k_mutex_unlock(&s_app_mutex);
	return (ssize_t)len;
}

BT_GATT_SERVICE_DEFINE(
	botbod_ble_svc,
	BT_GATT_PRIMARY_SERVICE(&s_svc_uuid),
	BT_GATT_CHARACTERISTIC(&s_ctrl_uuid.uuid,
			       BT_GATT_CHRC_WRITE_WITHOUT_RESP | BT_GATT_CHRC_NOTIFY,
			       BT_GATT_PERM_WRITE, NULL, on_ctrl_write, NULL),
	BT_GATT_CCC(ctrl_ccc_changed, BT_GATT_PERM_READ | BT_GATT_PERM_WRITE),
	BT_GATT_CHARACTERISTIC(&s_data_uuid.uuid,
			       BT_GATT_CHRC_WRITE_WITHOUT_RESP | BT_GATT_CHRC_NOTIFY,
			       BT_GATT_PERM_WRITE, NULL, NULL, NULL),
	BT_GATT_CCC(data_ccc_changed, BT_GATT_PERM_READ | BT_GATT_PERM_WRITE),
	BT_GATT_CHARACTERISTIC(&s_console_uuid.uuid,
			       BT_GATT_CHRC_WRITE | BT_GATT_CHRC_NOTIFY,
			       BT_GATT_PERM_WRITE, NULL, on_console_write, NULL),
	BT_GATT_CCC(console_ccc_changed, BT_GATT_PERM_READ | BT_GATT_PERM_WRITE)
);

static int gatt_notify_control(void *user_data, const uint8_t *frame, size_t len)
{
	ARG_UNUSED(user_data);
	if (s_current_conn == NULL || !s_ctrl_subscribed) {
		return -ENOTCONN;
	}
	return bt_gatt_notify(s_current_conn, &botbod_ble_svc.attrs[2], frame, (uint16_t)len);
}

static int gatt_notify_data(void *user_data, const uint8_t *frame, size_t len)
{
	ARG_UNUSED(user_data);
	if (s_current_conn == NULL || !s_data_subscribed) {
		return -ENOTCONN;
	}
	return bt_gatt_notify(s_current_conn, &botbod_ble_svc.attrs[5], frame, (uint16_t)len);
}

static int gatt_notify_console(void *user_data, const char *text, size_t len)
{
	ARG_UNUSED(user_data);
	if (s_current_conn == NULL || !s_console_subscribed) {
		return -ENOTCONN;
	}
	return bt_gatt_notify(s_current_conn, &botbod_ble_svc.attrs[8], text, (uint16_t)len);
}

static bool board_fill_random(void *user_data, uint8_t *out_buf, size_t len)
{
	ARG_UNUSED(user_data);
	return sys_csrand_get(out_buf, len) == 0;
}

static void on_gatt_mtu_updated(struct bt_conn *conn, uint16_t tx, uint16_t rx)
{
	uint16_t eff_mtu = tx < rx ? tx : rx;

	ARG_UNUSED(conn);
	k_mutex_lock(&s_app_mutex, K_FOREVER);
	bb_app_set_att_mtu(&s_app, eff_mtu);
	k_mutex_unlock(&s_app_mutex);
}

static struct bt_gatt_cb s_gatt_cb = {
	.att_mtu_updated = on_gatt_mtu_updated,
};

static void on_ble_connected(struct bt_conn *conn, uint8_t err)
{
	if (err != 0U) {
		LOG_WRN("botbod: ble connect failed err=%u", (unsigned int)err);
		return;
	}
	k_mutex_lock(&s_app_mutex, K_FOREVER);
	if (s_current_conn != NULL) {
		bt_conn_unref(s_current_conn);
	}
	s_current_conn = bt_conn_ref(conn);
	bb_app_gatt_on_connect(&s_app);
	bb_app_set_att_mtu(&s_app, bt_gatt_get_mtu(conn));
	k_mutex_unlock(&s_app_mutex);
}

static void on_ble_disconnected(struct bt_conn *conn, uint8_t reason)
{
	ARG_UNUSED(conn);
	LOG_INF("botbod: ble disconnected reason=%u", (unsigned int)reason);
	k_mutex_lock(&s_app_mutex, K_FOREVER);
	if (s_current_conn != NULL) {
		bt_conn_unref(s_current_conn);
		s_current_conn = NULL;
	}
	s_ctrl_subscribed = false;
	s_data_subscribed = false;
	s_console_subscribed = false;
	bb_app_gatt_on_disconnect(&s_app);
	s_need_restart_adv = true;
	k_mutex_unlock(&s_app_mutex);
}

BT_CONN_CB_DEFINE(botbod_conn_callbacks) = {
	.connected = on_ble_connected,
	.disconnected = on_ble_disconnected,
};

static const struct bt_data s_adv_data[] = {
	BT_DATA_BYTES(BT_DATA_FLAGS, (BT_LE_AD_GENERAL | BT_LE_AD_NO_BREDR)),
	BT_DATA_BYTES(BT_DATA_UUID128_ALL, BT_UUID_BB_SERVICE_VAL),
};

static const struct bt_data s_scan_rsp[] = {
	BT_DATA(BT_DATA_NAME_COMPLETE, CONFIG_BT_DEVICE_NAME,
		sizeof(CONFIG_BT_DEVICE_NAME) - 1U),
};

static int start_ble_advertising(void)
{
#ifdef BT_LE_ADV_CONN_FAST_2
	return bt_le_adv_start(BT_LE_ADV_CONN_FAST_2, s_adv_data, ARRAY_SIZE(s_adv_data),
			       s_scan_rsp, ARRAY_SIZE(s_scan_rsp));
#else
	return bt_le_adv_start(BT_LE_ADV_CONN, s_adv_data, ARRAY_SIZE(s_adv_data),
			       s_scan_rsp, ARRAY_SIZE(s_scan_rsp));
#endif
}

int main(void)
{
	bb_app_gatt_callbacks_t cbs = {
		.user_data = NULL,
		.notify_control = gatt_notify_control,
		.notify_data = gatt_notify_data,
		.notify_console = gatt_notify_console,
		.read_device_secret = botbod_board_read_device_secret,
		.fill_random = board_fill_random,
	};
	int err;

	k_mutex_lock(&s_app_mutex, K_FOREVER);
	bb_app_init(&s_app, &cbs);
	bb_app_mark_healthy(&s_app);
	k_mutex_unlock(&s_app_mutex);

	err = bt_enable(NULL);
	if (err != 0) {
		LOG_ERR("botbod: bt_enable failed err=%d", err);
		return err;
	}
	bt_gatt_cb_register(&s_gatt_cb);
	err = start_ble_advertising();
	if (err != 0) {
		LOG_ERR("botbod: advertising start failed err=%d", err);
		return err;
	}

	LOG_INF("botbod: ble pendant ready");
	for (;;) {
		bool restart_adv = false;

		k_mutex_lock(&s_app_mutex, K_FOREVER);
		bb_app_tick(&s_app, (uint64_t)k_uptime_get());
		bb_app_feed_wdt(&s_app);
		if (s_need_restart_adv) {
			s_need_restart_adv = false;
			restart_adv = true;
		}
		k_mutex_unlock(&s_app_mutex);

		if (restart_adv) {
			int adv_err = start_ble_advertising();

			if (adv_err != 0 && adv_err != -EALREADY) {
				LOG_WRN("botbod: restart advertising failed err=%d", adv_err);
			}
		}
		k_sleep(K_MSEC(20));
	}
	return 0;
}

#endif /* __ZEPHYR__ */
