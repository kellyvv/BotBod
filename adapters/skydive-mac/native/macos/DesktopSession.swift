// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 BotBod Contributors
//
// 无障碍菜单与窗口探测、经宿主安全拉起 Skydive、定向按键输入（不碰剪贴板），
// 以及 health / status / start_voice / stop / run_task 核心会话编排。

import AppKit
import ApplicationServices
import Carbon.HIToolbox
import Foundation

/// 菜单项无障碍快照。
struct MenuItemInfo {
    let element: AXUIElement
    let title: String
    let enabled: Bool
}

/// Skydive 菜单栏关键项快照（纯只读）。
struct SessionMenuSnapshot {
    let available: Bool
    let continueSetup: MenuItemInfo?
    let hideComposer: MenuItemInfo?
    let showComposer: MenuItemInfo?
    let startVoice: MenuItemInfo?
    let stopVoice: MenuItemInfo?
    let stopSkydive: MenuItemInfo?
    let stopSkydiveAndHide: MenuItemInfo?
    let quitSkydive: MenuItemInfo?

    static let empty = SessionMenuSnapshot(
        available: false,
        continueSetup: nil,
        hideComposer: nil,
        showComposer: nil,
        startVoice: nil,
        stopVoice: nil,
        stopSkydive: nil,
        stopSkydiveAndHide: nil,
        quitSkydive: nil
    )

    var isOnboarding: Bool {
        guard available else { return false }
        let hasSessionControls = hideComposer != nil || showComposer != nil || startVoice != nil || stopVoice != nil
        return (continueSetup?.enabled == true) && !hasSessionControls
    }

    var isVoiceActive: Bool {
        return stopVoice?.enabled == true
    }

    var isWorking: Bool {
        return stopSkydive?.enabled == true || stopSkydiveAndHide?.enabled == true
    }

    var composerState: ComposerState {
        if hideComposer != nil || stopSkydiveAndHide != nil {
            return .open
        }
        if showComposer != nil {
            return .closed
        }
        if isOnboarding {
            return .closed
        }
        return .unknown
    }
}

/// 正在执行的 `run_task` 活跃句柄，支持外部随时中断与幂等收尾。
final class ActiveTaskHandle {
    let requestID: String
    let taskID: String
    let clientGeneration: UInt64
    let cancelToken: TaskCancelToken
    private(set) var submitted = false

    private var replyChannel: ReplyChannel?
    private var timeoutTimer: Timer?
    private var watchTimer: Timer?
    private var finished = false
    private var completion: ((Result<RunTaskData, HostError>) -> Void)?
    private var onCleanup: (() -> Void)?

    init(
        requestID: String,
        taskID: String,
        clientGeneration: UInt64,
        cancelToken: TaskCancelToken,
        completion: @escaping (Result<RunTaskData, HostError>) -> Void,
        onCleanup: @escaping () -> Void
    ) {
        self.requestID = requestID
        self.taskID = taskID
        self.clientGeneration = clientGeneration
        self.cancelToken = cancelToken
        self.completion = completion
        self.onCleanup = onCleanup
    }

    func markSubmitted() {
        submitted = true
    }

    func attach(replyChannel: ReplyChannel) {
        if finished {
            replyChannel.close()
            return
        }
        self.replyChannel = replyChannel
    }

    func attachTimers(timeout: Timer, watch: Timer) {
        if finished {
            timeout.invalidate()
            watch.invalidate()
            return
        }
        self.timeoutTimer = timeout
        self.watchTimer = watch
    }

    func finish(_ result: Result<RunTaskData, HostError>) {
        if finished { return }
        finished = true

        timeoutTimer?.invalidate()
        timeoutTimer = nil
        watchTimer?.invalidate()
        watchTimer = nil

        replyChannel?.close()
        replyChannel = nil

        let cb = completion
        let cleanup = onCleanup
        completion = nil
        onCleanup = nil

        cleanup?()
        cb?(result)
    }

    func cancelAndFinish(kind: String = "cancelled", message: String) {
        cancelToken.cancel(reason: kind)
        finish(.failure(HostError(kind: kind, message: message, submitted: submitted, retryable: false)))
    }
}

/// 负责与宿主应用及 Skydive 交互的桌面会话管理器（所有可变操作均在主线程调用）。
final class DesktopSession {
    let guardChecker: HostGuard
    private let axMessagingTimeout: Float = 2.0

    init(guardChecker: HostGuard = HostGuard()) {
        self.guardChecker = guardChecker
    }

    // MARK: - 只读健康与状态探测

    /// 纯只读健康检查：绝不弹窗、绝不启动或激活任何应用、绝不点击任何按钮。
    func health(config: TargetConfig) -> HealthData {
        let desktopUnlocked = guardChecker.isDesktopUnlocked()
        let accessibility = guardChecker.isAccessibilityTrusted()
        let postEvent = guardChecker.canPostEvents()
        let hostResolution = guardChecker.resolveHost(config: config)
        let host = hostResolution.selected
        let skydiveLookup = guardChecker.findRunningSkydive(config: config)

        let hostFound = host != nil
        let hostPath = host?.url.path
        let hostVersion = host?.bundleVersion ?? host?.shortVersion

        switch skydiveLookup {
        case .notRunning:
            let detail = makeIdleOrEnvDetail(
                desktopUnlocked: desktopUnlocked,
                accessibility: accessibility,
                postEvent: postEvent,
                hostResolution: hostResolution,
                skydiveRunning: false
            )
            let hasEmbedded = host?.hasEmbeddedSkydive ?? false
            let ready = desktopUnlocked && accessibility && postEvent && hostFound && hasEmbedded
            return HealthData(
                ready: ready,
                state: SessionState.closed.rawValue,
                desktopUnlocked: desktopUnlocked,
                accessibility: accessibility,
                postEvent: postEvent,
                hostFound: hostFound,
                hostPath: hostPath,
                hostVersion: hostVersion,
                skydiveRunning: false,
                skydivePid: nil,
                voiceActive: false,
                composer: ComposerState.closed.rawValue,
                onboardingRequired: false,
                detail: detail
            )

        case let .unverified(pid, reason):
            return HealthData(
                ready: false,
                state: SessionState.closed.rawValue,
                desktopUnlocked: desktopUnlocked,
                accessibility: accessibility,
                postEvent: postEvent,
                hostFound: hostFound,
                hostPath: hostPath,
                hostVersion: hostVersion,
                skydiveRunning: true,
                skydivePid: Int(pid),
                voiceActive: false,
                composer: ComposerState.unknown.rawValue,
                onboardingRequired: false,
                detail: "skydive_signature_invalid: \(reason)"
            )

        case let .verified(app):
            let pid = Int(app.processIdentifier)
            guard accessibility else {
                return HealthData(
                    ready: false,
                    state: SessionState.busy.rawValue,
                    desktopUnlocked: desktopUnlocked,
                    accessibility: false,
                    postEvent: postEvent,
                    hostFound: hostFound,
                    hostPath: hostPath,
                    hostVersion: hostVersion,
                    skydiveRunning: true,
                    skydivePid: pid,
                    voiceActive: false,
                    composer: ComposerState.unknown.rawValue,
                    onboardingRequired: false,
                    detail: "accessibility_permission_required"
                )
            }

            let menu = readSessionMenu(for: app.processIdentifier, includeQuit: false)
            let (state, detail, onboarding) = classifyState(from: menu)
            let hasEmbedded = host?.hasEmbeddedSkydive ?? false
            let ready = desktopUnlocked && accessibility && postEvent && hostFound && hasEmbedded && !onboarding
            let finalDetail: String
            if !desktopUnlocked {
                finalDetail = "desktop_locked"
            } else if !postEvent {
                finalDetail = "post_event_permission_required"
            } else if !hostFound {
                finalDetail = hostResolution.unverifiedReason != nil ? "host_signature_invalid" : "host_not_found"
            } else {
                finalDetail = detail
            }
            return HealthData(
                ready: ready,
                state: state.rawValue,
                desktopUnlocked: desktopUnlocked,
                accessibility: accessibility,
                postEvent: postEvent,
                hostFound: hostFound,
                hostPath: hostPath,
                hostVersion: hostVersion,
                skydiveRunning: true,
                skydivePid: pid,
                voiceActive: menu.isVoiceActive,
                composer: menu.composerState.rawValue,
                onboardingRequired: onboarding,
                detail: finalDetail
            )
        }
    }

