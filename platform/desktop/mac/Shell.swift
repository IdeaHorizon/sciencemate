// 桌面壳：一个窗口，里面是这套东西自己的界面。
//
// ## 它做什么
//
// 挑一个空端口 → 起后端子进程 → 等它就绪 → 把 webview 指过去 → 关窗时收摊。
// 一共就这四件事。
//
// ## 它不做什么
//
// 不管路由、不管状态、不管权限。壳里一旦开始有产品逻辑，同一件事就有了两个
// 答案（一个在网页里、一个在壳里），而分叉的时候两边都不报错。
//
// ## 为什么是 WKWebView 而不是让人开浏览器
//
// 界面本来就是网页（Next.js 静态导出），这一点不变。变的是用户看到什么：
// 一个 Dock 图标、一个窗口，而不是"某个 localhost 端口的标签页"。浏览器那条
// 路上，关掉标签页 = 应用还在后台跑、而用户以为退了；换台机器换个默认浏览器
// 就是另一套行为。壳把这些收回来。
//
// ## 为什么不是 Tauri（RFC §4 定的是 Tauri）
//
// Tauri 要 Rust 工具链，而这台机器上没有、且它不该是"装一个 Mac 应用"的前提。
// WKWebView + Swift 只用系统自带的东西。代价是 Windows / Linux 各要一个壳
// —— 那两个平台本来就还没开工（WP-20 要一台 Win11 机器），到时候再决定是各写
// 一个薄壳还是统一上 Tauri。这个文件 300 行，换掉不心疼。

import AppKit
import CryptoKit
import Security
import WebKit

/// 壳说给人听的话 —— 两种语言并排写在调用点（同 Windows 那边的 `Speech.cs`）。
///
/// `test_the_mac_shell_speaks_both_languages.py` 扫盘守着：这份源码里每个带中文的字面量都必须是
/// `Speech.t` / `Speech.both` / `Speech.pair` 的中文参数（写日志的 `NSLog` 除外 —— 那不是界面），
/// 英文参数里不许有中文。
enum Speech {
    /// 这台 Mac 的系统语言列表里有中文就中文，否则英文 —— 同应用第一次打开的判据
    /// （前端 `languageForASystem`）。菜单、面板标题、按钮用它：放不下两行。
    /// `Locale.preferredLanguages` 是整张表（2026-10-19 实测 `["en-GB", "zh-Hans-CN"]`）——
    /// 网页里的 `navigator.languages` 只有第一项，原生这边拿得到全部。
    static let chinese: Bool = Locale.preferredLanguages.contains { tag in
        let t = tag.lowercased()
        return t == "zh" || t.hasPrefix("zh-") || t.hasPrefix("zh_")
    }

    static func t(_ zh: String, _ en: String) -> String { chinese ? zh : en }

    /// 中英两行并列 —— 界面还没出来、不知道这个人要哪种语言时（起不来、下载失败）。
    /// wangd 2026-10-19：「对话框中英两行并列」。中文在上；任一边是好几行，两段之间空一行。
    static func both(_ zh: String, _ en: String) -> String {
        zh + ((zh.contains("\n") || en.contains("\n")) ? "\n\n" : "\n") + en
    }

    /// 一句话的两种语言，交给别人去排（失败页是中文一段、英文一段）。
    static func pair(_ zh: String, _ en: String) -> Words { Words(zh: zh, en: en) }
}

struct Words {
    let zh: String
    let en: String
}

// MARK: - 后端子进程

/// 起后端、等它活过来、收摊。
///
/// 三件事都要在**这一个地方**：它们共享同一个事实（端口、进程、日志文件），
/// 拆开就得把这些事实抄来抄去。
final class Backend {
    private let process = Process()
    private let port: UInt16
    private let logURL: URL
    private var logHandle: FileHandle?
    /// 我们自己叫它停的。停之后的退出不是"后端死了"，别当事故报。
    private var stopping = false
    /// 后端**自己**退出时（不是我们叫停的）会被调一次：`(退出码)`。
    /// 退出码 3 的意思只有一个 —— 「请重新拉起我」（自更新装好之后用）。
    private let exitLock = NSLock()
    private var exitHandler: ((Int32) -> Void)?
    private var pendingExit: Int32?

    // A process can die after the ready probe but before the main thread
    // installs the callback. Deliver that exit exactly once in either order.
    func whenExited(_ handler: @escaping (Int32) -> Void) {
        exitLock.lock()
        let code = pendingExit
        pendingExit = nil
        if code == nil && !stopping { exitHandler = handler }
        exitLock.unlock()
        if let code { handler(code) }
    }

    private func exited(_ code: Int32) {
        exitLock.lock()
        let handler = exitHandler
        exitHandler = nil
        if handler == nil && !stopping { pendingExit = code }
        exitLock.unlock()
        handler?(code)
    }

    /// 后端的地址。窗口标题栏不显示它 —— 用户不需要知道自己在跟一个本机
    /// HTTP 服务说话。
    var url: URL { URL(string: "http://127.0.0.1:\(port)/")! }

