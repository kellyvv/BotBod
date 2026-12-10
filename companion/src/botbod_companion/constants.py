"""BotBod 自主蓝牙伴侣协议常量与枚举定义。

严格对齐：
- ``spec/bbp-ble/v1/README.md`` 与 ``ble-frame.schema.json``（BBP-BLE/1.0 空口规范）；
- ``spec/bbp-lite/v1/README.md`` 与 ``audio-frame-header.schema.json``（BBP-Lite/1.0 上行规范）。
"""

from __future__ import annotations

from enum import IntEnum, IntFlag

# ==============================================================================
# 1. BBP-BLE/1.0 自主 GATT UUID、帧头与传输单元常量
# ==============================================================================

BBP_BLE_MAGIC = b"BB"
BBP_BLE_VERSION = 1
BBP_BLE_HEADER_LEN = 4
BBP_BLE_MAX_FRAME_BYTES = 244
BBP_BLE_MAX_PAYLOAD_BYTES = 240
BBP_BLE_AUDIO_SEQ_LEN = 2
BBP_BLE_MAX_AUDIO_CHUNK_DATA = BBP_BLE_MAX_PAYLOAD_BYTES - BBP_BLE_AUDIO_SEQ_LEN

BBP_BLE_ADV_PREFIX = "BotBod-"
BBP_BLE_SERVICE_UUID = "bb010001-426f-7442-6f64-000000000001"
BBP_BLE_CONTROL_UUID = "bb010002-426f-7442-6f64-000000000001"
BBP_BLE_DATA_UUID = "bb010003-426f-7442-6f64-000000000001"
BBP_BLE_CONSOLE_UUID = "bb010004-426f-7442-6f64-000000000001"

# 标准蓝牙 SIG 电池服务与设备信息服务 16 位 UUID
BLE_BAS_SERVICE_UUID16 = 0x180F
BLE_BAS_BATTERY_LEVEL_UUID16 = 0x2A19
BLE_DIS_SERVICE_UUID16 = 0x180A
BLE_DIS_MANUFACTURER_NAME_UUID16 = 0x2A29
BLE_DIS_MODEL_NUMBER_UUID16 = 0x2A24
BLE_DIS_FIRMWARE_REVISION_UUID16 = 0x2A26

# ATT MTU 物理传输边界
BBP_BLE_MIN_ATT_MTU = 100
BBP_BLE_DEFAULT_ATT_MTU = 247
BBP_BLE_MAX_ATT_VALUE = 512
ATT_HEADER_BYTES = 3

# 双向设备证明（bb-ble-auth-v1）密码学与超时常量
BBP_BLE_AUTH_SALT = b"botbod-ble-auth-v1-salt"
BBP_BLE_AUTH_INFO = b"bb-ble-auth-v1"
BBP_BLE_AUTH_CLIENT_CONFIRM_PREFIX = b"client:"
BBP_BLE_AUTH_PSK_LEN = 32
BBP_BLE_AUTH_CHALLENGE_LEN = 16
BBP_BLE_AUTH_NONCE_LEN = 8
BBP_BLE_AUTH_KEY_LEN = 32
BBP_BLE_AUTH_PROOF_LEN = 32
BBP_BLE_AUTH_BUSY_RETRY_DELAY_S = 0.05
BBP_BLE_AUTH_SILENCE_TIMEOUT_S = 5.0
BBP_BLE_AUTH_TOTAL_TIMEOUT_S = 20.0

# 会话载荷密封（bb-ble-seal-v1，零三方依赖 Encrypt-then-MAC）常量
BBP_BLE_SEAL_SALT = b"botbod-ble-seal-v1-salt"
BBP_BLE_SEAL_INFO = b"bb-ble-seal-v1"
BBP_BLE_SEAL_INFO_PREFIX = b"bb-ble-seal-v1:"
BBP_BLE_SEAL_STREAM_LABEL = b"bb-ble-seal-stream-v1:"
BBP_BLE_SEAL_TAG_LABEL = b"bb-ble-seal-tag-v1:"
BBP_BLE_SEAL_KEY_LEN = 32
BBP_BLE_SEAL_COMBINED_KEY_LEN = 64
BBP_BLE_SEAL_IV_LEN = 12
BBP_BLE_SEAL_TAG_LEN = 16
BBP_BLE_SEAL_DIR_COMPANION_TO_PENDANT = 1
BBP_BLE_SEAL_DIR_PENDANT_TO_COMPANION = 2