    private func makeIdleOrEnvDetail(
        desktopUnlocked: Bool,
        accessibility: Bool,
        postEvent: Bool,
        hostResolution: HostResolution,
        skydiveRunning: Bool
    ) -> String {
        if !desktopUnlocked { return "desktop_locked" }
        if !accessibility { return "accessibility_permission_required" }
        if !postEvent { return "post_event_permission_required" }
        if let unverified = hostResolution.unverifiedReason, hostResolution.selected == nil {
            return "host_signature_invalid: \(unverified)"
        }
        guard let host = hostResolution.selected else {
            return "host_not_found"
        }
        if !host.hasEmbeddedSkydive && !skydiveRunning {
            return "host_found_without_embedded_skydive"
        }
        return skydiveRunning ? "ok" : "skydive_closed"
    }

    private func classifyState(from menu: SessionMenuSnapshot) -> (SessionState, String, Bool) {
        if !menu.available {
            return (.busy, "session_menu_unavailable", false)
        }
        if menu.isOnboarding {
            return (.onboarding, "onboarding_required", true)
        }
        if menu.isVoiceActive {
            return (.voiceActive, "voice_active", false)
        }
        if menu.isWorking {
            return (.working, "working", false)
        }
        if menu.startVoice != nil || menu.hideComposer != nil || menu.showComposer != nil {
            return (.idle, "idle", false)
        }
        return (.busy, "session_busy", false)
    }

    // MARK: - 语音启动与停止

    /// 启动 Skydive 原生语音会话（直接走菜单栏 Session，绝不擅自点击 Stop Voice）。
    func startVoice(
        config: TargetConfig,
        launchIfNeeded: Bool,
        restoreHostFocus: Bool,
        cancelToken: TaskCancelToken
    ) throws -> StartVoiceData {
        try requireInteractivePermissions()

        var launched = false
        var previousFrontApp: NSRunningApplication?
        let skydiveApp: NSRunningApplication

        switch guardChecker.findRunningSkydive(config: config) {
        case let .verified(app):
            skydiveApp = app
        case let .unverified(_, reason):
            throw HostError(kind: "skydive_signature_invalid", message: "运行中的 Skydive 代码签名校验失败: \(reason)")
        case .notRunning:
            guard launchIfNeeded else {
                throw HostError(kind: "skydive_not_running", message: "Skydive 未运行，且 launch_if_needed 为 false。", retryable: true)
            }
            previousFrontApp = captureRestorableFrontApp(config: config)
            skydiveApp = try launchSkydiveViaHost(config: config, cancelToken: cancelToken)
            launched = true
        }

        try checkCancelled(cancelToken, submitted: false)

        var menu = readSessionMenu(for: skydiveApp.processIdentifier, includeQuit: false)
        if !menu.available {
            _ = waitUntil(timeout: 3.0, interval: 0.1, cancelToken: cancelToken) {
                menu = self.readSessionMenu(for: skydiveApp.processIdentifier, includeQuit: false)
                return menu.available
            }
            try checkCancelled(cancelToken, submitted: false)
        }

        if menu.isOnboarding {
            throw HostError(kind: "onboarding_required", message: "Skydive 尚未完成首次引导（检测到 Continue Setup），请先在桌面完成设置。")
        }

        if menu.isVoiceActive {
            let restored = launched && restoreHostFocus ? restoreFrontApp(previousFrontApp, avoiding: skydiveApp) : false
            return StartVoiceData(
                alreadyActive: true,
                launched: launched,
                voiceActive: true,
                state: SessionState.voiceActive.rawValue,
                skydivePid: Int(skydiveApp.processIdentifier),
                focusRestored: restored,
                detail: "voice_already_active"
            )
        }

        // 若 Start Voice 暂不在菜单中，尝试先点击 Show Composer 再等待。
        if menu.startVoice == nil || menu.startVoice?.enabled == false {
            if let showItem = menu.showComposer, showItem.enabled {
                _ = pressMenuItem(showItem)
                _ = waitUntil(timeout: 2.0, interval: 0.1, cancelToken: cancelToken) {
                    menu = self.readSessionMenu(for: skydiveApp.processIdentifier, includeQuit: false)
                    return menu.isVoiceActive || (menu.startVoice?.enabled == true)
                }
                try checkCancelled(cancelToken, submitted: false)
                if menu.isVoiceActive {
                    let restored = launched && restoreHostFocus ? restoreFrontApp(previousFrontApp, avoiding: skydiveApp) : false
                    return StartVoiceData(
                        alreadyActive: true,
                        launched: launched,
                        voiceActive: true,
                        state: SessionState.voiceActive.rawValue,
                        skydivePid: Int(skydiveApp.processIdentifier),
                        focusRestored: restored,
                        detail: "voice_already_active"
                    )
                }
            }
        }

        guard let startItem = menu.startVoice, startItem.enabled else {
            throw HostError(kind: "start_voice_unavailable", message: "未找到可用的 Start Voice 菜单项。", retryable: true)
        }

        guard pressMenuItem(startItem) else {
            throw HostError(kind: "start_voice_failed", message: "触发 Start Voice 菜单项失败。", retryable: true)
        }

        var confirmed = false
        _ = waitUntil(timeout: 3.0, interval: 0.1, cancelToken: cancelToken) {
            let latest = self.readSessionMenu(for: skydiveApp.processIdentifier, includeQuit: false)
            if latest.isVoiceActive {
                confirmed = true
                return true
            }
            return false
        }
        try checkCancelled(cancelToken, submitted: false)

        guard confirmed else {
            throw HostError(kind: "start_voice_timeout", message: "点击 Start Voice 后 3 秒内未确认进入语音态。", retryable: true)
        }

        let restored = launched && restoreHostFocus ? restoreFrontApp(previousFrontApp, avoiding: skydiveApp) : false
        return StartVoiceData(
            alreadyActive: false,
            launched: launched,
            voiceActive: true,
            state: SessionState.voiceActive.rawValue,
            skydivePid: Int(skydiveApp.processIdentifier),
            focusRestored: restored,
            detail: "voice_started"
        )
    }

