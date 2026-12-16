import Cocoa
import WebKit

final class TitlebarDragView: NSView {
    override var mouseDownCanMoveWindow: Bool { true }

    override func mouseDown(with event: NSEvent) {
        if event.clickCount == 2 {
            window?.performZoom(nil)
            return
        }
        window?.performDrag(with: event)
    }
}

final class DraggableWindow: NSWindow {
    /// Bottom Y (in CSS top-down coordinates) of the draggable header region.
    var dragHeaderBottom: CGFloat = 74.0
    /// Interactive rects (CSS top-down coordinates) inside the header that must NOT start a drag.
    var dragExcludeRects: [NSRect] = []
    var hasExactExcludeRects: Bool = false

    private func shouldStartWindowDrag(at windowPoint: NSPoint) -> Bool {
        let w = frame.width
        let h = frame.height
        let cssX = windowPoint.x
        let cssY = h - windowPoint.y

        // Keep outer resize borders native
        if cssY < 5 || cssX < 6 || cssX > (w - 6) {
            return false
        }

        // Keep macOS traffic-light buttons native
        if cssX < 78 && cssY <= 36 {
            return false
        }

        // Top 34pt transparent titlebar strip (to the right of traffic lights) is always draggable
        if cssY <= 34 {
            return true
        }

        // Header bar region below top 34pt
        if cssY <= dragHeaderBottom {
            if hasExactExcludeRects {
                let pt = NSPoint(x: cssX, y: cssY)
                for rect in dragExcludeRects {
                    if rect.contains(pt) {
                        return false
                    }
                }
                return true
            } else {
                // Safe fallback before JS reports exact button rects: avoid right-side button cluster
                return cssX < max(180, w - 380)
            }
        }

        return false
    }

    override func sendEvent(_ event: NSEvent) {
        if event.type == .leftMouseDown, shouldStartWindowDrag(at: event.locationInWindow) {
            if event.clickCount == 2 {
                performZoom(nil)
                return
            }
            performDrag(with: event)
            return
        }
        super.sendEvent(event)
    }
}

final class AppDelegate: NSObject, NSApplicationDelegate, WKScriptMessageHandler, NSWindowDelegate {
    var window: DraggableWindow!
    var webView: WKWebView!
    var serverProcess: Process?
    var serverPort: Int = 17839

    private func resolveProjectRoot() -> URL? {
        // PJSK Auto.app sits directly inside the project / release folder alongside src/web_server.py
        let fm = FileManager.default
        let bundleDir = Bundle.main.bundleURL.deletingLastPathComponent()
        let direct = bundleDir.appendingPathComponent("src/web_server.py")
        if fm.fileExists(atPath: direct.path) {
            return bundleDir
        }
        // Fallback: check one level up (e.g. if placed in a subdirectory)
        let parentDir = bundleDir.deletingLastPathComponent()
        let parentCandidate = parentDir.appendingPathComponent("src/web_server.py")
        if fm.fileExists(atPath: parentCandidate.path) {
            return parentDir
        }
        return nil
    }

    private func pythonHasDeps(_ pythonPath: String) -> Bool {
        let fm = FileManager.default
        guard fm.isExecutableFile(atPath: pythonPath) else { return false }
        let check = Process()
        check.executableURL = URL(fileURLWithPath: pythonPath)
        check.arguments = ["-c", "import PIL, numpy, requests"]
        check.standardOutput = FileHandle.nullDevice
        check.standardError = FileHandle.nullDevice
        do {
            try check.run()
            check.waitUntilExit()
            return check.terminationStatus == 0
        } catch {
            return false
        }
    }

    private func resolvePythonExecutable(root: URL) -> String? {
        var candidates: [String] = [
            root.appendingPathComponent(".venv/bin/python3").path,
            root.appendingPathComponent("venv/bin/python3").path,
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "/usr/bin/python3",
        ]
        if let pathEnv = ProcessInfo.processInfo.environment["PATH"] {
            for dir in pathEnv.split(separator: ":") {
                let p = String(dir) + "/python3"
                if !candidates.contains(p) { candidates.append(p) }
            }
        }
        // First pass: pick the first executable that already has pillow/numpy/requests installed
        for path in candidates {
            if pythonHasDeps(path) {
                return path
            }
        }
        // Second pass: return any existing python3 so the error message can explain missing deps
        let fm = FileManager.default
        return candidates.first { fm.isExecutableFile(atPath: $0) }
    }

