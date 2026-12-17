// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 BotBod Contributors
//
// 结果回传通道：支持全局独占热键（Control+Option+Command+J）与自研轻量悬浮窗，
// 并在提交前过滤 ANSI 转义序列与 Unicode 双向控制字符。

import AppKit
import Carbon.HIToolbox
import Foundation

/// 回传通道完成结果。
enum ReplyOutcome {
    case submitted(String)
    case cancelled(String)
}

/// 可成为焦点窗口的无边框悬浮面板。
private final class FloatingReplyPanel: NSPanel {
    var onCancelRequested: (() -> Void)?

    override var canBecomeKey: Bool { true }
    override var canBecomeMain: Bool { true }

    override func cancelOperation(_ sender: Any?) {
        onCancelRequested?()
    }
}

/// 支持回车提交、Shift+回车换行、Esc 取消的多行纯文本输入框。
private final class ReplyTextView: NSTextView {
    var onSubmitRequested: (() -> Void)?
    var onCancelRequested: (() -> Void)?

    override func keyDown(with event: NSEvent) {
        let keyCode = event.keyCode
        let modifiers = event.modifierFlags.intersection(.deviceIndependentFlagsMask)

        if keyCode == UInt16(kVK_Escape) {
            onCancelRequested?()
            return
        }

        if (keyCode == UInt16(kVK_Return) || keyCode == UInt16(kVK_ANSI_KeypadEnter)) && !hasMarkedText() {
            if modifiers.contains(.shift) {
                super.insertNewline(nil)
                return
            }
            if modifiers.isDisjoint(with: [.command, .control, .option]) {
                onSubmitRequested?()
                return
            }
        }

        super.keyDown(with: event)
    }
}

/// 负责热键注册与 `BotBod Skydive Result` 悬浮窗生命周期的回传通道（仅在主线程访问）。
final class ReplyChannel {
    private static let hotKeySignature: OSType = 0x4242_444A // "BBDJ"
    private static let hotKeyIdentifier: UInt32 = 1

    private var hotKeyRef: EventHotKeyRef?
    private var eventHandlerRef: EventHandlerRef?

    private var panel: FloatingReplyPanel?
    private var textView: ReplyTextView?
    private var subtitleLabel: NSTextField?

    private var onOpened: (() -> Void)?
    private var onComplete: ((ReplyOutcome) -> Void)?
    private var hasNotifiedOpened = false
    private var isClosed = false
    private var hasPositionedPanel = false

    deinit {
        close()
    }

    /// 过滤 ANSI 转义序列、Unicode 双向控制字符及非换行/制表控制字符。
    static func sanitizeReplyText(_ raw: String) -> String {
        var text = raw
            .replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")

        // 移除 ANSI OSC 与 CSI 控制序列。
        let ansiPatterns = [
            "\\u{001B}\\][^\\u{0007}\\u{001B}]*(?:\\u{0007}|\\u{001B}\\\\)",
            "\\u{001B}\\[[0-9;?]*[ -/]*[@-~]",
            "\\u{001B}[@-_]",
        ]
        for pattern in ansiPatterns {
            if let regex = try? NSRegularExpression(pattern: pattern, options: []) {
                let range = NSRange(text.startIndex..<text.endIndex, in: text)
                text = regex.stringByReplacingMatches(in: text, options: [], range: range, withTemplate: "")
            }
        }

        // 过滤 C0/C1 控制字符与 Unicode 双向隔离/覆盖控制字符。
        let bidiScalars: Set<UInt32> = [
            0x061C, 0x200E, 0x200F,
            0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
            0x2066, 0x2067, 0x2068, 0x2069,
            0xFEFF,
        ]
        var filtered = String.UnicodeScalarView()
        filtered.reserveCapacity(text.unicodeScalars.count)
        for scalar in text.unicodeScalars {
            let v = scalar.value
            if bidiScalars.contains(v) {
                continue
            }
            if v < 0x20 && v != 0x0A && v != 0x09 {
                continue
            }
            if v == 0x7F || (v >= 0x80 && v <= 0x9F) {
                continue
            }
            filtered.append(scalar)
        }
        return String(filtered).trimmingCharacters(in: .whitespacesAndNewlines)
    }