# 默认音频参数
BBP_AUDIO_DEFAULT_SAMPLE_RATE_HZ = 16000
BBP_AUDIO_DEFAULT_CHANNELS = 1
BBP_LC3_DEFAULT_FRAME_MS = 10
BBP_LC3_DEFAULT_FRAME_US = 10000
BBP_LC3_DEFAULT_FRAME_BYTES = 40
BBP_OPUS_DEFAULT_FRAME_MS = 20
BBP_OPUS_DEFAULT_FRAME_US = 20000
BBP_OPUS_DEFAULT_FRAME_BYTES = 80
BBP_LC3_SYNC_BYTE = 0xA5


class BbpBleFrameType(IntEnum):
    """BBP-BLE/1.0 十种帧类型枚举（帧头第 3 字节低 4 位）。"""

    PING = 0x1
    STATUS = 0x2
    AUTH_CHALLENGE = 0x3
    AUTH_PROOF = 0x4
    GESTURE = 0x5
    APPROVAL_PROMPT = 0x6
    AUDIO_CHUNK = 0x7
    QUEUE_ACK = 0x8
    BOT_SWITCH = 0x9
    ERROR = 0xA


FRAME_TYPE_TO_NAME: dict[BbpBleFrameType, str] = {
    BbpBleFrameType.PING: "ping",
    BbpBleFrameType.STATUS: "status",
    BbpBleFrameType.AUTH_CHALLENGE: "auth_challenge",
    BbpBleFrameType.AUTH_PROOF: "auth_proof",
    BbpBleFrameType.GESTURE: "gesture",
    BbpBleFrameType.APPROVAL_PROMPT: "approval_prompt",
    BbpBleFrameType.AUDIO_CHUNK: "audio_chunk",
    BbpBleFrameType.QUEUE_ACK: "queue_ack",
    BbpBleFrameType.BOT_SWITCH: "bot_switch",
    BbpBleFrameType.ERROR: "error",
}
NAME_TO_FRAME_TYPE: dict[str, BbpBleFrameType] = {v: k for k, v in FRAME_TYPE_TO_NAME.items()}


class BbpBleFlags(IntFlag):
    """BBP-BLE/1.0 帧头第 4 字节标志位（bit3..7 保留置零）。"""

    NONE = 0x00
    END_OF_STREAM = 1 << 0
    ENCRYPTED = 1 << 1
    OFFLINE_REPLAY = 1 << 2
    RESERVED_MASK = 0xF8


class BbpBleGesture(IntEnum):
    """BBP-BLE/1.0 七种物理按键与手势事件枚举。"""

    PTT_PRESS = 0x01
    PTT_RELEASE = 0x02
    DOUBLE_PRESS = 0x03
    LONG_PRESS = 0x04
    APPROVAL_APPROVE = 0x05
    APPROVAL_DENY = 0x06
    BOT_NEXT = 0x07


GESTURE_TO_NAME: dict[BbpBleGesture, str] = {
    BbpBleGesture.PTT_PRESS: "ptt_press",
    BbpBleGesture.PTT_RELEASE: "ptt_release",
    BbpBleGesture.DOUBLE_PRESS: "double_press",
    BbpBleGesture.LONG_PRESS: "long_press",
    BbpBleGesture.APPROVAL_APPROVE: "approval_approve",
    BbpBleGesture.APPROVAL_DENY: "approval_deny",
    BbpBleGesture.BOT_NEXT: "bot_next",
}
NAME_TO_GESTURE: dict[str, BbpBleGesture] = {v: k for k, v in GESTURE_TO_NAME.items()}


class BbpBleDeviceMode(IntEnum):
    """挂件端运行模式枚举。"""

    IDLE = 0
    RECORDING = 1
    APPROVAL_PENDING = 2
    BOT_SELECT = 3
    RECOVERY = 0xFF


class BbpBleStatusFlag(IntFlag):
    """挂件状态帧中的能力与安全标志位。"""

    NONE = 0x00
    RECOVERY = 1 << 0
    AUTHENTICATED = 1 << 1
    RESET_HOLD_ALLOWED = 1 << 2


class BbpBleQueueOp(IntEnum):
    """离线音频队列确认与拉取子操作码（承载于 queue_ack 帧）。"""

    QUERY_STATUS = 0x01
    FETCH_SEGMENT = 0x02
    ACK_CLEAR = 0x03
    SEGMENT_META = 0x04


class BbpBleBotSwitchAction(IntEnum):
    """智能体切换帧动作码。"""

    REQUEST = 0x01
    RESULT_OK = 0x02
    RESULT_ERR = 0x03
    NEXT = 0x04
    PREV = 0x05


