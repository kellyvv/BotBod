"""BotBod 自主蓝牙伴侣中继分层异常定义。"""

from __future__ import annotations


class CompanionError(Exception):
    """伴侣中继全部异常的基类。"""


class ProtocolFramingError(CompanionError):
    """空口或上行协议帧格式非法、保留位非零、长度超限或分片重组异常。"""


class AttMtuTooSmallError(CompanionError, ValueError):
    """协商的属性传输单元低于最小合法下限 100 字节。"""


class AttMtuExceededError(CompanionError, ValueError):
    """单条控制或数据报文载荷超过当前属性传输单元允许上限。"""


class GattServiceNotFoundError(CompanionError):
    """外设缺少必需的 BotBod 自主 GATT 服务或特征。"""


class GattDisconnectedError(CompanionError):
    """底层低功耗蓝牙链路已断开或中途掉线。"""


class DeviceErrorNotification(CompanionError):
    """挂件在控制通道上报了 BBP-BLE/1.0 结构化错误帧。"""

    def __init__(
        self,
        origin_frame_type: int,
        error_code: int,
        detail: str | None = None,
    ) -> None:
        self.origin_frame_type = origin_frame_type
        self.error_code = error_code
        self.detail = detail
        msg = f"挂件帧类型 {origin_frame_type:#x} 返回错误码 {error_code}"
        if detail:
            msg = f"{msg}（说明：{detail}）"
        super().__init__(msg)


class AuthRequiredError(DeviceErrorNotification):
    """尚未完成当前连接的双向设备证明即尝试受保护操作。"""


class RecoveryModeError(CompanionError):
    """挂件处于安全恢复模式，必须立即中止认证与队列拉取并向中枢告警。"""

    def __init__(self, mode: int, detail: str = "") -> None:
        self.mode = mode
        self.detail = detail
        suffix = f"（{detail}）" if detail else ""
        super().__init__(f"挂件处于恢复模式（mode={mode}）{suffix}，已拒绝继续操作")


class AuthError(CompanionError):
    """双向设备证明（bb-ble-auth-v1）握手流程失败。"""


class AuthVerificationError(AuthError):
    """挂件返回的身份证明标签未通过恒定时间 HMAC 比对校验。"""


class AuthRejectedError(AuthError):
    """挂件明确拒绝了伴侣的双向认证确认帧。"""


class PskNotProvisionedError(AuthError, DeviceErrorNotification):
    """挂件尚未通过配网写入预共享密钥，无法执行认证。"""


class AuthTimeoutError(AuthError):
    """双向设备证明等待响应超时。"""


class SessionSealError(CompanionError):
    """会话载荷密封（bb-ble-seal-v1）加解密、AAD 绑定或防重放序号校验失败。"""


class ClipIntegrityError(CompanionError):
    """离线录音完整性校验、帧边界对齐或原子落盘失败。"""


class ClipPreemptedError(CompanionError):
    """离线录音拉取过程中收到实时推键手势而主动抢占中止。"""

    def __init__(
        self,
        message: str = "收到实时推键手势，主动抢占中止离线队列同步",
        *,
        gesture: object | None = None,
    ) -> None:
        self.gesture = gesture
        super().__init__(message)


class ApprovalExpiredError(CompanionError):
    """待审批操作已超出有效期，按故障闭锁原则拒绝放行。"""


class HubRelayError(CompanionError):
    """中枢 BBP-Lite/1.0 转发或应答校验失败。"""