    init(python: URL, logDirectory: URL) throws {
        port = try Backend.freePort()
        try FileManager.default.createDirectory(
            at: logDirectory, withIntermediateDirectories: true)
        logURL = logDirectory.appendingPathComponent("backend.log")
        // 追加，不截断。自更新会让后端退出再拉起 —— 截断的话，刚退出的那个后端
        // 的日志（正是更新出问题时要看的那份）在新后端起来的一瞬间就没了。
        if !FileManager.default.fileExists(atPath: logURL.path) {
            FileManager.default.createFile(atPath: logURL.path, contents: nil)
        }
        logHandle = try FileHandle(forWritingTo: logURL)
        logHandle?.seekToEndOfFile()

        process.executableURL = python
        // 从随包 Python 的根目录启动：-m 会优先从当前目录导入 app，继承到源码目录
        // 就会绕过随包的 launcher；即使撤掉开发者声明，重启也仍然会加载源码。
        process.currentDirectoryURL = python.deletingLastPathComponent().deletingLastPathComponent()
        // `-m app.launcher`：跟命令行 `research-platform` 走的是同一个入口。
        // 壳里另起一条启动路径的话，两条路会各自演化，而"我在终端里能跑、
        // 双击就不行"这类报告没有任何东西能解释。
        // `--exit-with-parent`：壳没了后端也收摊。
        //
        // 下面 `stop()` 那条路只在 AppKit 正常退出时走得到；用户按「强制退出」、
        // 壳崩了、或者别人 `kill` 了它，`applicationWillTerminate` 一律不跑。
        // 2026-09-06 真机实测，那种时候后端子进程会活下来 —— 一次清出 9 个孤儿。
        //
        // `-B`：`.app` 是签好名的产物，包里那个 python 往 `Resources/` 写一个 .pyc
        // 签名就不再成立，而这件事一声不响 —— 要等下一次 Gatekeeper 校验才说"应用已
        // 损坏"。环境变量下面也设了一份，两道都要：子进程重建环境时变量会掉，命令行
        // 标志掉不了。不加 `-I`：isolated 会把这里设的 PYTHON* 一起关掉。
        process.arguments = ["-B", "-m", "app.launcher", "start",
                             "--port", String(port), "--no-browser",
                             "--exit-with-parent"]
        var environment = ProcessInfo.processInfo.environment
        // 壳自己不决定数据放哪 —— 那个答案在 app/config.py 里，只有一份。
        // 这里只保证子进程拿得到一个干净的、非交互的环境。
        environment["PYTHONUNBUFFERED"] = "1"
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        process.environment = environment
        if let handle = logHandle {
            process.standardOutput = handle
            process.standardError = handle
        }
    }

    func start() throws {
        process.terminationHandler = { [weak self] finished in
            // 只有正常 exit 的码才有含义；被信号杀掉的没有"请重启"这回事。
            let code = finished.terminationReason == .exit ? finished.terminationStatus : -finished.terminationStatus
            self?.exited(code)
        }
        try process.run()
    }

    /// 后端要求重新拉起时用的退出码。与 app/services/self_update.py 的
    /// RESTART_EXIT_CODE 是同一个数 —— 壳只认这一个，别的码一律当事故。
    static let restartExitCode: Int32 = 3

    /// Run the installed launcher's recovery command, even if the selected source
    /// backend has no developer-mode API. The Python layer owns the declaration.
    static func resetDeveloperMode(python: URL) throws {
        let recovery = Process()
        recovery.executableURL = python
        recovery.currentDirectoryURL = python.deletingLastPathComponent().deletingLastPathComponent()
        recovery.arguments = ["-B", "-m", "app.launcher", "reset-developer-mode"]
        var environment = ProcessInfo.processInfo.environment
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        recovery.environment = environment
        let errors = Pipe()
        recovery.standardOutput = FileHandle.nullDevice
        recovery.standardError = errors
        try recovery.run()
        let details = errors.fileHandleForReading.readDataToEndOfFile()
        recovery.waitUntilExit()
        guard recovery.terminationStatus == 0 else {
            throw NSError(domain: "ScienceMate.DeveloperMode", code: Int(recovery.terminationStatus),
                          userInfo: [NSLocalizedDescriptionKey: String(decoding: details, as: UTF8.self)])
        }
    }

    /// 等到 `/health/ready` 答 200 为止。
    ///
    /// 判据不是"进程还活着"：后端可以起来、健康检查却一直不过（库开不了、
    /// 数据根建不出来）。那种时候要把日志给人看，而不是把一个空白窗口给人看。
    func waitUntilReady(timeout: TimeInterval) -> Result<Void, ShellError> {
        let deadline = Date().addingTimeInterval(timeout)
        let probe = url.appendingPathComponent("health/ready")
        while Date() < deadline {
            if !process.isRunning {
                let code = process.terminationReason == .exit ? process.terminationStatus : -process.terminationStatus
                return .failure(.backendExited(code: code, log: tailOfLog()))
            }
            var request = URLRequest(url: probe)
            request.timeoutInterval = 3
            let semaphore = DispatchSemaphore(value: 0)
            var ready = false
            URLSession.shared.dataTask(with: request) { _, response, _ in
                ready = (response as? HTTPURLResponse)?.statusCode == 200
                semaphore.signal()
            }.resume()
            _ = semaphore.wait(timeout: .now() + 5)
            if ready { return .success(()) }
            Thread.sleep(forTimeInterval: 0.3)
        }
        return .failure(.neverBecameReady(log: tailOfLog()))
    }

    /// 关窗 = 退出 = 后端也收摊。
    ///
    /// 先 SIGTERM 给它收尾的机会（在飞的那一轮要落盘），两秒不走再 SIGKILL。
    /// 不收摊的代价不是"多一个进程"：下次打开会撞上一个还占着数据根的旧实例。
    func stop() {
        exitLock.lock()
        stopping = true
        exitHandler = nil
        pendingExit = nil
        exitLock.unlock()
        guard process.isRunning else { return }
        process.terminate()
        let deadline = Date().addingTimeInterval(2.0)
        while process.isRunning && Date() < deadline {
            Thread.sleep(forTimeInterval: 0.05)
        }
        if process.isRunning { kill(process.processIdentifier, SIGKILL) }
        try? logHandle?.close()
    }

    func tailOfLog() -> String {
        guard let file = try? FileHandle(forReadingFrom: logURL) else { return "" }
        defer { try? file.close() }
        guard let size = try? file.seekToEnd(),
              (try? file.seek(toOffset: size > 32768 ? size - 32768 : 0)) != nil,
              let bytes = try? file.read(upToCount: 32768) else { return "" }
        let text = String(decoding: bytes, as: UTF8.self)
        return text.split(separator: "\n").suffix(25).joined(separator: "\n")
    }