    /// 停止 Skydive 语音与运行中任务，并按需隐藏输入框或退出应用。
    func stop(
        config: TargetConfig,
        hideComposer: Bool,
        quit: Bool,
        cancelledPendingTask: Bool
    ) throws -> StopData {
        let skydiveApp: NSRunningApplication
        switch guardChecker.findRunningSkydive(config: config) {
        case .notRunning:
            return StopData(
                wasRunning: false,
                stoppedVoice: false,
                stoppedTask: false,
                cancelledPendingTask: cancelledPendingTask,
                composerHidden: false,
                terminated: false,
                state: SessionState.closed.rawValue,
                detail: cancelledPendingTask ? "cancelled_pending_task_skydive_closed" : "skydive_not_running"
            )
        case let .unverified(_, reason):
            throw HostError(kind: "skydive_signature_invalid", message: "运行中的 Skydive 代码签名校验失败: \(reason)")
        case let .verified(app):
            skydiveApp = app
        }

        var stoppedVoice = false
        var stoppedTask = false
        var composerHidden = false
        var terminated = false

        if !guardChecker.isAccessibilityTrusted() {
            if quit {
                terminated = terminateApp(skydiveApp, pid: skydiveApp.processIdentifier, allowMenuFallback: false)
                return StopData(
                    wasRunning: true,
                    stoppedVoice: false,
                    stoppedTask: false,
                    cancelledPendingTask: cancelledPendingTask,
                    composerHidden: false,
                    terminated: terminated,
                    state: terminated ? SessionState.closed.rawValue : SessionState.busy.rawValue,
                    detail: terminated ? "terminated_without_accessibility" : "terminate_failed"
                )
            }
            throw HostError(kind: "accessibility_denied", message: "缺少辅助功能权限，无法操作 Skydive 菜单。")
        }

        let pid = skydiveApp.processIdentifier
        let noCancel = TaskCancelToken()

        // 1. 若 Stop Voice 启用则先停止语音。
        var menu = readSessionMenu(for: pid, includeQuit: false)
        if let stopVoiceItem = menu.stopVoice, stopVoiceItem.enabled {
            if pressMenuItem(stopVoiceItem) {
                stoppedVoice = true
                _ = waitUntil(timeout: 1.5, interval: 0.08, cancelToken: noCancel) {
                    !self.readSessionMenu(for: pid, includeQuit: false).isVoiceActive
                }
            }
        }

        // 2. 若 Stop Skydive 启用则停止任务。
        menu = readSessionMenu(for: pid, includeQuit: false)
        if let stopItem = menu.stopSkydive, stopItem.enabled {
            if pressMenuItem(stopItem) {
                stoppedTask = true
                _ = waitUntil(timeout: 1.5, interval: 0.08, cancelToken: noCancel) {
                    let latest = self.readSessionMenu(for: pid, includeQuit: false)
                    return latest.stopSkydive?.enabled != true
                }
            }
        }

        // 3. 若仍处于运行态且 Stop Skydive and Hide Composer 启用则点击。
        menu = readSessionMenu(for: pid, includeQuit: false)
        if menu.isWorking, let stopAndHide = menu.stopSkydiveAndHide, stopAndHide.enabled {
            if pressMenuItem(stopAndHide) {
                stoppedTask = true
                composerHidden = true
                _ = waitUntil(timeout: 1.0, interval: 0.08, cancelToken: noCancel) {
                    !self.readSessionMenu(for: pid, includeQuit: false).isWorking
                }
            }
        }

        // 4. 若请求隐藏输入框且 Hide Composer 启用则点击。
        if hideComposer {
            menu = readSessionMenu(for: pid, includeQuit: false)
            if let hideItem = menu.hideComposer, hideItem.enabled {
                if pressMenuItem(hideItem) {
                    composerHidden = true
                    pumpRunLoop(seconds: 0.2, cancelToken: noCancel)
                }
            }
        }

        // 5. 若请求退出则终止应用。
        if quit {
            terminated = terminateApp(skydiveApp, pid: pid, allowMenuFallback: true)
        }

        let finalState: String
        if terminated || skydiveApp.isTerminated {
            finalState = SessionState.closed.rawValue
        } else {
            let latest = readSessionMenu(for: pid, includeQuit: false)
            finalState = classifyState(from: latest).0.rawValue
        }

        return StopData(
            wasRunning: true,
            stoppedVoice: stoppedVoice,
            stoppedTask: stoppedTask,
            cancelledPendingTask: cancelledPendingTask,
            composerHidden: composerHidden,
            terminated: terminated,
            state: finalState,
            detail: "stopped"
        )
    }

    private func terminateApp(_ app: NSRunningApplication, pid: pid_t, allowMenuFallback: Bool) -> Bool {
        let noCancel = TaskCancelToken()
        var issued = app.terminate()
        if !issued && allowMenuFallback {
            let menu = readSessionMenu(for: pid, includeQuit: true)
            if let quitItem = menu.quitSkydive, quitItem.enabled {
                issued = pressMenuItem(quitItem)
            }
        }
        guard issued else { return app.isTerminated }
        return waitUntil(timeout: 2.0, interval: 0.1, cancelToken: noCancel) {
            app.isTerminated
        }
    }

    // MARK: - 任务提交与非阻塞回传等待

    /// 校验、安全注入并提交任务；提交确认后通过定时器和回调非阻塞等待结果回传。
    func startRunTask(
        handle: ActiveTaskHandle,
        config: TargetConfig,
        prompt: String,
        timeoutSeconds: Double,
        replyMode: ReplyMode,
        keepOpen: Bool,
        launchIfNeeded: Bool,
        restoreHostFocus: Bool,
        onStage: @escaping (String, String) -> Void
    ) {
        let startedAt = Date()
        let cancelToken = handle.cancelToken
        var previousFrontApp: NSRunningApplication?
        var trackedSkydiveApp: NSRunningApplication?

        do {
            try requireInteractivePermissions()
            try checkCancelled(cancelToken, submitted: false)

            previousFrontApp = captureRestorableFrontApp(config: config)
            let skydiveApp: NSRunningApplication

            switch guardChecker.findRunningSkydive(config: config) {
            case let .verified(app):
                skydiveApp = app
            case let .unverified(_, reason):
                throw HostError(kind: "skydive_signature_invalid", message: "运行中的 Skydive 代码签名校验失败: \(reason)")
            case .notRunning:
                guard launchIfNeeded else {
                    throw HostError(kind: "skydive_not_running", message: "Skydive 未运行，且 launch_if_needed 为 false。", retryable: true)
                }
                onStage("launching", "正在通过宿主应用拉起 Skydive")
                skydiveApp = try launchSkydiveViaHost(config: config, cancelToken: cancelToken)
            }
            trackedSkydiveApp = skydiveApp

            try checkCancelled(cancelToken, submitted: false)

            let pid = skydiveApp.processIdentifier
            let appElement = makeApplicationElement(pid: pid)
            var menu = readSessionMenu(for: pid, includeQuit: false)
            if !menu.available {
                _ = waitUntil(timeout: 3.0, interval: 0.1, cancelToken: cancelToken) {
                    menu = self.readSessionMenu(for: pid, includeQuit: false)
                    return menu.available
                }
                try checkCancelled(cancelToken, submitted: false)
            }

            if !menu.available {
                throw HostError(kind: "session_menu_unavailable", message: "无法读取 Skydive Session 菜单。", retryable: true)
            }
            if menu.isOnboarding {
                throw HostError(kind: "onboarding_required", message: "Skydive 尚未完成首次引导，请先在桌面完成设置。")
            }
            if menu.isVoiceActive {
                throw HostError(kind: "busy", message: "Skydive 正在进行原生语音会话，请先显式调用 stop。", retryable: true)
            }
            if menu.isWorking {
                throw HostError(kind: "busy", message: "Skydive 当前正在执行其他任务。", retryable: true)
            }

            onStage("opening_composer", "正在打开并定位 Skydive 输入框")
            var textArea = try openAndLocateComposer(
                app: skydiveApp,
                appElement: appElement,
                initialMenu: menu,
                cancelToken: cancelToken
            )
            try checkCancelled(cancelToken, submitted: false)

            // 检查是否已有他人草稿，绝不覆盖。
            let existingDraft = readTextAreaValue(textArea)
            if !existingDraft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                throw HostError(kind: "draft_present", message: "Skydive 输入框中已存在未发送草稿，已中止以避免覆盖。")
            }

            // 在写入并提交前先准备好回传通道（热键失败则降级为直接显示浮窗）。
            let blockedToken = generateBlockedToken()
            let replyChannel = ReplyChannel()
            handle.attach(replyChannel: replyChannel)

            var actualMode: ReplyMode = replyMode
            var fallbackReason: String?

            let finishFromReply: (ReplyOutcome) -> Void = { [weak self] outcome in
                guard let self else { return }
                let elapsedMs = Int(Date().timeIntervalSince(startedAt) * 1000.0)
                switch outcome {
                case let .submitted(rawText):
                    let cleaned = ReplyChannel.sanitizeReplyText(rawText)
                    onStage("received", "已收到任务回传结果")
                    let blockedPrefix = "BLOCKED-\(blockedToken):"
                    let isBlocked: Bool
                    let finalAnswer: String
                    if cleaned.hasPrefix(blockedPrefix) {
                        isBlocked = true
                        let stripped = cleaned.dropFirst(blockedPrefix.count).trimmingCharacters(in: .whitespacesAndNewlines)
                        finalAnswer = stripped.isEmpty ? cleaned : stripped
                    } else {
                        isBlocked = false
                        finalAnswer = cleaned
                    }
                    if !keepOpen && !skydiveApp.isTerminated {
                        let latestMenu = self.readSessionMenu(for: pid, includeQuit: false)
                        if let hideItem = latestMenu.hideComposer, hideItem.enabled {
                            _ = self.pressMenuItem(hideItem)
                        }
                    }
                    if restoreHostFocus && previousFrontApp != nil {
                        _ = self.restoreFrontApp(previousFrontApp, avoiding: skydiveApp)
                    }
                    handle.finish(.success(RunTaskData(
                        taskID: handle.taskID,
                        answer: finalAnswer,
                        blocked: isBlocked,
                        mode: actualMode.rawValue,
                        fallbackReason: fallbackReason,
                        submitted: true,
                        elapsedMs: max(0, elapsedMs)
                    )))

                case let .cancelled(reason):
                    if restoreHostFocus && previousFrontApp != nil {
                        _ = self.restoreFrontApp(previousFrontApp, avoiding: skydiveApp)
                    }
                    handle.finish(.failure(HostError(
                        kind: "cancelled",
                        message: "回传窗口已取消（\(reason)）。",
                        submitted: handle.submitted,
                        retryable: false
                    )))
                }
            }

            let prepared = replyChannel.prepare(
                requestedMode: replyMode,
                taskID: handle.taskID,
                onOpened: {
                    onStage("reply_opened", "回传悬浮窗已打开")
                },
                onComplete: finishFromReply
            )
            actualMode = prepared.mode
            fallbackReason = prepared.fallbackReason

            // 若回传浮窗在提交前已显示，需重新激活 Skydive 并重新定位输入框焦点。
            if actualMode == .panel {
                pumpRunLoop(seconds: 0.12, cancelToken: cancelToken)
                try checkCancelled(cancelToken, submitted: false)
                _ = activateAppAndWait(skydiveApp, timeout: 1.5, cancelToken: cancelToken)
                if let relocated = findInstructionsTextArea(in: appElement) {
                    textArea = relocated
                }
            }

            // 焦点探针验证：定向输入 "Task: " 并校验焦点与值完全匹配。
            try focusAndVerifyProbe(
                app: skydiveApp,
                appElement: appElement,
                textArea: textArea,
                cancelToken: cancelToken
            )
            onStage("focus_verified", "已完成输入框焦点与探针前缀校验")

            // 写入附带回传说明的正文并校验整段草稿。
            let bodyPayload = buildTaskPayload(
                prompt: prompt,
                mode: actualMode,
                blockedToken: blockedToken
            )
            let expectedDraft = HostConstants.probePrefix + bodyPayload
            do {
                try writeAndVerifyDraft(
                    pid: pid,
                    appElement: appElement,
                    textArea: textArea,
                    payload: bodyPayload,
                    expectedDraft: expectedDraft,
                    cancelToken: cancelToken
                )
                try checkCancelled(cancelToken, submitted: false)
            } catch {
                clearOwnedProbeDraft(textArea, expectedPrefix: HostConstants.probePrefix)
                throw error
            }

            // 仅按一次回车提交，立即标记 submitted = true，绝不自动重发。
            guard postKeyPress(to: pid, keyCode: CGKeyCode(kVK_Return), flags: []) else {
                clearOwnedProbeDraft(textArea, expectedPrefix: HostConstants.probePrefix)
                throw HostError(kind: "submit_key_failed", message: "发送回车提交按键失败。", submitted: false, retryable: false)
            }
            handle.markSubmitted()
            onStage("sent", "任务已发送至 Skydive")

            // 等待草稿清空或菜单进入运行态以确认提交生效。
            var confirmed = false
            _ = waitUntil(timeout: 3.0, interval: 0.08, cancelToken: cancelToken) {
                let currentVal = self.readTextAreaValue(textArea)
                if currentVal.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    confirmed = true
                    return true
                }
                if self.findInstructionsTextArea(in: appElement) == nil {
                    confirmed = true
                    return true
                }
                if self.readSessionMenu(for: pid, includeQuit: false).isWorking {
                    confirmed = true
                    return true
                }
                return false
            }

