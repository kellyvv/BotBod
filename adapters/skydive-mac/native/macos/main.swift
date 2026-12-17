// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 BotBod Contributors
//
// BotBod Skydive 原生常驻 Swift 桥接核入口：
// 支持 --version、--self-check（纯只读）、--socket <path> 与默认 stdin/stdout NDJSON 双向通道。

import AppKit
import Darwin
import Foundation

/// 启动配置（包含运行模式与进程级不可变的目标应用签名校验参数）。
private struct LaunchOptions {
    let mode: LaunchMode
    let targetConfig: TargetConfig
}

/// 持有 Unix 域套接字监听描述符、互斥锁描述符与 inode 标识，确保退出不误删后起实例套接字。
private struct UnixSocketHandle {
    let listenFD: Int32
    let lockFD: Int32
    let path: String
    let lockPath: String
    let dev: dev_t
    let inode: ino_t
}
private enum LaunchMode {
    case version
    case selfCheck
    case stdio
    case unixSocket(String)
}

/// 线程安全 NDJSON 帧写入中心，按连接代数隔离避免旧连接延迟响应串帧。
private final class TransportHub {
    private let lock = NSLock()
    private var activeFD: Int32 = -1
    private var activeGeneration: UInt64 = 0
    private let isStdio: Bool

    init(isStdio: Bool) {
        self.isStdio = isStdio
        if isStdio {
            self.activeFD = STDOUT_FILENO
            self.activeGeneration = 1
        }
    }

    var currentGeneration: UInt64 {
        lock.lock()
        defer { lock.unlock() }
        return activeGeneration
    }

    var hasActiveClient: Bool {
        lock.lock()
        defer { lock.unlock() }
        return activeFD >= 0
    }

    func attachClient(fd: Int32) -> UInt64 {
        configureSendTimeout(fd: fd)
        lock.lock()
        activeFD = fd
        activeGeneration &+= 1
        if activeGeneration == 0 { activeGeneration = 1 }
        let gen = activeGeneration
        lock.unlock()
        return gen
    }

    private func configureSendTimeout(fd: Int32) {
        var tv = timeval(tv_sec: 2, tv_usec: 0)
        _ = withUnsafePointer(to: &tv) { ptr in
            Darwin.setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, ptr, socklen_t(MemoryLayout<timeval>.size))
        }
        var noSigPipe: Int32 = 1
        _ = withUnsafePointer(to: &noSigPipe) { ptr in
            Darwin.setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, ptr, socklen_t(MemoryLayout<Int32>.size))
        }
    }

    func detachClient(generation: UInt64) {
        lock.lock()
        if activeGeneration == generation {
            activeFD = -1
        }
        lock.unlock()
    }

    func send<T: Encodable>(_ value: T, toGeneration: UInt64? = nil) {
        guard let data = JSONCodec.encodeLine(value) else { return }
        lock.lock()
        defer { lock.unlock() }
        guard activeFD >= 0 else { return }
        if let expected = toGeneration, expected != activeGeneration {
            return
        }
        if !writeAll(fd: activeFD, data: data) && !isStdio {
            // 套接字写入超时或失败可能已输出半帧，立即解绑并关闭写端避免后续 NDJSON 串帧
            _ = Darwin.shutdown(activeFD, SHUT_RDWR)
            activeFD = -1
        }
    }

    private func writeAll(fd: Int32, data: Data) -> Bool {
        return data.withUnsafeBytes { rawBuf in
            guard let base = rawBuf.baseAddress else { return true }
            var written = 0
            while written < data.count {
                let n = Darwin.write(fd, base.advanced(by: written), data.count - written)
                if n > 0 {
                    written += n
                } else if n < 0 && errno == EINTR {
                    continue
                } else {
                    return false
                }
            }
            return true
        }
    }
}

/// 主线程请求路由器与状态轮询控制器。
private final class HostController {
    private let session: DesktopSession
    private let transport: TransportHub
    private let stateLock = NSLock()

