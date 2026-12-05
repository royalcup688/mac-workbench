// 「Mac24 工作台」「Mac16 工作台」的独立窗口应用。
// 双击图标：工作台后台没开就先开（启动器.sh --启动），再在自己的窗口里显示工作台页面。
// 关窗口只关窗口，工作台后台照跑；想彻底关掉后台，用「关闭工作台.command」。
// 应用里只认 Info.plist 里的 WorkbenchDir（工作台文件夹）和 WorkbenchPort（端口，默认 8765）。
//
// 改了这个文件后，在 Mac24 上重新编译（两台都是 Apple 芯片，编一次两台通用）：
//   /Library/Developer/CommandLineTools/usr/bin/swiftc -O -swift-version 5 -module-name WorkbenchApp \
//     -target arm64-apple-macos13.0 -sdk /Library/Developer/CommandLineTools/SDKs/MacOSX.sdk \
//     -module-cache-path "$TMPDIR/swift缓存" 工作台应用.swift -o 工作台应用
// 再用 bash 启动器.sh --做应用 "名字" "图标.icns" "输出.app" ["旧应用挪去的文件夹"] 装成应用。
import Cocoa
import WebKit

// MARK: - 配置

let plist = Bundle.main.infoDictionary ?? [:]
let workbenchDir = plist["WorkbenchDir"] as? String ?? ""
let homePort = plist["WorkbenchPort"] as? Int ?? 8765
let appTitle = plist["CFBundleName"] as? String ?? "工作台"
let homeURL = URL(string: "http://127.0.0.1:\(homePort)/")!

func readSettings() -> [String: Any] {
    let url = URL(fileURLWithPath: workbenchDir).appendingPathComponent("设置.json")
    guard let data = try? Data(contentsOf: url),
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return [:] }
    return obj
}

/// 「Mac16 工作台 ↗」隔着通道打开的端口（设置里「另一台」的「转发端口」，默认 8777）
func peerPort() -> Int {
    (readSettings()["另一台"] as? [String: Any])?["转发端口"] as? Int ?? 8777
}

func esc(_ s: String) -> String {
    s.replacingOccurrences(of: "&", with: "&amp;").replacingOccurrences(of: "<", with: "&lt;")
        .replacingOccurrences(of: ">", with: "&gt;").replacingOccurrences(of: "\"", with: "&quot;")
}

// MARK: - 哪些网址留在应用里

enum Route { case inApp, system }

/// 只有这台的工作台和隔着通道的另一台工作台留在应用里；
/// 别的网页（其他程序的网页、外部网站）交给默认浏览器，codex:// claude:// 这类交给对应的程序。
func route(_ url: URL?) -> Route {
    guard let url = url, let scheme = url.scheme?.lowercased() else { return .inApp }   // 先开的空白新窗口
    switch scheme {
    case "about", "data", "blob":
        return .inApp
    case "http", "https":
        let host = (url.host ?? "").lowercased()
        let port = url.port ?? (scheme == "https" ? 443 : 80)
        return ["127.0.0.1", "localhost"].contains(host) && [homePort, peerPort()].contains(port) ? .inApp : .system
    default:
        return .system
    }
}

var openExternally: (URL) -> Void = { NSWorkspace.shared.open($0) }

// MARK: - 后台