            if cancelToken.isCancelled {
                handle.finish(.failure(HostError(
                    kind: "cancelled",
                    message: "任务在提交确认阶段被取消。",
                    submitted: true,
                    retryable: false
                )))
                return
            }

            guard confirmed else {
                handle.finish(.failure(HostError(
                    kind: "submission_unconfirmed",
                    message: "回车后 3 秒内未检测到草稿清空或任务启动，未自动重发。",
                    submitted: true,
                    retryable: false
                )))
                return
            }

            onStage("working", "Skydive 正在处理任务，等待回传结果")

            // 非阻塞等待阶段：挂载超时定时器与进程存活监视定时器。
            let elapsed = Date().timeIntervalSince(startedAt)
            let remaining = max(1.0, timeoutSeconds - elapsed)
            let timeoutTimer = Timer.scheduledTimer(withTimeInterval: remaining, repeats: false) { [weak self] _ in
                if let self, restoreHostFocus && previousFrontApp != nil {
                    _ = self.restoreFrontApp(previousFrontApp, avoiding: skydiveApp)
                }
                handle.finish(.failure(HostError(
                    kind: "timeout",
                    message: "等待 Skydive 回传结果超时（\(Int(timeoutSeconds.rounded())) 秒）。",
                    submitted: true,
                    retryable: false
                )))
            }