    private func showStartupError(title: String, detail: String) {
        let escapedTitle = title
            .replacingOccurrences(of: "&", with: "&amp;")
            .replacingOccurrences(of: "<", with: "&lt;")
            .replacingOccurrences(of: ">", with: "&gt;")
        let escapedDetail = detail
            .replacingOccurrences(of: "&", with: "&amp;")
            .replacingOccurrences(of: "<", with: "&lt;")
            .replacingOccurrences(of: ">", with: "&gt;")
        let html = """
        <!doctype html><html><head><meta charset="utf-8"><style>
        body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;background:#0e1019;color:#eef1ff;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;padding:28px;box-sizing:border-box;}
        .box{max-width:600px;background:rgba(24,27,42,0.92);border:1px solid rgba(244,114,182,0.45);border-radius:14px;padding:22px 24px;line-height:1.7;}
        h2{margin:0 0 10px;font-size:17px;color:#f9a8d4;}
        pre{margin:12px 0 0;padding:12px;border-radius:9px;background:#090b13;color:#99f6e4;font-family:"SF Mono",Menlo,monospace;font-size:12px;white-space:pre-wrap;word-break:break-word;user-select:text;-webkit-user-select:text;}
        </style></head><body><div class="box"><h2>\(escapedTitle)</h2><pre>\(escapedDetail)</pre></div></body></html>
        """
        DispatchQueue.main.async { [weak self] in
            self?.webView.loadHTMLString(html, baseURL: nil)
        }
    }

    private func findFreePort() -> Int {
        var addr = sockaddr_in()
        addr.sin_len = UInt8(MemoryLayout<sockaddr_in>.size)
        addr.sin_family = sa_family_t(AF_INET)
        addr.sin_port = in_port_t(0)
        addr.sin_addr = in_addr(s_addr: inet_addr("127.0.0.1"))
        let sock = Darwin.socket(AF_INET, SOCK_STREAM, 0)
        if sock < 0 { return 17839 }
        defer { Darwin.close(sock) }
        var bindAddr = addr
        let res = withUnsafePointer(to: &bindAddr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(sock, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        if res != 0 { return 17839 }
        var len = socklen_t(MemoryLayout<sockaddr_in>.size)
        var outAddr = sockaddr_in()
        let gres = withUnsafeMutablePointer(to: &outAddr) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.getsockname(sock, $0, &len)
            }
        }
        if gres != 0 { return 17839 }
        return Int(UInt16(bigEndian: outAddr.sin_port))
    }

    private func startBackend(completion: @escaping (String) -> Void) {
        serverPort = findFreePort()
        guard let root = resolveProjectRoot() else {
            showStartupError(
                title: "未找到 PJSK AUTO 引擎目录",
                detail: "请保持「PJSK Auto.app」与解压目录中的 src/、playtools_bridge/ 等文件位于同一文件夹内，切勿单独拖出 .app 运行。"
            )
            return
        }
        guard let pythonPath = resolvePythonExecutable(root: root) else {
            showStartupError(
                title: "未找到 Python 3 运行环境",
                detail: "请先双击同目录的「首次安装.command」（或在终端运行 bash setup.sh）完成环境配置。"
            )
            return
        }

        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: pythonPath)
        proc.currentDirectoryURL = root
        proc.arguments = [
            "-u", "-m", "src.web_server",
            "--host", "127.0.0.1",
            "--port", String(serverPort),
            "--parent-pid", String(ProcessInfo.processInfo.processIdentifier),
        ]

        var env = ProcessInfo.processInfo.environment
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        let extraPaths = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        env["PATH"] = (env["PATH"] ?? "").isEmpty ? extraPaths : "\(extraPaths):\(env["PATH"]!)"
        proc.environment = env

        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = errPipe

        do {
            try proc.run()
            self.serverProcess = proc
        } catch {
            showStartupError(
                title: "无法启动本地 Python 引擎",
                detail: "解释器: \(pythonPath)\n错误: \(error.localizedDescription)\n\n请先双击「首次安装.command」或在终端执行 bash setup.sh。"
            )
            return
        }

