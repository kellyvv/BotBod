// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 BotBod Contributors
//
// NDJSON 双向协议模型、错误定义、标签表与线程安全取消令牌。

import Foundation

/// 桥接核全局常量与默认目标应用配置。
enum HostConstants {
    static let binaryName = "botbod-skydive-host"
    static let version = "0.1.0"
    static let protocolVersion = "botbod-skydive-host/1.0"

    static let defaultHostBundleID = "com.openai.codex"
    static let defaultSkydiveBundleID = "com.openai.sky.dive"
    static let defaultTeamIdentifier = "2DC432GLL2"
    static let defaultAllowUnverifiedHost = false

    static let replyWindowTitle = "BotBod Skydive Result"
    static let probePrefix = "Task: "
    static let maxLineBytes = 2 * 1024 * 1024
    static let defaultTimeoutSeconds: Double = 90.0
    static let minTimeoutSeconds: Double = 5.0
    static let maxTimeoutSeconds: Double = 1800.0
}

/// 集中维护的无障碍与菜单栏标签集合，便于中英文扩展。
enum UILabels {
    static let openSkydiveButtons = ["打开 Skydive", "Open Skydive"]
    static let showSidebarMenuItems = ["显示侧边栏", "Show Sidebar"]

    static let sessionMenus = ["Session"]
    static let appMenus = ["Skydive"]
    static let continueSetupItems = ["Continue Setup…", "Continue Setup...", "Continue Setup"]
    static let hideComposerItems = ["Hide Composer"]
    static let showComposerItems = ["Show Composer"]
    static let startVoiceItems = ["Start Voice"]
    static let stopVoiceItems = ["Stop Voice"]
    static let stopSkydiveItems = ["Stop Skydive"]
    static let stopSkydiveAndHideItems = ["Stop Skydive and Hide Composer"]
    static let quitSkydiveItems = ["Quit Skydive"]

    static let launcherWindowTitles = ["Skydive Launcher", "Skydive"]
    static let instructionsLabels = ["Instructions"]

    /// 将标签归一化以便稳健比对（去除首尾空白、统一省略号与大小写）。
    static func normalize(_ raw: String) -> String {
        return raw
            .trimmingCharacters(in: .whitespacesAndNewlines)
            .replacingOccurrences(of: "…", with: "...")
            .lowercased()
    }

    /// 判断候选文本是否与目标标签列表中的任一项匹配。
    static func matches(_ raw: String?, anyOf candidates: [String]) -> Bool {
        guard let raw else { return false }
        let normalized = normalize(raw)
        if normalized.isEmpty { return false }
        return candidates.contains { normalize($0) == normalized }
    }
}

/// 目标宿主与 Skydive 签名校验配置。
struct TargetConfig: Equatable {
    let hostBundleID: String
    let skydiveBundleID: String
    let teamIdentifier: String
    let allowUnverifiedHost: Bool

    static let `default` = TargetConfig(
        hostBundleID: HostConstants.defaultHostBundleID,
        skydiveBundleID: HostConstants.defaultSkydiveBundleID,
        teamIdentifier: HostConstants.defaultTeamIdentifier,
        allowUnverifiedHost: HostConstants.defaultAllowUnverifiedHost
    )
}

/// 支持的操作类型。
enum OperationKind: String {
    case health
    case status
    case startVoice = "start_voice"
    case stop
    case runTask = "run_task"
}

/// 结果回传通道模式。
enum ReplyMode: String, Encodable {
    case shortcut
    case panel
}

/// Skydive 会话状态枚举。
enum SessionState: String, Encodable {
    case closed
    case onboarding
    case idle
    case voiceActive = "voice_active"
    case working
    case busy
}

/// 输入框可见状态枚举。
enum ComposerState: String, Encodable {
    case closed
    case open
    case unknown
}

/// 下行请求帧结构。
struct HostRequest: Decodable {
    let id: String
    let op: String

    let hostBundleID: String?
    let skydiveBundleID: String?
    let teamIdentifier: String?
    let allowUnverifiedHost: Bool?

    let launchIfNeeded: Bool?
    let restoreHostFocus: Bool?
    let hideComposer: Bool?
    let quit: Bool?

    let taskID: String?
    let prompt: String?
    let timeoutS: Double?
    let replyMode: String?
    let keepOpen: Bool?

    enum CodingKeys: String, CodingKey {
        case id
        case op
        case hostBundleID = "host_bundle_id"
        case skydiveBundleID = "skydive_bundle_id"
        case teamIdentifier = "team_identifier"
        case allowUnverifiedHost = "allow_unverified_host"
        case launchIfNeeded = "launch_if_needed"
        case restoreHostFocus = "restore_host_focus"
        case hideComposer = "hide_composer"
        case quit
        case taskID = "task_id"
        case prompt
        case timeoutS = "timeout_s"
        case replyMode = "reply_mode"
        case keepOpen = "keep_open"
    }