    /// 让系统挑一个空端口。写死一个的话，个人电脑上十有八九已经被占了，
    /// 而"端口被占"是最不该让用户自己去查的一类失败。
    private static func freePort() throws -> UInt16 {
        let handle = socket(AF_INET, SOCK_STREAM, 0)
        guard handle >= 0 else { throw ShellError.noPort }
        defer { close(handle) }
        var address = sockaddr_in()
        address.sin_family = sa_family_t(AF_INET)
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        address.sin_port = 0
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                bind(handle, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        guard bound == 0 else { throw ShellError.noPort }
        var assigned = sockaddr_in()
        var length = socklen_t(MemoryLayout<sockaddr_in>.size)
        let named = withUnsafeMutablePointer(to: &assigned) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                getsockname(handle, $0, &length)
            }
        }
        guard named == 0 else { throw ShellError.noPort }
        return UInt16(bigEndian: assigned.sin_port)
    }
}

enum ShellError: Error {
    case noPort
    case backendExited(code: Int32, log: String)
    case neverBecameReady(log: String)

    /// 给人看的一句话（两种语言）。壳自己修不了这些问题，它的职责是**不隐瞒**。
    var said: Words {
        switch self {
        case .noPort:
            return Speech.pair("找不到可用的本机端口。", "No free local port could be found.")
        case .backendExited(let code, _):
            return Speech.pair("后端启动后退出了（exit \(code)）。", "The backend exited after starting (exit \(code)).")
        case .neverBecameReady:
            return Speech.pair("后端起来了，但一直没有就绪。", "The backend started but never became ready.")
        }
    }

    /// 现场（日志尾巴）—— 原样给，不翻。
    var evidence: String {
        switch self {
        case .noPort: return ""
        case .backendExited(_, let log), .neverBecameReady(let log): return log
        }
    }
}

