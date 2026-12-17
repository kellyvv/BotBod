// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 BotBod Contributors
//
// 系统权限只读探测、桌面锁屏状态检查、宿主应用副本择优与代码签名校验。

import AppKit
import ApplicationServices
import Foundation
import Security

/// 代码签名校验结果。
struct CodeSignInfo {
    let valid: Bool
    let signingIdentifier: String?
    let teamIdentifier: String?
    let reason: String
}

/// 宿主应用候选信息。
struct HostCandidate {
    let url: URL
    let bundleVersion: String?
    let shortVersion: String?
    let hasEmbeddedSkydive: Bool
    let runningApp: NSRunningApplication?
    let signature: CodeSignInfo
}

/// 宿主解析结果。
struct HostResolution {
    let selected: HostCandidate?
    let unverifiedReason: String?
}

/// 运行中 Skydive 进程查询结果。
enum SkydiveLookup {
    case notRunning
    case verified(NSRunningApplication)
    case unverified(pid: pid_t, reason: String)
}

/// 静态签名缓存键，结合路径修改时间与校验目标。
private struct StaticSignCacheKey: Hashable {
    let path: String
    let executableMtime: TimeInterval
    let expectedBundleID: String
    let expectedTeamID: String
}

/// 动态进程签名缓存键。
private struct DynamicSignCacheKey: Hashable {
    let pid: pid_t
    let launchTimestamp: TimeInterval
    let expectedBundleID: String
    let expectedTeamID: String
}

/// 宿主安全守卫与只读环境探测器。
final class HostGuard {
    private let cacheLock = NSLock()
    private var staticCache: [StaticSignCacheKey: CodeSignInfo] = [:]
    private var dynamicCache: [DynamicSignCacheKey: CodeSignInfo] = [:]
    private let maxCacheEntries = 64

    /// 检查辅助功能权限（纯只读，绝不弹出系统提示框）。
    func isAccessibilityTrusted() -> Bool {
        let key = kAXTrustedCheckOptionPrompt.takeUnretainedValue() as String
        let options = [key: false] as CFDictionary
        return AXIsProcessTrustedWithOptions(options)
    }

    /// 检查投递输入事件权限（纯只读，绝不弹出系统提示框）。
    func canPostEvents() -> Bool {
        return CGPreflightPostEventAccess()
    }

    /// 检查当前图形会话是否处于控制台活跃且未锁屏状态。
    func isDesktopUnlocked() -> Bool {
        guard let rawDict = CGSessionCopyCurrentDictionary() as? [String: Any] else {
            return false
        }
        if let locked = rawDict["CGSSessionScreenIsLocked"] as? Bool, locked {
            return false
        }
        if let lockedNum = rawDict["CGSSessionScreenIsLocked"] as? NSNumber, lockedNum.boolValue {
            return false
        }
        if let onConsole = rawDict[kCGSessionOnConsoleKey as String] as? Bool, !onConsole {
            return false
        }
        if let onConsoleNum = rawDict[kCGSessionOnConsoleKey as String] as? NSNumber, !onConsoleNum.boolValue {
            return false
        }
        return true
    }