class BbpBleErrorCode(IntEnum):
    """BBP-BLE/1.0 结构化错误回执码。"""

    UNSUPPORTED = 1
    INVALID_LENGTH = 2
    INVALID_VALUE = 3
    BUSY = 4
    NOT_PROVISIONED = 5
    AUTH_REQUIRED = 6
    INSECURE = 7
    RECOVERY_MODE = 8
    AUTH_REJECTED = 9
    APPROVAL_EXPIRED = 10


# ==============================================================================
# 2. BBP-Lite/1.0 上行控制信封与 16 字节大端音频帧头常量
# ==============================================================================

BBP_LITE_VERSION = "1.0"
BBP_LITE_AUDIO_MAGIC = b"BB"
BBP_LITE_AUDIO_VERSION = 1
BBP_LITE_AUDIO_HEADER_LEN = 16
BBP_LITE_AUDIO_MAX_PAYLOAD = 16384
BBP_LITE_GUIDE_MAX_UTF8_BYTES = 4096


class BbpLiteAudioFlags(IntFlag):
    """BBP-Lite/1.0 音频帧头低 4 位标志。"""

    NONE = 0x00
    END_OF_STREAM = 1 << 0
    OFFLINE_REPLAY = 1 << 1
    RESERVED_MASK = 0x0C


class BbpLiteCodec(IntEnum):
    """BBP-Lite/1.0 音频编解码枚举（16 字节帧头第 4 字节）。"""

    OPUS = 0x01
    LC3 = 0x02
    PCM16LE = 0x03


CODEC_TO_NAME: dict[BbpLiteCodec, str] = {
    BbpLiteCodec.OPUS: "opus",
    BbpLiteCodec.LC3: "lc3",
    BbpLiteCodec.PCM16LE: "pcm16le",
}
NAME_TO_CODEC: dict[str, BbpLiteCodec] = {v: k for k, v in CODEC_TO_NAME.items()}


class BbpLiteSampleRateCode(IntEnum):
    """BBP-Lite/1.0 采样率编码（16 字节帧头第 5 字节）。"""

    HZ_16000 = 0x01
    HZ_24000 = 0x02
    HZ_8000 = 0x03
    HZ_48000 = 0x04


SAMPLE_RATE_CODE_TO_HZ: dict[BbpLiteSampleRateCode, int] = {
    BbpLiteSampleRateCode.HZ_16000: 16000,
    BbpLiteSampleRateCode.HZ_24000: 24000,
    BbpLiteSampleRateCode.HZ_8000: 8000,
    BbpLiteSampleRateCode.HZ_48000: 48000,
}
HZ_TO_SAMPLE_RATE_CODE: dict[int, BbpLiteSampleRateCode] = {
    v: k for k, v in SAMPLE_RATE_CODE_TO_HZ.items()
}


class BbpLiteFrameMsCode(IntEnum):
    """BBP-Lite/1.0 音频帧时长编码（16 字节帧头第 6 字节低 4 位）。"""

    MS_10 = 0x1
    MS_20 = 0x2
    MS_40 = 0x3
    MS_60 = 0x4


FRAME_MS_CODE_TO_MS: dict[BbpLiteFrameMsCode, int] = {
    BbpLiteFrameMsCode.MS_10: 10,
    BbpLiteFrameMsCode.MS_20: 20,
    BbpLiteFrameMsCode.MS_40: 40,
    BbpLiteFrameMsCode.MS_60: 60,
}
MS_TO_FRAME_MS_CODE: dict[int, BbpLiteFrameMsCode] = {
    v: k for k, v in FRAME_MS_CODE_TO_MS.items()
}


def max_att_payload(mtu: int) -> int:
    """计算合法属性传输单元对应的单次最大 GATT 特征载荷字节数。

    依据物理约束，属性传输单元不得低于 100 字节；单次有效载荷上限为
    ``min(mtu - 3, 512)``。当 ``mtu == 100`` 时，上限精确为 97 字节；
    当 ``mtu == 247`` 时，上限精确为 244 字节（正好容纳 BBP-BLE/1.0 完整单帧）。
    """
    from .exceptions import AttMtuTooSmallError

    if not isinstance(mtu, int) or isinstance(mtu, bool) or mtu < BBP_BLE_MIN_ATT_MTU:
        raise AttMtuTooSmallError(
            f"属性传输单元非法或低于最小合法门限 {BBP_BLE_MIN_ATT_MTU} 字节: {mtu!r}"
        )
    return min(mtu - ATT_HEADER_BYTES, BBP_BLE_MAX_ATT_VALUE)