    private let lockedConfig: TargetConfig
    private var activeTask: ActiveTaskHandle?
    private var activeShortOpCancel: TaskCancelToken?
    private var isTransitioning = false
    private var isDrainingStops = false
    private var pendingStopRequests: [(HostRequest, UInt64)] = []
    private static let maxPendingStops = 32
    private var lastPublishedState: PublishedStateKey?
    private var pollTimer: Timer?

    init(session: DesktopSession, transport: TransportHub, targetConfig: TargetConfig = .default) {
        self.session = session
        self.transport = transport
        self.lockedConfig = targetConfig
    }

    /// 启动 1.0 秒后台纯只读状态轮询，仅在核心状态变化时推送事件。
    func startPolling() {
        pollTimer?.invalidate()
        lastPublishedState = session.health(config: lockedConfig).stateKey()
        pollTimer = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] _ in
            self?.pollOnce()
        }
    }

    func stopPolling() {
        pollTimer?.invalidate()
        pollTimer = nil
    }

    /// 供后台读取线程调用：若收到 stop 先立刻设置取消标志，再投递主线程执行。
    func enqueueRawLine(_ lineData: Data, generation: UInt64) {
        let request: HostRequest
        do {
            request = try JSONCodec.decodeRequest(from: lineData)
        } catch {
            let fallbackID = JSONCodec.extractRequestID(from: lineData)
            transport.send(
                ErrorResponse(
                    id: fallbackID,
                    error: HostError(kind: "invalid_request", message: "请求 JSON 解析失败: \(error.localizedDescription)")
                ),
                toGeneration: generation
            )
            return
        }

        if request.op == OperationKind.stop.rawValue {
            signalImmediateCancel(reason: "stopped_by_request")
        }

        DispatchQueue.main.async { [weak self] in
            self?.handleRequestOnMain(request, generation: generation)
        }
    }

    /// 客户端连接建立时发送就绪帧并同步基线状态。
    func handleClientConnected(generation: UInt64) {
        transport.send(ReadyEvent(), toGeneration: generation)
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            self.lastPublishedState = self.session.health(config: self.lockedConfig).stateKey()
        }
    }

    /// 客户端断开时清理该连接对应的等待任务，避免孤立浮窗残留在桌面上。
    func handleClientDisconnected(generation: UInt64) {
        transport.detachClient(generation: generation)
        signalImmediateCancelIfOwned(by: generation, reason: "client_disconnected")
        DispatchQueue.main.async { [weak self] in
            guard let self else { return }
            if let task = self.activeTask, task.clientGeneration == generation {
                task.cancelAndFinish(kind: "cancelled", message: "客户端连接已断开，已关闭回传窗口。")
            }
        }
    }

    /// 进程退出前统一清理。
    func shutdown() {
        signalImmediateCancel(reason: "host_shutdown")
        stopPolling()
        activeTask?.cancelAndFinish(kind: "cancelled", message: "桥接核正在退出。")
        activeTask = nil
    }

    private func signalImmediateCancel(reason: String) {
        stateLock.lock()
        let taskToken = activeTask?.cancelToken
        let shortToken = activeShortOpCancel
        stateLock.unlock()
        taskToken?.cancel(reason: reason)
        shortToken?.cancel(reason: reason)
    }

    private func signalImmediateCancelIfOwned(by generation: UInt64, reason: String) {
        stateLock.lock()
        let taskToken = (activeTask?.clientGeneration == generation) ? activeTask?.cancelToken : nil
        stateLock.unlock()
        taskToken?.cancel(reason: reason)
    }

    private func setActiveTask(_ task: ActiveTaskHandle?) {
        stateLock.lock()
        activeTask = task
        stateLock.unlock()
    }

    private func setShortOpCancel(_ token: TaskCancelToken?) {
        stateLock.lock()
        activeShortOpCancel = token
        stateLock.unlock()
    }

    private func pollOnce() {
        guard transport.hasActiveClient, !isTransitioning else { return }
        let snapshot = session.health(config: lockedConfig)
        publishStateIfChanged(snapshot)
    }

    private func publishStateIfChanged(_ snapshot: HealthData) {
        let key = snapshot.stateKey()
        if let previous = lastPublishedState, previous == key {
            return
        }
        let shouldEmit = lastPublishedState != nil
        lastPublishedState = key
        if shouldEmit {
            transport.send(snapshot.stateChangedEvent())
        }
    }

    private func handleRequestOnMain(_ request: HostRequest, generation: UInt64) {
        if let forbiddenField = request.conflictsWithLockedConfig(lockedConfig) {
            transport.send(
                ErrorResponse(
                    id: request.id,
                    error: HostError(
                        kind: "target_config_override_forbidden",
                        message: "禁止通过下行控制帧覆盖本地锁定的签名校验参数: \(forbiddenField)"
                    )
                ),
                toGeneration: generation
            )
            return
        }
        let config = lockedConfig

        guard let op = OperationKind(rawValue: request.op) else {
            transport.send(
                ErrorResponse(
                    id: request.id,
                    error: HostError(kind: "unknown_op", message: "不支持的操作: \(request.op)")
                ),
                toGeneration: generation
            )
            return
        }

        switch op {
        case .health, .status:
            let snapshot = session.health(config: config)
            publishStateIfChanged(snapshot)
            transport.send(SuccessResponse(id: request.id, data: snapshot), toGeneration: generation)

        case .startVoice:
            handleStartVoice(request, config: config, generation: generation)

        case .stop:
            handleStop(request, config: config, generation: generation)

        case .runTask:
            handleRunTask(request, config: config, generation: generation)
        }
    }

    private func handleStartVoice(_ request: HostRequest, config: TargetConfig, generation: UInt64) {
        if isTransitioning || activeTask != nil {
            transport.send(
                ErrorResponse(
                    id: request.id,
                    error: HostError(kind: "busy", message: "当前已有正在进行的 Skydive 操作或任务。", retryable: true)
                ),
                toGeneration: generation
            )
            return
        }

        let cancelToken = TaskCancelToken()
        isTransitioning = true
        setShortOpCancel(cancelToken)
        defer {
            isTransitioning = false
            setShortOpCancel(nil)
            drainPendingStops()
        }

        do {
            let data = try session.startVoice(
                config: config,
                launchIfNeeded: request.launchIfNeeded ?? true,
                restoreHostFocus: request.restoreHostFocus ?? true,
                cancelToken: cancelToken
            )
            transport.send(SuccessResponse(id: request.id, data: data), toGeneration: generation)
            publishStateIfChanged(session.health(config: config))
        } catch let err as HostError {
            transport.send(ErrorResponse(id: request.id, error: err), toGeneration: generation)
        } catch {
            transport.send(
                ErrorResponse(id: request.id, error: HostError(kind: "internal_error", message: error.localizedDescription)),
                toGeneration: generation
            )
        }
    }

    private func drainPendingStops() {
        guard !isDrainingStops, !isTransitioning else { return }
        isDrainingStops = true
        defer { isDrainingStops = false }
        while !isTransitioning, !pendingStopRequests.isEmpty {
            let (req, gen) = pendingStopRequests.removeFirst()
            handleStop(req, config: lockedConfig, generation: gen)
        }
    }

    private func handleStop(_ request: HostRequest, config: TargetConfig, generation: UInt64) {
        signalImmediateCancel(reason: "stopped_by_request")
        if isTransitioning {
            // 当前正处于嵌套 RunLoop 同步过渡阶段：先触发取消信号并延后执行 stop，杜绝主线程重入竞态
            if pendingStopRequests.count >= HostController.maxPendingStops {
                let (droppedReq, droppedGen) = pendingStopRequests.removeFirst()
                transport.send(
                    ErrorResponse(
                        id: droppedReq.id,
                        error: HostError(kind: "busy", message: "等待队列中的重复 stop 请求已被后续请求取代。", retryable: true)
                    ),
                    toGeneration: droppedGen
                )
            }
            pendingStopRequests.append((request, generation))
            return
        }
        isTransitioning = true
        defer {
            isTransitioning = false
            drainPendingStops()
        }

        var cancelledPending = false
        if let pending = activeTask {
            cancelledPending = true
            pending.cancelAndFinish(kind: "cancelled", message: "收到 stop 请求，已中断任务等待并关闭回传窗口。")
        }
        activeShortOpCancel?.cancel(reason: "stopped_by_request")

        do {
            let data = try session.stop(
                config: config,
                hideComposer: request.hideComposer ?? false,
                quit: request.quit ?? false,
                cancelledPendingTask: cancelledPending
            )
            transport.send(SuccessResponse(id: request.id, data: data), toGeneration: generation)
            publishStateIfChanged(session.health(config: config))
        } catch let err as HostError {
            transport.send(ErrorResponse(id: request.id, error: err), toGeneration: generation)
        } catch {
            transport.send(
                ErrorResponse(id: request.id, error: HostError(kind: "internal_error", message: error.localizedDescription)),
                toGeneration: generation
            )
        }
    }

    private func handleRunTask(_ request: HostRequest, config: TargetConfig, generation: UInt64) {
        if isTransitioning || activeTask != nil {
            transport.send(
                ErrorResponse(
                    id: request.id,
                    error: HostError(kind: "busy", message: "当前已有正在执行的任务，请等待完成或先调用 stop。", submitted: false, retryable: true)
                ),
                toGeneration: generation
            )
            return
        }

        let prompt = (request.prompt ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        guard !prompt.isEmpty else {
            transport.send(
                ErrorResponse(
                    id: request.id,
                    error: HostError(kind: "invalid_request", message: "run_task 缺少非空的 prompt 字段。")
                ),
                toGeneration: generation
            )
            return
        }

        let modeString = (request.replyMode ?? ReplyMode.shortcut.rawValue).lowercased()
        guard let replyMode = ReplyMode(rawValue: modeString) else {
            transport.send(
                ErrorResponse(
                    id: request.id,
                    error: HostError(kind: "invalid_request", message: "不支持的 reply_mode: \(modeString)（仅支持 shortcut 或 panel）。")
                ),
                toGeneration: generation
            )
            return
        }

        let rawTimeout = request.timeoutS ?? HostConstants.defaultTimeoutSeconds
        let timeoutSeconds = min(HostConstants.maxTimeoutSeconds, max(HostConstants.minTimeoutSeconds, rawTimeout))
        let taskID = (request.taskID?.trimmingCharacters(in: .whitespacesAndNewlines)).flatMap { $0.isEmpty ? nil : $0 }
            ?? UUID().uuidString

        let cancelToken = TaskCancelToken()
        let handle = ActiveTaskHandle(
            requestID: request.id,
            taskID: taskID,
            clientGeneration: generation,
            cancelToken: cancelToken,
            completion: { [weak self] result in
                guard let self else { return }
                switch result {
                case let .success(data):
                    self.transport.send(SuccessResponse(id: request.id, data: data), toGeneration: generation)
                case let .failure(err):
                    self.transport.send(ErrorResponse(id: request.id, error: err), toGeneration: generation)
                }
                self.publishStateIfChanged(self.session.health(config: config))
            },
            onCleanup: { [weak self] in
                self?.setActiveTask(nil)
            }
        )

        setActiveTask(handle)
        isTransitioning = true
        session.startRunTask(
            handle: handle,
            config: config,
            prompt: prompt,
            timeoutSeconds: timeoutSeconds,
            replyMode: replyMode,
            keepOpen: request.keepOpen ?? true,
            launchIfNeeded: request.launchIfNeeded ?? true,
            restoreHostFocus: request.restoreHostFocus ?? true,
            onStage: { [weak self] stage, detail in
                self?.transport.send(
                    StageEvent(taskID: taskID, stage: stage, detail: detail),
                    toGeneration: generation
                )
            }
        )
        isTransitioning = false
        drainPendingStops()
    }
}