    /// 合并请求中的覆盖字段并生成生效的目标配置。
    func targetConfig() -> TargetConfig {
        let hostID = (hostBundleID?.trimmingCharacters(in: .whitespacesAndNewlines)).flatMap { $0.isEmpty ? nil : $0 }
        let skyID = (skydiveBundleID?.trimmingCharacters(in: .whitespacesAndNewlines)).flatMap { $0.isEmpty ? nil : $0 }
        let teamID = (teamIdentifier?.trimmingCharacters(in: .whitespacesAndNewlines)).flatMap { $0.isEmpty ? nil : $0 }
        return TargetConfig(
            hostBundleID: hostID ?? HostConstants.defaultHostBundleID,
            skydiveBundleID: skyID ?? HostConstants.defaultSkydiveBundleID,
            teamIdentifier: teamID ?? HostConstants.defaultTeamIdentifier,
            allowUnverifiedHost: allowUnverifiedHost ?? HostConstants.defaultAllowUnverifiedHost
        )
    }

    /// 判断请求是否显式提供了任意目标配置字段。
    var hasTargetConfigOverride: Bool {
        return hostBundleID != nil || skydiveBundleID != nil || teamIdentifier != nil || allowUnverifiedHost != nil
    }
}

/// 统一结构化错误，明确区分是否已提交与是否可重试。
struct HostError: Error, Encodable {
    let kind: String
    let message: String
    let submitted: Bool
    let retryable: Bool

    init(kind: String, message: String, submitted: Bool = false, retryable: Bool = false) {
        self.kind = kind
        self.message = message
        self.submitted = submitted
        self.retryable = retryable
    }
}

/// `health` 与 `status` 返回的数据体，显式保留可空字段的 `null` 值。
struct HealthData: Encodable, Equatable {
    let ready: Bool
    let state: String
    let desktopUnlocked: Bool
    let accessibility: Bool
    let postEvent: Bool
    let hostFound: Bool
    let hostPath: String?
    let hostVersion: String?
    let skydiveRunning: Bool
    let skydivePid: Int?
    let voiceActive: Bool
    let composer: String
    let onboardingRequired: Bool
    let detail: String

    enum CodingKeys: String, CodingKey {
        case ready
        case state
        case desktopUnlocked = "desktop_unlocked"
        case accessibility
        case postEvent = "post_event"
        case hostFound = "host_found"
        case hostPath = "host_path"
        case hostVersion = "host_version"
        case skydiveRunning = "skydive_running"
        case skydivePid = "skydive_pid"
        case voiceActive = "voice_active"
        case composer
        case onboardingRequired = "onboarding_required"
        case detail
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(ready, forKey: .ready)
        try container.encode(state, forKey: .state)
        try container.encode(desktopUnlocked, forKey: .desktopUnlocked)
        try container.encode(accessibility, forKey: .accessibility)
        try container.encode(postEvent, forKey: .postEvent)
        try container.encode(hostFound, forKey: .hostFound)
        try container.encode(hostPath, forKey: .hostPath)
        try container.encode(hostVersion, forKey: .hostVersion)
        try container.encode(skydiveRunning, forKey: .skydiveRunning)
        try container.encode(skydivePid, forKey: .skydivePid)
        try container.encode(voiceActive, forKey: .voiceActive)
        try container.encode(composer, forKey: .composer)
        try container.encode(onboardingRequired, forKey: .onboardingRequired)
        try container.encode(detail, forKey: .detail)
    }

    /// 转换为状态变化比较键。
    func stateKey() -> PublishedStateKey {
        return PublishedStateKey(
            state: state,
            composer: composer,
            voiceActive: voiceActive,
            pid: skydivePid
        )
    }

    /// 转换为 `state_changed` 事件帧。
    func stateChangedEvent() -> StateChangedEvent {
        return StateChangedEvent(
            state: state,
            composer: composer,
            voiceActive: voiceActive,
            pid: skydivePid,
            detail: detail
        )
    }
}

/// 用于抑制重复状态推送的核心状态键。
struct PublishedStateKey: Equatable {
    let state: String
    let composer: String
    let voiceActive: Bool
    let pid: Int?
}

/// `start_voice` 返回的数据体。
struct StartVoiceData: Encodable {
    let alreadyActive: Bool
    let launched: Bool
    let voiceActive: Bool
    let state: String
    let skydivePid: Int?
    let focusRestored: Bool
    let detail: String

    enum CodingKeys: String, CodingKey {
        case alreadyActive = "already_active"
        case launched
        case voiceActive = "voice_active"
        case state
        case skydivePid = "skydive_pid"
        case focusRestored = "focus_restored"
        case detail
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(alreadyActive, forKey: .alreadyActive)
        try container.encode(launched, forKey: .launched)
        try container.encode(voiceActive, forKey: .voiceActive)
        try container.encode(state, forKey: .state)
        try container.encode(skydivePid, forKey: .skydivePid)
        try container.encode(focusRestored, forKey: .focusRestored)
        try container.encode(detail, forKey: .detail)
    }
}