/// 运行 启动器.sh --启动：后台没开就开，开着就什么都不动。done(成功, 说明)
func runLauncher(_ done: @escaping (Bool, String) -> Void) {
    let script = URL(fileURLWithPath: workbenchDir).appendingPathComponent("启动器.sh")
    guard !workbenchDir.isEmpty, FileManager.default.fileExists(atPath: script.path) else {
        done(false, "找不到工作台文件夹：\(workbenchDir)（是不是被移动或改名了？）")
        return
    }
    DispatchQueue.global(qos: .userInitiated).async {
        // 输出写进临时文件，不用管道：后台程序不会因为管道没人读而卡住应用
        let out = FileManager.default.temporaryDirectory.appendingPathComponent("工作台应用-\(UUID().uuidString).log")
        FileManager.default.createFile(atPath: out.path, contents: nil)
        var ok = false
        var text = ""
        do {
            let fh = try FileHandle(forWritingTo: out)
            let p = Process()
            p.executableURL = URL(fileURLWithPath: "/bin/bash")
            p.arguments = [script.path, "--启动"]
            p.standardInput = FileHandle.nullDevice
            p.standardOutput = fh
            p.standardError = fh
            let finished = DispatchSemaphore(value: 0)
            p.terminationHandler = { _ in finished.signal() }
            try p.run()
            if finished.wait(timeout: .now() + 240) == .timedOut {
                p.terminate()
                text = "等了 4 分钟，工作台还没准备好。"
            } else {
                ok = p.terminationStatus == 0
            }
            try? fh.close()
            if text.isEmpty {
                text = ((try? String(contentsOf: out, encoding: .utf8)) ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
            }
        } catch {
            text = "启动程序没能运行：\(error.localizedDescription)"
        }
        try? FileManager.default.removeItem(at: out)
        DispatchQueue.main.async { done(ok, text.isEmpty ? "没有说明原因。" : text) }
    }
}

// MARK: - 状态页（正在打开、没能打开）

/// 每台电脑一种主色，和工作台页面里的 pcHue 同一个算法：Mac24 蓝、Mac16 紫
func machineColor() -> (String, String) {
    let digits = appTitle.filter(\.isNumber)
    let n = Int(digits).map { $0 / 8 } ?? appTitle.unicodeScalars.reduce(0) { $0 + Int($1.value) }
    return [("#0f766e", "#2bb3a3"), ("#b45309", "#f0a24a"), ("#7646f0", "#a585ff"), ("#0b6bf2", "#3d8bff")][n % 4]
}

func statusHTML(_ body: String) -> String {
    let (acc, accDark) = machineColor()
    return """
    <!doctype html><meta charset="utf-8"><title>\(esc(appTitle))</title>
    <style>
    :root{color-scheme:light dark;--acc:\(acc);--bg:#fff;--t1:#1d1d1f;--t2:#5f5f66;--well:#f2f2f5}
    @media (prefers-color-scheme:dark){:root{--acc:\(accDark);--bg:#1d1d1f;--t1:#f5f5f7;--t2:#b4b4ba;--well:#2a2a2d}}
    body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;background:var(--bg);
         font:16px/1.65 -apple-system,"PingFang SC",sans-serif;color:var(--t2);-webkit-font-smoothing:antialiased;-webkit-user-select:none}
    main{max-width:520px;padding:32px}
    h2{margin:20px 0 6px;font-size:22px;font-weight:650;letter-spacing:-.01em;color:var(--t1)}
    p{margin:0 0 10px}
    pre{white-space:pre-wrap;font:13px/1.55 ui-monospace,Menlo,monospace;background:var(--well);padding:12px 14px;border-radius:10px;color:var(--t1);-webkit-user-select:text}
    .spin{width:28px;height:28px;border-radius:50%;border:3px solid color-mix(in srgb,var(--t1) 12%,transparent);border-top-color:var(--acc);animation:s 1s linear infinite}
    @keyframes s{to{transform:rotate(360deg)}}
    @media (prefers-reduced-motion:reduce){.spin{animation-duration:3s}}
    .warn{width:30px;height:30px;border-radius:50%;background:#e8870b;color:#fff;display:grid;place-items:center;font:700 18px/1 -apple-system,sans-serif}
    button{font:600 16px -apple-system,"PingFang SC",sans-serif;height:44px;padding:0 24px;margin-top:8px;border:0;border-radius:10px;background:var(--acc);color:#fff;cursor:pointer}
    button:hover{filter:brightness(1.07)}
    </style>
    <main>\(body)</main>
    """
}

let loadingHTML = statusHTML("<div class=\"spin\"></div><h2>正在打开工作台…</h2><p>工作台刚开时要先把各个项目看一遍，大约要一分钟。不用点任何东西，好了会自己显示。</p>")

func errorHTML(_ msg: String) -> String {
    let who = readSettings()["助手"] as? String ?? "Claude"
    return statusHTML("""
    <div class="warn">!</div><h2>工作台没能打开</h2><p>原因：</p><pre>\(esc(msg))</pre>
    <p>点「重试」再开一次。还是不行，告诉 \(esc(who))「工作台打不开」就行，它会自己去查原因。</p>
    <button onclick="webkit.messageHandlers.app.postMessage('retry')">重试</button>
    """)
}

// MARK: - 窗口

/// 记住最近一次按下鼠标：网页说“按在顶上空白处了”时，用它拖动窗口
final class AppWebView: WKWebView {
    var lastMouseDown: NSEvent?
    override func mouseDown(with event: NSEvent) {
        lastMouseDown = event
        super.mouseDown(with: event)
    }
}

/// 窗口顶上那一条（52 点高）当标题栏用：按住空白处拖动窗口、双击放大；按钮、输入框照常能点
let dragScript = """
window.__appShell = 2;   // 告诉页面：在新版窗口应用里（侧栏透出系统材质、顶上一条当标题栏）
addEventListener('mousedown', e => {
  if (e.button !== 0 || e.clientY > 52 || window.top !== window) return;
  if (e.target.closest && e.target.closest('button,a,input,textarea,select,summary,label,iframe,[role=button],[role=radio],[contenteditable],[tabindex],.no-drag')) return;
  webkit.messageHandlers.app.postMessage({ window: e.detail >= 2 ? 'zoom' : 'drag' });
}, true);
"""

@MainActor
final class PageWindow: NSObject, NSWindowDelegate, WKNavigationDelegate, WKUIDelegate {
    let window: NSWindow
    let web: WKWebView
    let isMain: Bool
    unowned let app: AppDelegate
    var showingWorkbench = false      // 主窗口里现在是不是工作台页面（不是“正在打开 / 没能打开”）
    var autoRetried = false
    private var titleWatch: NSKeyValueObservation?

    init(config: WKWebViewConfiguration, isMain: Bool, app: AppDelegate, near: NSWindow?) {
        self.isMain = isMain
        self.app = app
        web = AppWebView(frame: .zero, configuration: config)
        web.pageZoom = app.zoom
        web.setValue(false, forKey: "drawsBackground")        // 网页没铺底色的地方透出系统材质（侧栏）
        window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 1280, height: 860),
                          styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
                          backing: .buffered, defer: false)
        super.init()
        window.title = appTitle                               // 标题不显示在窗口上，程序坞和「窗口」菜单里照样用
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        let bar = NSToolbar(identifier: "工作台")             // 空工具栏：顶上那一条变成 52 点高，红黄绿按钮在里面居中
        bar.showsBaselineSeparator = false
        window.toolbar = bar
        window.toolbarStyle = .unified
        window.minSize = NSSize(width: 720, height: 480)
        let material = NSVisualEffectView()
        material.material = .sidebar
        material.blendingMode = .behindWindow
        material.state = .followsWindowActiveState
        web.frame = material.bounds
        web.autoresizingMask = [.width, .height]
        material.addSubview(web)
        window.contentView = material
        window.isReleasedWhenClosed = false
        window.delegate = self
        web.navigationDelegate = self
        web.uiDelegate = self
        if isMain {
            window.center()
            if app.selfTest == nil { window.setFrameAutosaveName("工作台主窗口") }    // 记住上次的大小和位置（自测时不记）
        } else if let near = near {
            window.setFrame(near.frame, display: false)
            window.setFrameTopLeftPoint(window.cascadeTopLeft(from: NSPoint(x: near.frame.minX, y: near.frame.maxY)))
        }
        titleWatch = web.observe(\.title, options: [.new]) { [weak self] web, _ in
            let title = web.title ?? ""
            MainActor.assumeIsolated { self?.window.title = title.isEmpty ? appTitle : title }
        }
    }

    func showStatus(_ html: String) {
        showingWorkbench = false
        web.loadHTMLString(html, baseURL: nil)
    }

    func loadHome() {
        showingWorkbench = true
        web.load(URLRequest(url: homeURL))
    }

    /// 弹出来还没装过页面的窗口（比如要交给浏览器的网址）跟着关掉
    private var blank: Bool { web.url == nil || web.url?.absoluteString == "about:blank" }

    // 导航：子框架（工作台里嵌的程序网页）照常加载；主框架按 route 分
    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void) {
        if let frame = action.targetFrame, !frame.isMainFrame { decisionHandler(.allow); return }
        guard let url = action.request.url, route(url) == .system else { decisionHandler(.allow); return }
        openExternally(url)
        decisionHandler(.cancel)
        app.selfTest?.events.append("交给系统：\(url.absoluteString)，空白=\(blank)")
        if !isMain && blank { window.close() }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard isMain, showingWorkbench, webView.url?.port == homePort else { return }
        autoRetried = false
        app.selfTest?.homeLoaded(self)
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        failed(error)
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        failed(error)
    }

    private func failed(_ error: Error) {
        let e = error as NSError
        if e.domain == NSURLErrorDomain && e.code == NSURLErrorCancelled { return }   // 换页时取消上一页，不算出错
        if e.domain == "WebKitErrorDomain" && e.code == 102 { return }                // 交给系统打开的网址
        guard isMain, showingWorkbench else { return }
        if !autoRetried {                 // 后台可能刚停了：先自己重开一次后台，再载入
            autoRetried = true
            app.start()
        } else {
            showStatus(errorHTML("连不上工作台（\(e.localizedDescription)）"))
        }
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        if isMain && !showingWorkbench { app.start() } else { webView.reload() }
    }

    // 网页里 window.open：工作台和另一台的工作台开成应用里的新窗口，别的交给浏览器
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = action.request.url, route(url) == .system {
            openExternally(url)
            return nil
        }
        let popup = PageWindow(config: configuration, isMain: false, app: app, near: window)
        app.selfTest?.events.append("开新窗口：\(action.request.url?.absoluteString ?? "空白")")
        app.popups.append(popup)
        popup.window.makeKeyAndOrderFront(nil)
        return popup.web
    }

    func webViewDidClose(_ webView: WKWebView) {
        app.selfTest?.events.append("网页要求关窗：\(webView.url?.absoluteString ?? "")")
        window.close()
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping @MainActor () -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "好")
        alert.beginSheetModal(for: window) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping @MainActor (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "好")
        alert.addButton(withTitle: "取消")
        alert.beginSheetModal(for: window) { completionHandler($0 == .alertFirstButtonReturn) }
    }

    func windowWillClose(_ notification: Notification) {
        titleWatch = nil
        app.closed(self)
    }
}