    /// 准备回传通道：默认注册独占热键，失败则自动降级为直接显示悬浮窗。
    func prepare(
        requestedMode: ReplyMode,
        taskID: String,
        onOpened: @escaping () -> Void,
        onComplete: @escaping (ReplyOutcome) -> Void
    ) -> (mode: ReplyMode, fallbackReason: String?) {
        if !isClosed && (hotKeyRef != nil || eventHandlerRef != nil || panel != nil) {
            close()
        }
        self.isClosed = false
        self.hasNotifiedOpened = false
        self.onOpened = onOpened
        self.onComplete = onComplete

        if requestedMode == .shortcut {
            if registerExclusiveHotKey() {
                buildPanelIfNeeded(taskID: taskID)
                return (.shortcut, nil)
            }
            showPanel(taskID: taskID)
            return (.panel, "shortcut_unavailable")
        }

        showPanel(taskID: taskID)
        return (.panel, nil)
    }

    /// 显式弹出并聚焦悬浮窗。
    func showPanel(taskID: String? = nil) {
        guard !isClosed else { return }
        buildPanelIfNeeded(taskID: taskID ?? "")
        guard let panel, let textView else { return }

        if !hasPositionedPanel {
            positionPanelCenteredUpper(panel)
            hasPositionedPanel = true
        }

        NSApp.activate(ignoringOtherApps: true)
        panel.makeKeyAndOrderFront(nil)
        panel.orderFrontRegardless()
        panel.makeFirstResponder(textView)

        if !hasNotifiedOpened {
            hasNotifiedOpened = true
            onOpened?()
        }
    }

    /// 幂等关闭悬浮窗、注销全局热键并释放回调。
    func close() {
        if isClosed { return }
        isClosed = true

        unregisterHotKey()
        onOpened = nil
        onComplete = nil

        if let panel {
            panel.onCancelRequested = nil
            panel.orderOut(nil)
            panel.close()
        }
        textView?.onSubmitRequested = nil
        textView?.onCancelRequested = nil
        panel = nil
        textView = nil
        subtitleLabel = nil
    }

    /// 注册独占热键 Control+Option+Command+J。
    private func registerExclusiveHotKey() -> Bool {
        var eventSpec = EventTypeSpec(
            eventClass: OSType(kEventClassKeyboard),
            eventKind: UInt32(kEventHotKeyPressed)
        )
        let selfPtr = Unmanaged.passUnretained(self).toOpaque()
        let callback: EventHandlerUPP = { _, eventRef, userData -> OSStatus in
            guard let eventRef, let userData else {
                return OSStatus(eventNotHandledErr)
            }
            var incoming = EventHotKeyID()
            let status = GetEventParameter(
                eventRef,
                EventParamName(kEventParamDirectObject),
                EventParamType(typeEventHotKeyID),
                nil,
                MemoryLayout<EventHotKeyID>.size,
                nil,
                &incoming
            )
            guard status == noErr,
                  incoming.signature == ReplyChannel.hotKeySignature,
                  incoming.id == ReplyChannel.hotKeyIdentifier else {
                return OSStatus(eventNotHandledErr)
            }
            let channel = Unmanaged<ReplyChannel>.fromOpaque(userData).takeUnretainedValue()
            DispatchQueue.main.async {
                channel.handleHotKeyTriggered()
            }
            return noErr
        }

        let installStatus = InstallEventHandler(
            GetApplicationEventTarget(),
            callback,
            1,
            &eventSpec,
            selfPtr,
            &eventHandlerRef
        )
        guard installStatus == noErr, eventHandlerRef != nil else {
            unregisterHotKey()
            return false
        }

        let hotKeyID = EventHotKeyID(
            signature: ReplyChannel.hotKeySignature,
            id: ReplyChannel.hotKeyIdentifier
        )
        let modifiers = UInt32(controlKey | optionKey | cmdKey)
        let registerStatus = RegisterEventHotKey(
            UInt32(kVK_ANSI_J),
            modifiers,
            hotKeyID,
            GetApplicationEventTarget(),
            OptionBits(kEventHotKeyExclusive),
            &hotKeyRef
        )
        guard registerStatus == noErr, hotKeyRef != nil else {
            unregisterHotKey()
            return false
        }
        return true
    }

    private func unregisterHotKey() {
        if let ref = hotKeyRef {
            UnregisterEventHotKey(ref)
            hotKeyRef = nil
        }
        if let handler = eventHandlerRef {
            RemoveEventHandler(handler)
            eventHandlerRef = nil
        }
    }

    private func handleHotKeyTriggered() {
        guard !isClosed else { return }
        showPanel()
    }