/// 逐行读取文件描述符中的 NDJSON 帧（带单行长度上限保护）。
private func readLinesLoop(
    fd: Int32,
    onLine: (Data) -> Void,
    onTooLong: () -> Void
) {
    var buffer = Data()
    var readChunk = [UInt8](repeating: 0, count: 4096)
    var droppingOversizedLine = false

    while true {
        let count = Darwin.read(fd, &readChunk, readChunk.count)
        if count > 0 {
            for i in 0..<count {
                let byte = readChunk[i]
                if byte == 0x0A {
                    if droppingOversizedLine {
                        droppingOversizedLine = false
                        buffer.removeAll(keepingCapacity: true)
                    } else if !buffer.isEmpty {
                        var line = buffer
                        if line.last == 0x0D {
                            line.removeLast()
                        }
                        buffer.removeAll(keepingCapacity: true)
                        if !line.isEmpty {
                            onLine(line)
                        }
                    }
                    continue
                }
                if droppingOversizedLine { continue }
                if buffer.count >= HostConstants.maxLineBytes {
                    droppingOversizedLine = true
                    buffer.removeAll(keepingCapacity: false)
                    onTooLong()
                    continue
                }
                buffer.append(byte)
            }
        } else if count == 0 {
            break
        } else if errno == EINTR {
            continue
        } else {
            break
        }
    }
}