// MARK: - 应用

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    private var window: NSWindow!
    private var webView: WKWebView!
    private var backend: Backend?
    private var backendGeneration = UUID()
    private var resettingDeveloperMode = false
    func applicationDidFinishLaunching(_ notification: Notification) {
        // 起任何东西之前先看数据根里有没有比我新的壳（上次更新留下的）。有就换成它并重新
        // 拉起自己 —— 此刻还没起后端、没开窗口，是壳能被自更新换掉的唯一时机（#953 ④）。
        if handleInstallation() { return }
        cleanupOldShellFiles()
        if replaceMyselfIfANewerShellIsStaged() { return }

        noteStage("starting")
        let configuration = WKWebViewConfiguration()
        // 界面是本机服务的同源页面，用不着任何跨站能力。
        configuration.websiteDataStore = .default()
        webView = WKWebView(frame: .zero, configuration: configuration)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        installMenus()
        webView.setValue(false, forKey: "drawsBackground")

        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1280, height: 840),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered, defer: false)
        window.title = "ScienceMate"
        // AppKit owns the drag strip above the web view. The sidebar shows the product name.
        window.titleVisibility = .hidden
        window.minSize = NSSize(width: 900, height: 600)
        window.center()
        window.setFrameAutosaveName("main")
        window.contentView = webView
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        declareMyself()
        startBackend()
    }

    /// 把「装着的壳是哪一份」写给后端看：`<数据根>/shell.json`。
    ///
    /// 自更新只换 harness 与界面，换不了壳（#953）。后端要回答「这次更新含不含壳的改动、
    /// 装着的壳会不会自己换」，就得知道装着的壳到底是哪一份 —— 只有壳自己最清楚。
    /// 数据根的规则和 `startBackend` 里那条完全一样（不另抄第二份）。
    /// 只有临时签名的壳能在本机重签。正式签名的更新由完整安装包交付。
    /// 写不出来不拦启动。
    /// 数据根：和 config.py 那条规则一样（HARNESS_FRAMEWORK_HOME，没有就是 ~/.harness-framework）。
    /// 壳里三处要用（日志、自报家门、自替换），只算这一次。
    private func dataRoot() -> URL {
        ProcessInfo.processInfo.environment["HARNESS_FRAMEWORK_HOME"]
            .map { URL(fileURLWithPath: ($0 as NSString).expandingTildeInPath) }
            ?? FileManager.default.homeDirectoryForCurrentUser
                .appendingPathComponent(".harness-framework")
    }

    /// 日志在哪：`<数据根>/logs`。后端的 stdout/stderr 接到这里的 backend.log（`startBackend`），
    /// 「打开日志文件夹」打开的也是这里 —— 一个答案，两处使用。
    private func logsDirectory() -> URL { dataRoot().appendingPathComponent("logs") }

    /// 出错页上那个按钮的地址。只在这个壳里有意义：点了由 `decidePolicyFor` 截下来，
    /// 打开日志文件夹，不做任何导航。
    private static let openLogsURL = "sciencemate-logs:open"
    private static let diagnosticsURL = "sciencemate-diagnostics:open"
    private var latestStage = Data()

    // Keep a single bounded marker even when Python never starts. No paths, argv or logs.
    private func noteStage(_ code: String, exit: Int32? = nil) {
        var event: [String: Any] = ["at": ISO8601DateFormatter().string(from: Date()), "code": code]
        event["version"] = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String
        event["exit"] = exit
        guard let data = try? JSONSerialization.data(withJSONObject: event) else { return }
        latestStage = data
        try? FileManager.default.createDirectory(at: logsDirectory(), withIntermediateDirectories: true)
        try? data.write(to: logsDirectory().appendingPathComponent("startup.json"), options: .atomic)
    }

    @objc func openDiagnostics(_ sender: Any?) {
        let name = "ScienceMate-Diagnostics.html"
        let bundled = Bundle.main.resourceURL?.appendingPathComponent(name)
        #if EMBED_OFFLINE
        if let data = Data(base64Encoded: offlinePageBase64) {
            let page = String(decoding: data, as: UTF8.self).replacingOccurrences(
                of: "name=\"shell-event\" content=\"\"",
                with: "name=\"shell-event\" content=\"\(latestStage.base64EncodedString())\"")
            let url = FileManager.default.temporaryDirectory.appendingPathComponent("ScienceMate-\(UUID()).html")
            if (try? page.write(to: url, atomically: true, encoding: .utf8)) != nil,
               NSWorkspace.shared.open(url) { return }
        }
        #endif
        if let bundled, NSWorkspace.shared.open(bundled) { return }
        openLogsFolder(sender)
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        if backend != nil { noteStage("webview_failed") }
    }

    /// 「帮助 → 打开日志文件夹」和出错页上的按钮都走这里。
    ///
    /// 界面里的「下载诊断包」要后端活着才点得到。后端起不来、中途退出的时候 —— 正是
    /// 最需要日志的时候 —— 只剩壳这一条路。有 backend.log 就在访达里选中它，没有就
    /// 打开目录（目录不在先建出来，别让人对着一个"找不到"发愣）。
    @objc func openLogsFolder(_ sender: Any?) {
        let logs = logsDirectory()
        try? FileManager.default.createDirectory(at: logs, withIntermediateDirectories: true)
        let backendLog = logs.appendingPathComponent("backend.log")
        if FileManager.default.fileExists(atPath: backendLog.path) {
            NSWorkspace.shared.activateFileViewerSelecting([backendLog])
        } else {
            NSWorkspace.shared.open(logs)
        }
    }

    private func sha256(of url: URL) -> String? {
        guard let bytes = try? Data(contentsOf: url) else { return nil }
        return SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
    }

    /// "0.4.6" → [0,4,6]；和后端 self_update.parse_version 同一把尺（数字段，非数字当 0）。
    private func parseVersion(_ text: String) -> [Int] {
        let head = text.split(separator: "-", maxSplits: 1).first.map(String.init) ?? ""
        var parts = head.split(separator: "+", maxSplits: 1).first.map(String.init)!
            .split(separator: ".", omittingEmptySubsequences: false)
            .map { Int(String($0.prefix { $0.isNumber })) ?? 0 }
        while parts.count < 3 { parts.append(0) }
        return parts
    }

    private func isNewer(_ candidate: String, than installed: String) -> Bool {
        if installed.isEmpty { return false }   // 不知道自己哪一版 → 不动
        let a = parseVersion(candidate), b = parseVersion(installed)
        for i in 0..<max(a.count, b.count) {
            let x = i < a.count ? a[i] : 0, y = i < b.count ? b[i] : 0
            if x != y { return x > y }
        }
        return false
    }

    /// A signed release must retain its publisher identity across updates. Cache
    /// the original signature before touching any files in the running bundle.
    private let canReplaceShell: Bool = {
        var code: SecCode?
        var info: CFDictionary?
        var disk: SecStaticCode?
        guard SecCodeCopySelf([], &code) == errSecSuccess, let code,
              SecCodeCopyStaticCode(code, [], &disk) == errSecSuccess, let disk,
              SecCodeCopySigningInformation(disk, [], &info) == errSecSuccess,
              let flags = (info as? [String: Any])?[kSecCodeInfoFlags as String] as? UInt32
        else { return false }
        return SecCodeSignatureFlags(rawValue: flags).contains(.adhoc)
    }()

    /// 旧壳也是上次重签时封入 bundle 的资源，删除之后必须重新封签。
    private func cleanupOldShellFiles() {
        guard canReplaceShell else { return }
        guard let exe = Bundle.main.executableURL,
              let version = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String else { return }
        let old = exe.appendingPathExtension("old")
        guard FileManager.default.fileExists(atPath: old.path) else { return }
        do {
            try FileManager.default.removeItem(at: old)
            alignMyVersion(to: version, forceResign: true)
        } catch { NSLog("SHELL-CLEANUP failed: %@", "\(error)") }
    }

    /// 数据根里有比我新的壳就换成它并重新拉起自己。返回 true = 已拉起新的，调用方该收摊。
    ///
    /// 自更新把新壳放在 `<数据根>/payload/<版本>/extras/shell/macos/ScienceMate`。运行中的
    /// 二进制在 macOS 上可以改名、不能覆盖 —— 改名成 .old、把新的拷上来、拉起新的自己。
    /// 两道闸缺一不可：**版本**（载荷比 Info.plist 里我随哪一版装的新，别把重装的新壳换成旧的）
    /// 和**哈希**（不是同一份字节才换 —— 这是循环的终止条件）。
    /// 任何一步失败都回滚到「旧的还能用」。
    private func replaceMyselfIfANewerShellIsStaged() -> Bool {
        guard canReplaceShell else { return false }
        let root = dataRoot()
        let pointer = root.appendingPathComponent("payload/current.json")
        guard let data = try? Data(contentsOf: pointer),
              let doc = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let version = doc["version"] as? String, !version.isEmpty else { return false }
        let mine = (Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String) ?? ""
        guard isNewer(version, than: mine) else {
            NSLog("SHELL-SWAP skip: payload %@ 不比我（%@）新", version, mine); return false
        }
        let candidate = root.appendingPathComponent("payload/\(version)/extras/shell/macos/ScienceMate")
        guard FileManager.default.fileExists(atPath: candidate.path),
              let exe = Bundle.main.executableURL,
              let theirs = sha256(of: candidate), let ours = sha256(of: exe) else { return false }
        if theirs == ours {
            // 壳早就换好了，Info.plist 却还写着随包那一版 —— 0.5.7 之前的壳换完不改它，
            // 访达「显示简介」与设置页说两个数（10-19 本机 0.5.6 → 0.5.7）。补上，不用重启。
            NSLog("SHELL-SWAP skip: 载荷里的壳就是我；版本号 %@ → %@ 补齐", mine, version)
            alignQueue.async { [weak self] in self?.alignMyVersion(to: version) }
            return false
        }

        let old = exe.appendingPathExtension("old")
        do {
            try? FileManager.default.removeItem(at: old)
            try FileManager.default.moveItem(at: exe, to: old)
            do {
                try FileManager.default.copyItem(at: candidate, to: exe)
                // 载荷里的文件按普通文件打包（0644），可执行位要自己补回来。
                try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: exe.path)
            } catch {
                try? FileManager.default.removeItem(at: exe)
                try? FileManager.default.moveItem(at: old, to: exe)
                throw error
            }
        } catch {
            NSLog("SHELL-SWAP failed, rolled back: %@", "\(error)"); return false
        }
        NSLog("SHELL-SWAP done: %@ → %@，拉起新的自己", mine, version)
        // 拉起之前把版本号对齐、重签：新的自己一起来，Info.plist 说的就是它自己那一版。
        alignMyVersion(to: version)
        // 用 open(1) 起新的自己：它走 LaunchServices，和用户双击是同一条路；
        // 等它真起来再退出，别让 Dock 上空一拍。
        let relaunch = Process()
        relaunch.executableURL = URL(fileURLWithPath: "/usr/bin/open")
        relaunch.arguments = ["-n", Bundle.main.bundleURL.path]
        try? relaunch.run()
        DispatchQueue.main.asyncAfter(deadline: .now() + 1.0) { NSApp.terminate(nil) }
        return true
    }

    /// 换壳闸有两个调用点（启动时、后端起来后），补齐可能被叫两次：排成一队，后一次进来时
    /// Info.plist 已经对上，直接返回 —— 别让两个 codesign 同时改同一个 bundle。
    private let alignQueue = DispatchQueue(label: "sciencemate.version-align")

    /// Info.plist 的版本号跟上载荷，再按打包时同一组参数重签 bundle。
    ///
    /// 为什么要改：访达「显示简介」、关于本机、崩溃报告都读 Info.plist。只换二进制不改它，
    /// 设置页说 0.5.7、访达说 0.5.6。也是换壳闸的另一半 —— `isNewer(version, than: mine)`
    /// 读的就是这里，不改就每次启动都要去比一遍哈希。
    ///
    /// 为什么要重签：bundle 的签名封住了 Info.plist 和可执行文件。换过二进制的 bundle
    /// `codesign --verify --strict` 已经不过（新壳是 linker-signed，标识也不同），再改
    /// Info.plist 更不过。先签新壳本身，再签 bundle（外层要把内层算进去，顺序不能反）；
    /// 内层的 python / git 等原生二进制没动，不重签。签不成只记日志：应用照样能跑
    /// （ad-hoc、没有隔离属性），和改之前一样。
    private func alignMyVersion(to version: String, forceResign: Bool = false) {
        guard canReplaceShell else { return }
        let bundle = Bundle.main.bundleURL
        let plistURL = bundle.appendingPathComponent("Contents/Info.plist")
        guard let data = try? Data(contentsOf: plistURL),
              var plist = (try? PropertyListSerialization.propertyList(from: data, options: [], format: nil)) as? [String: Any]
        else { NSLog("VERSION-ALIGN skip: 读不出 Info.plist"); return }
        if !forceResign, (plist["CFBundleShortVersionString"] as? String) == version,
           (plist["CFBundleVersion"] as? String) == version { return }
        plist["CFBundleShortVersionString"] = version
        plist["CFBundleVersion"] = version
        do {
            let out = try PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
            try out.write(to: plistURL, options: .atomic)
        } catch {
            NSLog("VERSION-ALIGN failed: 写不进 Info.plist：%@", "\(error)"); return
        }
        var targets: [URL] = []
        if let exe = Bundle.main.executableURL { targets.append(exe) }
        targets.append(bundle)
        for target in targets {
            let sign = Process()
            sign.executableURL = URL(fileURLWithPath: "/usr/bin/codesign")
            sign.arguments = ["--force", "--sign", "-", "--timestamp=none", target.path]
            sign.standardOutput = FileHandle.nullDevice
            sign.standardError = FileHandle.nullDevice
            do {
                try sign.run()
                sign.waitUntilExit()
                if sign.terminationStatus != 0 {
                    NSLog("VERSION-ALIGN: codesign %@ 退出码 %d", target.lastPathComponent, sign.terminationStatus)
                    return
                }
            } catch {
                NSLog("VERSION-ALIGN: codesign 起不来：%@", "\(error)"); return
            }
        }
        NSLog("VERSION-ALIGN done: Info.plist → %@，已重签", version)
    }

    private func declareMyself() {
        guard let exe = Bundle.main.executableURL,
              let bytes = try? Data(contentsOf: exe) else { return }
        let digest = SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
        let home = dataRoot()
        var record: [String: Any] = [
            "platform": "macos",
            "path": exe.path,
            "sha256": digest,
            "size": bytes.count,
            "self_replace": canReplaceShell,
            "declared_at": ISO8601DateFormatter().string(from: Date()),
        ]
        if !canReplaceShell, let hash = Bundle.main.infoDictionary?["ScienceMatePayloadShellSHA256"] as? String {
            record["payload_sha256"] = hash
        }
        guard let json = try? JSONSerialization.data(withJSONObject: record, options: [.prettyPrinted, .sortedKeys]) else { return }
        try? FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        // 原子写：后端可能正好在读，别让它读到半个 JSON。
        try? json.write(to: home.appendingPathComponent("shell.json"), options: .atomic)
    }

    /// 起本机后端。**总是起** —— 这个应用永远是这台机器上的一个实例。
    ///
    /// 从前这里有个分支：数据根里有 `server.json` 就不起后端，webview 整个指向
    /// 那台组织服务器。于是专业版打开就是别人家的登录页 —— 想在本机开个项目都
    /// 不行，而一台服务器上住着好几个组织，登录还得先挑一个（2026-09-22 wangd
    /// 逐条否掉）。病根是把"项目住哪"做成了"应用是什么"。
    ///
    /// 现在：组织是本机后端握着的几条连接，项目出生时挑一个家。壳只管起后端。
    private func startBackend() {
        noteStage("starting")
        let generation = UUID()
        backendGeneration = generation
        let resources = Bundle.main.resourceURL!
        let python = resources.appendingPathComponent("python/bin/python3")
        // 日志落在数据根里，跟别的东西一起。数据根的规则只有一条（config.py：
        // HARNESS_FRAMEWORK_HOME，没有就是 ~/.harness-framework），壳照抄那一条
        // ——写死 ~/.harness-framework 的话，换了数据根的人会在一个地方找数据、
        // 在另一个地方找日志，而两边都"存在"。
        let logs = logsDirectory()
        // 起后端会阻塞几秒（建库、跑迁移）。放后台线程，别让窗口在这几秒里
        // 变成一个不响应的灰块 —— 那正是用户会强退的时刻。
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            do {
                let backend = try Backend(python: python, logDirectory: logs)
                try backend.start()
                switch backend.waitUntilReady(timeout: 120) {
                case .success:
                    DispatchQueue.main.async {
                        guard self?.backendGeneration == generation else { backend.stop(); return }
                        self?.backend = backend
                        self?.noteStage("ready")
                        // 后端刚起来就把暂存的更新搬成了当前载荷 —— 那一版带了新壳的话，
                        // 此刻数据根里已经有它。换成它并重新拉起自己（applicationWillTerminate
                        // 会收掉这个后端，新壳再起一个）。首次启动时 didFinishLaunching 已经
                        // 查过一遍，这里再查是为「更新 → 重启」那条路：那时窗口早就开着了。
                        if self?.replaceMyselfIfANewerShellIsStaged() == true { return }
                        // 后端自己退出：码 3 = 装好了更新、请重新拉起（重挑端口、重指
                        // webview，走的就是这同一条 startBackend）。别的码 = 事故，把
                        // 日志尾巴给人看，而不是留一个失联的白窗口。
                        backend.whenExited { [weak self, weak backend] code in
                            DispatchQueue.main.async {
                                guard self?.backendGeneration == generation, let backend else { return }
                                self?.backend = nil
                                if code == Backend.restartExitCode {
                                    self?.startBackend()
                                } else {
                                    self?.noteStage("backend_exit", exit: code)
                                    self?.showMessage(Speech.pair("后端退出了（code \(code)）。",
                                                                  "The backend stopped (code \(code))."),
                                                      evidence: backend.tailOfLog())
                                }
                            }
                        }
                        self?.webView.load(URLRequest(url: backend.url))
                    }
                case .failure(let error):
                    backend.stop()
                    DispatchQueue.main.async {
                        guard self?.backendGeneration == generation else { return }
                        self?.show(error)
                    }
                }
            } catch let error as ShellError {
                DispatchQueue.main.async {
                    guard self?.backendGeneration == generation else { return }
                    self?.show(error)
                }
            } catch {
                DispatchQueue.main.async {
                    guard self?.backendGeneration == generation else { return }
                    self?.noteStage("launch_failed")
                    self?.showMessage(Speech.pair("起不来。", "Could not start."),
                                      evidence: error.localizedDescription)
                }
            }
        }
    }

    @objc func returnToInstalledVersion(_ sender: Any?) {
        guard !resettingDeveloperMode else { return }
        resettingDeveloperMode = true
        let python = Bundle.main.resourceURL!.appendingPathComponent("python/bin/python3")
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            do {
                try Backend.resetDeveloperMode(python: python)
                DispatchQueue.main.async {
                    self?.backendGeneration = UUID()
                    self?.backend?.stop()
                    self?.backend = nil
                    self?.resettingDeveloperMode = false
                    self?.startBackend()
                }
            } catch {
                DispatchQueue.main.async {
                    self?.resettingDeveloperMode = false
                    self?.showMessage(Speech.pair("未能退出开发者模式。", "Could not leave developer mode."),
                                      evidence: error.localizedDescription)
                }
            }
        }
    }

    private func show(_ error: ShellError) {
        switch error {
        case .noPort: noteStage("no_port")
        case .backendExited(let code, _): noteStage("startup_exit", exit: code)
        case .neverBecameReady: noteStage("startup_timeout")
        }
        showMessage(error.said, evidence: error.evidence)
    }

    /// 失败也要有个界面。一个白窗口 + 一个 Dock 图标是最难查的一种失败。
    ///
    /// 中文一段、英文一段（wangd 2026-10-19：「对话框中英两行并列」）—— 起不来的时候界面还没
    /// 出来，壳不知道这个人要哪种语言。现场（日志尾巴）放在最后，只给一份。
    private func showMessage(_ what: Words, evidence: String = "") {
        func escape(_ raw: String) -> String {
            raw.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
        }
        let logsPath = escape(logsDirectory().path)
        let heading = Speech.pair("应用遇到了问题", "Something went wrong")
        let logs = Speech.pair("<a href=\"\(Self.diagnosticsURL)\">生成离线诊断报告</a>。检查后把报告发到工作群。请勿直接发送 <code>\(logsPath)</code> 里的原始日志。",
                               "<a href=\"\(Self.diagnosticsURL)\">Create an offline report</a>. Review and send it in your work chat. Do not send raw logs from <code>\(logsPath)</code>.")
        let open = Speech.pair("<a href=\"\(Self.openLogsURL)\">打开日志文件夹</a>（菜单栏「帮助」里也有）",
                               "<a href=\"\(Self.openLogsURL)\">Open the logs folder</a> (also in the Help menu)")
        func section(_ pick: (Words) -> String, _ lang: String) -> String {
            "<section lang=\"\(lang)\"><h1>\(escape(pick(heading)))</h1><p>\(escape(pick(what)))</p>"
                + "<p>\(pick(logs))</p><p>\(pick(open))</p></section>"
        }
        let body = section({ $0.zh }, "zh-CN") + "<hr>" + section({ $0.en }, "en")
            + (evidence.isEmpty ? "" : "<pre>\(escape(evidence))</pre>")
        webView.loadHTMLString("""
        <html><head><meta charset="utf-8"><style>
          :root { color-scheme: light dark; }
          body { font: 13px/1.6 -apple-system, system-ui, sans-serif;
                 margin: 0; padding: 48px; }
          h1 { font-size: 15px; margin: 0 0 16px; }
          pre { white-space: pre-wrap; font-size: 11px; opacity: .75;
                border-left: 2px solid currentColor; padding-left: 12px; }
          hr { border: 0; border-top: 1px solid currentColor; opacity: .2; margin: 24px 0; }
        </style></head><body>\(body)</body></html>
        """, baseURL: nil)
    }

    /// 菜单栏。没有它，⌘C/⌘V 在 webview 里**一个都不响应** —— AppKit 的编辑快捷键
    /// 是挂在菜单项上的，没菜单就没快捷键。用户会以为是界面坏了。
    private func installMenus() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        let appMenu = NSMenu()
        // 菜单项放不下两行：按这台 Mac 的系统语言说（同应用第一次打开的判据）。
        appMenu.addItem(withTitle: Speech.t("退出 ScienceMate", "Quit ScienceMate"),
                        action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appItem.submenu = appMenu
        main.addItem(appItem)
        let editItem = NSMenuItem()
        let edit = NSMenu(title: Speech.t("编辑", "Edit"))
        for (title, action, key) in [(Speech.t("撤销", "Undo"), "undo:", "z"), (Speech.t("重做", "Redo"), "redo:", "Z"),
                                     (Speech.t("剪切", "Cut"), "cut:", "x"), (Speech.t("复制", "Copy"), "copy:", "c"),
                                     (Speech.t("粘贴", "Paste"), "paste:", "v"),
                                     (Speech.t("全选", "Select All"), "selectAll:", "a")] {
            edit.addItem(withTitle: title, action: Selector(action), keyEquivalent: key)
        }
        editItem.submenu = edit
        main.addItem(editItem)
        // 「帮助」：出了事去哪找日志。放这里是因为它不依赖后端 —— 后端死了它也在。
        let helpItem = NSMenuItem()
        let help = NSMenu(title: Speech.t("帮助", "Help"))
        let diagnose = NSMenuItem(title: Speech.t("离线诊断与反馈", "Offline Diagnostics"),
                                  action: #selector(openDiagnostics(_:)), keyEquivalent: "")
        diagnose.target = self
        help.addItem(diagnose)
        let openLogs = NSMenuItem(title: Speech.t("打开日志文件夹", "Open Logs Folder"),
                                  action: #selector(openLogsFolder(_:)), keyEquivalent: "")
        openLogs.target = self
        help.addItem(openLogs)
        let resetDeveloper = NSMenuItem(title: Speech.t("返回安装版并重启", "Return to Installed Version and Restart"),
                                       action: #selector(returnToInstalledVersion(_:)), keyEquivalent: "")
        resetDeveloper.target = self
        help.addItem(resetDeveloper)
        helpItem.submenu = help
        main.addItem(helpItem)
        NSApp.mainMenu = main
        NSApp.helpMenu = help
    }

    private func isLocal(_ url: URL) -> Bool {
        if url.scheme == "about" { return true }
        // 本机后端就是这个窗口唯一的源 —— 它总是起着（`startBackend`）。
        guard let origin = backend?.url else { return false }
        if url.scheme == "blob" {
            return url.absoluteString.hasPrefix("blob:" + origin.absoluteString)
        }
        return url.scheme == origin.scheme && url.host == origin.host && url.port == origin.port
    }

    /// 外链交给系统浏览器，别让壳变成一个没有地址栏、没有返回键的浏览器。
    ///
    /// 页面里有论文、仓库、mailto 这类链接。在这个窗口里打开它们，用户就**回不来了**
    /// ——没有后退键，只能退出重开。别的协议一律拦下。
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url else { decisionHandler(.cancel); return }
        if url.absoluteString == Self.diagnosticsURL && action.navigationType == .linkActivated {
            openDiagnostics(nil)
            decisionHandler(.cancel)
            return
        }
        if url.absoluteString == Self.openLogsURL {
            openLogsFolder(nil)
            decisionHandler(.cancel)
            return
        }
        if isLocal(url) {
            decisionHandler(action.shouldPerformDownload ? .download : .allow)
        } else {
            if action.navigationType == .linkActivated && ["https", "http", "mailto"].contains(url.scheme ?? "") {
                NSWorkspace.shared.open(url)
            }
            decisionHandler(.cancel)
        }
    }

    /// 浏览器显示不了的类型（zip、csv、pdf 视设置而定）就存盘，而不是什么都不发生。
    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        decisionHandler(response.canShowMIMEType ? .allow : .download)
    }

    /// `target=_blank`：同源的就在本窗口开，外链交给系统浏览器。壳不开第二个窗口。
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url, action.navigationType == .linkActivated {
            if isLocal(url) { webView.load(action.request) }
            else if ["https", "http", "mailto"].contains(url.scheme ?? "") { NSWorkspace.shared.open(url) }
        }
        return nil
    }

    func webView(_ webView: WKWebView, navigationAction: WKNavigationAction, didBecome download: WKDownload) {
        download.delegate = self
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    /// 下载落到哪由用户说了算。没有这一段，交付物在壳里**点了没反应**。
    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                  suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        let panel = NSSavePanel()
        panel.title = Speech.t("保存研究文件", "Save Research File")
        panel.nameFieldStringValue = (suggestedFilename as NSString).lastPathComponent
        panel.canCreateDirectories = true
        panel.beginSheetModal(for: window) { answer in
            completionHandler(answer == .OK ? panel.url : nil)
        }
    }

    func download(_ download: WKDownload, didFailWithError error: Error, resumeData: Data?) {
        guard (error as NSError).code != NSURLErrorCancelled else { return }
        let alert = NSAlert()
        alert.messageText = Speech.both("文件下载失败", "The download failed")
        alert.informativeText = error.localizedDescription
        alert.beginSheetModal(for: window)
    }

    // alert/confirm/文件选择：WKWebView 默认**什么都不做**。页面上「确认删除」这类
    // 对话框于是静默消失，用户看到的是"点了没反应"。
    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.beginSheetModal(for: window) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        // 按钮放不下两行：按系统语言。提示文字本身是网页按界面语言给的。
        alert.addButton(withTitle: Speech.t("确认", "OK"))
        alert.addButton(withTitle: Speech.t("取消", "Cancel"))
        alert.beginSheetModal(for: window) { answer in completionHandler(answer == .alertFirstButtonReturn) }
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.canChooseFiles = true
        panel.beginSheetModal(for: window) { answer in completionHandler(answer == .OK ? panel.urls : nil) }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        // 这一行是验收判据：装出来的包到底有没有把界面显示出来，
        // 除了人眼看，只有它说得清。
        webView.evaluateJavaScript("document.title") { title, _ in
            FileHandle.standardError.write(
                "shell: webview loaded: \(title ?? "(no title)")\n".data(using: .utf8)!)
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationWillTerminate(_ notification: Notification) { backend?.stop() }
}