    private func buildPanelIfNeeded(taskID: String) {
        if panel != nil {
            if !taskID.isEmpty {
                let shortID = String(taskID.prefix(16))
                subtitleLabel?.stringValue = "Task \(shortID) · Return 提交 · Shift+Return 换行 · Esc 取消"
            }
            return
        }

        let width: CGFloat = 540
        let height: CGFloat = 276
        let rect = NSRect(x: 0, y: 0, width: width, height: height)

        let createdPanel = FloatingReplyPanel(
            contentRect: rect,
            styleMask: [.borderless],
            backing: .buffered,
            defer: false
        )
        createdPanel.title = HostConstants.replyWindowTitle
        createdPanel.setAccessibilityTitle(HostConstants.replyWindowTitle)
        createdPanel.setAccessibilityLabel(HostConstants.replyWindowTitle)
        createdPanel.level = .floating
        createdPanel.isOpaque = false
        createdPanel.backgroundColor = .clear
        createdPanel.hasShadow = true
        createdPanel.isMovableByWindowBackground = true
        createdPanel.hidesOnDeactivate = false
        createdPanel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .transient]
        createdPanel.onCancelRequested = { [weak self] in
            self?.finish(with: .cancelled("cancelled_by_escape"))
        }

        // 毛玻璃圆角根容器。
        let effectView = NSVisualEffectView(frame: rect)
        effectView.material = .popover
        effectView.blendingMode = .behindWindow
        effectView.state = .active
        effectView.autoresizingMask = [.width, .height]
        effectView.wantsLayer = true
        effectView.layer?.cornerRadius = 16
        effectView.layer?.masksToBounds = true
        effectView.layer?.borderWidth = 1
        effectView.layer?.borderColor = NSColor.separatorColor.withAlphaComponent(0.38).cgColor

        // 顶部状态圆点与标题。
        let dotView = NSView(frame: .zero)
        dotView.translatesAutoresizingMaskIntoConstraints = false
        dotView.wantsLayer = true
        dotView.layer?.backgroundColor = NSColor.systemTeal.cgColor
        dotView.layer?.cornerRadius = 5

        let titleField = NSTextField(labelWithString: HostConstants.replyWindowTitle)
        titleField.translatesAutoresizingMaskIntoConstraints = false
        titleField.font = NSFont.systemFont(ofSize: 14, weight: .semibold)
        titleField.textColor = .labelColor

        let shortID = taskID.isEmpty ? "" : "Task \(String(taskID.prefix(16))) · "
        let subField = NSTextField(labelWithString: "\(shortID)Return 提交 · Shift+Return 换行 · Esc 取消")
        subField.translatesAutoresizingMaskIntoConstraints = false
        subField.font = NSFont.systemFont(ofSize: 11, weight: .regular)
        subField.textColor = .secondaryLabelColor
        subField.lineBreakMode = .byTruncatingMiddle

        // 中部多行纯文本编辑区。
        let scrollView = NSScrollView(frame: .zero)
        scrollView.translatesAutoresizingMaskIntoConstraints = false
        scrollView.hasVerticalScroller = true
        scrollView.hasHorizontalScroller = false
        scrollView.autohidesScrollers = true
        scrollView.borderType = .noBorder
        scrollView.drawsBackground = true
        scrollView.backgroundColor = NSColor.textBackgroundColor.withAlphaComponent(0.65)
        scrollView.wantsLayer = true
        scrollView.layer?.cornerRadius = 10
        scrollView.layer?.masksToBounds = true
        scrollView.layer?.borderWidth = 1
        scrollView.layer?.borderColor = NSColor.separatorColor.withAlphaComponent(0.3).cgColor

        let createdTextView = ReplyTextView(frame: NSRect(x: 0, y: 0, width: width - 40, height: 150))
        createdTextView.minSize = NSSize(width: 0, height: 140)
        createdTextView.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
        createdTextView.isVerticallyResizable = true
        createdTextView.isHorizontallyResizable = false
        createdTextView.autoresizingMask = [.width]
        createdTextView.textContainer?.containerSize = NSSize(width: width - 56, height: CGFloat.greatestFiniteMagnitude)
        createdTextView.textContainer?.widthTracksTextView = true
        createdTextView.textContainerInset = NSSize(width: 8, height: 8)
        createdTextView.drawsBackground = false
        createdTextView.isRichText = false
        createdTextView.importsGraphics = false
        createdTextView.allowsUndo = true
        createdTextView.isAutomaticQuoteSubstitutionEnabled = false
        createdTextView.isAutomaticDashSubstitutionEnabled = false
        createdTextView.isAutomaticTextReplacementEnabled = false
        createdTextView.isAutomaticSpellingCorrectionEnabled = false
        createdTextView.isAutomaticLinkDetectionEnabled = false
        createdTextView.font = NSFont.systemFont(ofSize: 13)
        createdTextView.textColor = .labelColor
        createdTextView.setAccessibilityLabel("Result")
        createdTextView.onSubmitRequested = { [weak self] in
            self?.handleSubmitClick()
        }
        createdTextView.onCancelRequested = { [weak self] in
            self?.finish(with: .cancelled("cancelled_by_escape"))
        }
        scrollView.documentView = createdTextView