/// 创建并绑定权限为 0600 的 Unix 域套接字（使用 flock 互斥、umask(0o177) 建权并记录 inode）。
private func createUnixListeningSocket(at path: String) -> UnixSocketHandle? {
    guard path.hasPrefix("/") else {
        fputs("错误: --socket 必须传入绝对路径。\n", stderr)
        return nil
    }

    let lockPath = "\(path).lock"
    let lockFD = Darwin.open(lockPath, O_CREAT | O_RDWR | O_NOFOLLOW | O_EXLOCK | O_NONBLOCK | O_CLOEXEC, 0o600)
    guard lockFD >= 0 else {
        if errno == EWOULDBLOCK || errno == EAGAIN {
            fputs("错误: 已有另一实例正在占用套接字: \(path)\n", stderr)
        } else {
            fputs("错误: 创建套接字互斥锁文件失败: \(String(cString: strerror(errno)))\n", stderr)
        }
        return nil
    }

    var st = stat()
    if lstat(path, &st) == 0 {
        let isSocket = (st.st_mode & S_IFMT) == S_IFSOCK
        guard isSocket else {
            fputs("错误: 路径已存在且不是 Unix 域套接字，拒绝覆盖: \(path)\n", stderr)
            Darwin.close(lockFD)
            return nil
        }
        guard unlink(path) == 0 else {
            fputs("错误: 清理旧套接字失败: \(String(cString: strerror(errno)))\n", stderr)
            Darwin.close(lockFD)
            return nil
        }
    }

    let fd = Darwin.socket(AF_UNIX, SOCK_STREAM, 0)
    guard fd >= 0 else {
        fputs("错误: 创建 Unix 域套接字失败: \(String(cString: strerror(errno)))\n", stderr)
        Darwin.close(lockFD)
        return nil
    }
    _ = fcntl(fd, F_SETFD, FD_CLOEXEC)

    var addr = sockaddr_un()
    addr.sun_family = sa_family_t(AF_UNIX)
    let pathBytes = Array(path.utf8CString)
    let maxLen = MemoryLayout.size(ofValue: addr.sun_path)
    guard pathBytes.count <= maxLen else {
        Darwin.close(fd)
        Darwin.close(lockFD)
        fputs("错误: 套接字路径长度超过系统限制（\(maxLen - 1) 字节）。\n", stderr)
        return nil
    }

    withUnsafeMutablePointer(to: &addr.sun_path) { ptr in
        ptr.withMemoryRebound(to: CChar.self, capacity: maxLen) { cPtr in
            pathBytes.withUnsafeBufferPointer { src in
                if let base = src.baseAddress {
                    cPtr.initialize(from: base, count: pathBytes.count)
                }
            }
        }
    }

    let offset = MemoryLayout<sockaddr_un>.offset(of: \.sun_path) ?? 2
    let addrLen = socklen_t(offset + pathBytes.count)
    let prevUmask = Darwin.umask(0o177)
    let bindResult = withUnsafePointer(to: &addr) { ptr in
        ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
            Darwin.bind(fd, sockPtr, addrLen)
        }
    }
    _ = Darwin.umask(prevUmask)
    guard bindResult == 0 else {
        fputs("错误: 绑定套接字失败: \(String(cString: strerror(errno)))\n", stderr)
        Darwin.close(fd)
        Darwin.close(lockFD)
        return nil
    }

    guard chmod(path, 0o600) == 0 else {
        fputs("错误: 设置套接字权限 0600 失败: \(String(cString: strerror(errno)))\n", stderr)
        Darwin.close(fd)
        _ = unlink(path)
        Darwin.close(lockFD)
        return nil
    }

    guard Darwin.listen(fd, 4) == 0 else {
        fputs("错误: 监听套接字失败: \(String(cString: strerror(errno)))\n", stderr)
        Darwin.close(fd)
        _ = unlink(path)
        Darwin.close(lockFD)
        return nil
    }

    var boundSt = stat()
    guard lstat(path, &boundSt) == 0 else {
        fputs("错误: 读取已绑定套接字 inode 失败: \(String(cString: strerror(errno)))\n", stderr)
        Darwin.close(fd)
        _ = unlink(path)
        Darwin.close(lockFD)
        return nil
    }

    return UnixSocketHandle(
        listenFD: fd,
        lockFD: lockFD,
        path: path,
        lockPath: lockPath,
        dev: boundSt.st_dev,
        inode: boundSt.st_ino
    )
}