            let watchTimer = Timer.scheduledTimer(withTimeInterval: 0.5, repeats: true) { [weak self] _ in
                guard let self else { return }
                if skydiveApp.isTerminated {
                    if restoreHostFocus && previousFrontApp != nil {
                        _ = self.restoreFrontApp(previousFrontApp, avoiding: skydiveApp)
                    }
                    handle.finish(.failure(HostError(
                        kind: "skydive_exited",
                        message: "等待回传期间 Skydive 已退出。",
                        submitted: true,
                        retryable: false
                    )))
                }
            }
            handle.attachTimers(timeout: timeoutTimer, watch: watchTimer)
        } catch let hostError as HostError {
            if restoreHostFocus, let sky = trackedSkydiveApp, previousFrontApp != nil {
                _ = restoreFrontApp(previousFrontApp, avoiding: sky)
            }
            handle.finish(.failure(hostError))
        } catch {
            if restoreHostFocus, let sky = trackedSkydiveApp, previousFrontApp != nil {
                _ = restoreFrontApp(previousFrontApp, avoiding: sky)
            }
            handle.finish(.failure(HostError(
                kind: "internal_error",
                message: error.localizedDescription,
                submitted: handle.submitted,
                retryable: false
            )))
        }
    }

    private func openAndLocateComposer(
        app: NSRunningApplication,
        appElement: AXUIElement,
        initialMenu: SessionMenuSnapshot,
        cancelToken: TaskCancelToken
    ) throws -> AXUIElement {
        let pid = app.processIdentifier
        var menu = initialMenu

        if let showItem = menu.showComposer, showItem.enabled {
            _ = pressMenuItem(showItem)
            pumpRunLoop(seconds: 0.25, cancelToken: cancelToken)
            try checkCancelled(cancelToken, submitted: false)
        }

        _ = activateAppAndWait(app, timeout: 1.5, cancelToken: cancelToken)
        pumpRunLoop(seconds: 0.15, cancelToken: cancelToken)

        if let area = findInstructionsTextArea(in: appElement) {
            return area
        }

        // 冷启动未激活时 SwiftUI 可能先暴露空子元素；若 Hide Composer 存在则执行一次隐藏/恢复刷新。
        menu = readSessionMenu(for: pid, includeQuit: false)
        if menu.hideComposer != nil {
            app.hide()
            pumpRunLoop(seconds: 0.15, cancelToken: cancelToken)
            app.unhide()
            pumpRunLoop(seconds: 0.15, cancelToken: cancelToken)
            _ = activateAppAndWait(app, timeout: 1.5, cancelToken: cancelToken)
            pumpRunLoop(seconds: 0.25, cancelToken: cancelToken)
            try checkCancelled(cancelToken, submitted: false)
        }

        var found: AXUIElement?
        _ = waitUntil(timeout: 2.0, interval: 0.15, cancelToken: cancelToken) {
            found = self.findInstructionsTextArea(in: appElement)
            return found != nil
        }
        try checkCancelled(cancelToken, submitted: false)

        guard let found else {
            throw HostError(kind: "composer_unavailable", message: "未能定位 Skydive 输入框（Instructions）。", retryable: true)
        }
        return found
    }

    /// 仅当输入框内容以本轮写入的探针前缀开头（且写入前已校验为空）时安全清空，避免残留触发后续 draft_present。
    private func clearOwnedProbeDraft(_ textArea: AXUIElement, expectedPrefix: String) {
        let current = normalizeLineEndings(readTextAreaValue(textArea))
        guard !current.isEmpty,
              current == expectedPrefix || expectedPrefix.hasPrefix(current) || current.hasPrefix(expectedPrefix) else {
            return
        }
        _ = AXUIElementSetAttributeValue(textArea, kAXValueAttribute as CFString, "" as CFTypeRef)
    }

    private func focusAndVerifyProbe(
        app: NSRunningApplication,
        appElement: AXUIElement,
        textArea: AXUIElement,
        cancelToken: TaskCancelToken
    ) throws {
        _ = activateAppAndWait(app, timeout: 1.0, cancelToken: cancelToken)
        _ = AXUIElementSetAttributeValue(textArea, kAXFocusedAttribute as CFString, kCFBooleanTrue)
        pumpRunLoop(seconds: 0.1, cancelToken: cancelToken)

        let before = readTextAreaValue(textArea)
        if !before.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            throw HostError(kind: "draft_present", message: "写入前检测到输入框非空，已中止。", retryable: false)
        }

        guard postUnicodeText(to: app.processIdentifier, text: HostConstants.probePrefix, cancelToken: cancelToken) else {
            clearOwnedProbeDraft(textArea, expectedPrefix: HostConstants.probePrefix)
            throw HostError(kind: "focus_verification_failed", message: "投递探针前缀事件失败。", retryable: true)
        }

        var verified = false
        _ = waitUntil(timeout: 0.8, interval: 0.05, cancelToken: cancelToken) {
            let focused = self.isElementFocused(textArea, in: appElement)
            let value = self.readTextAreaValue(textArea)
            if focused && value == HostConstants.probePrefix {
                verified = true
                return true
            }
            return false
        }
        do {
            try checkCancelled(cancelToken, submitted: false)
        } catch {
            clearOwnedProbeDraft(textArea, expectedPrefix: HostConstants.probePrefix)
            throw error
        }

        guard verified else {
            let actualVal = readTextAreaValue(textArea)
            let focused = isElementFocused(textArea, in: appElement)
            clearOwnedProbeDraft(textArea, expectedPrefix: HostConstants.probePrefix)
            throw HostError(
                kind: "focus_verification_failed",
                message: "输入框焦点或探针前缀校验未通过（focused=\(focused)，值长度=\(actualVal.count)）。",
                retryable: actualVal.isEmpty
            )
        }
    }

    private func writeAndVerifyDraft(
        pid: pid_t,
        appElement: AXUIElement,
        textArea: AXUIElement,
        payload: String,
        expectedDraft: String,
        cancelToken: TaskCancelToken
    ) throws {
        let normalizedExpected = normalizeLineEndings(expectedDraft)

        // 优先使用 AXSelectedText 插入正文，速度最快且不碰系统剪贴板。
        let setStatus = AXUIElementSetAttributeValue(textArea, kAXSelectedTextAttribute as CFString, payload as CFTypeRef)
        if setStatus == .success {
            var matched = false
            _ = waitUntil(timeout: 0.35, interval: 0.05, cancelToken: cancelToken) {
                let current = self.normalizeLineEndings(self.readTextAreaValue(textArea))
                if current == normalizedExpected {
                    matched = true
                    return true
                }
                return false
            }
            if matched {
                guard isElementFocused(textArea, in: appElement) else {
                    throw HostError(kind: "draft_verification_failed", message: "正文写入后输入框失去焦点，未提交。", retryable: false)
                }
                return
            }
        }

        // 回退：仅当当前草稿为期望前缀时，分块通过 CGEvent.postToPid 定向写入剩余部分。
        try checkCancelled(cancelToken, submitted: false)
        let current = normalizeLineEndings(readTextAreaValue(textArea))
        guard normalizedExpected.hasPrefix(current), current.hasPrefix(HostConstants.probePrefix) else {
            throw HostError(kind: "draft_verification_failed", message: "AXSelectedText 写入后草稿内容不一致，已中止以避免重复写入。", retryable: false)
        }

        let remaining = String(normalizedExpected.dropFirst(current.count))
        if !remaining.isEmpty {
            guard postUnicodeText(to: pid, text: remaining, cancelToken: cancelToken) else {
                throw HostError(kind: "draft_verification_failed", message: "分块定向写入正文失败。", retryable: false)
            }
        }

        var verified = false
        _ = waitUntil(timeout: 0.8, interval: 0.06, cancelToken: cancelToken) {
            let latest = self.normalizeLineEndings(self.readTextAreaValue(textArea))
            let focused = self.isElementFocused(textArea, in: appElement)
            if focused && latest == normalizedExpected {
                verified = true
                return true
            }
            return false
        }
        try checkCancelled(cancelToken, submitted: false)

        guard verified else {
            throw HostError(kind: "draft_verification_failed", message: "整段草稿与焦点一致性校验未通过，未提交。", retryable: false)
        }
    }

    private func buildTaskPayload(prompt: String, mode: ReplyMode, blockedToken: String) -> String {
        let cleanPrompt = normalizeLineEndings(prompt).trimmingCharacters(in: .whitespacesAndNewlines)
        let openHint: String
        switch mode {
        case .shortcut:
            openHint = "When finished, press Control+Option+Command+J once to open the \"\(HostConstants.replyWindowTitle)\" popup, type your concise final plain-text answer inside it, and press Return once. (完成后请按一次 Control+Option+Command+J 打开「\(HostConstants.replyWindowTitle)」弹窗，输入最终答案并按一次回车。)"
        case .panel:
            openHint = "When finished, focus the already open \"\(HostConstants.replyWindowTitle)\" popup, type your concise final plain-text answer inside it, and press Return once. (完成后请切换到已打开的「\(HostConstants.replyWindowTitle)」弹窗，输入最终答案并按一次回车。)"
        }
        let blockedHint = "If you are blocked and cannot complete the task, start the reply with \"BLOCKED-\(blockedToken):\" followed by the reason. (若受阻无法完成，请以 \"BLOCKED-\(blockedToken):\" 开头说明原因。)"
        return "\(cleanPrompt)\n\n[Reply Instructions / 回传说明]\n\(openHint)\n\(blockedHint)"
    }

    private func generateBlockedToken() -> String {
        let alphabet = Array("ABCDEFGHJKLMNPQRSTUVWXYZ23456789")
        var result = ""
        result.reserveCapacity(4)
        for _ in 0..<4 {
            let idx = Int(UInt32.random(in: 0..<UInt32(alphabet.count)))
            result.append(alphabet[idx])
        }
        return result
    }

    // MARK: - 经宿主应用安全拉起 Skydive

    /// 绝不直接启动 Skydive.app，必须激活宿主并通过验证后的「打开 Skydive」按钮拉起。
    private func launchSkydiveViaHost(config: TargetConfig, cancelToken: TaskCancelToken) throws -> NSRunningApplication {
        let resolution = guardChecker.resolveHost(config: config)
        guard let candidate = resolution.selected else {
            if let reason = resolution.unverifiedReason {
                throw HostError(kind: "host_signature_invalid", message: "宿主应用代码签名校验未通过: \(reason)")
            }
            throw HostError(kind: "host_not_found", message: "未找到可用的宿主应用（\(config.hostBundleID)）。")
        }

        let hostApp: NSRunningApplication
        if let running = candidate.runningApp, !running.isTerminated {
            hostApp = running
        } else {
            hostApp = try openHostApplication(at: candidate.url, config: config, cancelToken: cancelToken)
        }

        try checkCancelled(cancelToken, submitted: false)
        guard activateAppAndWait(hostApp, timeout: 3.0, cancelToken: cancelToken) else {
            throw HostError(kind: "host_activation_failed", message: "无法将宿主应用切换到前台以拉起 Skydive。", retryable: true)
        }

        let hostElement = makeApplicationElement(pid: hostApp.processIdentifier)
        var openButton: AXUIElement?
        _ = waitUntil(timeout: 3.5, interval: 0.2, cancelToken: cancelToken) {
            if case .verified = self.guardChecker.findRunningSkydive(config: config) {
                return true
            }
            openButton = self.findOpenSkydiveButton(in: hostElement)
            return openButton != nil
        }
        try checkCancelled(cancelToken, submitted: false)

        if case let .verified(alreadyUp) = guardChecker.findRunningSkydive(config: config) {
            return alreadyUp
        }

        guard let button = openButton else {
            if hasEnabledShowSidebarMenuItem(in: hostElement) {
                throw HostError(
                    kind: "open_button_missing",
                    message: "未在宿主窗口中找到「打开 Skydive / Open Skydive」按钮，检测到侧边栏当前处于收起状态，请先在宿主应用中展开侧边栏。",
                    retryable: true
                )
            }
            throw HostError(
                kind: "open_button_missing",
                message: "未在宿主窗口中找到「打开 Skydive / Open Skydive」按钮，请确认已展开侧边栏且宿主版本包含 Skydive。",
                retryable: true
            )
        }

        try triggerOpenSkydiveButton(button, hostApp: hostApp, cancelToken: cancelToken)

        // 等待 Skydive 进程启动并通过签名校验。
        var launchedApp: NSRunningApplication?
        var signatureError: String?
        _ = waitUntil(timeout: 10.0, interval: 0.15, cancelToken: cancelToken) {
            switch self.guardChecker.findRunningSkydive(config: config) {
            case let .verified(app):
                launchedApp = app
                return true
            case let .unverified(_, reason):
                signatureError = reason
                return true
            case .notRunning:
                return false
            }
        }
        try checkCancelled(cancelToken, submitted: false)

        if let signatureError {
            throw HostError(kind: "skydive_signature_invalid", message: "拉起后的 Skydive 代码签名校验失败: \(signatureError)")
        }
        guard let skydiveApp = launchedApp else {
            throw HostError(kind: "skydive_launch_timeout", message: "点击拉起按钮后 10 秒内未检测到 Skydive 进程。", retryable: true)
        }

        // 等待 Session 菜单就绪。
        _ = waitUntil(timeout: 5.0, interval: 0.15, cancelToken: cancelToken) {
            self.readSessionMenu(for: skydiveApp.processIdentifier, includeQuit: false).available
        }
        try checkCancelled(cancelToken, submitted: false)
        return skydiveApp
    }

    private func openHostApplication(
        at url: URL,
        config: TargetConfig,
        cancelToken: TaskCancelToken
    ) throws -> NSRunningApplication {
        let openConfig = NSWorkspace.OpenConfiguration()
        openConfig.activates = true
        openConfig.addsToRecentItems = false

        let lock = NSLock()
        var done = false
        var launchedApp: NSRunningApplication?
        var launchError: Error?

        NSWorkspace.shared.openApplication(at: url, configuration: openConfig) { app, error in
            lock.lock()
            launchedApp = app
            launchError = error
            done = true
            lock.unlock()
        }

        _ = waitUntil(timeout: 12.0, interval: 0.1, cancelToken: cancelToken) {
            lock.lock()
            let isDone = done
            lock.unlock()
            return isDone
        }
        try checkCancelled(cancelToken, submitted: false)

        lock.lock()
        let app = launchedApp
        let error = launchError
        lock.unlock()

        if let error {
            throw HostError(kind: "host_launch_failed", message: "启动宿主应用失败: \(error.localizedDescription)", retryable: true)
        }
        guard let app else {
            throw HostError(kind: "host_launch_timeout", message: "启动宿主应用超时。", retryable: true)
        }
        let sig = guardChecker.verifyRunningApplication(
            app,
            expectedBundleID: config.hostBundleID,
            expectedTeamID: config.teamIdentifier,
            allowUnverified: config.allowUnverifiedHost
        )
        guard sig.valid else {
            throw HostError(kind: "host_signature_invalid", message: "启动后的宿主应用代码签名校验失败: \(sig.reason)")
        }

        // 等待宿主至少暴露一个窗口。
        let hostElement = makeApplicationElement(pid: app.processIdentifier)
        _ = waitUntil(timeout: 8.0, interval: 0.15, cancelToken: cancelToken) {
            !self.axWindows(hostElement).isEmpty
        }
        try checkCancelled(cancelToken, submitted: false)
        return app
    }

    /// 优先使用 AXPress；若不支持，则先确保前台激活并通过系统级坐标命中校验后再投递左键单击。
    private func triggerOpenSkydiveButton(
        _ button: AXUIElement,
        hostApp: NSRunningApplication,
        cancelToken: TaskCancelToken
    ) throws {
        let actions = axActions(button)
        if actions.contains(kAXPressAction as String) {
            if axPerformPress(button) {
                return
            }
        }

        if actions.contains("AXScrollToVisible") {
            _ = AXUIElementPerformAction(button, "AXScrollToVisible" as CFString)
            pumpRunLoop(seconds: 0.12, cancelToken: cancelToken)
        }

        guard activateAppAndWait(hostApp, timeout: 1.5, cancelToken: cancelToken) else {
            throw HostError(kind: "host_activation_failed", message: "点击前宿主应用未处于前台，已拒绝点击。", retryable: true)
        }

        guard let position = axPoint(button, kAXPositionAttribute),
              let size = axSize(button, kAXSizeAttribute),
              size.width >= 4, size.height >= 4 else {
            throw HostError(kind: "open_button_geometry_invalid", message: "无法获取「打开 Skydive」按钮的有效屏幕几何坐标。", retryable: true)
        }

        let center = CGPoint(x: position.x + size.width / 2.0, y: position.y + size.height / 2.0)

        // 系统级精确命中校验：确认目标点未被其他窗口遮挡且元素属性完全匹配。
        let systemWide = AXUIElementCreateSystemWide()
        var hitRef: AXUIElement?
        let hitStatus = AXUIElementCopyElementAtPosition(systemWide, Float(center.x), Float(center.y), &hitRef)
        guard hitStatus == .success, let hitElement = hitRef else {
            throw HostError(kind: "open_button_occluded", message: "系统级坐标命中校验失败（status=\(hitStatus.rawValue)），已拒绝点击。", retryable: true)
        }
        guard axPid(hitElement) == hostApp.processIdentifier else {
            throw HostError(kind: "open_button_occluded", message: "「打开 Skydive」按钮被其他进程窗口遮挡，已拒绝点击。", retryable: true)
        }
        guard matchesOpenSkydiveHitChain(hitElement, expectedPid: hostApp.processIdentifier) else {
            throw HostError(kind: "open_button_occluded", message: "目标坐标命中元素与「打开 Skydive」按钮不匹配，已拒绝盲点。", retryable: true)
        }
        guard hostApp.isActive else {
            throw HostError(kind: "host_activation_failed", message: "投递点击瞬间宿主失去焦点，已拒绝点击。", retryable: true)
        }

        try checkCancelled(cancelToken, submitted: false)
        guard postLeftClick(at: center) else {
            throw HostError(kind: "click_failed", message: "投递鼠标左键单击事件失败。", retryable: true)
        }
    }

    private func matchesOpenSkydiveHitChain(_ start: AXUIElement, expectedPid: pid_t) -> Bool {
        var current: AXUIElement? = start
        for _ in 0..<5 {
            guard let el = current else { break }
            if axPid(el) != expectedPid { return false }
            if axString(el, kAXRoleAttribute) == (kAXButtonRole as String),
               axBool(el, kAXEnabledAttribute) != false,
               matchesAnyElementLabel(el, UILabels.openSkydiveButtons) {
                return true
            }
            current = axElement(el, kAXParentAttribute)
        }
        return false
    }

    // MARK: - 无障碍树查询与事件投递

    private func requireInteractivePermissions() throws {
        guard guardChecker.isDesktopUnlocked() else {
            throw HostError(kind: "desktop_locked", message: "当前桌面已锁屏或不在控制台会话中。", retryable: true)
        }
        guard guardChecker.isAccessibilityTrusted() else {
            throw HostError(kind: "accessibility_denied", message: "缺少辅助功能权限，请在系统设置中授权。")
        }
        guard guardChecker.canPostEvents() else {
            throw HostError(kind: "post_event_denied", message: "缺少辅助功能/输入事件投递权限，请在系统设置中授权。")
        }
    }

    private func checkCancelled(_ token: TaskCancelToken, submitted: Bool) throws {
        if token.isCancelled {
            throw HostError(kind: "cancelled", message: "操作已按请求取消（\(token.reason ?? "cancelled")）。", submitted: submitted, retryable: false)
        }
    }

    private func makeApplicationElement(pid: pid_t) -> AXUIElement {
        let el = AXUIElementCreateApplication(pid)
        AXUIElementSetMessagingTimeout(el, axMessagingTimeout)
        return el
    }

    private func readSessionMenu(for pid: pid_t, includeQuit: Bool) -> SessionMenuSnapshot {
        let appElement = makeApplicationElement(pid: pid)
        guard let menuBar = axElement(appElement, kAXMenuBarAttribute) else {
            return .empty
        }
        let barItems = axChildren(menuBar)

        var sessionItems: [AXUIElement]?
        var quitItem: MenuItemInfo?

        for (index, barItem) in barItems.enumerated() {
            let title = axString(barItem, kAXTitleAttribute)
            if UILabels.matches(title, anyOf: UILabels.sessionMenus) {
                sessionItems = menuChildren(of: barItem)
            } else if includeQuit && (index == 1 || UILabels.matches(title, anyOf: UILabels.appMenus)) {
                for item in menuChildren(of: barItem) {
                    let itemTitle = axString(item, kAXTitleAttribute) ?? ""
                    if UILabels.matches(itemTitle, anyOf: UILabels.quitSkydiveItems) {
                        quitItem = MenuItemInfo(
                            element: item,
                            title: itemTitle,
                            enabled: axBool(item, kAXEnabledAttribute) ?? true
                        )
                    }
                }
            }
        }

        guard let items = sessionItems else {
            return .empty
        }

        var continueSetup: MenuItemInfo?
        var hideComposer: MenuItemInfo?
        var showComposer: MenuItemInfo?
        var startVoice: MenuItemInfo?
        var stopVoice: MenuItemInfo?
        var stopSkydive: MenuItemInfo?
        var stopSkydiveAndHide: MenuItemInfo?

        for item in items {
            let title = axString(item, kAXTitleAttribute) ?? ""
            if title.isEmpty { continue }
            let info = MenuItemInfo(
                element: item,
                title: title,
                enabled: axBool(item, kAXEnabledAttribute) ?? true
            )
            if UILabels.matches(title, anyOf: UILabels.continueSetupItems) {
                continueSetup = info
            } else if UILabels.matches(title, anyOf: UILabels.hideComposerItems) {
                hideComposer = info
            } else if UILabels.matches(title, anyOf: UILabels.showComposerItems) {
                showComposer = info
            } else if UILabels.matches(title, anyOf: UILabels.startVoiceItems) {
                startVoice = info
            } else if UILabels.matches(title, anyOf: UILabels.stopVoiceItems) {
                stopVoice = info
            } else if UILabels.matches(title, anyOf: UILabels.stopSkydiveAndHideItems) {
                stopSkydiveAndHide = info
            } else if UILabels.matches(title, anyOf: UILabels.stopSkydiveItems) {
                stopSkydive = info
            }
        }

        let hasAny = continueSetup != nil || hideComposer != nil || showComposer != nil
            || startVoice != nil || stopVoice != nil || stopSkydive != nil || stopSkydiveAndHide != nil

        return SessionMenuSnapshot(
            available: hasAny || !items.isEmpty,
            continueSetup: continueSetup,
            hideComposer: hideComposer,
            showComposer: showComposer,
            startVoice: startVoice,
            stopVoice: stopVoice,
            stopSkydive: stopSkydive,
            stopSkydiveAndHide: stopSkydiveAndHide,
            quitSkydive: quitItem
        )
    }

    private func menuChildren(of menuBarItem: AXUIElement) -> [AXUIElement] {
        var result: [AXUIElement] = []
        for child in axChildren(menuBarItem) {
            if axString(child, kAXRoleAttribute) == (kAXMenuRole as String) {
                result.append(contentsOf: axChildren(child))
            } else if axString(child, kAXRoleAttribute) == (kAXMenuItemRole as String) {
                result.append(child)
            }
        }
        return result
    }

    private func hasEnabledShowSidebarMenuItem(in hostElement: AXUIElement) -> Bool {
        guard let menuBar = axElement(hostElement, kAXMenuBarAttribute) else {
            return false
        }
        for barItem in axChildren(menuBar) {
            for item in menuChildren(of: barItem) {
                let title = axString(item, kAXTitleAttribute)
                if UILabels.matches(title, anyOf: UILabels.showSidebarMenuItems),
                   axBool(item, kAXEnabledAttribute) != false {
                    return true
                }
            }
        }
        return false
    }

    private func findOpenSkydiveButton(in hostElement: AXUIElement) -> AXUIElement? {
        let windows = axWindows(hostElement)
        var queue: [(AXUIElement, Int)] = windows.map { ($0, 0) }
        var head = 0
        let maxNodes = 4000
        let maxDepth = 24

        while head < queue.count && head < maxNodes {
            let (node, depth) = queue[head]
            head += 1

            if axString(node, kAXRoleAttribute) == (kAXButtonRole as String),
               axBool(node, kAXEnabledAttribute) != false,
               matchesAnyElementLabel(node, UILabels.openSkydiveButtons) {
                return node
            }
            if depth >= maxDepth { continue }
            for child in axChildren(node) {
                queue.append((child, depth + 1))
            }
        }
        return nil
    }

    private func findInstructionsTextArea(in appElement: AXUIElement) -> AXUIElement? {
        let allWindows = axWindows(appElement)
        let prioritized = allWindows.sorted { lhs, rhs in
            let lMatch = UILabels.matches(axString(lhs, kAXTitleAttribute), anyOf: UILabels.launcherWindowTitles)
            let rMatch = UILabels.matches(axString(rhs, kAXTitleAttribute), anyOf: UILabels.launcherWindowTitles)
            return lMatch && !rMatch
        }

        var fallbackTextArea: AXUIElement?
        for window in prioritized {
            var queue: [(AXUIElement, Int)] = [(window, 0)]
            var head = 0
            let maxNodes = 2000
            let maxDepth = 20

            while head < queue.count && head < maxNodes {
                let (node, depth) = queue[head]
                head += 1

                if axString(node, kAXRoleAttribute) == (kAXTextAreaRole as String) {
                    if matchesAnyElementLabel(node, UILabels.instructionsLabels) {
                        return node
                    }
                    if fallbackTextArea == nil,
                       UILabels.matches(axString(window, kAXTitleAttribute), anyOf: UILabels.launcherWindowTitles) {
                        fallbackTextArea = node
                    }
                }
                if depth >= maxDepth { continue }
                for child in axChildren(node) {
                    queue.append((child, depth + 1))
                }
            }
        }
        return fallbackTextArea
    }

    private func matchesAnyElementLabel(_ element: AXUIElement, _ candidates: [String]) -> Bool {
        let attrs = [
            kAXTitleAttribute,
            kAXDescriptionAttribute,
            kAXHelpAttribute,
            kAXPlaceholderValueAttribute,
            kAXIdentifierAttribute,
        ]
        for attr in attrs {
            if UILabels.matches(axString(element, attr), anyOf: candidates) {
                return true
            }
        }
        return false
    }

    private func readTextAreaValue(_ textArea: AXUIElement) -> String {
        let value = axString(textArea, kAXValueAttribute) ?? ""
        if value.isEmpty { return "" }
        if let placeholder = axString(textArea, kAXPlaceholderValueAttribute),
           !placeholder.isEmpty,
           value == placeholder {
            return ""
        }
        return value
    }

    private func isElementFocused(_ element: AXUIElement, in appElement: AXUIElement) -> Bool {
        if axBool(element, kAXFocusedAttribute) == true {
            return true
        }
        if let focused = axElement(appElement, kAXFocusedUIElementAttribute),
           CFEqual(focused, element) {
            return true
        }
        return false
    }

    private func pressMenuItem(_ item: MenuItemInfo) -> Bool {
        guard item.enabled else { return false }
        return axPerformPress(item.element)
    }

    private func axPerformPress(_ element: AXUIElement) -> Bool {
        return AXUIElementPerformAction(element, kAXPressAction as CFString) == .success
    }

    private func axCopyRaw(_ element: AXUIElement, _ attr: String) -> CFTypeRef? {
        var value: CFTypeRef?
        let status = AXUIElementCopyAttributeValue(element, attr as CFString, &value)
        guard status == .success else { return nil }
        return value
    }

    private func axElement(_ element: AXUIElement, _ attr: String) -> AXUIElement? {
        guard let raw = axCopyRaw(element, attr),
              CFGetTypeID(raw) == AXUIElementGetTypeID() else {
            return nil
        }
        return unsafeBitCast(raw, to: AXUIElement.self)
    }

    private func axElementArray(_ element: AXUIElement, _ attr: String) -> [AXUIElement] {
        guard let raw = axCopyRaw(element, attr) as? [Any] else {
            return []
        }
        var items: [AXUIElement] = []
        items.reserveCapacity(raw.count)
        let targetTypeID = AXUIElementGetTypeID()
        for entry in raw {
            let cfObj = entry as CFTypeRef
            if CFGetTypeID(cfObj) == targetTypeID {
                items.append(unsafeBitCast(cfObj, to: AXUIElement.self))
            }
        }
        return items
    }

    private func axWindows(_ appElement: AXUIElement) -> [AXUIElement] {
        var windows = axElementArray(appElement, kAXWindowsAttribute)
        if windows.isEmpty, let focused = axElement(appElement, kAXFocusedWindowAttribute) {
            windows.append(focused)
        }
        return windows
    }

    private func axChildren(_ element: AXUIElement) -> [AXUIElement] {
        return axElementArray(element, kAXChildrenAttribute)
    }

    private func axString(_ element: AXUIElement, _ attr: String) -> String? {
        guard let raw = axCopyRaw(element, attr) else { return nil }
        if let str = raw as? String { return str }
        if let attrStr = raw as? NSAttributedString { return attrStr.string }
        return nil
    }

    private func axBool(_ element: AXUIElement, _ attr: String) -> Bool? {
        guard let raw = axCopyRaw(element, attr) else { return nil }
        if let b = raw as? Bool { return b }
        if let n = raw as? NSNumber { return n.boolValue }
        return nil
    }

    private func axPoint(_ element: AXUIElement, _ attr: String) -> CGPoint? {
        guard let raw = axCopyRaw(element, attr),
              CFGetTypeID(raw) == AXValueGetTypeID() else {
            return nil
        }
        let axVal = unsafeBitCast(raw, to: AXValue.self)
        guard AXValueGetType(axVal) == .cgPoint else { return nil }
        var pt = CGPoint.zero
        return AXValueGetValue(axVal, .cgPoint, &pt) ? pt : nil
    }

    private func axSize(_ element: AXUIElement, _ attr: String) -> CGSize? {
        guard let raw = axCopyRaw(element, attr),
              CFGetTypeID(raw) == AXValueGetTypeID() else {
            return nil
        }
        let axVal = unsafeBitCast(raw, to: AXValue.self)
        guard AXValueGetType(axVal) == .cgSize else { return nil }
        var sz = CGSize.zero
        return AXValueGetValue(axVal, .cgSize, &sz) ? sz : nil
    }

    private func axActions(_ element: AXUIElement) -> [String] {
        var names: CFArray?
        let status = AXUIElementCopyActionNames(element, &names)
        guard status == .success, let list = names as? [String] else {
            return []
        }
        return list
    }

    private func axPid(_ element: AXUIElement) -> pid_t? {
        var pid: pid_t = 0
        let status = AXUIElementGetPid(element, &pid)
        return status == .success ? pid : nil
    }

    // MARK: - 键盘与鼠标事件投递（绝不碰系统剪贴板）

    private func postLeftClick(at point: CGPoint) -> Bool {
        let savedLocation = CGEvent(source: nil)?.location
        guard let source = CGEventSource(stateID: .hidSystemState),
              let move = CGEvent(mouseEventSource: source, mouseType: .mouseMoved, mouseCursorPosition: point, mouseButton: .left),
              let down = CGEvent(mouseEventSource: source, mouseType: .leftMouseDown, mouseCursorPosition: point, mouseButton: .left),
              let up = CGEvent(mouseEventSource: source, mouseType: .leftMouseUp, mouseCursorPosition: point, mouseButton: .left) else {
            return false
        }
        move.post(tap: .cghidEventTap)
        usleep(15_000)
        down.post(tap: .cghidEventTap)
        usleep(20_000)
        up.post(tap: .cghidEventTap)
        if let saved = savedLocation,
           let restore = CGEvent(mouseEventSource: source, mouseType: .mouseMoved, mouseCursorPosition: saved, mouseButton: .left) {
            usleep(10_000)
            restore.post(tap: .cghidEventTap)
        }
        return true
    }

    private func postKeyPress(to pid: pid_t, keyCode: CGKeyCode, flags: CGEventFlags) -> Bool {
        guard let source = CGEventSource(stateID: .privateState),
              let down = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: true),
              let up = CGEvent(keyboardEventSource: source, virtualKey: keyCode, keyDown: false) else {
            return false
        }
        down.flags = flags
        up.flags = flags
        down.postToPid(pid)
        usleep(12_000)
        up.postToPid(pid)
        return true
    }

    /// 按字符安全分块定向输入 Unicode 文本；换行改用 Shift+Return 避免提前触发提交。
    private func postUnicodeText(to pid: pid_t, text: String, cancelToken: TaskCancelToken) -> Bool {
        let normalized = normalizeLineEndings(text)
        var chunk: [UniChar] = []
        // macOS CGEventKeyboardSetUnicodeString 安全上限为 20 个 UTF-16 码元，超长可能被系统截断
        let maxChunkUnits = 20

        func flushChunk() -> Bool {
            if chunk.isEmpty { return true }
            if cancelToken.isCancelled { return false }
            guard let source = CGEventSource(stateID: .privateState),
                  let down = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: true),
                  let up = CGEvent(keyboardEventSource: source, virtualKey: 0, keyDown: false) else {
                return false
            }
            chunk.withUnsafeBufferPointer { buf in
                if let base = buf.baseAddress {
                    down.keyboardSetUnicodeString(stringLength: buf.count, unicodeString: base)
                    up.keyboardSetUnicodeString(stringLength: buf.count, unicodeString: base)
                }
            }
            down.postToPid(pid)
            usleep(2_000)
            up.postToPid(pid)
            usleep(3_000)
            chunk.removeAll(keepingCapacity: true)
            return true
        }

        for scalar in normalized.unicodeScalars {
            if cancelToken.isCancelled { return false }
            if scalar == "\n" {
                if !flushChunk() { return false }
                if !postKeyPress(to: pid, keyCode: CGKeyCode(kVK_Return), flags: .maskShift) {
                    return false
                }
                usleep(12_000)
                continue
            }
            let units = Array(scalar.utf16)
            if chunk.count + units.count > maxChunkUnits {
                if !flushChunk() { return false }
            }
            chunk.append(contentsOf: units)
        }
        return flushChunk()
    }

    private func normalizeLineEndings(_ text: String) -> String {
        return text
            .replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
    }

    // MARK: - 焦点切换与可中断短等待

    private func captureRestorableFrontApp(config: TargetConfig) -> NSRunningApplication? {
        guard let front = NSWorkspace.shared.frontmostApplication else { return nil }
        let selfPid = ProcessInfo.processInfo.processIdentifier
        if front.processIdentifier == selfPid { return nil }
        if front.bundleIdentifier == config.skydiveBundleID { return nil }
        if front.bundleIdentifier == config.hostBundleID { return nil }
        return front
    }

    private func activateApplication(_ app: NSRunningApplication) {
        if #available(macOS 14.0, *) {
            NSApp.yieldActivation(to: app)
            _ = app.activate()
        } else {
            _ = app.activate(options: .activateIgnoringOtherApps)
        }
    }

    private func activateAppAndWait(_ app: NSRunningApplication, timeout: TimeInterval, cancelToken: TaskCancelToken) -> Bool {
        if app.isActive { return true }
        activateApplication(app)
        return waitUntil(timeout: timeout, interval: 0.05, cancelToken: cancelToken) {
            app.isActive || NSWorkspace.shared.frontmostApplication?.processIdentifier == app.processIdentifier
        }
    }

    private func restoreFrontApp(_ app: NSRunningApplication?, avoiding skydive: NSRunningApplication) -> Bool {
        guard let app, !app.isTerminated, app.processIdentifier != skydive.processIdentifier else {
            return false
        }
        activateApplication(app)
        return true
    }

    private func pumpRunLoop(seconds: TimeInterval, cancelToken: TaskCancelToken) {
        let deadline = Date().addingTimeInterval(seconds)
        while !cancelToken.isCancelled && Date() < deadline {
            let step = min(0.05, max(0.005, deadline.timeIntervalSinceNow))
            RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(step))
        }
    }

    private func waitUntil(
        timeout: TimeInterval,
        interval: TimeInterval,
        cancelToken: TaskCancelToken,
        condition: () -> Bool
    ) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while !cancelToken.isCancelled {
            if condition() { return true }
            let remaining = deadline.timeIntervalSinceNow
            if remaining <= 0 { break }
            let step = min(interval, max(0.01, remaining))
            RunLoop.current.run(mode: .default, before: Date().addingTimeInterval(step))
        }
        return !cancelToken.isCancelled && condition()
    }
}