// MARK: - 应用

@MainActor
final class AppDelegate: NSObject, NSApplicationDelegate, WKScriptMessageHandler {
    var main: PageWindow?
    var popups: [PageWindow] = []
    var launching = false
    var selfTest: SelfTest?
    var zoom: CGFloat = {
        let z = UserDefaults.standard.double(forKey: "页面缩放")
        return z > 0 ? CGFloat(z) : 1
    }()

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.mainMenu = buildMenu()
        if let i = CommandLine.arguments.firstIndex(of: "--自测"), i + 1 < CommandLine.arguments.count {
            selfTest = SelfTest(dir: URL(fileURLWithPath: CommandLine.arguments[i + 1]), app: self)
        }
        openMain()
        NSApp.activate(ignoringOtherApps: true)
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    /// 应用开着时再双击图标（或点程序坞图标）：窗口拿到前面；后台被关了就重新开（页面自己会接上）
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        guard let main = main else { openMain(); return false }
        main.window.makeKeyAndOrderFront(nil)
        if main.showingWorkbench { runLauncher { _, _ in } } else { start() }
        return false
    }

    func openMain() {
        let config = WKWebViewConfiguration()
        config.websiteDataStore = .default()
        config.preferences.javaScriptCanOpenWindowsAutomatically = true
        config.userContentController.add(self, name: "app")
        config.userContentController.addUserScript(WKUserScript(source: dragScript, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        let pw = PageWindow(config: config, isMain: true, app: self, near: nil)
        main = pw
        pw.window.makeKeyAndOrderFront(nil)
        start()
    }

    /// 先确认后台开着，再载入工作台
    func start() {
        guard let main = main, !launching else { return }
        launching = true
        main.showStatus(loadingHTML)
        runLauncher { [weak self] ok, msg in
            guard let self = self else { return }
            self.launching = false
            guard let main = self.main else { return }
            if ok { main.loadHome() } else { main.showStatus(errorHTML(msg)) }
        }
    }

    func closed(_ pw: PageWindow) {
        selfTest?.events.append("窗口关了：\(pw.isMain ? "主窗口" : "新窗口") \(pw.web.url?.absoluteString ?? "")")
        if pw === main {
            main = nil
            pw.web.configuration.userContentController.removeScriptMessageHandler(forName: "app")
        }
        popups.removeAll { $0 === pw }
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        if message.body as? String == "retry" { start(); return }
        guard let what = (message.body as? [String: Any])?["window"] as? String,
              let pw = ([main] + popups).compactMap({ $0 }).first(where: { $0.web === message.webView }) else { return }
        selfTest?.events.append("顶上那一条：\(what)")
        if what == "zoom" {
            switch UserDefaults.standard.string(forKey: "AppleActionOnDoubleClick") {   // 跟着系统设置里“连按标题栏”的选择
            case "Minimize": pw.window.miniaturize(nil)
            case "None": break
            default: pw.window.zoom(nil)
            }
        } else if what == "drag", let down = (pw.web as? AppWebView)?.lastMouseDown {
            if selfTest != nil || NSEvent.pressedMouseButtons & 1 == 0 { return }   // 手已经松开了就不拖；自测只核对消息到了
            pw.window.performDrag(with: down)
        }
    }

    private var current: PageWindow? {
        let key = NSApp.keyWindow
        return main?.window === key ? main : popups.first { $0.window === key } ?? main
    }

    @objc func reloadPage(_ sender: Any?) {
        guard let pw = current else { return }
        if pw.isMain && !pw.showingWorkbench { start() } else { pw.web.reload() }
    }

    private func setZoom(_ z: CGFloat) {
        zoom = min(3, max(0.5, (z * 10).rounded() / 10))
        UserDefaults.standard.set(Double(zoom), forKey: "页面缩放")
        for pw in [main].compactMap({ $0 }) + popups { pw.web.pageZoom = zoom }
    }
    @objc func zoomIn(_ sender: Any?) { setZoom(zoom + 0.1) }
    @objc func zoomOut(_ sender: Any?) { setZoom(zoom - 0.1) }
    @objc func zoomReset(_ sender: Any?) { setZoom(1) }

    private func buildMenu() -> NSMenu {
        let bar = NSMenu()
        func add(_ title: String, _ items: [NSMenuItem]) -> NSMenu {
            let top = NSMenuItem()
            let menu = NSMenu(title: title)
            items.forEach(menu.addItem)
            top.submenu = menu
            bar.addItem(top)
            return menu
        }
        func item(_ title: String, _ action: Selector?, _ key: String, _ mods: NSEvent.ModifierFlags = .command) -> NSMenuItem {
            let it = NSMenuItem(title: title, action: action, keyEquivalent: key)
            it.keyEquivalentModifierMask = mods
            return it
        }
        _ = add(appTitle, [
            item("关于 \(appTitle)", #selector(NSApplication.orderFrontStandardAboutPanel(_:)), ""),
            .separator(),
            item("隐藏 \(appTitle)", #selector(NSApplication.hide(_:)), "h"),
            item("隐藏其他", #selector(NSApplication.hideOtherApplications(_:)), "h", [.command, .option]),
            item("全部显示", #selector(NSApplication.unhideAllApplications(_:)), ""),
            .separator(),
            item("退出 \(appTitle)", #selector(NSApplication.terminate(_:)), "q"),
        ])
        _ = add("编辑", [
            item("撤销", Selector(("undo:")), "z"),
            item("重做", Selector(("redo:")), "z", [.command, .shift]),
            .separator(),
            item("剪切", #selector(NSText.cut(_:)), "x"),
            item("拷贝", #selector(NSText.copy(_:)), "c"),
            item("粘贴", #selector(NSText.paste(_:)), "v"),
            item("全选", #selector(NSText.selectAll(_:)), "a"),
        ])
        let view = add("显示", [
            item("重新载入", #selector(reloadPage(_:)), "r"),
            .separator(),
            item("实际大小", #selector(zoomReset(_:)), "0"),
            item("放大", #selector(zoomIn(_:)), "+"),
            item("缩小", #selector(zoomOut(_:)), "-"),
        ])
        let zoomInAlt = item("放大", #selector(zoomIn(_:)), "=")      // 不按 Shift 的 ⌘= 也能放大
        zoomInAlt.isHidden = true
        zoomInAlt.allowsKeyEquivalentWhenHidden = true
        view.addItem(zoomInAlt)
        let win = add("窗口", [
            item("最小化", #selector(NSWindow.performMiniaturize(_:)), "m"),
            item("缩放", #selector(NSWindow.performZoom(_:)), ""),
            .separator(),
            item("关闭窗口", #selector(NSWindow.performClose(_:)), "w"),
            .separator(),
            item("前置全部窗口", #selector(NSApplication.arrangeInFront(_:)), ""),
        ])
        NSApp.windowsMenu = win
        return bar
    }
}

// MARK: - 自测（只在带 --自测 <文件夹> 启动时运行：Claude 验收用，平时不跑）

@MainActor
final class SelfTest {
    let dir: URL
    unowned let app: AppDelegate
    var results: [String: Any] = [:]
    var externals: [String] = []
    var events: [String] = []
    var homeLoads = 0
    var started = false

    init(dir: URL, app: AppDelegate) {
        self.dir = dir
        self.app = app
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        openExternally = { [weak self] url in self?.externals.append(url.absoluteString) }
        after(1.5) { if !self.started, let m = self.app.main { self.snapshot(m, "正在打开.png") {} } }
        after(12) {               // 12 秒还没进工作台：多半停在“没能打开”，截下来就收工
            guard !self.started, let m = self.app.main else { return }
            self.started = true
            self.results["停在状态页"] = m.window.title
            self.snapshot(m, "状态页.png") { self.finish() }
        }
    }

    func homeLoaded(_ pw: PageWindow) {
        homeLoads += 1
        guard !started else { return }
        started = true
        after(5) { self.step1() }
    }

    func after(_ s: Double, _ f: @escaping @MainActor () -> Void) {
        DispatchQueue.main.asyncAfter(deadline: .now() + s) { MainActor.assumeIsolated { f() } }
    }

    var main: PageWindow { app.main! }

    func js(_ code: String, _ done: @escaping @MainActor (Any?) -> Void) {
        main.web.callAsyncJavaScript(code, arguments: [:], in: nil, in: .page) { r in
            switch r {
            case .success(let v): done(v)
            case .failure(let e): done("出错：\(e)")
            }
        }
    }

    func key(_ ch: String, _ mods: NSEvent.ModifierFlags = .command) -> Bool {
        guard let ev = NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: mods, timestamp: 0,
                                        windowNumber: main.window.windowNumber, context: nil, characters: ch,
                                        charactersIgnoringModifiers: ch, isARepeat: false, keyCode: 0) else { return false }
        return NSApp.mainMenu?.performKeyEquivalent(with: ev) ?? false
    }

    func snapshot(_ pw: PageWindow, _ name: String, _ done: @escaping @MainActor () -> Void) {
        pw.web.takeSnapshot(with: nil) { image, _ in
            if let image = image, let tiff = image.tiffRepresentation, let rep = NSBitmapImageRep(data: tiff),
               let png = rep.representation(using: .png, properties: [:]) {
                try? png.write(to: self.dir.appendingPathComponent(name))
            }
            MainActor.assumeIsolated { done() }
        }
    }

    // 1. 窗口、标题、截图
    func step1() {
        results["窗口标题"] = main.window.title
        results["网址"] = main.web.url?.absoluteString ?? ""
        results["图标"] = Bundle.main.object(forInfoDictionaryKey: "CFBundleIconFile") as? String ?? ""
        results["程序坞显示"] = NSApp.activationPolicy() == .regular
        var routes: [String: String] = [:]
        for u in ["http://127.0.0.1:\(homePort)/", "http://127.0.0.1:\(peerPort())/", "http://127.0.0.1:8501/",
                  "https://www.feishu.cn/", "codex://threads/x", "claude://x", "file:///tmp/x", "about:blank"] {
            routes[u] = route(URL(string: u)) == .inApp ? "应用里" : "交给系统"
        }
        results["网址去向"] = routes
        snapshot(main, "主窗口.png") { self.stepTop() }
    }

    // 1b. 顶上那一条：按钮点得到、空白处能拖动窗口、双击放大
    var origin = NSRect.zero
    func mouse(_ type: NSEvent.EventType, _ cssX: CGFloat, _ cssY: CGFloat, clicks: Int = 1) -> NSEvent? {
        let z = main.web.pageZoom, h = main.window.contentView?.bounds.height ?? 0
        return NSEvent.mouseEvent(with: type, location: NSPoint(x: cssX * z, y: h - cssY * z), modifierFlags: [],
                                  timestamp: ProcessInfo.processInfo.systemUptime, windowNumber: main.window.windowNumber,
                                  context: nil, eventNumber: 0, clickCount: clicks, pressure: type == .leftMouseUp ? 0 : 1)
    }
    func click(_ x: CGFloat, _ y: CGFloat, clicks: Int = 1) {
        if let d = mouse(.leftMouseDown, x, y, clicks: clicks) { main.window.sendEvent(d) }
        if let u = mouse(.leftMouseUp, x, y, clicks: clicks) { main.window.sendEvent(u) }
    }
    func stepTop() {
        let w = main.window
        origin = w.frame
        if let b = w.standardWindowButton(.closeButton) {
            let r = b.convert(b.bounds, to: nil)
            results["红黄绿按钮"] = ["左": r.minX, "离顶": w.frame.height - r.maxY, "高": r.height,
                                "顶上那一条高": w.frame.height - w.contentLayoutRect.maxY]
        }
        js("""
           const b = document.createElement('button'); b.id = 'topHit'; b.textContent = '测';
           b.style.cssText = 'position:fixed;left:300px;top:12px;width:120px;height:28px;z-index:99999';
           b.onclick = () => { window.__topHit = (window.__topHit || 0) + 1 };
           const d = document.createElement('div'); d.id = 'topDrag';
           d.style.cssText = 'position:fixed;left:520px;top:0;width:200px;height:52px;z-index:99999';
           document.body.append(b, d);
           return document.documentElement.classList.contains('in-app')
           """) { inApp in
            self.results["网页认出在应用里"] = inApp ?? ""
            self.click(360, 26)
            self.after(0.8) {
                self.js("return window.__topHit || 0") { hits in
                    self.results["顶上那一条的按钮点得到"] = hits ?? ""
                    let drags = self.events.filter { $0.hasSuffix("drag") }.count
                    self.click(620, 26)
                    self.after(1.2) {
                        self.results["空白处按下会拖动窗口"] = self.events.filter { $0.hasSuffix("drag") }.count > drags
                        self.after(0.5) {
                            let b2 = self.main.window.frame
                            self.click(620, 26, clicks: 2)
                            self.after(1.2) {
                                let z = self.main.window.frame
                                self.results["双击放大"] = ["宽变了": z.width != b2.width || z.height != b2.height]
                                self.main.window.setFrame(self.origin, display: true)
                                self.js("document.getElementById('topHit').remove(); document.getElementById('topDrag').remove(); return 1") { _ in
                                    self.after(0.8) { self.step2() }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    // 2. codex:// 链接和别的网页交给系统，不在应用里开
    func step2() {
        js("location.href = 'codex://threads/selftest'; return 1") { _ in
            self.after(1.5) {
                self.js("window.open('http://127.0.0.1:8501/', '_blank'); return 1") { _ in
                    self.after(1.5) {
                        self.results["交给系统的网址"] = self.externals
                        self.results["主窗口还在工作台"] = self.main.web.url?.port == homePort
                        self.results["别的网页没开新窗口"] = self.app.popups.isEmpty
                        self.step3()
                    }
                }
            }
        }
    }

    // 3. ⌘V 粘贴、⌘C 拷贝走菜单进到网页；网页自己的复制按钮
    func step3() {
        let pb = NSPasteboard.general
        let saved = pb.string(forType: .string)
        js("""
           const t = document.createElement('textarea'); t.id = 'appSelfTest';
           t.style.cssText = 'position:fixed;left:10px;top:10px;width:200px;height:40px;z-index:99999';
           document.body.appendChild(t); t.focus(); return document.activeElement === t
           """) { focused in
            self.main.window.makeFirstResponder(self.main.web)
            pb.clearContents(); pb.setString("工作台粘贴自测", forType: .string)
            let pasteKey = self.key("v")
            self.after(0.8) {
                self.js("const t = document.getElementById('appSelfTest'); const v = t.value; t.value = '工作台拷贝自测'; t.select(); return v") { pasted in
                    let copyKey = self.key("c")
                    self.after(0.8) {
                        self.results["⌘V 粘贴"] = ["菜单接住": pasteKey, "框里得到": pasted ?? "", "框拿到焦点": focused ?? ""]
                        self.results["⌘C 拷贝"] = ["菜单接住": copyKey, "剪贴板得到": pb.string(forType: .string) ?? ""]
                        self.js("document.getElementById('appSelfTest').remove(); try { await navigator.clipboard.writeText('网页直接复制自测'); return '可以' } catch (e) { return '不行：' + e }") { direct in
                            let directGot = pb.string(forType: .string) ?? ""
                            self.js("return await copyReply('网页复制按钮自测')") { r in
                                self.after(1.5) {
                                    self.results["网页直接复制"] = ["结果": direct ?? "", "剪贴板得到": directGot]
                                    self.results["网页复制按钮"] = ["返回": r ?? "", "剪贴板得到": pb.string(forType: .string) ?? ""]
                                    pb.clearContents()
                                    if let saved = saved { pb.setString(saved, forType: .string) }
                                    self.step4()
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    // 4. ⌘R 重新载入、⌘加号/减号缩放
    func step4() {
        let loads = homeLoads
        let reloadKey = key("r")
        after(6) {
            let zIn = self.key("=")
            let z1 = self.main.web.pageZoom
            let zOut = self.key("-")
            let z2 = self.main.web.pageZoom
            let z0 = self.key("0")
            self.results["⌘R 重新载入"] = ["菜单接住": reloadKey, "重新载入了": self.homeLoads > loads]
            self.results["缩放"] = ["放大接住": zIn, "放大后": z1, "缩小接住": zOut, "缩小后": z2, "复原接住": z0, "复原后": self.main.web.pageZoom]
            self.step5()
        }
    }

    // 5. 「另一台 ↗」开成应用里的新窗口（设置里配了另一台才试）
    func step5() {
        guard readSettings()["另一台"] != nil else { results["另一台窗口"] = "没配另一台，不试"; finish(); return }
        js("openPeer(); return 1") { _ in self.waitPeer(0) }
    }

    func waitPeer(_ n: Int) {
        if let pw = app.popups.first, pw.web.url?.port == peerPort(), !pw.web.isLoading, let t = pw.web.title, t.contains("工作台") {
            after(4) {
                self.results["另一台窗口"] = ["标题": pw.window.title, "网址": pw.web.url?.absoluteString ?? "", "窗口数": self.app.popups.count + 1]
                self.snapshot(pw, "另一台窗口.png") { pw.window.close(); self.finish() }
            }
            return
        }
        if n >= 40 {
            results["另一台窗口"] = ["没等到": true, "弹出窗口数": app.popups.count,
                                 "网址": app.popups.first?.web.url?.absoluteString ?? "", "标题": app.popups.first?.web.title ?? ""]
            finish()
            return
        }
        after(1) { self.waitPeer(n + 1) }
    }

    func finish() {
        if origin != .zero, let m = app.main { m.window.setFrame(origin, display: false) }
        results["交给系统的网址"] = externals
        results["经过"] = events
        if let data = try? JSONSerialization.data(withJSONObject: results, options: [.prettyPrinted, .sortedKeys]) {
            try? data.write(to: dir.appendingPathComponent("结果.json"))
        }
        NSApp.terminate(nil)
    }
}

// MARK: - 入口

MainActor.assumeIsolated {
    let application = NSApplication.shared
    let delegate = AppDelegate()
    application.delegate = delegate
    application.setActivationPolicy(.regular)
    application.run()
}
