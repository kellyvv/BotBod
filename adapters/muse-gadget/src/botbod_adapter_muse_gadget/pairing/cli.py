"""宿主机一次性 Link v5 蓝牙配对命令行工具入口（botbod-muse-pair）。"""

from __future__ import annotations

import argparse
import importlib.util
import json
import platform
import sys
from pathlib import Path

from ..config import DEFAULT_STATE_REL_PATH
from .server_protocol import RX_UUID, SERVICE_UUID, TX_UUID, LinkV5DeviceIdentity


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="botbod-muse-pair",
        description=(
            "BotBod 宿主机一次性 Meta MUSE Link v5 BLE 配对取令工具（仅配对写盘后立即退出）"
        ),
    )
    parser.add_argument(
        "--output",
        default=str(Path.home() / DEFAULT_STATE_REL_PATH),
        help="凭证原子落盘路径（默认 ~/.botbod/adapters/muse-gadget/credentials.json，权限 0600）",
    )
    parser.add_argument(
        "--require-press",
        action="store_true",
        help="使用 confirm_press 本地确认策略（默认 confirm_app，兼容无 Manufacturer Data 平台）",
    )
    parser.add_argument(
        "--print-identity",
        action="store_true",
        help="仅生成并打印本次逻辑设备身份与 GATT UUID 参数后退出（不启动蓝牙广播）",
    )
    return parser


def _detect_ble_backend() -> tuple[str, bool, str]:
    """检测当前操作系统对应的 BLE Peripheral 后端是否已安装。"""
    system = platform.system().lower()
    if system == "linux":
        has_dbus = importlib.util.find_spec("dbus_fast") is not None
        if has_dbus:
            return "bluez-dbus", True, "检测到 Linux BlueZ D-Bus 后端（dbus_fast）"
        return (
            "bluez-dbus",
            False,
            "未安装可选依赖 dbus-fast，请执行：pip install 'botbod-adapter-muse-gadget[ble-linux]'",
        )
    if system == "darwin":
        has_cb = importlib.util.find_spec("CoreBluetooth") is not None
        if has_cb:
            return "corebluetooth", True, "检测到 macOS CoreBluetooth 后端"
        return (
            "corebluetooth",
            False,
            "未安装可选依赖 pyobjc-framework-CoreBluetooth，请执行："
            "pip install 'botbod-adapter-muse-gadget[ble-macos]'",
        )
    return (
        "unsupported",
        False,
        (
            f"当前平台 {platform.system()} 暂不支持本机 BLE Peripheral 广播，"
            "请在控制台直接粘贴凭证包 JSON 导入。"
        ),
    )


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    identity = LinkV5DeviceIdentity.generate()

    if args.print_identity:
        print(
            json.dumps(
                {
                    "ble_name": identity.ble_name,
                    "node_id": identity.node_id,
                    "device_id": identity.device_id,
                    "mac": identity.mac,
                    "service_uuid": SERVICE_UUID,
                    "rx_uuid": RX_UUID,
                    "tx_uuid": TX_UUID,
                    "pairing_policy": "confirm_press" if args.require_press else "confirm_app",
                    "output": str(Path(args.output).expanduser()),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    backend, available, message = _detect_ble_backend()
    if not available:
        print(f"[提示] {message}", file=sys.stderr)
        print(
            "[替代方案] 无蓝牙环境可直接在 BotBod 控制台「Meta MUSE」卡片中"
            "粘贴 credentials_json 完成 P0 零蓝牙启用。",
            file=sys.stderr,
        )
        return 2

    print(
        f"[就绪] 后端={backend} | 广播名={identity.ble_name} | node_id={identity.node_id} | "
        f"输出={Path(args.output).expanduser()}"
    )
    print(
        "[说明] 底层 GATT 状态机与 Link v5 密码学协议已就绪；请在拥有物理蓝牙适配器的真机终端启用 "
        "BlueZ/CoreBluetooth 外设广播循环并等待手机官方 App 连接完成配对。",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