        let targetURL = "http://127.0.0.1:\(serverPort)/"
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let handle = outPipe.fileHandleForReading
            var buffer = Data()
            var isReady = false
            let deadline = Date().addingTimeInterval(10.0)
            while Date() < deadline {
                let chunk = handle.availableData
                if chunk.isEmpty { break }
                buffer.append(chunk)
                if let text = String(data: buffer, encoding: .utf8), text.contains("READY ") {
                    isReady = true
                    break
                }
            }
            if !isReady && !proc.isRunning {
                let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
                let errText = String(data: errData, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                self?.showStartupError(
                    title: "本地引擎启动失败（可能缺少 Python 依赖）",
                    detail: "请先双击同目录的「首次安装.command」（或在终端执行 bash setup.sh）安装依赖。\n\n使用解释器: \(pythonPath)\n退出码: \(proc.terminationStatus)\n\n\(errText)"
                )
                return
            }
            DispatchQueue.main.async {
                completion(targetURL)
            }
        }
    }

    private func setupMainMenu() {
        let mainMenu = NSMenu()

        let appMenuItem = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "退出 PJSK Auto", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        appMenuItem.submenu = appMenu
        mainMenu.addItem(appMenuItem)

        let editMenuItem = NSMenuItem()
        let editMenu = NSMenu(title: "编辑")
        editMenu.addItem(withTitle: "剪切", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "拷贝", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "粘贴", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "全选", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editMenuItem.submenu = editMenu
        mainMenu.addItem(editMenuItem)

        NSApp.mainMenu = mainMenu
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.regular)
        setupMainMenu()

        let config = WKWebViewConfiguration()
        config.userContentController.add(self, name: "pjskNative")

        let rect = NSRect(x: 0, y: 0, width: 880, height: 680)
        window = DraggableWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable, .fullSizeContentView],
            backing: .buffered,
            defer: false
        )
        window.title = "PJSK AUTO"
        window.titleVisibility = .hidden
        window.titlebarAppearsTransparent = true
        window.appearance = NSAppearance(named: .darkAqua)
        window.backgroundColor = NSColor(red: 0.055, green: 0.063, blue: 0.098, alpha: 1.0)
        window.isMovable = true
        window.isMovableByWindowBackground = false
        window.minSize = NSSize(width: 660, height: 540)
        window.delegate = self
        window.center()

        let contentBounds = window.contentView!.bounds
        webView = WKWebView(frame: contentBounds, configuration: config)
        webView.autoresizingMask = [.width, .height]
        webView.setValue(false, forKey: "drawsBackground")
        window.contentView?.addSubview(webView)

        // Native drag strip over the transparent top 34pt titlebar margin (clear of traffic lights)
        let dragStripHeight: CGFloat = 34
        let trafficLightInset: CGFloat = 78
        let dragStrip = TitlebarDragView(frame: NSRect(
            x: trafficLightInset,
            y: contentBounds.height - dragStripHeight,
            width: max(0, contentBounds.width - trafficLightInset),
            height: dragStripHeight
        ))
        dragStrip.autoresizingMask = [.width, .minYMargin]
        window.contentView?.addSubview(dragStrip, positioned: .above, relativeTo: webView)

        // Loading splash while local backend boots (~150ms)
        let splash = """
        <!doctype html><html><body style="margin:0;height:100vh;display:flex;align-items:center;justify-content:center;background:#0e1019;color:#8e96b5;font-family:-apple-system,sans-serif;font-size:14px;">
        <div>正在启动 PJSK AUTO 引擎...</div></body></html>
        """
        webView.loadHTMLString(splash, baseURL: nil)

        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        startBackend { [weak self] urlString in
            guard let self = self, let url = URL(string: urlString) else { return }
            self.webView.load(URLRequest(url: url))
        }
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let body = message.body as? [String: Any],
              let action = body["action"] as? String else { return }

        switch action {
        case "updateDragRegions":
            if let bottom = body["headerBottom"] as? Double, bottom > 34, bottom < 140 {
                window.dragHeaderBottom = CGFloat(bottom)
            }
            if let rawRects = body["excludeRects"] as? [[String: Double]] {
                window.dragExcludeRects = rawRects.compactMap { r in
                    guard let x = r["x"], let y = r["y"], let w = r["w"], let h = r["h"] else {
                        return nil
                    }
                    return NSRect(x: x, y: y, width: w, height: h)
                }
                window.hasExactExcludeRects = true
            }
        case "toggleZoom":
            window.performZoom(nil)
        case "setAlwaysOnTop":
            let on = (body["value"] as? Bool) ?? false
            window.level = on ? .floating : .normal
        case "openAccessibility":
            if let u = URL(string: "x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility") {
                NSWorkspace.shared.open(u)
            }
        case "openPlayCover":
            let pc = URL(fileURLWithPath: "/Applications/PlayCover.app")
            NSWorkspace.shared.open(pc)
        default:
            break
        }
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        return true
    }

    func applicationWillTerminate(_ notification: Notification) {
        if let proc = serverProcess, proc.isRunning {
            proc.terminate()
            proc.waitUntilExit()
        }
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.run()
