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

    private func resolveProjectRoot() -> URL {
        // PJSK Auto.app sits inside /Users/dengdeng/ProjectSekai (or wherever the user keeps it)
        let bundleDir = Bundle.main.bundleURL.deletingLastPathComponent()
        let candidate = bundleDir.appendingPathComponent("src/web_server.py")
        if FileManager.default.fileExists(atPath: candidate.path) {
            return bundleDir
        }
        return URL(fileURLWithPath: "/Users/dengdeng/ProjectSekai")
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
        let root = resolveProjectRoot()
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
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
        proc.environment = env

        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = FileHandle.nullDevice

        do {
            try proc.run()
            self.serverProcess = proc
        } catch {
            NSLog("Failed to launch Python backend: \(error)")
            return
        }

        let targetURL = "http://127.0.0.1:\(serverPort)/"
        DispatchQueue.global(qos: .userInitiated).async {
            let handle = pipe.fileHandleForReading
            var buffer = Data()
            let deadline = Date().addingTimeInterval(6.0)
            while Date() < deadline {
                let chunk = handle.availableData
                if chunk.isEmpty { break }
                buffer.append(chunk)
                if let text = String(data: buffer, encoding: .utf8), text.contains("READY ") {
                    break
                }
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