/// 解析命令行参数；签名校验与目标应用标识仅允许在本地启动时一次性锁定。
private func parseArguments() -> LaunchOptions? {
    let args = Array(CommandLine.arguments.dropFirst())
    var mode: LaunchMode = .stdio
    var modeSpecified = false
    var hostBundleID = HostConstants.defaultHostBundleID
    var skydiveBundleID = HostConstants.defaultSkydiveBundleID
    var teamIdentifier = HostConstants.defaultTeamIdentifier
    var allowUnverifiedHost = HostConstants.defaultAllowUnverifiedHost

    var idx = 0
    while idx < args.count {
        let arg = args[idx]
        switch arg {
        case "--version":
            guard !modeSpecified else {
                fputs("错误: 参数组合无效，请使用 --help 查看说明。\n", stderr)
                return nil
            }
            mode = .version
            modeSpecified = true
        case "--self-check":
            guard !modeSpecified else {
                fputs("错误: 参数组合无效，请使用 --help 查看说明。\n", stderr)
                return nil
            }
            mode = .selfCheck
            modeSpecified = true
        case "--socket":
            guard !modeSpecified, idx + 1 < args.count else {
                fputs("错误: --socket 缺少路径参数或与其他模式冲突。\n", stderr)
                return nil
            }
            mode = .unixSocket(args[idx + 1])
            modeSpecified = true
            idx += 1
        case "--host-bundle-id":
            guard idx + 1 < args.count else { return nil }
            hostBundleID = args[idx + 1]
            idx += 1
        case "--skydive-bundle-id":
            guard idx + 1 < args.count else { return nil }
            skydiveBundleID = args[idx + 1]
            idx += 1
        case "--team-identifier":
            guard idx + 1 < args.count else { return nil }
            teamIdentifier = args[idx + 1]
            idx += 1
        case "--allow-unverified-host":
            allowUnverifiedHost = true
        case "-h", "--help":
            print("用法: \(HostConstants.binaryName) [--version | --self-check | --socket <绝对路径>] [--host-bundle-id <id>] [--skydive-bundle-id <id>] [--team-identifier <id>] [--allow-unverified-host]")
            exit(0)
        default:
            fputs("错误: 未知参数 '\(arg)'\n", stderr)
            return nil
        }
        idx += 1
    }
    let cfg = TargetConfig(
        hostBundleID: hostBundleID,
        skydiveBundleID: skydiveBundleID,
        teamIdentifier: teamIdentifier,
        allowUnverifiedHost: allowUnverifiedHost
    )
    return LaunchOptions(mode: mode, targetConfig: cfg)
}