    /// 解析最佳宿主应用：优先已运行且通过签名校验者；其次扫描已安装副本，优先内含 Skydive 且版本最高者。
    func resolveHost(config: TargetConfig) -> HostResolution {
        var firstUnverifiedReason: String?

        // 第一阶段：检查已运行的同 Bundle ID 实例。
        let runningApps = NSRunningApplication
            .runningApplications(withBundleIdentifier: config.hostBundleID)
            .filter { !$0.isTerminated }

        var verifiedRunning: [HostCandidate] = []
        for app in runningApps {
            guard let url = app.bundleURL?.standardizedFileURL else { continue }
            let signature = verifyRunningApplication(
                app,
                expectedBundleID: config.hostBundleID,
                expectedTeamID: config.teamIdentifier,
                allowUnverified: config.allowUnverifiedHost
            )
            if signature.valid {
                verifiedRunning.append(makeHostCandidate(url: url, runningApp: app, signature: signature))
            } else if firstUnverifiedReason == nil {
                firstUnverifiedReason = "\(url.path): \(signature.reason)"
            }
        }

        if let bestRunning = verifiedRunning.sorted(by: isPreferredHost).first {
            return HostResolution(selected: bestRunning, unverifiedReason: nil)
        }

        // 第二阶段：扫描本机所有已安装副本并按标准路径去重。
        let installedURLs = NSWorkspace.shared.urlsForApplications(withBundleIdentifier: config.hostBundleID)
        var seenPaths = Set<String>()
        var verifiedInstalled: [HostCandidate] = []

        for rawURL in installedURLs {
            let url = rawURL.standardizedFileURL
            if !seenPaths.insert(url.path).inserted { continue }
            guard FileManager.default.fileExists(atPath: url.path) else { continue }

            let signature = verifyStaticApplication(
                at: url,
                expectedBundleID: config.hostBundleID,
                expectedTeamID: config.teamIdentifier,
                allowUnverified: config.allowUnverifiedHost
            )
            if signature.valid {
                verifiedInstalled.append(makeHostCandidate(url: url, runningApp: nil, signature: signature))
            } else if firstUnverifiedReason == nil {
                firstUnverifiedReason = "\(url.path): \(signature.reason)"
            }
        }

        let bestInstalled = verifiedInstalled.sorted(by: isPreferredHost).first
        return HostResolution(selected: bestInstalled, unverifiedReason: bestInstalled == nil ? firstUnverifiedReason : nil)
    }

    /// 查找正在运行的 Skydive 进程并校验其动态代码签名。
    func findRunningSkydive(config: TargetConfig) -> SkydiveLookup {
        let apps = NSRunningApplication
            .runningApplications(withBundleIdentifier: config.skydiveBundleID)
            .filter { !$0.isTerminated }

        if apps.isEmpty {
            return .notRunning
        }

        var verified: [NSRunningApplication] = []
        var firstFailure: (pid_t, String)?

        for app in apps {
            let sig = verifyRunningApplication(
                app,
                expectedBundleID: config.skydiveBundleID,
                expectedTeamID: config.teamIdentifier,
                allowUnverified: config.allowUnverifiedHost
            )
            if sig.valid {
                verified.append(app)
            } else if firstFailure == nil {
                firstFailure = (app.processIdentifier, sig.reason)
            }
        }

        if let chosen = verified.sorted(by: isPreferredRunningApp).first {
            return .verified(chosen)
        }
        if let failure = firstFailure {
            return .unverified(pid: failure.0, reason: failure.1)
        }
        return .notRunning
    }

    /// 校验运行中进程的动态代码签名，避免进程号复用伪造。
    func verifyRunningApplication(
        _ app: NSRunningApplication,
        expectedBundleID: String,
        expectedTeamID: String,
        allowUnverified: Bool
    ) -> CodeSignInfo {
        if allowUnverified {
            return CodeSignInfo(valid: true, signingIdentifier: app.bundleIdentifier, teamIdentifier: nil, reason: "allow_unverified_host")
        }

        let cacheKey = DynamicSignCacheKey(
            pid: app.processIdentifier,
            launchTimestamp: app.launchDate?.timeIntervalSince1970 ?? 0,
            expectedBundleID: expectedBundleID,
            expectedTeamID: expectedTeamID
        )
        cacheLock.lock()
        if let cached = dynamicCache[cacheKey] {
            cacheLock.unlock()
            return cached
        }
        cacheLock.unlock()

        let result = performDynamicCodeValidation(
            pid: app.processIdentifier,
            expectedBundleID: expectedBundleID,
            expectedTeamID: expectedTeamID
        )

        cacheLock.lock()
        if dynamicCache.count >= maxCacheEntries {
            dynamicCache.removeAll()
        }
        dynamicCache[cacheKey] = result
        cacheLock.unlock()
        return result
    }