@main
struct ShellApplication {
    static func main() {
        let arguments = CommandLine.arguments
        if arguments.contains("--install") || arguments.contains("--install-to") {
            do {
                var directories = installationDirectories()
                if let index = arguments.firstIndex(of: "--install-to") {
                    guard index + 1 < arguments.count, arguments[index + 1].hasPrefix("/") else {
                        throw DesktopInstallation.failure("--install-to requires an absolute directory.")
                    }
                    directories = [URL(fileURLWithPath: arguments[index + 1], isDirectory: true)]
                }
                let outcome = try DesktopInstallation.install(source: Bundle.main.bundleURL,
                    directories: directories, preferredDirectory: preferredInstallationDirectory(directories),
                    isRunning: installationIsRunning)
                print(outcome.changed ? "Installed ScienceMate \(outcome.version)" : "ScienceMate \(outcome.version) is already installed; installation skipped.")
                for warning in outcome.warnings { fputs(warning + "\n", stderr) }
                // Last line is the path install.sh opens, including an existing custom filename.
                print(outcome.application.path)
                exit(0)
            } catch {
                fputs("ScienceMate installation failed: \(error.localizedDescription)\n", stderr)
                exit(1)
            }
        }
        let application = NSApplication.shared
        let delegate = AppDelegate()
        application.delegate = delegate
        application.setActivationPolicy(.regular)
        withExtendedLifetime(delegate) { application.run() }
    }
}

