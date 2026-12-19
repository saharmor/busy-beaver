// A floating client of the local device socket. The service owns the chats and opens them.
import AppKit
import CryptoKit
import WebKit

final class BeaverPanel: NSPanel {
    var editing = false
    override var canBecomeKey: Bool { editing }
    override var canBecomeMain: Bool { false }
}

final class BeaverView: WKWebView {
    override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }
    override var needsPanelToBecomeKey: Bool { false }

    // A non-activating accessory panel has no active menu bar, so standard Cmd editing shortcuts
    // (Cut/Copy/Paste/Select All/Undo/Redo) must be dispatched explicitly to the responder chain.
    override func performKeyEquivalent(with event: NSEvent) -> Bool {
        let flags = event.modifierFlags.intersection(.deviceIndependentFlagsMask)
        if flags == .command, let key = event.charactersIgnoringModifiers?.lowercased() {
            switch key {
            case "x": return NSApp.sendAction(#selector(NSText.cut(_:)), to: nil, from: self)
            case "c": return NSApp.sendAction(#selector(NSText.copy(_:)), to: nil, from: self)
            case "v": return NSApp.sendAction(#selector(NSText.paste(_:)), to: nil, from: self)
            case "a": return NSApp.sendAction(#selector(NSText.selectAll(_:)), to: nil, from: self)
            case "z": return NSApp.sendAction(Selector(("undo:")), to: nil, from: self)
            default: break
            }
        } else if flags == [.command, .shift], event.charactersIgnoringModifiers?.lowercased() == "z" {
            return NSApp.sendAction(Selector(("redo:")), to: nil, from: self)
        }
        return super.performKeyEquivalent(with: event)
    }
}

func desktopSettings() -> (origin: URL, secret: String)? {
    let binary = URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath()
    let file = binary.deletingLastPathComponent().deletingLastPathComponent().appendingPathComponent("backend/.env")
    guard let contents = try? String(contentsOf: file, encoding: .utf8) else { return nil }
    var settings: [String: String] = [:]
    for line in contents.split(whereSeparator: \.isNewline) {
        let pair = line.split(separator: "=", maxSplits: 1)
        guard pair.count == 2 else { continue }
        let key = pair[0].trimmingCharacters(in: .whitespaces)
        guard key == "BEAVER_SECRET" || key == "WATCH_PORT" else { continue }
        let value = pair[1].trimmingCharacters(in: .whitespaces)
        if let quote = value.first, quote == "\"" || quote == "'" {
            settings[key] = String(value.dropFirst().prefix { $0 != quote })
        } else {
            settings[key] = value.components(separatedBy: " #")[0].trimmingCharacters(in: .whitespaces)
        }
    }
    guard let secret = settings["BEAVER_SECRET"], !secret.isEmpty,
          let port = UInt16(ProcessInfo.processInfo.environment["WATCH_PORT"] ?? settings["WATCH_PORT"] ?? "8788"),
          let origin = URL(string: "http://127.0.0.1:\(port)")
    else { return nil }
    return (origin, secret)
}

// Only the listener on the configured port may answer the challenge.
final class NoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest) async -> URLRequest? { nil }
}

let helloSession: URLSession = {
    let config = URLSessionConfiguration.ephemeral
    config.timeoutIntervalForResource = 2
    config.httpShouldSetCookies = false
    config.urlCache = nil
    return URLSession(configuration: config, delegate: NoRedirects(), delegateQueue: nil)
}()

func provesSecret(_ origin: URL, secret: String) async -> Bool {
    let nonce = (0..<16).map { _ in String(format: "%02x", UInt8.random(in: 0...255)) }.joined()
    var request = URLRequest(url: origin.appendingPathComponent("hook/hello"))
    request.setValue(nonce, forHTTPHeaderField: "X-Beaver-Nonce")
    let key = SymmetricKey(data: Data(secret.utf8))
    let mac = HMAC<SHA256>.authenticationCode(for: Data("hello:\(nonce)".utf8), using: key)
    let expected = Array(mac.map { String(format: "%02x", $0) }.joined().utf8)
    do {
        let (bytes, response) = try await helloSession.bytes(for: request)
        defer { bytes.task.cancel() }
        guard (response as? HTTPURLResponse)?.statusCode == 200 else { return false }
        var body = [UInt8]()
        for try await byte in bytes {
            guard body.count < expected.count else { return false }
            body.append(byte)
        }
        return body.count == expected.count && timingsafe_bcmp(body, expected, expected.count) == 0
    } catch {
        return false
    }
}

final class Desktop: NSObject, NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate {
    let panel = BeaverPanel(contentRect: NSRect(x: 0, y: 0, width: 252, height: 34),
                            styleMask: [.borderless, .nonactivatingPanel], backing: .buffered, defer: false)
    let parent = getppid()
    let follow = CommandLine.arguments.contains("--follow-parent")
    var page: URL?
    var view: BeaverView!
    var retry = 0.25

    func applicationDidFinishLaunching(_ notification: Notification) {
        let mainMenu = NSMenu()
        let editItem = NSMenuItem()
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "Z")
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        mainMenu.addItem(editItem)
        NSApp.mainMenu = mainMenu

        if follow {
            Timer.scheduledTimer(timeInterval: 1, target: self, selector: #selector(checkParent(_:)), userInfo: nil, repeats: true)
        }
        panel.level = .floating
        panel.isFloatingPanel = true
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary]
        panel.becomesKeyOnlyIfNeeded = true
        panel.hidesOnDeactivate = false
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.isReleasedWhenClosed = false

        let config = WKWebViewConfiguration()
        config.mediaTypesRequiringUserActionForPlayback = []
        config.userContentController.add(self, name: "beaver")
        view = BeaverView(frame: panel.contentView!.bounds, configuration: config)
        view.setValue(false, forKey: "drawsBackground")
        view.navigationDelegate = self
        panel.contentView = view
        load()
    }

    @objc func checkParent(_ timer: Timer) {
        if parent <= 1 || getppid() != parent { NSApp.terminate(nil) }
    }

    // run.sh starts us before the service. On first launch even the settings file may not exist yet.
    func load() {
        guard let (origin, secret) = desktopSettings() else {
            if follow { retryLoad() }
            else {
                fputs("Check BEAVER_SECRET and WATCH_PORT in backend/.env.\n", stderr)
                NSApp.terminate(nil)
            }
            return
        }
        Task {
            guard await provesSecret(origin, secret: secret),
                  let token = secret.addingPercentEncoding(withAllowedCharacters: .alphanumerics),
                  let url = URL(string: "/desktop?token=\(token)", relativeTo: origin)?.absoluteURL else {
                retryLoad()
                return
            }
            page = url
            view.load(URLRequest(url: url))
        }
    }

    func retryLoad() {
        DispatchQueue.main.asyncAfter(deadline: .now() + retry) { self.load() }
        retry = min(8, retry * 2)
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        retry = 0.25
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
        retryLoad()
    }

    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
        retryLoad()
    }

    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        load()
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping @MainActor (WKNavigationActionPolicy) -> Void) {
        guard let page, action.targetFrame?.isMainFrame == true, action.request.url == page else {
            decisionHandler(.cancel)
            return
        }
        self.page = nil  // One proof authorizes a single navigation, including on reconnect.
        decisionHandler(.allow)
    }

    func userContentController(_ controller: WKUserContentController, didReceive message: WKScriptMessage) {
        guard message.frameInfo.isMainFrame, let body = message.body as? [String: Any] else { return }
        if body["reconnect"] as? Bool == true {
            retryLoad()
        } else if let editing = body["editing"] as? Bool {
            guard panel.editing != editing else { return }
            panel.editing = editing
            if editing {
                panel.makeKey()
                panel.makeFirstResponder(view)
            } else if panel.isKeyWindow {
                // Give the previous app its key window back without activating this application.
                panel.orderOut(nil)
                panel.orderFrontRegardless()
            }
        } else if let width = body["width"] as? CGFloat, let height = body["height"] as? CGFloat,
                  width > 0, height > 0 {
            position(NSSize(width: width, height: height))
            if !panel.isVisible { panel.orderFrontRegardless() }
        }
    }

    func position(_ size: NSSize) {
        guard let screen = (NSScreen.screens.first ?? NSScreen.main)?.visibleFrame else { return }
        panel.setFrame(NSRect(x: screen.maxX - size.width - 16, y: screen.minY + 16,
                              width: size.width, height: size.height), display: true)
    }

    func applicationDidChangeScreenParameters(_ notification: Notification) {
        position(panel.frame.size)
    }
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
let desktop = Desktop()
app.delegate = desktop
app.run()