    /// 校验磁盘上应用包的静态代码签名，并按可执行文件修改时间缓存结果。
    func verifyStaticApplication(
        at url: URL,
        expectedBundleID: String,
        expectedTeamID: String,
        allowUnverified: Bool
    ) -> CodeSignInfo {
        if allowUnverified {
            return CodeSignInfo(valid: true, signingIdentifier: expectedBundleID, teamIdentifier: nil, reason: "allow_unverified_host")
        }

        let mtime = executableModificationTime(for: url)
        let cacheKey = StaticSignCacheKey(
            path: url.standardizedFileURL.path,
            executableMtime: mtime,
            expectedBundleID: expectedBundleID,
            expectedTeamID: expectedTeamID
        )
        cacheLock.lock()
        if let cached = staticCache[cacheKey] {
            cacheLock.unlock()
            return cached
        }
        cacheLock.unlock()

        let result = performStaticCodeValidation(
            at: url,
            expectedBundleID: expectedBundleID,
            expectedTeamID: expectedTeamID
        )

        cacheLock.lock()
        if staticCache.count >= maxCacheEntries {
            staticCache.removeAll()
        }
        staticCache[cacheKey] = result
        cacheLock.unlock()
        return result
    }

    /// 检查宿主应用包内是否包含内嵌的 Skydive.app。
    private func hasEmbeddedSkydive(at hostURL: URL) -> Bool {
        let embedded = hostURL.appendingPathComponent("Contents/Resources/Skydive.app")
        return FileManager.default.fileExists(atPath: embedded.path)
    }

    private func makeHostCandidate(
        url: URL,
        runningApp: NSRunningApplication?,
        signature: CodeSignInfo
    ) -> HostCandidate {
        let info = Bundle(url: url)?.infoDictionary
        let bundleVersion = info?["CFBundleVersion"] as? String
        let shortVersion = info?["CFBundleShortVersionString"] as? String
        return HostCandidate(
            url: url,
            bundleVersion: bundleVersion,
            shortVersion: shortVersion,
            hasEmbeddedSkydive: hasEmbeddedSkydive(at: url),
            runningApp: runningApp,
            signature: signature
        )
    }

    /// 候选排序：优先内含 Skydive.app，其次 CFBundleVersion 更高，其次短版本更高。
    private func isPreferredHost(_ lhs: HostCandidate, _ rhs: HostCandidate) -> Bool {
        if lhs.hasEmbeddedSkydive != rhs.hasEmbeddedSkydive {
            return lhs.hasEmbeddedSkydive
        }
        let verCmp = compareVersions(lhs.bundleVersion, rhs.bundleVersion)
        if verCmp != .orderedSame {
            return verCmp == .orderedDescending
        }
        let shortCmp = compareVersions(lhs.shortVersion, rhs.shortVersion)
        if shortCmp != .orderedSame {
            return shortCmp == .orderedDescending
        }
        return lhs.url.path < rhs.url.path
    }

    private func isPreferredRunningApp(_ lhs: NSRunningApplication, _ rhs: NSRunningApplication) -> Bool {
        if lhs.isActive != rhs.isActive {
            return lhs.isActive
        }
        let lDate = lhs.launchDate ?? .distantPast
        let rDate = rhs.launchDate ?? .distantPast
        if lDate != rDate {
            return lDate > rDate
        }
        return lhs.processIdentifier > rhs.processIdentifier
    }

    private func compareVersions(_ lhs: String?, _ rhs: String?) -> ComparisonResult {
        switch (lhs, rhs) {
        case (nil, nil):
            return .orderedSame
        case (nil, _):
            return .orderedAscending
        case (_, nil):
            return .orderedDescending
        case let (l?, r?):
            return l.compare(r, options: .numeric)
        }
    }

    private func executableModificationTime(for appURL: URL) -> TimeInterval {
        let execURL = Bundle(url: appURL)?.executableURL ?? appURL
        let attrs = try? FileManager.default.attributesOfItem(atPath: execURL.path)
        let date = attrs?[.modificationDate] as? Date
        return date?.timeIntervalSince1970 ?? 0
    }

    /// 构造并编译代码签名约束表达式，同时严格过滤标识符字符集防止语法注入。
    private func buildRequirement(bundleID: String, teamID: String) -> SecRequirement? {
        guard isSafeIdentifier(bundleID) else { return nil }
        var expr = "anchor apple generic and identifier \"\(bundleID)\""
        if !teamID.isEmpty {
            guard isSafeIdentifier(teamID) else { return nil }
            expr += " and certificate leaf[subject.OU] = \"\(teamID)\""
        }
        var requirement: SecRequirement?
        let status = SecRequirementCreateWithString(expr as CFString, SecCSFlags(), &requirement)
        guard status == errSecSuccess else { return nil }
        return requirement
    }