// MARK: - 程序入口

signal(SIGPIPE, SIG_IGN)

guard let launchOptions = parseArguments() else {
    exit(2)
}

switch launchOptions.mode {
case .version:
    print("\(HostConstants.binaryName) \(HostConstants.version)")
    exit(0)

case .selfCheck:
    let session = DesktopSession()
    let data = session.health(config: launchOptions.targetConfig)
    let response = SuccessResponse(id: "self-check", data: data)
    guard let line = JSONCodec.encodeLine(response) else {
        fputs("错误: 序列化自检响应失败。\n", stderr)
        exit(1)
    }
    FileHandle.standardOutput.write(line)
    fflush(stdout)
    exit(0)

case .stdio, .unixSocket:
    let socketHandle: UnixSocketHandle?

    if case let .unixSocket(path) = launchOptions.mode {
        guard let handle = createUnixListeningSocket(at: path) else {
            exit(1)
        }
        socketHandle = handle
    } else {
        socketHandle = nil
    }

    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)

    let isStdio = (socketHandle == nil)
    let transport = TransportHub(isStdio: isStdio)
    let session = DesktopSession()
    let controller = HostController(
        session: session,
        transport: transport,
        targetConfig: launchOptions.targetConfig
    )
    controller.startPolling()

    // 安装 SIGINT / SIGTERM 优雅退出处理；仅删除自身 dev/inode 匹配的套接字。
    let cleanupAndExit: () -> Void = {
        controller.shutdown()
        if let handle = socketHandle {
            Darwin.close(handle.listenFD)
            var curSt = stat()
            if lstat(handle.path, &curSt) == 0 && curSt.st_dev == handle.dev && curSt.st_ino == handle.inode {
                _ = unlink(handle.path)
            }
            Darwin.close(handle.lockFD)
        }
        exit(0)
    }

    signal(SIGINT, SIG_IGN)
    signal(SIGTERM, SIG_IGN)
    let sigIntSource = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
    let sigTermSource = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
    sigIntSource.setEventHandler(handler: cleanupAndExit)
    sigTermSource.setEventHandler(handler: cleanupAndExit)
    sigIntSource.resume()
    sigTermSource.resume()

    let readerQueue = DispatchQueue(label: "ai.botbod.skydive-host.reader", qos: .userInitiated)

    if isStdio {
        controller.handleClientConnected(generation: transport.currentGeneration)
        readerQueue.async {
            readLinesLoop(
                fd: STDIN_FILENO,
                onLine: { line in
                    controller.enqueueRawLine(line, generation: 1)
                },
                onTooLong: {
                    transport.send(
                        ErrorResponse(id: "", error: HostError(kind: "frame_too_large", message: "单行请求超过 2 MiB 上限。")),
                        toGeneration: 1
                    )
                }
            )
            DispatchQueue.main.async {
                cleanupAndExit()
            }
        }
    } else if let serverFD = socketHandle?.listenFD {
        readerQueue.async {
            while true {
                var clientAddr = sockaddr_un()
                var clientLen = socklen_t(MemoryLayout<sockaddr_un>.size)
                let clientFD = withUnsafeMutablePointer(to: &clientAddr) { ptr in
                    ptr.withMemoryRebound(to: sockaddr.self, capacity: 1) { sockPtr in
                        Darwin.accept(serverFD, sockPtr, &clientLen)
                    }
                }
                if clientFD < 0 {
                    if errno == EINTR { continue }
                    break
                }
                let generation = transport.attachClient(fd: clientFD)
                controller.handleClientConnected(generation: generation)
                readLinesLoop(
                    fd: clientFD,
                    onLine: { line in
                        controller.enqueueRawLine(line, generation: generation)
                    },
                    onTooLong: {
                        transport.send(
                            ErrorResponse(id: "", error: HostError(kind: "frame_too_large", message: "单行请求超过 2 MiB 上限。")),
                            toGeneration: generation
                        )
                    }
                )
                // 必须先按代次原子解绑再关闭 FD，防止高并发重连下 FD 复用被误写或误关闭
                controller.handleClientDisconnected(generation: generation)
                Darwin.close(clientFD)
            }
        }
    }

    withExtendedLifetime((sigIntSource, sigTermSource, controller)) {
        app.run()
    }
}