/// `stop` 返回的数据体。
struct StopData: Encodable {
    let wasRunning: Bool
    let stoppedVoice: Bool
    let stoppedTask: Bool
    let cancelledPendingTask: Bool
    let composerHidden: Bool
    let terminated: Bool
    let state: String
    let detail: String

    enum CodingKeys: String, CodingKey {
        case wasRunning = "was_running"
        case stoppedVoice = "stopped_voice"
        case stoppedTask = "stopped_task"
        case cancelledPendingTask = "cancelled_pending_task"
        case composerHidden = "composer_hidden"
        case terminated
        case state
        case detail
    }
}

/// `run_task` 返回的数据体。
struct RunTaskData: Encodable {
    let taskID: String
    let answer: String
    let blocked: Bool
    let mode: String
    let fallbackReason: String?
    let submitted: Bool
    let elapsedMs: Int

    enum CodingKeys: String, CodingKey {
        case taskID = "task_id"
        case answer
        case blocked
        case mode
        case fallbackReason = "fallback_reason"
        case submitted
        case elapsedMs = "elapsed_ms"
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(taskID, forKey: .taskID)
        try container.encode(answer, forKey: .answer)
        try container.encode(blocked, forKey: .blocked)
        try container.encode(mode, forKey: .mode)
        try container.encode(fallbackReason, forKey: .fallbackReason)
        try container.encode(submitted, forKey: .submitted)
        try container.encode(elapsedMs, forKey: .elapsedMs)
    }
}

/// 上行启动就绪帧。
struct ReadyEvent: Encodable {
    let type = "ready"
    let version = HostConstants.version
    let pid = Int(ProcessInfo.processInfo.processIdentifier)
    let proto = HostConstants.protocolVersion

    enum CodingKeys: String, CodingKey {
        case type
        case version
        case pid
        case proto = "protocol"
    }
}

/// 上行状态变化事件帧。
struct StateChangedEvent: Encodable {
    let type = "state_changed"
    let state: String
    let composer: String
    let voiceActive: Bool
    let pid: Int?
    let detail: String

    enum CodingKeys: String, CodingKey {
        case type
        case state
        case composer
        case voiceActive = "voice_active"
        case pid
        case detail
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(type, forKey: .type)
        try container.encode(state, forKey: .state)
        try container.encode(composer, forKey: .composer)
        try container.encode(voiceActive, forKey: .voiceActive)
        try container.encode(pid, forKey: .pid)
        try container.encode(detail, forKey: .detail)
    }
}

/// 上行任务阶段进度事件帧。
struct StageEvent: Encodable {
    let type = "stage"
    let taskID: String
    let stage: String
    let detail: String

    enum CodingKeys: String, CodingKey {
        case type
        case taskID = "task_id"
        case stage
        case detail
    }
}

/// 上行成功响应帧。
struct SuccessResponse<T: Encodable>: Encodable {
    let type = "response"
    let id: String
    let ok = true
    let data: T
}

/// 上行失败响应帧。
struct ErrorResponse: Encodable {
    let type = "response"
    let id: String
    let ok = false
    let error: HostError
}

/// 线程安全单行 JSON 编解码工具。
enum JSONCodec {
    private static func makeEncoder() -> JSONEncoder {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.withoutEscapingSlashes, .sortedKeys]
        return encoder
    }

    static func encodeLine<T: Encodable>(_ value: T) -> Data? {
        guard var data = try? makeEncoder().encode(value) else {
            return nil
        }
        data.append(0x0A)
        return data
    }

    static func decodeRequest(from data: Data) throws -> HostRequest {
        return try JSONDecoder().decode(HostRequest.self, from: data)
    }

    /// 尽力从畸形但仍为 JSON 对象的请求中提取 `id`，便于返回关联错误。
    static func extractRequestID(from data: Data) -> String {
        if let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let id = object["id"] as? String {
            return id
        }
        return ""
    }
}

/// 线程安全取消令牌，支持后台读取线程即时中断主线程等待。
final class TaskCancelToken {
    private let lock = NSLock()
    private var cancelled = false
    private var reasonText: String?
    private var handlers: [(String) -> Void] = []

    var isCancelled: Bool {
        lock.lock()
        defer { lock.unlock() }
        return cancelled
    }

    var reason: String? {
        lock.lock()
        defer { lock.unlock() }
        return reasonText
    }

    func cancel(reason: String) {
        lock.lock()
        if cancelled {
            lock.unlock()
            return
        }
        cancelled = true
        reasonText = reason
        let currentHandlers = handlers
        handlers.removeAll()
        lock.unlock()

        for handler in currentHandlers {
            handler(reason)
        }
    }

    func onCancel(_ handler: @escaping (String) -> Void) {
        lock.lock()
        if cancelled {
            let currentReason = reasonText ?? "cancelled"
            lock.unlock()
            handler(currentReason)
            return
        }
        handlers.append(handler)
        lock.unlock()
    }
}