    private func isSafeIdentifier(_ value: String) -> Bool {
        if value.isEmpty || value.count > 128 { return false }
        let allowed = CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-_")
        return value.unicodeScalars.allSatisfy { allowed.contains($0) }
    }

    private func performDynamicCodeValidation(
        pid: pid_t,
        expectedBundleID: String,
        expectedTeamID: String
    ) -> CodeSignInfo {
        guard let requirement = buildRequirement(bundleID: expectedBundleID, teamID: expectedTeamID) else {
            return CodeSignInfo(valid: false, signingIdentifier: nil, teamIdentifier: nil, reason: "invalid_signature_requirement")
        }

        let attrs = [kSecGuestAttributePid as String: NSNumber(value: pid)] as CFDictionary
        var dynamicCode: SecCode?
        let guestStatus = SecCodeCopyGuestWithAttributes(nil, attrs, SecCSFlags(), &dynamicCode)
        guard guestStatus == errSecSuccess, let code = dynamicCode else {
            return CodeSignInfo(valid: false, signingIdentifier: nil, teamIdentifier: nil, reason: "dynamic_code_lookup_failed:\(guestStatus)")
        }

        var staticCode: SecStaticCode?
        _ = SecCodeCopyStaticCode(code, SecCSFlags(), &staticCode)
        let (signingID, teamID) = staticCode.map(extractSigningIdentifiers) ?? (nil, nil)

        var cfError: Unmanaged<CFError>?
        let checkStatus = SecCodeCheckValidityWithErrors(code, SecCSFlags(), requirement, &cfError)
        if checkStatus == errSecSuccess {
            return CodeSignInfo(valid: true, signingIdentifier: signingID, teamIdentifier: teamID, reason: "ok")
        }
        let detail = cfError?.takeRetainedValue().localizedDescription ?? "osstatus_\(checkStatus)"
        return CodeSignInfo(valid: false, signingIdentifier: signingID, teamIdentifier: teamID, reason: detail)
    }

    private func performStaticCodeValidation(
        at url: URL,
        expectedBundleID: String,
        expectedTeamID: String
    ) -> CodeSignInfo {
        guard let requirement = buildRequirement(bundleID: expectedBundleID, teamID: expectedTeamID) else {
            return CodeSignInfo(valid: false, signingIdentifier: nil, teamIdentifier: nil, reason: "invalid_signature_requirement")
        }

        var staticCode: SecStaticCode?
        let createStatus = SecStaticCodeCreateWithPath(url as CFURL, SecCSFlags(), &staticCode)
        guard createStatus == errSecSuccess, let code = staticCode else {
            return CodeSignInfo(valid: false, signingIdentifier: nil, teamIdentifier: nil, reason: "static_code_open_failed:\(createStatus)")
        }

        let (signingID, teamID) = extractSigningIdentifiers(code)

        var cfError: Unmanaged<CFError>?
        let checkStatus = SecStaticCodeCheckValidityWithErrors(code, SecCSFlags(), requirement, &cfError)
        if checkStatus == errSecSuccess {
            return CodeSignInfo(valid: true, signingIdentifier: signingID, teamIdentifier: teamID, reason: "ok")
        }
        let detail = cfError?.takeRetainedValue().localizedDescription ?? "osstatus_\(checkStatus)"
        return CodeSignInfo(valid: false, signingIdentifier: signingID, teamIdentifier: teamID, reason: detail)
    }

    private func extractSigningIdentifiers(_ staticCode: SecStaticCode) -> (String?, String?) {
        var infoRef: CFDictionary?
        let status = SecCodeCopySigningInformation(staticCode, SecCSFlags(rawValue: kSecCSSigningInformation), &infoRef)
        guard status == errSecSuccess, let dict = infoRef as? [String: Any] else {
            return (nil, nil)
        }
        let signingID = dict[kSecCodeInfoIdentifier as String] as? String
        let teamID = dict[kSecCodeInfoTeamIdentifier as String] as? String
        return (signingID, teamID)
    }
}