        // 底部取消与提交按钮。
        let cancelButton = NSButton(title: "取消", target: self, action: #selector(handleCancelClick))
        cancelButton.translatesAutoresizingMaskIntoConstraints = false
        cancelButton.bezelStyle = .rounded
        cancelButton.setAccessibilityTitle("Cancel")

        let submitButton = NSButton(title: "提交", target: self, action: #selector(handleSubmitClick))
        submitButton.translatesAutoresizingMaskIntoConstraints = false
        submitButton.bezelStyle = .rounded
        submitButton.bezelColor = .controlAccentColor
        submitButton.setAccessibilityTitle("Submit")

        effectView.addSubview(dotView)
        effectView.addSubview(titleField)
        effectView.addSubview(subField)
        effectView.addSubview(scrollView)
        effectView.addSubview(cancelButton)
        effectView.addSubview(submitButton)

        NSLayoutConstraint.activate([
            dotView.leadingAnchor.constraint(equalTo: effectView.leadingAnchor, constant: 18),
            dotView.centerYAnchor.constraint(equalTo: titleField.centerYAnchor),
            dotView.widthAnchor.constraint(equalToConstant: 10),
            dotView.heightAnchor.constraint(equalToConstant: 10),

            titleField.leadingAnchor.constraint(equalTo: dotView.trailingAnchor, constant: 8),
            titleField.topAnchor.constraint(equalTo: effectView.topAnchor, constant: 16),
            titleField.trailingAnchor.constraint(lessThanOrEqualTo: effectView.trailingAnchor, constant: -18),

            subField.leadingAnchor.constraint(equalTo: effectView.leadingAnchor, constant: 18),
            subField.topAnchor.constraint(equalTo: titleField.bottomAnchor, constant: 4),
            subField.trailingAnchor.constraint(equalTo: effectView.trailingAnchor, constant: -18),

            scrollView.leadingAnchor.constraint(equalTo: effectView.leadingAnchor, constant: 18),
            scrollView.topAnchor.constraint(equalTo: subField.bottomAnchor, constant: 12),
            scrollView.trailingAnchor.constraint(equalTo: effectView.trailingAnchor, constant: -18),
            scrollView.bottomAnchor.constraint(equalTo: submitButton.topAnchor, constant: -12),

            submitButton.trailingAnchor.constraint(equalTo: effectView.trailingAnchor, constant: -18),
            submitButton.bottomAnchor.constraint(equalTo: effectView.bottomAnchor, constant: -14),
            submitButton.widthAnchor.constraint(greaterThanOrEqualToConstant: 78),

            cancelButton.trailingAnchor.constraint(equalTo: submitButton.leadingAnchor, constant: -10),
            cancelButton.centerYAnchor.constraint(equalTo: submitButton.centerYAnchor),
            cancelButton.widthAnchor.constraint(greaterThanOrEqualToConstant: 78),
        ])

        createdPanel.contentView = effectView
        self.panel = createdPanel
        self.textView = createdTextView
        self.subtitleLabel = subField
    }

    private func positionPanelCenteredUpper(_ panel: NSPanel) {
        let mouseLocation = NSEvent.mouseLocation
        let screen = NSScreen.screens.first { NSMouseInRect(mouseLocation, $0.frame, false) }
            ?? NSScreen.main
            ?? NSScreen.screens.first
        guard let visible = screen?.visibleFrame else {
            panel.center()
            return
        }
        let size = panel.frame.size
        let x = visible.origin.x + (visible.width - size.width) / 2.0
        let y = visible.origin.y + (visible.height - size.height) * 0.62
        panel.setFrameOrigin(NSPoint(x: x.rounded(), y: y.rounded()))
    }

    @objc private func handleSubmitClick() {
        let raw = textView?.string ?? ""
        let bounded: String
        if raw.utf8.count > HostConstants.maxReplyTextBytes {
            var utf8Count = 0
            var endIdx = raw.startIndex
            for idx in raw.indices {
                let charBytes = raw[idx].utf8.count
                if utf8Count + charBytes > HostConstants.maxReplyTextBytes {
                    break
                }
                utf8Count += charBytes
                endIdx = raw.index(after: idx)
            }
            bounded = String(raw[..<endIdx])
        } else {
            bounded = raw
        }
        finish(with: .submitted(bounded))
    }

    @objc private func handleCancelClick() {
        finish(with: .cancelled("cancelled_by_button"))
    }

    private func finish(with outcome: ReplyOutcome) {
        guard !isClosed else { return }
        let callback = onComplete
        close()
        callback?(outcome)
    }
}