private func installationDirectories() -> [URL] {
    [URL(fileURLWithPath: "/Applications", isDirectory: true),
     FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Applications", isDirectory: true)]
}

private func preferredInstallationDirectory(_ directories: [URL]) -> URL {
    directories.first { FileManager.default.isWritableFile(atPath: $0.path) } ?? directories.last!
}

private func installationIsRunning(_ application: URL) -> Bool {
    NSRunningApplication.runningApplications(withBundleIdentifier: DesktopInstallation.bundleID).contains {
        $0.processIdentifier != ProcessInfo.processInfo.processIdentifier
            && $0.bundleURL.map { DesktopInstallation.samePath($0, application) } == true
    }
}

extension AppDelegate {
    /// Route DMG/download copies through installation before starting a backend.
    fileprivate func handleInstallation() -> Bool {
        let source = Bundle.main.bundleURL.standardizedFileURL
        // Build products are intentionally portable so packaging probes stay isolated.
        if source.pathComponents.contains(where: { $0.hasSuffix(".noindex") }) { return false }
        let directories = installationDirectories()
        let existing = DesktopInstallation.newest(in: directories)
        if let existing = existing, DesktopInstallation.samePath(existing, source) { return false }
        let incoming = DesktopInstallation.version(at: source) ?? ""
        if let existing = existing, let installed = DesktopInstallation.version(at: existing),
           DesktopInstallation.compare(installed, incoming) >= 0 {
            let alert = NSAlert()
            alert.messageText = Speech.both("已安装相同或更高版本", "This version or a newer version is already installed")
            alert.informativeText = Speech.both("已安装 \(installed)，此安装包为 \(incoming)。将打开已安装的应用。",
                "Installed: \(installed). This package: \(incoming). The installed application will open.")
            alert.runModal()
            openInstalledApplication(existing)
            return true
        }
        let alert = NSAlert()
        alert.messageText = Speech.both("安装 ScienceMate \(incoming)", "Install ScienceMate \(incoming)")
        alert.informativeText = Speech.both("应用将安装到“应用程序”。已有的旧版本会被替换，项目和设置会保留。",
            "ScienceMate will be installed in Applications. The previous version will be replaced; projects and settings will be kept.")
        alert.addButton(withTitle: Speech.t("安装并打开", "Install and Open"))
        alert.addButton(withTitle: Speech.t("取消", "Cancel"))
        guard alert.runModal() == .alertFirstButtonReturn else { NSApp.terminate(nil); return true }
        do {
            let outcome = try DesktopInstallation.install(source: source, directories: directories,
                preferredDirectory: preferredInstallationDirectory(directories), isRunning: installationIsRunning)
            if !outcome.warnings.isEmpty {
                let warning = NSAlert()
                warning.messageText = Speech.both("安装完成，旧副本未全部清理", "Installed; some previous copies could not be removed")
                warning.informativeText = outcome.warnings.joined(separator: "\n")
                warning.runModal()
            }
            openInstalledApplication(outcome.application)
        } catch {
            let failure = NSAlert()
            failure.messageText = Speech.both("未能安装 ScienceMate", "ScienceMate could not be installed")
            failure.informativeText = error.localizedDescription
            failure.runModal()
            NSApp.terminate(nil)
        }
        return true
    }

    private func openInstalledApplication(_ url: URL) {
        NSWorkspace.shared.openApplication(at: url, configuration: NSWorkspace.OpenConfiguration()) { _, error in
            DispatchQueue.main.async {
                if let error = error {
                    let alert = NSAlert()
                    alert.messageText = Speech.both("未能打开 ScienceMate", "ScienceMate could not be opened")
                    alert.informativeText = error.localizedDescription
                    alert.runModal()
                }
                NSApp.terminate(nil)
            }
        }
    }
}
