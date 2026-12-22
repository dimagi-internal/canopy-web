// Canopy Runner — native macOS menu-bar control surface for the runner daemon.
//
// Replaces the pyobjc menu-bar app, which macOS refused to host: launched as generic
// framework "Python.app", its status item orphaned to the screen corner instead of the
// menu bar (proven 2026-07-16 via the app's own startup log). A real compiled Mach-O
// inside a real .app bundle gets a real identity, so macOS hosts the status item like
// any other app (superwhisper, etc.).
//
// Thin surface, no state of its own: runner state is read from the runner's own files
// (the PAUSED sentinel, the heartbeat file, launchctl); pausing writes the same PAUSED
// sentinel the daemon already honors. The status tree is tinted per state.

import AppKit
import Foundation
import SwiftUI
import WebKit

// ── paths + config (shared with the daemon) ──────────────────────────────────────
let home = FileManager.default.homeDirectoryForCurrentUser
let canopyDir = home.appendingPathComponent(".canopy")
let pauseFile = canopyDir.appendingPathComponent("PAUSED")
let heartbeatFile = canopyDir.appendingPathComponent("heartbeat")
// canopy's answer to the daemon's last heartbeat (canopy_runner/server_status.py).
let serverStatusFile = canopyDir.appendingPathComponent("server-status.json")
let configFile = canopyDir.appendingPathComponent("runner.json")
let logFile = canopyDir.appendingPathComponent("runner.log")
let launchLabel = "com.canopy.runner"
// The plist launchd ACTUALLY loaded, not the repo's copy of one. Pointing at the
// checkout was a silent breakage: "Take one turn" reads ProgramArguments + env
// from here (see takeOneTurn) so it can't drift from how the daemon runs — but
// the repo copy listed a single PYTHONPATH entry while the runner imports three
// packages, so every invocation died on ModuleNotFoundError, unreported, because
// the launch is fire-and-forget. install-runner.sh generates this file.
let plistPath = home.appendingPathComponent("Library/LaunchAgents/com.canopy.runner.plist")
let updaterPlistPath = home.appendingPathComponent("Library/LaunchAgents/com.canopy.runner.updater.plist")
let updaterLabel = "com.canopy.runner.updater"

// ── bundled mode (the downloadable installer) ────────────────────────────────────
// A release build carries its whole runtime in Contents/Resources/runtime
// (runner/packaging/build_payload.py): Python + the runner, Node, the ACP adapter,
// canopy-device-key and the `bin/canopy-runner` shim. Its release.json is the marker.
// A developer build (runner/menubar/build.sh) has no runtime and behaves exactly as
// before: the runner is installed and paired by install-runner.sh, not by this app.
let runtimeDir = Bundle.main.resourceURL?.appendingPathComponent("runtime")
let isBundled = runtimeDir.map {
    FileManager.default.fileExists(atPath: $0.appendingPathComponent("release.json").path)
} ?? false
// Where a bundled app lives: per-user, so installing and self-updating never need admin.
let installedAppURL = home.appendingPathComponent("Applications/Canopy Runner.app")
// Written by `canopy-runner pair --browser` while a pairing waits for the person's
// approval ({user_code, verify_url, …}) and removed once it is claimed or abandoned.
let pairingFile = canopyDir.appendingPathComponent("pairing.json")

struct Pairing {
    let code: String
    let verifyURL: URL

    static func load() -> Pairing? {
        guard let data = try? Data(contentsOf: pairingFile),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let code = obj["user_code"] as? String,
              let raw = obj["verify_url"] as? String, let url = URL(string: raw) else { return nil }
        // A pairing that failed (declined, expired) is left behind with its status for
        // the record; only one still waiting for the person is worth showing.
        if let status = obj["status"] as? String, status != "pending" { return nil }
        if let exp = obj["expires_at"] as? Double, Date(timeIntervalSince1970: exp) < Date() { return nil }
        if let raw = obj["expires_at"] as? String, !raw.isEmpty {
            let iso = ISO8601DateFormatter()
            iso.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
            let exp = iso.date(from: raw) ?? ISO8601DateFormatter().date(from: raw)
            if let exp, exp < Date() { return nil }
        }
        return Pairing(code: code, verifyURL: url)
    }
}

// A bundled app run from anywhere but ~/Applications (the DMG, Downloads, an App
// Translocation path) copies itself there, starts that copy, and exits — so the
// launchd jobs `setup` writes point at a path that survives the DMG being ejected,
// and self-update replaces one known copy. Returns true when this process should exit.
func relocateIfNeeded() -> Bool {
    guard isBundled else { return false }
    let here = Bundle.main.bundleURL.resolvingSymlinksInPath().standardizedFileURL
    let target = installedAppURL.resolvingSymlinksInPath().standardizedFileURL
    if here.path == target.path { return false }
    let fm = FileManager.default
    let myVersion = Bundle.main.infoDictionary?["CFBundleVersion"] as? String
    let theirs = NSDictionary(contentsOf: target.appendingPathComponent("Contents/Info.plist"))
    let sameBuild = theirs?["CFBundleVersion"] as? String == myVersion
        && fm.fileExists(atPath: target.appendingPathComponent("Contents/Resources/runtime/release.json").path)
    if !sameBuild {
        // An older copy that is RUNNING is this same app: ask it to quit (as Cmd-Q
        // would) so the relaunch below starts the new build rather than activating it.
        // Nothing else is touched — the runner daemon keeps running until `setup`.
        for other in NSRunningApplication.runningApplications(withBundleIdentifier: Bundle.main.bundleIdentifier ?? "")
        where other.processIdentifier != getpid()
            && other.bundleURL?.resolvingSymlinksInPath().standardizedFileURL.path == target.path {
            other.terminate()
        }
        // Copy beside the target, then swap: a half-finished copy is never the app.
        let staging = target.deletingLastPathComponent()
            .appendingPathComponent(".Canopy Runner.app.installing-\(getpid())")
        try? fm.createDirectory(at: target.deletingLastPathComponent(), withIntermediateDirectories: true)
        try? fm.removeItem(at: staging)
        guard spawn("/usr/bin/ditto", [here.path, staging.path]) == 0 else {
            NSLog("Canopy Runner: could not copy to \(target.path)")
            return false  // run from where we are rather than not at all
        }
        try? fm.removeItem(at: target)
        do { try fm.moveItem(at: staging, to: target) } catch {
            NSLog("Canopy Runner: could not install to \(target.path): \(error)")
            return false
        }
    }
    // -n: a new instance even though this one (same bundle id) is still running.
    return spawn("/usr/bin/open", ["-n", target.path]) == 0
}

// Run a program with an argv (no shell, so no quoting of paths), wait, return its status.
@discardableResult
func spawn(_ path: String, _ args: [String]) -> Int32 {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: path)
    p.arguments = args
    do { try p.run() } catch { return -1 }
    p.waitUntilExit()
    return p.terminationStatus
}

func baseURL() -> String {
    guard let data = try? Data(contentsOf: configFile),
          let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
          let url = obj["base_url"] as? String else {
        return "https://canopy.dimagi.com"
    }
    return url.hasSuffix("/") ? String(url.dropLast()) : url
}

// ── runner state (mirrors canopy_runner.menubar._runner_state) ────────────────────
// Green means canopy is accepting this box AND calls it ready, not merely that the
// loop is turning: a revoked token kept the loop turning (and the tree green) for
// hours while the server showed the runner offline and gave its work to other
// boxes, and a box whose emdash lost its debug port read green while Health read
// it degraded. The verdict is canopy's (its heartbeat reply), so the two agree.
enum RunnerState: String {
    case running, paused, degraded, stopped, stale, rejected, unreachable
    var color: NSColor {
        switch self {
        case .running: return NSColor(srgbRed: 0.40, green: 0.71, blue: 0.52, alpha: 1)  // green
        case .paused, .degraded: return NSColor(srgbRed: 0.89, green: 0.69, blue: 0.28, alpha: 1)  // amber
        case .stopped, .rejected: return NSColor(srgbRed: 0.85, green: 0.35, blue: 0.32, alpha: 1)  // red
        case .stale, .unreachable: return NSColor(srgbRed: 0.90, green: 0.57, blue: 0.27, alpha: 1)  // orange
        }
    }
    var label: String {
        switch self {
        case .running: return "Running"
        case .paused:  return "Paused"
        case .degraded: return "Degraded — not taking turns"
        case .stopped: return "Stopped"
        case .stale:   return "Stale (no recent heartbeat)"
        case .rejected: return "Offline — canopy is refusing this runner"
        case .unreachable: return "Offline — can't reach canopy"
        }
    }
}

// What canopy said to the last heartbeat. Absent on a daemon too old to write it,
// in which case the local loop is all we can go on.
struct ServerStatus {
    let ok: Bool
    let at: Date
    let lastOk: Date?
    let httpStatus: Int?
    let detail: String
    // Canopy's verdict on an accepted heartbeat: its status for the box, whether
    // it is ready, the box's own notes, and the fix for a known cause.
    let runnerStatus: String
    let ready: Bool
    let note: String
    let remedy: String
    // Where to approve a key on this Mac that waits for a person; "" when none does.
    let keyWaiting: String
    // Is this Mac its owner's private runner? nil from a daemon or server too old to say.
    let isPrivate: Bool?

    static func load() -> ServerStatus? {
        guard let data = try? Data(contentsOf: serverStatusFile),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let ok = obj["ok"] as? Bool, let at = obj["at"] as? Double else { return nil }
        return ServerStatus(
            ok: ok, at: Date(timeIntervalSince1970: at),
            lastOk: (obj["last_ok_at"] as? Double).map { Date(timeIntervalSince1970: $0) },
            httpStatus: obj["status"] as? Int, detail: obj["detail"] as? String ?? "",
            runnerStatus: obj["runner_status"] as? String ?? "", ready: obj["ready"] as? Bool ?? true,
            note: obj["note"] as? String ?? "", remedy: obj["remedy"] as? String ?? "",
            keyWaiting: obj["key_waiting"] as? String ?? "", isPrivate: obj["private"] as? Bool)
    }

    // Whose sign-in a Claude Code session started on this Mac uses (canopy-web#1705).
    // On a private runner it is recorded as the owner's direct turn; on a shared one
    // each person signs in with their own canopy login, so their own license applies.
    var localSessions: String? {
        guard ok, let isPrivate else { return nil }
        return isPrivate
            ? "Direct sessions here run as your private runner"
            : "Direct sessions here sign in as each person (their own canopy login)"
    }

    // Accepted, but canopy says the box cannot take work.
    var degraded: Bool { ok && (runnerStatus == "degraded" || !ready) }

    // A refusal canopy will repeat however often it is retried: the token is
    // revoked or expired (401), or no longer allowed this runner (403/404).
    var refusedByCanopy: Bool { !ok && [401, 403, 404].contains(httpStatus ?? 0) }

    // One line saying what canopy last said and since when.
    var summary: String {
        let since = lastOk.map { "last accepted \(ago($0))" } ?? "never accepted since this file began"
        if ok { return "canopy accepted the last heartbeat \(ago(at))" }
        if refusedByCanopy {
            let why = httpStatus == 401
                ? "the runner's token was rejected (401) — mint a new one in canopy Settings → Tokens"
                : "canopy refused it (\(httpStatus ?? 0))"
            return "\(why); \(since)"
        }
        return "can't reach canopy; \(since)"
    }
}

func ago(_ d: Date) -> String {
    let s = max(0, Int(Date().timeIntervalSince(d)))
    if s < 90 { return "\(s)s ago" }
    if s < 5400 { return "\(s / 60) min ago" }
    return "\(s / 3600) h ago"
}

@discardableResult
func run(_ args: [String]) -> (code: Int32, out: String) {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/bin/sh")
    p.arguments = ["-c", args.joined(separator: " ")]
    let pipe = Pipe()
    p.standardOutput = pipe
    p.standardError = pipe
    do { try p.run() } catch { return (-1, "") }
    p.waitUntilExit()
    let data = pipe.fileHandleForReading.readDataToEndOfFile()
    return (p.terminationStatus, String(data: data, encoding: .utf8) ?? "")
}

func daemonLoaded() -> Bool {
    run(["launchctl", "print", "gui/\(getuid())/\(launchLabel)", ">/dev/null", "2>&1"]).code == 0
}

// The updater job is mid-run (launchctl reports a pid only while it runs).
func updaterRunning() -> Bool {
    run(["launchctl", "print", "gui/\(getuid())/\(updaterLabel)"]).out.contains("pid = ")
}

func heartbeatAgeSeconds() -> Int? {
    guard let attrs = try? FileManager.default.attributesOfItem(atPath: heartbeatFile.path),
          let m = attrs[.modificationDate] as? Date else { return nil }
    return Int(Date().timeIntervalSince(m))
}

func currentState() -> RunnerState {
    if !daemonLoaded() { return .stopped }
    if FileManager.default.fileExists(atPath: pauseFile.path) { return .paused }
    guard let age = heartbeatAgeSeconds(), age < 120 else { return .stale }
    // The loop is turning; now ask what canopy made of it.
    guard let server = ServerStatus.load(), Date().timeIntervalSince(server.at) < 120 else {
        return .running
    }
    if server.ok { return server.degraded ? .degraded : .running }
    if server.refusedByCanopy { return .rejected }
    // A blip is not an outage: only orange once nothing has been accepted for 2 min.
    if let lastOk = server.lastOk, Date().timeIntervalSince(lastOk) < 120 { return .running }
    return .unreachable
}

// The runner CLI exactly as launchd runs it: ProgramArguments + EnvironmentVariables
// from the plist it actually loaded (see plistPath), so the menu can never drift from
// the daemon's interpreter, venv or config.
struct RunnerCLI {
    let argv: [String]
    let env: [String: String]

    static func load() -> RunnerCLI? {
        guard let data = try? Data(contentsOf: plistPath),
              let plist = try? PropertyListSerialization.propertyList(from: data, format: nil)
                  as? [String: Any],
              let argv = plist["ProgramArguments"] as? [String], !argv.isEmpty else {
            return nil
        }
        var env = ProcessInfo.processInfo.environment
        for (k, v) in plist["EnvironmentVariables"] as? [String: String] ?? [:] { env[k] = v }
        return RunnerCLI(argv: argv, env: env)
    }

    // The --config the daemon runs with, or nil to take the CLI's default.
    var config: String? {
        guard let i = argv.firstIndex(of: "--config"), i + 1 < argv.count else { return nil }
        return argv[i + 1]
    }

    func process(_ args: [String]) -> Process {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: argv[0])
        proc.arguments = args
        proc.environment = env
        return proc
    }

    // A subcommand with the daemon's config, run to completion. Blocking.
    func run(_ subcommand: String, _ args: [String]) -> (code: Int32, out: String) {
        let proc = process([subcommand] + (config.map { ["--config", $0] } ?? []) + args)
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = FileHandle.nullDevice
        do { try proc.run() } catch { return (-1, "") }
        let data = pipe.fileHandleForReading.readDataToEndOfFile()
        proc.waitUntilExit()
        return (proc.terminationStatus, String(data: data, encoding: .utf8) ?? "")
    }
}

// ── the app ───────────────────────────────────────────────────────────────────────
final class Controller: NSObject, NSApplicationDelegate, NSMenuDelegate, NSWindowDelegate, WKUIDelegate, WKNavigationDelegate {
    let statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    var baseTree: NSImage?
    var timer: Timer?
    var window: NSWindow?
    var web: WKWebView!
    var authed = false  // have we minted + injected the session cookie this launch?
    // Bundled mode only (see FirstRun below): the `canopy-runner setup` this launch ran.
    var setupProc: Process?
    var setupStarted = false
    var setupExit: Int32?
    var setupLastLine = ""
    var firstRunWindow: NSWindow?
    var firstRunText: NSTextField?
    var firstRunCode: NSTextField?
    var firstRunButton: NSButton?
    var firstRunLog: NSTextView?

    func applicationDidFinishLaunching(_ n: Notification) {
        baseTree = loadTree()
        buildWindow()
        buildMainMenu()
        if isBundled { startSetupIfNeeded() }
        // Left-click opens the shared web fleet UI; right-click shows local controls.
        if let btn = statusItem.button {
            btn.target = self
            btn.action = #selector(statusClicked)
            btn.sendAction(on: [.leftMouseUp, .rightMouseUp])
        }
        rebuild()
        refreshOpensOn()
        timer = Timer.scheduledTimer(withTimeInterval: 5, repeats: true) { [weak self] _ in
            self?.rebuild()
        }
    }

    // A Dock-icon click (and any re-open when no window is visible) routes here — open the
    // SAME shared window the menu-bar icon opens.
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        showWindow()
        return true
    }

    // Closing the window must NOT quit: this is still the background runner controller
    // (menu-bar tree, status poll, daemon control). Quit is explicit (right-click menu /
    // Cmd-Q).
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool {
        false
    }

    // A .regular app needs a main menu for a sane focused experience (Cmd-Q, the app menu).
    // An app menu with Show + Quit, and the standard Edit menu: AppKit routes Cmd-C/V/X/A/Z
    // only through menu key equivalents, so without it the web view gets no copy or paste.
    func buildMainMenu() {
        let main = NSMenu()
        let appItem = NSMenuItem()
        main.addItem(appItem)
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Show Canopy Runner", action: #selector(showWindow), keyEquivalent: "")
        appMenu.addItem(withTitle: "Settings…", action: #selector(openRunnerSettings), keyEquivalent: ",")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Quit Canopy Runner", action: #selector(quit), keyEquivalent: "q")
        appItem.submenu = appMenu

        let editItem = NSMenuItem()
        main.addItem(editItem)
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Undo", action: Selector(("undo:")), keyEquivalent: "z")
        let redo = editMenu.addItem(withTitle: "Redo", action: Selector(("redo:")), keyEquivalent: "z")
        redo.keyEquivalentModifierMask = [.command, .shift]
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        editItem.submenu = editMenu
        // View: ⌘R reloads the page in the window, as in any browser. A page that failed
        // to load says "refresh", and before this menu existed the window had no way to;
        // the only reload was in the menu-bar icon's right-click menu.
        let viewItem = NSMenuItem()
        main.addItem(viewItem)
        let viewMenu = NSMenu(title: "View")
        viewMenu.addItem(withTitle: "Reload", action: #selector(reloadPage), keyEquivalent: "r")
        let home = viewMenu.addItem(withTitle: "Reload panel", action: #selector(reloadPanel), keyEquivalent: "r")
        home.keyEquivalentModifierMask = [.command, .shift]
        viewItem.submenu = viewMenu
        NSApp.mainMenu = main
    }

    // The fleet UI is the DEPLOYED React app — the SAME one the phone PWA
    // and desktop browser load (CLAUDE.md: "loaded by three consumers"). Hosting it in a
    // WKWebView keeps the menu bar DRY with web + mobile: zero duplicated components, and
    // a persistent data store so the Google login persists across opens.
    func buildWindow() {
        let cfg = WKWebViewConfiguration()
        cfg.websiteDataStore = .default()
        // Say what this frame is. WebKit refuses passkeys to an app without Apple's
        // associated-domains entitlement, and this window's session is minted from the
        // runner's token, on which canopy refuses every step-up anyway — so on seeing
        // `CanopyRunner/` the page hands each passkey moment to the default browser
        // (frontend/src/auth/passkeyHere.ts), through window.open below.
        let version = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String ?? "0"
        cfg.applicationNameForUserAgent = "CanopyRunner/\(version)"
        web = WKWebView(frame: NSRect(x: 0, y: 0, width: 420, height: 640), configuration: cfg)
        // Without a UI delegate WKWebView answers every window.confirm() with false and
        // drops alert()/prompt()/window.open() — so "Delete session…" in the IDE silently
        // did nothing here while working in a browser. See the WKUIDelegate methods below.
        web.uiDelegate = self
        web.navigationDelegate = self
        let win = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 420, height: 640),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered, defer: false)
        win.title = "Canopy Runner"
        win.contentView = web
        // Reused across opens: closing HIDES it (see applicationShouldTerminateAfterLastWindowClosed),
        // so it must not be deallocated on close or the next open dereferences a freed window.
        win.isReleasedWhenClosed = false
        win.delegate = self
        win.center()
        window = win
    }

    // ── JS dialogs (WKUIDelegate) ───────────────────────────────────────────────────
    // The deployed app asks with window.confirm()/alert()/prompt() and opens links with
    // window.open(); a browser shows those, a bare WKWebView does not. Each is a sheet on
    // the panel window, falling back to a modal when the window is not up.

    private func present(_ alert: NSAlert, _ done: @escaping (NSApplication.ModalResponse) -> Void) {
        if let win = window, win.isVisible {
            alert.beginSheetModal(for: win, completionHandler: done)
        } else {
            done(alert.runModal())
        }
    }

    func webView(_ webView: WKWebView, runJavaScriptAlertPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping () -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "OK")
        present(alert) { _ in completionHandler() }
    }

    func webView(_ webView: WKWebView, runJavaScriptConfirmPanelWithMessage message: String,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping (Bool) -> Void) {
        let alert = NSAlert()
        alert.messageText = message
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        present(alert) { completionHandler($0 == .alertFirstButtonReturn) }
    }

    func webView(_ webView: WKWebView, runJavaScriptTextInputPanelWithPrompt prompt: String,
                 defaultText: String?, initiatedByFrame frame: WKFrameInfo,
                 completionHandler: @escaping (String?) -> Void) {
        let alert = NSAlert()
        alert.messageText = prompt
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 280, height: 24))
        field.stringValue = defaultText ?? ""
        alert.accessoryView = field
        alert.addButton(withTitle: "OK")
        alert.addButton(withTitle: "Cancel")
        alert.window.initialFirstResponder = field
        present(alert) { completionHandler($0 == .alertFirstButtonReturn ? field.stringValue : nil) }
    }

    // <input type="file"> (the chat composer's Attach button): a bare WKWebView drops the
    // click unless its UI delegate shows a panel, so attaching silently did nothing here.
    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        if let win = window, win.isVisible {
            panel.beginSheetModal(for: win) { completionHandler($0 == .OK ? panel.urls : nil) }
        } else {
            completionHandler(panel.runModal() == .OK ? panel.urls : nil)
        }
    }

    // A file dragged from Finder and dropped where the page takes no drop: WebKit's
    // default is to load the file in place of canopy, and this window has no Back.
    // The page cancels such drops itself (frontend/src/lib/strayFileDrop.ts); this
    // catches one from a page built before it did.
    //
    // A link to another app (slack://, mailto:): WebKit cannot load it, so allowing it does
    // nothing. Hand it to macOS as a browser would, for the page itself only: a framed
    // document (an app page, an uploaded one) does not get to launch apps. A new-window
    // request has no target frame and goes through createWebViewWith below.
    func webView(_ webView: WKWebView, decidePolicyFor navigationAction: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = navigationAction.request.url, let scheme = url.scheme?.lowercased() else {
            return decisionHandler(.allow)
        }
        if url.isFileURL { return decisionHandler(.cancel) }
        let loadsHere: Set<String> = ["http", "https", "about", "blob", "data", "javascript"]
        guard !loadsHere.contains(scheme), let target = navigationAction.targetFrame else {
            return decisionHandler(.allow)
        }
        if target.isMainFrame { NSWorkspace.shared.open(url) }
        decisionHandler(.cancel)
    }

    // window.open / target=_blank: open in the default browser rather than nowhere.
    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url { NSWorkspace.shared.open(url) }
        return nil
    }

    @objc func statusClicked() {
        let event = NSApp.currentEvent
        if event?.type == .rightMouseUp || event?.modifierFlags.contains(.control) == true {
            // Show the local-controls menu, then clear it so left-click still opens the panel.
            refreshOpensOn()  // lands before the "Opens on" submenu is opened
            statusItem.menu = buildMenu(currentState())
            statusItem.button?.performClick(nil)
            DispatchQueue.main.async { self.statusItem.menu = nil }
        } else {
            showWindow()
        }
    }

    @objc func showWindow() {
        // Bring the window back as it was left: an open IDE session, its scroll and a
        // half-typed message survive a click. Only the first open loads the home page
        // (minting + injecting the session cookie); the page keeps itself live, and
        // "Opens on" and the Reload items load it again when asked.
        if web.url == nil { if authed { loadHome() } else { authenticateThenLoad() } }
        if window?.isVisible != true { applyFrame() }
        NSApp.activate(ignoringOtherApps: true)
        window?.makeKeyAndOrderFront(nil)
    }

    // SHARED AUTH: the panel is authenticated with the SAME PAT the daemon uses (both read
    // ~/.canopy/runner.json → the workbench token). We POST it to /api/debug/mint-session/,
    // inject the returned session cookie into the WebView, then load the home page already
    // signed in — no separate Google login. Falls back to interactive login if minting fails.
    func authenticateThenLoad(_ path: String = "/runner-app/") {
        let loadHome = { self.load(path) }
        guard let token = readToken(),
              let mintURL = URL(string: baseURL() + "/api/debug/mint-session/"),
              let host = URL(string: baseURL())?.host else {
            loadHome(); return
        }
        var req = URLRequest(url: mintURL)
        req.httpMethod = "POST"
        req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.httpBody = #"{"ttl_seconds":604800}"#.data(using: .utf8)  // 7 days
        URLSession.shared.dataTask(with: req) { [weak self] data, _, _ in
            guard let self else { return }
            guard let data,
                  let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let name = obj["cookie_name"] as? String,
                  let value = obj["cookie_value"] as? String,
                  let cookie = HTTPCookie(properties: [
                      .domain: host, .path: "/", .name: name, .value: value, .secure: "TRUE",
                  ]) else {
                DispatchQueue.main.async { loadHome() }  // fall back to login
                return
            }
            DispatchQueue.main.async {
                self.web.configuration.websiteDataStore.httpCookieStore.setCookie(cookie) {
                    self.authed = true
                    loadHome()
                }
            }
        }.resume()
    }

    // The home page is the one the person chose in canopy's Settings ("Canopy Runner app
    // opens on": supervisor, IDE, …). /runner-app/ redirects there, so a new choice needs
    // no change here.
    func loadHome() { load("/runner-app/") }
    func load(_ path: String) {
        if let url = URL(string: baseURL() + path) { web.load(URLRequest(url: url)) }
    }

    // Settings… (Cmd-, in the app menu, and in the right-click menu): THIS runner's own
    // page on canopy, Settings tab — Session runtime (emdash / Claude desktop / Claude
    // CLI), pause, sessions, flags. It opens in the panel, which is already signed in,
    // not the browser, which on a runner account usually is not. `/runners/<id>/settings`
    // forwards to the runner's page under its workspace (RunnerRedirect.tsx); an unpaired
    // box has no id yet, and gets the supervisor.
    @objc func openRunnerSettings() {
        openInPanel(runnerID().map { "/runners/\($0)/settings" } ?? "/supervisor")
    }

    // Show the panel on one page of canopy (minting the session first if it has none).
    func openInPanel(_ path: String) {
        if authed { load(path) } else { authenticateThenLoad(path) }
        if window?.isVisible != true { applyFrame() }
        NSApp.activate(ignoringOtherApps: true)
        window?.makeKeyAndOrderFront(nil)
    }

    // This box's runner id on canopy (runner.json "runner_id"), written when it paired.
    func runnerID() -> String? {
        guard let data = try? Data(contentsOf: configFile),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let id = obj["runner_id"] as? String, !id.isEmpty else { return nil }
        return id
    }

    // The workbench PAT, shared with the daemon (runner.json "token", possibly an @file ref).
    func readToken() -> String? {
        guard let data = try? Data(contentsOf: configFile),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              var tok = obj["token"] as? String else { return nil }
        if tok.hasPrefix("@") {
            let path = NSString(string: String(tok.dropFirst())).expandingTildeInPath
            tok = (try? String(contentsOfFile: path, encoding: .utf8))?
                .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        }
        return tok.isEmpty ? nil : tok
    }

    // Load the committed monochrome menu-bar mark (bundled from assets/brand), sized for
    // the menu bar. The mark is wide and low, so its image is landscape (24x16pt, the
    // MENUBAR_PT in assets/brand/generate.py). Falls back to an SF Symbol so the app
    // never launches icon-less.
    func loadTree() -> NSImage {
        for name in ["menubar-mark@2x", "menubar-mark"] {
            if let path = Bundle.main.path(forResource: name, ofType: "png"),
               let img = NSImage(contentsOfFile: path) {
                img.size = NSSize(width: 24, height: 16)
                return img
            }
        }
        return NSImage(systemSymbolName: "tree", accessibilityDescription: "Canopy") ?? NSImage()
    }

    func tinted(_ base: NSImage, _ color: NSColor) -> NSImage {
        let img = base.copy() as! NSImage
        img.lockFocus()
        color.set()
        NSRect(origin: .zero, size: img.size).fill(using: .sourceAtop)
        img.unlockFocus()
        img.isTemplate = false
        return img
    }

    func rebuild() {
        let state = currentState()
        if let btn = statusItem.button, let tree = baseTree {
            btn.image = tinted(tree, state.color)
            var tip = "Canopy Runner — \(state.label)"
            if state == .rejected || state == .unreachable, let server = ServerStatus.load() {
                tip += "\n\(server.summary)"
            }
            if state == .degraded, let server = ServerStatus.load() {
                if !server.note.isEmpty { tip += "\n\(server.note)" }
                if !server.remedy.isEmpty { tip += "\nTo fix: \(server.remedy)" }
            }
            if let pairing = Pairing.load() {
                tip = "Canopy Runner — approve this Mac in your browser (code \(pairing.code))"
            }
            if runningApps > 0 {
                tip += "\n\(runningApps) unreleased app\(runningApps == 1 ? "" : "s") running"
            }
            btn.toolTip = tip
            applyBadge()
        }
        refreshAppStatusOnTick()
        if isBundled { refreshFirstRun() }
        // Note: we do NOT assign statusItem.menu here — a permanent menu would swallow the
        // left-click we use to open the web panel. The menu is shown on demand (right-click).
    }

    func buildMenu(_ state: RunnerState) -> NSMenu {
        let menu = NSMenu()

        // First run (bundled): the one thing the person has to do, above everything else.
        if let pairing = Pairing.load() {
            let item = NSMenuItem(title: "Approve this Mac in your browser — code \(pairing.code)",
                                  action: #selector(openPairing), keyEquivalent: "")
            item.target = self
            item.attributedTitle = NSAttributedString(
                string: item.title, attributes: [.font: NSFont.boldSystemFont(ofSize: NSFont.systemFontSize)])
            menu.addItem(item)
            menu.addItem(.separator())
        } else if let server = ServerStatus.load(), server.ok, !server.keyWaiting.isEmpty {
            // A new key on this Mac waits for a person: until it is approved the agents
            // whose secrets need it cannot run here. Canopy also emails and pushes this.
            let item = NSMenuItem(title: "A new key on this Mac needs your approval…",
                                  action: #selector(openKeyApproval), keyEquivalent: "")
            item.target = self
            item.attributedTitle = NSAttributedString(
                string: item.title, attributes: [.font: NSFont.boldSystemFont(ofSize: NSFont.systemFontSize)])
            menu.addItem(item)
            menu.addItem(.separator())
        } else if isBundled, setupProc != nil {
            let item = NSMenuItem(title: "Setting up… \(setupLastLine)", action: #selector(showFirstRun),
                                  keyEquivalent: "")
            item.target = self
            menu.addItem(item)
            menu.addItem(.separator())
        } else if isBundled, let code = setupExit, code != 0 {
            add(menu, "Setup did not finish — Retry setup", #selector(retrySetup))
            menu.addItem(.separator())
        }

        let header = NSMenuItem(title: "Runner: \(state.label)", action: nil, keyEquivalent: "")
        header.isEnabled = false
        menu.addItem(header)
        if let server = ServerStatus.load() {
            let line = NSMenuItem(title: "  \(server.summary)", action: nil, keyEquivalent: "")
            line.isEnabled = false
            menu.addItem(line)
            if let local = server.localSessions {
                let item = NSMenuItem(title: "  \(local)", action: nil, keyEquivalent: "")
                item.isEnabled = false
                menu.addItem(item)
            }
            if state == .degraded {
                for text in [server.note, server.remedy.isEmpty ? "" : "To fix: \(server.remedy)"] where !text.isEmpty {
                    let item = NSMenuItem(title: "  \(text)", action: nil, keyEquivalent: "")
                    item.isEnabled = false
                    menu.addItem(item)
                }
            }
        } else if let age = heartbeatAgeSeconds() {
            let hb = NSMenuItem(title: "  last heartbeat \(age)s ago", action: nil, keyEquivalent: "")
            hb.isEnabled = false
            menu.addItem(hb)
        }
        menu.addItem(.separator())

        // Pause / Resume — the whole point: works with or without this UI, since it just
        // writes the sentinel file the daemon already checks each cycle.
        if state == .paused {
            add(menu, "Resume runner", #selector(resume))
        } else {
            add(menu, "Pause runner", #selector(pause))
        }

        // Start / Stop the daemon via launchctl.
        if state == .stopped {
            add(menu, "Start daemon", #selector(startDaemon))
        } else {
            add(menu, "Stop daemon", #selector(stopDaemon))
        }
        // Take exactly ONE queued turn without running the whole daemon — works even
        // while paused. Dispatch a turn (composer / a session Continue), then tap this.
        add(menu, "Take one turn", #selector(takeOneTurn))
        if updaterRunning() {
            let item = NSMenuItem(title: "Updating the runner…", action: nil, keyEquivalent: "")
            item.isEnabled = false
            menu.addItem(item)
        } else {
            add(menu, "Update runner now", #selector(updateNow))
        }
        let closeItem = NSMenuItem(title: "Close sessions", action: nil, keyEquivalent: "")
        let sub = NSMenu(title: "Close sessions")
        sub.delegate = self
        closeMenu = sub
        closeItem.submenu = sub
        menu.addItem(closeItem)
        addExperimentalItem(to: menu)
        menu.addItem(.separator())

        let opensItem = NSMenuItem(title: "Opens on", action: nil, keyEquivalent: "")
        let opens = NSMenu(title: "Opens on")
        opens.delegate = self
        opensOnMenu = opens
        opensItem.submenu = opens
        menu.addItem(opensItem)

        add(menu, "Settings…", #selector(openRunnerSettings))
        add(menu, "Open Supervisor in browser…", #selector(openSupervisor))
        add(menu, "Reload panel", #selector(reloadPanel))
        add(menu, "Force refresh (clear cache)", #selector(forceRefresh))
        add(menu, "Open Log", #selector(openLog))
        menu.addItem(.separator())
        add(menu, "Quit Canopy Runner", #selector(quit))
        return menu
    }

    func add(_ menu: NSMenu, _ title: String, _ sel: Selector) {
        let item = NSMenuItem(title: title, action: sel, keyEquivalent: "")
        item.target = self
        menu.addItem(item)
    }

    // -- actions --
    @objc func pause() {
        FileManager.default.createFile(
            atPath: pauseFile.path,
            contents: ISO8601DateFormatter().string(from: Date()).data(using: .utf8))
        rebuild()
    }
    @objc func resume() {
        try? FileManager.default.removeItem(at: pauseFile)
        rebuild()
    }
    @objc func startDaemon() {
        run(["launchctl", "bootstrap", "gui/\(getuid())", "'\(plistPath.path)'"])
        run(["launchctl", "kickstart", "gui/\(getuid())/\(launchLabel)"])
        rebuild()
    }
    @objc func stopDaemon() {
        run(["launchctl", "bootout", "gui/\(getuid())/\(launchLabel)"])
        rebuild()
    }

    // Run the runner CLI ONCE with --drain-one: claim + execute a single queued turn,
    // then exit. We reuse the daemon's OWN launchd plist (same interpreter, PYTHONPATH,
    // config) so this can't drift from how the daemon runs — just with --drain-one and no
    // KeepAlive loop. Fire-and-forget on a background queue so the menu stays responsive.
    @objc func takeOneTurn() {
        guard let cli = RunnerCLI.load() else { return }
        let proc = cli.process(Array(cli.argv.dropFirst()) + ["--drain-one"])
        DispatchQueue.global(qos: .userInitiated).async {
            try? proc.run()
            proc.waitUntilExit()
            DispatchQueue.main.async { self.rebuild() }
        }
    }

    // Start the updater job now instead of waiting up to 30 min for its timer. It is the
    // same job either way (a developer install's canopy-runner-update, the released app's
    // `self-update`), so it installs what canopy has deployed and nothing newer, honours
    // ~/.canopy/hold-updates, and runs outside this app — which the released app's update
    // replaces. Its answer lands in ~/.canopy/updater.log like every timed run.
    @objc func updateNow() {
        run(["launchctl", "kickstart", "gui/\(getuid())/\(updaterLabel)"])
        rebuild()
    }

    // -- close sessions --
    // The submenu lists this box's open sessions per project ("ace — 6"), read when it
    // opens (menuNeedsUpdate) rather than on every right-click, since it shells out to
    // the runner CLI. Closing deletes the emdash tasks exactly as a close from the phone
    // does — transcripts and canopy's record of the conversation are kept.
    var closeMenu: NSMenu?

    func menuNeedsUpdate(_ menu: NSMenu) {
        if menu === opensOnMenu { fillOpensOn(menu); return }
        if menu === experimentalMenu { fillExperimental(menu); return }
        guard menu === closeMenu else { return }
        menu.removeAllItems()
        func note(_ title: String) {
            let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            item.isEnabled = false
            menu.addItem(item)
        }
        guard let cli = RunnerCLI.load() else { note("Runner is not installed"); return }
        let (code, out) = cli.run("close-sessions", ["--list", "--json"])
        if code == 2 { note("Needs a newer runner — update it first"); return }
        guard code == 0,
              let obj = try? JSONSerialization.jsonObject(with: Data(out.utf8)) as? [String: Any],
              let projects = obj["projects"] as? [String: Int],
              let total = obj["total"] as? Int else {
            note("Could not read emdash's sessions"); return
        }
        if total == 0 { note("No open sessions"); return }
        // The CLI sends them busiest-first; a JSON object does not keep that order.
        for (project, n) in projects.sorted(by: { ($0.value, $1.key) > ($1.value, $0.key) }) {
            // Listed so the counts add up to the total, but not closable on their
            // own: with no project a delete would be by name alone, which can take
            // another agent's session. "All sessions" reports each one to canopy,
            // where Supervisor says why it stayed open.
            if project.isEmpty {
                note("(no project) — \(n) session\(n == 1 ? "" : "s")")
                continue
            }
            let item = NSMenuItem(title: "\(project) — \(n) session\(n == 1 ? "" : "s")…",
                                  action: #selector(closeProjectSessions(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = ["project": project, "count": n]
            menu.addItem(item)
        }
        menu.addItem(.separator())
        let all = NSMenuItem(title: "All sessions — \(total)…",
                             action: #selector(closeProjectSessions(_:)), keyEquivalent: "")
        all.target = self
        all.representedObject = ["count": total]
        menu.addItem(all)
    }

    @objc func closeProjectSessions(_ sender: NSMenuItem) {
        guard let info = sender.representedObject as? [String: Any],
              let count = info["count"] as? Int, let cli = RunnerCLI.load() else { return }
        let project = info["project"] as? String
        let what = project.map { "\(count) of \($0)'s session\(count == 1 ? "" : "s")" }
            ?? "all \(count) open session\(count == 1 ? "" : "s")"
        let confirm = NSAlert()
        confirm.messageText = "Close \(what)?"
        confirm.informativeText = "Each session's emdash task is deleted, as a close from the "
            + "phone does. Anything still running in them stops. Transcripts and canopy's "
            + "record of each conversation are kept."
        confirm.addButton(withTitle: "Close")
        confirm.addButton(withTitle: "Cancel")
        NSApp.activate(ignoringOtherApps: true)
        guard confirm.runModal() == .alertFirstButtonReturn else { return }
        let scope = project.map { ["--project", $0] } ?? ["--all"]
        DispatchQueue.global(qos: .userInitiated).async {
            let (code, out) = cli.run("close-sessions", scope)
            DispatchQueue.main.async {
                let done = NSAlert()
                done.messageText = code == 0 ? "Sessions closed" : "Some sessions did not close"
                done.informativeText = out.isEmpty ? "The runner reported nothing (exit \(code))."
                    : out.trimmingCharacters(in: .whitespacesAndNewlines)
                NSApp.activate(ignoringOtherApps: true)
                done.runModal()
            }
        }
    }
    // -- opens on --
    // The page the window opens on is a canopy setting (Settings → Runner app), not a
    // local one, so it follows the person to every box. The menu lists the pages canopy
    // offers (GET /api/me/runner-app/ → choices), so a new page needs no change here.
    var opensOnMenu: NSMenu?
    var opensOn: (current: String, choices: [(value: String, label: String)])?

    func refreshOpensOn() {
        runnerAppRequest("GET", body: nil) { [weak self] pref in
            guard let self, let pref else { return }
            let changed = pref.current != self.opensOn?.current
            self.opensOn = pref
            // The window opened before canopy answered (first launch) or the choice
            // changed on another box: size it for the page it is actually showing.
            if changed && self.window?.isVisible == true { self.applyFrame() }
        }
    }

    func fillOpensOn(_ menu: NSMenu) {
        menu.removeAllItems()
        guard let pref = opensOn else {
            let item = NSMenuItem(title: "Open the window and sign in first", action: nil, keyEquivalent: "")
            item.isEnabled = false
            menu.addItem(item)
            return
        }
        for choice in pref.choices {
            let item = NSMenuItem(title: choice.label, action: #selector(setOpensOn(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = choice.value
            item.state = choice.value == pref.current ? .on : .off
            menu.addItem(item)
        }
    }

    @objc func setOpensOn(_ sender: NSMenuItem) {
        guard let value = sender.representedObject as? String,
              let body = try? JSONSerialization.data(withJSONObject: ["opens_on": value]) else { return }
        runnerAppRequest("PATCH", body: body) { [weak self] pref in
            guard let self, let pref else { return }
            self.saveFrame()  // keep the old page's size before switching
            self.opensOn = pref
            if self.window?.isVisible == true {  // show the new page now, at its own size
                self.applyFrame()
                self.loadHome()
            }
        }
    }

    // -- window size per page --
    // Each page keeps its own frame: the supervisor is phone-sized, the IDE wants a big
    // window. The frame is saved as you move or resize it and restored the next time the
    // window opens on that page; the first time, it gets the page's default size.
    var framePage: String { opensOn?.current ?? "supervisor" }

    func applyFrame() {
        guard let win = window else { return }
        let page = framePage
        if win.setFrameUsingName("CanopyRunner.\(page)") { return }
        let screen = (win.screen ?? NSScreen.main)?.visibleFrame ?? NSRect(x: 0, y: 0, width: 1440, height: 900)
        let size = page == "supervisor"
            ? NSSize(width: 420, height: 640)
            : NSSize(width: (screen.width * 0.85).rounded(), height: (screen.height * 0.85).rounded())
        win.setFrame(NSRect(x: screen.midX - size.width / 2, y: screen.midY - size.height / 2,
                            width: size.width, height: size.height), display: true)
    }

    func saveFrame() {
        guard let win = window, win.isVisible else { return }
        win.saveFrame(usingName: "CanopyRunner.\(framePage)")
    }

    func windowDidEndLiveResize(_ n: Notification) { saveFrame() }
    func windowDidMove(_ n: Notification) { saveFrame() }
    func windowWillClose(_ n: Notification) { saveFrame() }

    // GET/PATCH /api/me/runner-app/ as the person: with the runner PAT when the box has
    // one, else with the window's own signed-in session (its cookies, plus the CSRF
    // token Django wants on a PATCH). Completes on the main queue; nil on any failure.
    func runnerAppRequest(_ method: String, body: Data?,
                          done: @escaping ((current: String, choices: [(value: String, label: String)])?) -> Void) {
        guard let url = URL(string: baseURL() + "/api/me/runner-app/") else { done(nil); return }
        var req = URLRequest(url: url, timeoutInterval: 10)
        req.httpMethod = method
        req.httpBody = body
        req.httpShouldHandleCookies = false
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        func send() {
            URLSession.shared.dataTask(with: req) { data, resp, _ in
                var pref: (current: String, choices: [(value: String, label: String)])?
                if (resp as? HTTPURLResponse)?.statusCode == 200, let data,
                   let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                   let current = obj["opens_on"] as? String,
                   let choices = obj["choices"] as? [[String: Any]] {
                    pref = (current, choices.compactMap { c in
                        guard let v = c["value"] as? String, let l = c["label"] as? String else { return nil }
                        return (v, l)
                    })
                }
                DispatchQueue.main.async { done(pref) }
            }.resume()
        }
        if let token = readToken() {
            req.setValue("Bearer \(token)", forHTTPHeaderField: "Authorization")
            send(); return
        }
        guard let host = url.host else { done(nil); return }
        web.configuration.websiteDataStore.httpCookieStore.getAllCookies { cookies in
            let mine = cookies.filter { c in
                let domain = c.domain.hasPrefix(".") ? String(c.domain.dropFirst()) : c.domain
                return host == domain || host.hasSuffix("." + domain)
            }
            for (k, v) in HTTPCookie.requestHeaderFields(with: mine) { req.setValue(v, forHTTPHeaderField: k) }
            if let csrf = mine.first(where: { $0.name.hasPrefix("csrftoken") }) {
                req.setValue(csrf.value, forHTTPHeaderField: "X-CSRFToken")
            }
            req.setValue("\(url.scheme ?? "https")://\(host)", forHTTPHeaderField: "Origin")
            req.setValue(baseURL() + "/", forHTTPHeaderField: "Referer")
            send()
        }
    }

    @objc func openKeyApproval() {
        guard let raw = ServerStatus.load()?.keyWaiting, let url = URL(string: raw) else { return }
        NSWorkspace.shared.open(url)
    }
    @objc func openSupervisor() {
        if let url = URL(string: baseURL() + "/supervisor") { NSWorkspace.shared.open(url) }
    }
    // ⌘R: reload the page that is showing, keeping where you are. With nothing loaded
    // yet, load the home page as the first open does.
    @objc func reloadPage() {
        if web.url != nil { web.reload() } else { authenticateThenLoad() }
    }
    @objc func reloadPanel() {
        authenticateThenLoad()  // re-mint the session cookie, then reload the home page
    }
    // The bulletproof hard-refresh, WITHOUT logging you out. "Reload panel" is a
    // normal navigation, so a stale service worker keeps serving the cached bundle.
    // This purges the service-worker registration + every CACHE so the next load must
    // fetch the current page and register the fresh (auto-updating) SW — but it
    // KEEPS cookies (the session) and localStorage (theme/prefs), so the reload comes
    // straight back signed in. No re-mint, no Google login. ("Reload panel" remains the
    // re-auth path for when the session itself needs refreshing.)
    @objc func forceRefresh() {
        let store = web.configuration.websiteDataStore
        var types = WKWebsiteDataStore.allWebsiteDataTypes()
        types.remove(WKWebsiteDataTypeCookies)
        types.remove(WKWebsiteDataTypeLocalStorage)
        store.removeData(ofTypes: types, modifiedSince: Date(timeIntervalSince1970: 0)) { [weak self] in
            self?.loadHome()  // cookie preserved -> already authed -> fresh bundle
        }
    }
    @objc func openLog() {
        NSWorkspace.shared.open(logFile)
    }
    @objc func quit() { NSApplication.shared.terminate(nil) }

    // -- experimental: local apps --
    // Everything here comes from `canopy-runner app …`, so the menu has no opinion of its
    // own about what is installed or running. `status --json` never touches the network;
    // `list --json` can, so it only runs when the menu is about to be shown, off the main
    // thread, and the submenu draws whatever it last said.
    var experimentalMenu: NSMenu?
    var startWindow: NSWindow?
    var runWindow: NSWindow?
    var runModel: AppRunModel?
    var runPoll: Timer?
    var localApps: LocalAppList?
    var localAppsLoading = false
    var runningApps = 0
    var appStatusInFlight = false
    var appStatusTick = 0
    // Every third 5-second refresh: a Python start costs more than the rest of a refresh.
    let appStatusEveryTicks = 3

    func addExperimentalItem(to menu: NSMenu) {
        let item = NSMenuItem(title: runningApps > 0 ? "Unreleased apps — \(runningApps) running" : "Unreleased apps",
                              action: nil, keyEquivalent: "")
        let sub = NSMenu(title: "Unreleased apps")
        sub.delegate = self
        experimentalMenu = sub
        item.submenu = sub
        menu.addItem(item)
        refreshLocalApps()
    }

    func refreshLocalApps() {
        guard !localAppsLoading, let cli = RunnerCLI.load() else { return }
        localAppsLoading = true
        DispatchQueue.global(qos: .userInitiated).async {
            let answer = cli.run("app", ["list", "--json"])
            let list = LocalAppList.parse(answer.out, code: answer.code)
            DispatchQueue.main.async {
                self.localAppsLoading = false
                self.localApps = list
                self.runningApps = list.apps.filter(\.running).count
                self.applyBadge()
                if let menu = self.experimentalMenu { self.fillExperimental(menu) }
            }
        }
    }

    func fillExperimental(_ menu: NSMenu) {
        menu.removeAllItems()
        func note(_ title: String) {
            let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
            item.isEnabled = false
            menu.addItem(item)
        }
        note("These can change or disappear without notice")
        menu.addItem(.separator())
        if RunnerCLI.load() == nil {
            note("Runner is not installed")
        } else if let list = localApps {
            if list.needsNewerRunner {
                note("Needs a newer runner — update it first")
            } else {
                if list.offline { note("Can't reach canopy — showing what's on this Mac") }
                let startable = list.apps
                if startable.isEmpty { note("No apps installed") }
                for app in startable { addLocalApp(app, to: menu) }
            }
        } else {
            note("Loading…")
        }
        menu.addItem(.separator())
        add(menu, "Stop all", #selector(stopAllApps))
        add(menu, "Browse apps…", #selector(browseApps))
    }

    func addLocalApp(_ app: LocalApp, to menu: NSMenu) {
        let item = NSMenuItem(title: app.menuTitle, action: nil, keyEquivalent: "")
        let sub = NSMenu(title: app.name)
        let status = NSMenuItem(title: app.statusLine, action: nil, keyEquivalent: "")
        status.isEnabled = false
        sub.addItem(status)
        if app.running {
            let show = NSMenuItem(title: "Show status…", action: #selector(showRunWindowFromMenu(_:)), keyEquivalent: "")
            show.target = self
            show.representedObject = app.key
            sub.addItem(show)
        }
        if let url = app.sessionURL {
            let open = NSMenuItem(title: "Open session…", action: #selector(openAppSession(_:)), keyEquivalent: "")
            open.target = self
            open.representedObject = url
            sub.addItem(open)
        }
        sub.addItem(.separator())
        let toggle = NSMenuItem(title: app.running ? "Stop" : "Start…",
                                action: app.running ? #selector(stopApp(_:)) : #selector(startApp(_:)),
                                keyEquivalent: "")
        toggle.target = self
        toggle.representedObject = app.key
        toggle.isEnabled = app.running || app.refusal == nil
        sub.addItem(toggle)
        item.submenu = sub
        menu.addItem(item)
    }

    func showAppAlert(_ title: String, _ text: String) {
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = text
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
    }

    // The start screen: the checks run first, and a failed one shows there with its fix; then
    // what the app works with, its steps and its notice; then Start.
    @objc func startApp(_ sender: NSMenuItem) {
        guard let key = sender.representedObject as? String else { return }
        openStartWindow(key: key)
    }

    func openStartWindow(key: String) {
        guard let cli = RunnerCLI.load(), let app = localApps?.apps.first(where: { $0.key == key }) else { return }
        DispatchQueue.global(qos: .userInitiated).async {
            let answer = cli.run("app", ["check", key, "--json"])
            let failure = LocalAppList.checkFailure(answer.out, code: answer.code)
            DispatchQueue.main.async { self.showStartWindow(app: app, failure: failure, cli: cli) }
        }
    }

    func showStartWindow(app: LocalApp, failure: String?, cli: RunnerCLI) {
        startWindow?.close()
        let view = StartAppView(
            app: app, failure: failure,
            onStart: { [weak self] in
                self?.startWindow?.close()
                self?.launch(app: app, cli: cli)
            },
            onRetry: { [weak self] in
                self?.startWindow?.close()
                self?.openStartWindow(key: app.key)
            },
            onCancel: { [weak self] in self?.startWindow?.close() })
        let win = hostWindow(view, title: "Start \(app.name)", floating: false, closable: true)
        startWindow = win
        NSApp.activate(ignoringOtherApps: true)
        win.makeKeyAndOrderFront(nil)
    }

    func launch(app: LocalApp, cli: RunnerCLI) {
        DispatchQueue.global(qos: .userInitiated).async {
            let (code, out) = cli.run("app", ["start", app.key, "--accept-notice"])
            DispatchQueue.main.async {
                if code != 0 {
                    self.showAppAlert("\(app.name) didn't start",
                                      out.isEmpty ? "The runner reported nothing (exit \(code))."
                                          : out.trimmingCharacters(in: .whitespacesAndNewlines))
                } else {
                    self.showRunWindow(app: app)
                }
                self.refreshAppStatus()
                self.refreshLocalApps()
            }
        }
    }

    // The window that stays up while an app runs, and says how it ended. It has no close
    // button while running: Stop is how it ends, so a person can't lose track of a live feed.
    func showRunWindow(app: LocalApp) {
        if let model = runModel, model.app.key == app.key, let win = runWindow {
            model.app = app
            win.makeKeyAndOrderFront(nil)
            return
        }
        runWindow?.close()
        let model = AppRunModel(app: app, run: AppRun.read(key: app.key) ?? AppRun(running: true, state: "starting"))
        model.onStop = { [weak self] in self?.runStop([app.key]) }
        model.onEnd = { [weak self, weak model] in
            model?.ending = true
            self?.runEnd(app.key)
        }
        model.onClose = { [weak self] in
            self?.runWindow?.close()
            self?.runWindow = nil
            self?.runModel = nil
        }
        runModel = model
        let win = hostWindow(RunStatusView(model: model), title: app.name, floating: true, closable: false)
        if let screen = NSScreen.main?.visibleFrame {
            win.setFrameTopLeftPoint(NSPoint(x: screen.maxX - win.frame.width - 16, y: screen.maxY - 16))
        }
        runWindow = win
        win.orderFrontRegardless()
        runPoll?.invalidate()
        runPoll = Timer.scheduledTimer(withTimeInterval: 1.0, repeats: true) { [weak self] timer in
            guard let self, let model = self.runModel else { timer.invalidate(); return }
            if let run = AppRun.read(key: model.app.key), run != model.run {
                model.run = run
                // Finished: it can be closed now, and the badge should catch up.
                if !run.running {
                    self.runWindow?.styleMask.insert(.closable)
                    self.refreshAppStatus()
                }
            }
        }
    }

    @objc func showRunWindowFromMenu(_ sender: NSMenuItem) {
        guard let key = sender.representedObject as? String,
              let app = localApps?.apps.first(where: { $0.key == key }) else { return }
        showRunWindow(app: app)
    }

    @objc func stopApp(_ sender: NSMenuItem) {
        guard let key = sender.representedObject as? String else { return }
        runStop([key])
    }

    @objc func stopAllApps() { runStop(["--all"]) }

    // End the meeting and keep it: the app finishes the way a meeting that ends by itself does.
    func runEnd(_ key: String) {
        guard let cli = RunnerCLI.load() else { return }
        DispatchQueue.global(qos: .userInitiated).async {
            let (code, out) = cli.run("app", ["end", key])
            DispatchQueue.main.async {
                if code != 0 {
                    self.runModel?.ending = false
                    self.showAppAlert("Couldn't end the meeting",
                                      out.isEmpty ? "The runner reported nothing (exit \(code))."
                                          : out.trimmingCharacters(in: .whitespacesAndNewlines))
                }
            }
        }
    }

    func runStop(_ scope: [String]) {
        guard let cli = RunnerCLI.load() else { return }
        DispatchQueue.global(qos: .userInitiated).async {
            let (code, out) = cli.run("app", ["stop"] + scope)
            DispatchQueue.main.async {
                if code != 0 {
                    self.showAppAlert("Couldn't stop it",
                                      out.isEmpty ? "The runner reported nothing (exit \(code))."
                                          : out.trimmingCharacters(in: .whitespacesAndNewlines))
                }
                self.refreshAppStatus()
            }
        }
    }

    @objc func openAppSession(_ sender: NSMenuItem) {
        if let raw = sender.representedObject as? String, let url = URL(string: raw) {
            NSWorkspace.shared.open(url)
        }
    }

    @objc func browseApps() {
        if let url = URL(string: baseURL() + "/apps") { NSWorkspace.shared.open(url) }
    }

    // The badge: an app that's listening should be obvious at a glance. No apps folder means
    // nothing was ever installed here, so most runners never start a process for this.
    func refreshAppStatusOnTick() {
        appStatusTick += 1
        if appStatusTick % appStatusEveryTicks == 0 { refreshAppStatus() }
    }

    func refreshAppStatus() {
        guard !appStatusInFlight,
              FileManager.default.fileExists(atPath: canopyDir.appendingPathComponent("apps").path),
              let cli = RunnerCLI.load() else { return }
        appStatusInFlight = true
        DispatchQueue.global(qos: .utility).async {
            let (code, out) = cli.run("app", ["status", "--json"])
            let running = code == 0 ? LocalAppList.runningCount(out) : nil
            DispatchQueue.main.async {
                self.appStatusInFlight = false
                if let running {
                    self.runningApps = running
                    self.applyBadge()
                    // Started from a terminal or before this menu bar launched: still show it.
                    if running > 0, self.runWindow == nil,
                       let app = self.localApps?.apps.first(where: { AppRun.read(key: $0.key)?.running == true }) {
                        self.showRunWindow(app: app)
                    }
                }
            }
        }
    }

    func applyBadge() {
        guard let btn = statusItem.button else { return }
        if runningApps > 0 {
            btn.imagePosition = .imageLeading
            btn.attributedTitle = NSAttributedString(string: " ●", attributes: [
                .foregroundColor: NSColor.systemRed,
                .font: NSFont.menuBarFont(ofSize: 10)])
        } else {
            btn.imagePosition = .imageOnly
            btn.title = ""
        }
    }
}

// What `app list --json` says about one app. Every field is optional on the wire, because
// a runner and this menu bar can be different versions for a while.
struct LocalApp {
    let key: String
    let name: String
    let version: String
    let running: Bool
    let unpublished: Bool
    let refusal: String?
    let stopReason: String?
    let sessionURL: String?
    let notice: String
    let fullNotice: String
    let reads: [String]
    let sends: [String]
    let needsAcceptance: Bool
    let changes: [String]
    let agent: String?
    let presentation: AppPresentation

    init?(_ raw: [String: Any]) {
        guard let key = raw["key"] as? String else { return nil }
        self.key = key
        name = raw["name"] as? String ?? key
        version = raw["version"] as? String ?? ""
        running = raw["running"] as? Bool ?? false
        unpublished = raw["unpublished"] as? Bool ?? false
        refusal = raw["refusal"] as? String
        stopReason = raw["stop_reason"] as? String
        sessionURL = (raw["session_url"] as? String).flatMap { $0.isEmpty ? nil : $0 }
        notice = raw["notice"] as? String ?? ""
        fullNotice = raw["full_notice"] as? String ?? ""
        let disclosure = raw["disclosure"] as? [String: Any] ?? [:]
        reads = disclosure["reads"] as? [String] ?? []
        sends = disclosure["sends"] as? [String] ?? []
        needsAcceptance = raw["needs_acceptance"] as? Bool ?? false
        changes = raw["changes"] as? [String] ?? []
        agent = (raw["agent"] as? String).flatMap { $0.isEmpty ? nil : $0 }
        presentation = AppPresentation(raw["presentation"] as? [String: Any] ?? [:])
    }

    init(key: String, name: String, version: String, notice: String, reads: [String], sends: [String],
         agent: String?, presentation: AppPresentation, needsAcceptance: Bool = false, changes: [String] = []) {
        self.key = key; self.name = name; self.version = version; running = false; unpublished = false
        refusal = nil; stopReason = nil; sessionURL = nil; self.notice = notice; fullNotice = ""
        self.reads = reads; self.sends = sends; self.needsAcceptance = needsAcceptance; self.changes = changes
        self.agent = agent; self.presentation = presentation
    }

    var menuTitle: String {
        var title = name
        if unpublished { title += " (unpublished)" }
        if running { title += " — running" }
        return title
    }

    var statusLine: String {
        if running { return "Running" }
        if let refusal { return "Can't start: \(refusal)" }
        if let stopReason, !stopReason.isEmpty { return "Stopped: \(stopReason)" }
        return "Not running"
    }

    var noticeText: String {
        var lines: [String] = []
        // The runner composes this, and it names the agent.
        if !fullNotice.isEmpty {
            lines.append(fullNotice)
        } else {
            if !notice.isEmpty { lines.append(notice) }
            lines += reads.map { "Reads: \($0)" }
            lines += sends.map { "Sends: \($0)" }
        }
        if needsAcceptance {
            lines.append("A newer version is waiting for you to accept what changed, so this runs the one you accepted:")
            lines += changes
        }
        return lines.joined(separator: "\n\n")
    }
}

struct LocalAppList {
    let apps: [LocalApp]
    let offline: Bool
    let needsNewerRunner: Bool

    // Exit 2 is argparse: a runner too old to know the `app` command.
    static func parse(_ out: String, code: Int32) -> LocalAppList {
        guard code == 0,
              let obj = try? JSONSerialization.jsonObject(with: Data(out.utf8)) as? [String: Any],
              let raw = obj["apps"] as? [[String: Any]] else {
            return LocalAppList(apps: [], offline: code != 2, needsNewerRunner: code == 2)
        }
        return LocalAppList(apps: raw.compactMap(LocalApp.init), offline: obj["offline"] as? Bool ?? false,
                            needsNewerRunner: false)
    }

    static func runningCount(_ out: String) -> Int? {
        guard let obj = try? JSONSerialization.jsonObject(with: Data(out.utf8)) as? [String: Any] else { return nil }
        return obj["running"] as? Int
    }

    // nil when the app may start; otherwise what to tell the person.
    static func checkFailure(_ out: String, code: Int32) -> String? {
        if code == 2 { return "This needs a newer runner. Update it first." }
        guard let obj = try? JSONSerialization.jsonObject(with: Data(out.utf8)) as? [String: Any] else {
            return "The runner couldn't run the checks (exit \(code))."
        }
        if let refusal = obj["refusal"] as? String { return refusal }
        if obj["ok"] as? Bool == true { return nil }
        let failed = (obj["checks"] as? [[String: Any]] ?? []).filter { $0["ok"] as? Bool != true }
        let lines = failed.map { "\($0["label"] as? String ?? "A check failed")\nTo fix: \($0["fix"] as? String ?? "")" }
        return lines.isEmpty ? "The checks failed." : lines.joined(separator: "\n\n")
    }
}

// ── local apps: the start screen and the live status window ────────────────────────
// A person starting an app should see, at a glance, what it works with, what they'll do,
// and what leaves their Mac; and while it runs, one window that stays up and says what it
// is doing right now. Every word here comes from the app's manifest (`presentation`), so
// nothing about any one app is written into the menu bar.

struct AppPresentation {
    let uses: String
    let steps: [String]
    let states: [String: String]
    // The label of a button that ends the meeting and keeps it ("End meeting"), for an app
    // whose source records the meeting itself. Empty: the app has only Stop.
    let end: String

    init(_ raw: [String: Any]) {
        uses = raw["uses"] as? String ?? ""
        steps = (raw["steps"] as? [String] ?? []).filter { !$0.isEmpty }
        states = raw["states"] as? [String: String] ?? [:]
        end = raw["end"] as? String ?? ""
    }

    init(uses: String, steps: [String], states: [String: String], end: String = "") {
        self.uses = uses; self.steps = steps; self.states = states; self.end = end
    }

    func fill(_ text: String, agent: String?) -> String {
        text.replacingOccurrences(of: "{agent}", with: agent ?? "The agent")
    }
}

// One run as this Mac knows it, read from the runner's own run.json: no process, no network.
struct AppRun: Equatable {
    var running = false
    var state = ""
    var lastEvent = ""
    var stopReason = ""
    var sessionURL: String?
    var batches = 0
    var words = 0
    var startedAt: Date?

    static func read(key: String) -> AppRun? {
        let file = canopyDir.appendingPathComponent("apps/\(key)/run.json")
        guard let data = try? Data(contentsOf: file),
              let raw = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        var run = AppRun()
        let stopped = raw["stopped_at"] is NSNumber
        let pid = (raw["pid"] as? NSNumber)?.int32Value ?? 0
        run.running = !stopped && pid > 0 && kill(pid, 0) == 0
        run.state = raw["state"] as? String ?? ""
        run.lastEvent = raw["last_event"] as? String ?? ""
        run.stopReason = raw["stop_reason"] as? String ?? (stopped || run.running ? "" : "host_died")
        run.sessionURL = (raw["session_url"] as? String).flatMap { $0.isEmpty ? nil : $0 }
        let counts = raw["counts"] as? [String: Any] ?? [:]
        run.batches = (counts["sent"] as? NSNumber)?.intValue ?? 0
        run.words = (counts["words"] as? NSNumber)?.intValue ?? 0
        if let t = raw["started_at"] as? NSNumber { run.startedAt = Date(timeIntervalSince1970: t.doubleValue) }
        return run
    }
}

enum RunPhase: Int { case starting, waiting, live, done, failed }

// What the window says. The app's own sentence for its latest step when it has one, else plain words.
struct RunDescription {
    let phase: RunPhase
    let title: String
    let detail: String

    // Stops that mean the person or the meeting ended it as intended.
    static let goodEnds: Set<String> = ["meeting_ended", "no_new_speech", "stopped_by_you", "finished"]

    init(run: AppRun, app: LocalApp) {
        let states = app.presentation.states
        func say(_ key: String) -> String? { states[key].map { app.presentation.fill($0, agent: app.agent) } }
        // A state's first line is the headline; anything after a line break is the line under it.
        func split(_ text: String?) -> (String?, String?) {
            guard let text else { return (nil, nil) }
            let parts = text.split(separator: "\n", maxSplits: 1).map(String.init)
            return (parts.first, parts.count > 1 ? parts[1] : nil)
        }
        if run.running {
            // A source's step leads until the app is live; then the app's own state does.
            let key = run.state == "listening" ? run.state : (states[run.lastEvent] != nil ? run.lastEvent : run.state)
            switch key {
            case "listening": phase = .live
            case "", "starting": phase = .starting
            default: phase = .waiting
            }
            let (head, sub) = split(say(key))
            title = head ?? (phase == .live ? "Listening" : "Starting…")
            if phase == .live {
                let who = app.agent ?? "the agent"
                detail = run.words == 0 ? (sub ?? "Nothing sent yet.")
                    : "\(run.words) words sent to \(who) in \(run.batches) \(run.batches == 1 ? "batch" : "batches")."
            } else {
                detail = sub ?? ""
            }
        } else {
            // An app's save_* event is its last word on how a run ended, more specific than the stop.
            let key = run.lastEvent.hasPrefix("save") && states[run.lastEvent] != nil ? run.lastEvent : run.stopReason
            phase = RunDescription.goodEnds.contains(run.stopReason) || key.hasPrefix("saved") ? .done : .failed
            let (head, sub) = split(say(key))
            title = head ?? (phase == .done ? "Finished" : "Stopped (\(run.stopReason.replacingOccurrences(of: "_", with: " ")))")
            let sent = run.words > 0 ? "\(run.words) words went to \(app.agent ?? "the agent")." : ""
            detail = [sent, sub ?? ""].filter { !$0.isEmpty }.joined(separator: "\n")
        }
    }
}

final class AppRunModel: ObservableObject {
    @Published var app: LocalApp
    @Published var run: AppRun
    var onStop: () -> Void = {}
    var onEnd: () -> Void = {}
    @Published var ending = false
    var onClose: () -> Void = {}

    init(app: LocalApp, run: AppRun) { self.app = app; self.run = run }
}

// Colors that hold in light and dark, from the system palette.
extension RunPhase {
    var tint: Color {
        switch self {
        case .starting, .waiting: return .orange
        case .live: return .green
        case .done: return .accentColor
        case .failed: return .secondary
        }
    }
    var symbol: String {
        switch self {
        case .starting: return "hourglass"
        case .waiting: return "waveform.badge.mic"
        case .live: return "waveform"
        case .done: return "checkmark.circle.fill"
        case .failed: return "stop.circle"
        }
    }
}

struct Chip: View {
    let symbol: String
    let text: String
    var body: some View {
        Label(text, systemImage: symbol)
            .font(.system(size: 11, weight: .medium))
            .padding(.horizontal, 8).padding(.vertical, 3)
            .background(Capsule().fill(Color.primary.opacity(0.07)))
            .foregroundStyle(.secondary)
    }
}

struct AppHeader: View {
    let app: LocalApp
    var body: some View {
        HStack(alignment: .center, spacing: 12) {
            ZStack {
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(LinearGradient(colors: [Color.accentColor.opacity(0.9), Color.accentColor.opacity(0.6)],
                                         startPoint: .topLeading, endPoint: .bottomTrailing))
                Image(systemName: app.presentation.uses.isEmpty ? "app.badge" : "waveform.and.mic")
                    .font(.system(size: 20, weight: .semibold)).foregroundStyle(.white)
            }
            .frame(width: 42, height: 42)
            VStack(alignment: .leading, spacing: 4) {
                Text(app.name).font(.system(size: 17, weight: .semibold))
                HStack(spacing: 6) {
                    if !app.presentation.uses.isEmpty { Chip(symbol: "mic", text: "With \(app.presentation.uses)") }
                    if let agent = app.agent { Chip(symbol: "sparkles", text: "Feedback from \(agent)") }
                }
            }
            Spacer(minLength: 0)
        }
    }
}

// The start screen. Checks have already run; a failed one shows here, with its fix, instead of Start.
struct StartAppView: View {
    let app: LocalApp
    let failure: String?
    let onStart: () -> Void
    let onRetry: () -> Void
    let onCancel: () -> Void
    @State private var showDetails = false

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            AppHeader(app: app)

            if let failure {
                // The runner says "<check>\nTo fix: <fix>" per failed check: the fix is what to read.
                let lines = failure.components(separatedBy: "\n").filter { !$0.isEmpty }
                let fixes = lines.filter { $0.hasPrefix("To fix: ") }.map { String($0.dropFirst(8)) }
                Callout(symbol: "exclamationmark.triangle.fill", tint: .orange, title: "Not ready yet",
                        text: fixes.isEmpty ? failure : fixes.joined(separator: "\n"))
            } else if !app.presentation.steps.isEmpty {
                VStack(alignment: .leading, spacing: 10) {
                    Text("How it works").font(.system(size: 12, weight: .semibold)).foregroundStyle(.secondary)
                    ForEach(Array(app.presentation.steps.enumerated()), id: \.offset) { i, step in
                        HStack(alignment: .firstTextBaseline, spacing: 10) {
                            Text("\(i + 1)")
                                .font(.system(size: 11, weight: .bold, design: .rounded))
                                .frame(width: 20, height: 20)
                                .background(Circle().fill(Color.accentColor.opacity(0.15)))
                                .foregroundStyle(Color.accentColor)
                            Text(app.presentation.fill(step, agent: app.agent))
                                .font(.system(size: 13)).fixedSize(horizontal: false, vertical: true)
                        }
                    }
                }
            }

            if failure == nil {
                if !app.notice.isEmpty {
                    Callout(symbol: "person.2.wave.2.fill", tint: .orange, title: nil, text: app.notice)
                }
                if app.needsAcceptance && !app.changes.isEmpty {
                    Callout(symbol: "arrow.triangle.2.circlepath", tint: .blue,
                            title: "A newer version is waiting for you to accept it on the app's page",
                            text: "This runs the version you accepted.")
                }
                if !app.reads.isEmpty || !app.sends.isEmpty {
                    DisclosureGroup(isExpanded: $showDetails) {
                        VStack(alignment: .leading, spacing: 6) {
                            ForEach(app.reads, id: \.self) { Bullet(symbol: "eye", text: $0) }
                            ForEach(app.sends, id: \.self) { Bullet(symbol: "arrow.up.right", text: $0) }
                        }
                        .padding(.top, 6)
                    } label: {
                        Text("What it reads and sends").font(.system(size: 12, weight: .medium)).foregroundStyle(.secondary)
                    }
                }
            }

            HStack {
                Spacer()
                Button("Cancel", action: onCancel).keyboardShortcut(.cancelAction)
                if failure != nil {
                    Button("Try again", action: onRetry).keyboardShortcut(.defaultAction).buttonStyle(.borderedProminent)
                } else {
                    Button("Start", action: onStart).keyboardShortcut(.defaultAction).buttonStyle(.borderedProminent)
                }
            }
        }
        .padding(22)
        .frame(width: 440)
    }
}

struct Callout: View {
    let symbol: String
    let tint: Color
    let title: String?
    let text: String
    var body: some View {
        HStack(alignment: .top, spacing: 10) {
            Image(systemName: symbol).foregroundStyle(tint).font(.system(size: 14, weight: .semibold))
            VStack(alignment: .leading, spacing: 3) {
                if let title { Text(title).font(.system(size: 13, weight: .semibold)) }
                Text(text).font(.system(size: 12.5)).foregroundStyle(title == nil ? .primary : .secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Spacer(minLength: 0)
        }
        .padding(12)
        .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(tint.opacity(0.10)))
        .overlay(RoundedRectangle(cornerRadius: 10, style: .continuous).stroke(tint.opacity(0.25), lineWidth: 1))
    }
}

struct Bullet: View {
    let symbol: String
    let text: String
    var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Image(systemName: symbol).font(.system(size: 10, weight: .semibold)).foregroundStyle(.secondary).frame(width: 14)
            Text(text).font(.system(size: 12)).foregroundStyle(.secondary).fixedSize(horizontal: false, vertical: true)
        }
    }
}

// The window that stays up while an app runs.
struct RunStatusView: View {
    @ObservedObject var model: AppRunModel
    @State private var pulse = false

    var body: some View {
        let d = RunDescription(run: model.run, app: model.app)
        VStack(alignment: .leading, spacing: 14) {
            HStack(spacing: 8) {
                Circle().fill(d.phase.tint).frame(width: 8, height: 8)
                    .opacity(model.run.running ? (pulse ? 0.35 : 1) : 1)
                    .animation(model.run.running ? .easeInOut(duration: 0.9).repeatForever(autoreverses: true) : .default,
                               value: pulse)
                Text(model.app.name).font(.system(size: 12, weight: .semibold)).foregroundStyle(.secondary)
                Spacer()
                if let started = model.run.startedAt, model.run.running {
                    Text(started, style: .timer).font(.system(size: 12, design: .monospaced)).foregroundStyle(.secondary)
                }
            }

            HStack(alignment: .top, spacing: 12) {
                Image(systemName: d.phase.symbol)
                    .font(.system(size: 22, weight: .semibold)).foregroundStyle(d.phase.tint).frame(width: 28)
                VStack(alignment: .leading, spacing: 4) {
                    Text(d.title).font(.system(size: 15, weight: .semibold)).fixedSize(horizontal: false, vertical: true)
                    if !d.detail.isEmpty {
                        Text(d.detail).font(.system(size: 12)).foregroundStyle(.secondary)
                    }
                }
            }

            PhaseTrack(phase: d.phase, uses: model.app.presentation.uses)

            HStack {
                if let url = model.run.sessionURL.flatMap(URL.init(string:)) {
                    Button { NSWorkspace.shared.open(url) } label: { Label("Open chat", systemImage: "bubble.left.and.bubble.right") }
                }
                Spacer()
                if model.run.running {
                    if !model.app.presentation.end.isEmpty {
                        Button(role: .destructive, action: model.onStop) { Text("Discard") }
                            .help("Stops listening and saves nothing")
                        Button(action: model.onEnd) {
                            Text(model.ending ? "Ending…" : model.app.presentation.end)
                        }
                        .keyboardShortcut(.defaultAction)
                        .disabled(model.ending)
                        .help("Ends the meeting and saves the transcript to your Meetings page")
                    } else {
                        Button(role: .destructive, action: model.onStop) { Text("Stop") }
                            .help("Stops listening and saves nothing")
                    }
                } else {
                    Button("Close", action: model.onClose).keyboardShortcut(.defaultAction)
                }
            }
        }
        .padding(18)
        .frame(width: 380)
        .onAppear { pulse = true }
    }
}

struct PhaseTrack: View {
    let phase: RunPhase
    let uses: String
    var body: some View {
        let labels = ["Waiting", "Listening", phase == .failed ? "Stopped" : "Done"]
        let reached: Int = {
            switch phase {
            case .starting, .waiting: return 0
            case .live: return 1
            case .done, .failed: return 2
            }
        }()
        HStack(spacing: 6) {
            ForEach(0..<3, id: \.self) { i in
                VStack(alignment: .leading, spacing: 5) {
                    Capsule().fill(i <= reached ? phase.tint : Color.primary.opacity(0.10)).frame(height: 4)
                    Text(labels[i]).font(.system(size: 10.5, weight: i == reached ? .semibold : .regular))
                        .foregroundStyle(i == reached ? .primary : .secondary).lineLimit(1)
                }
            }
        }
    }
}

// A window that hosts a SwiftUI view and sizes itself to it.
func hostWindow<V: View>(_ view: V, title: String, floating: Bool, closable: Bool) -> NSWindow {
    let host = NSHostingController(rootView: view)
    var style: NSWindow.StyleMask = [.titled, .fullSizeContentView]
    if closable { style.insert(.closable) }
    let win = NSWindow(contentViewController: host)
    win.styleMask = style
    win.title = title
    win.titlebarAppearsTransparent = true
    win.titleVisibility = .hidden
    win.isMovableByWindowBackground = true
    win.isReleasedWhenClosed = false
    if floating {
        win.level = .floating
        win.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
    }
    win.center()
    return win
}

// Renders each screen to PNG, for a reviewer to look at without running an app:
// `CanopyRunner --render-app-previews <dir>`.
@MainActor
func renderAppPreviews(to dir: String) {
    let presentation = AppPresentation(uses: "Canopy Listen", steps: [
        "Press Start: your Mac records and transcribes the meeting itself.",
        "{agent} listens and comments in a chat while you talk.",
        "Press End meeting and the transcript is saved to your Meetings page.",
    ], states: [
        "recording": "Recording on this Mac\nWaiting for the first words.",
        "waiting_for_words": "Recording\nWaiting for the first words.",
        "listening": "Listening\n{agent} comments in the chat when something's worth saying.",
        "meeting_ended": "Meeting ended\nThe transcript is saved to your Meetings page.",
        "saved": "Saved to your Meetings page\nOpen it from Meetings to ask {agent} for follow-up.",
        "recording_did_not_start": "The recording didn't start\nCheck that canopy-listen is installed and the microphone is allowed for Canopy Runner.",
    ], end: "End meeting")
    let app = LocalApp(key: "meeting-assistant", name: "Meeting assistant", version: "0.5.0",
                       notice: "What's said in this meeting leaves your Mac. Tell the people in it.",
                       reads: ["your microphone, while a meeting runs, through canopy-listen on this Mac"],
                       sends: ["transcript text to the chat it opens, and so to the agent's model provider",
                               "the whole transcript to your private Meetings page, when the meeting ends"],
                       agent: "Hal", presentation: presentation)
    var waiting = AppRun(); waiting.running = true; waiting.state = "waiting_for_words"
    waiting.lastEvent = "recording"; waiting.startedAt = Date(timeIntervalSinceNow: -12)
    var live = waiting; live.state = "listening"; live.batches = 3; live.words = 412
    live.sessionURL = "https://canopy.dimagi.com/s/1"; live.startedAt = Date(timeIntervalSinceNow: -251)
    var saved = live; saved.running = false; saved.stopReason = "meeting_ended"; saved.lastEvent = "saved"
    var none = AppRun(); none.stopReason = "recording_did_not_start"
    let noop = {}
    let screens: [(String, AnyView)] = [
        ("start", AnyView(StartAppView(app: app, failure: nil, onStart: noop, onRetry: noop, onCancel: noop))),
        ("start-not-ready", AnyView(StartAppView(app: app, failure: "The recorder can record\nTo fix: Install canopy-listen, or open Superwhisper, then press Start again.",
                                                 onStart: noop, onRetry: noop, onCancel: noop))),
        ("run-waiting", AnyView(RunStatusView(model: AppRunModel(app: app, run: waiting)))),
        ("run-listening", AnyView(RunStatusView(model: AppRunModel(app: app, run: live)))),
        ("run-saved", AnyView(RunStatusView(model: AppRunModel(app: app, run: saved)))),
        ("run-did-not-start", AnyView(RunStatusView(model: AppRunModel(app: app, run: none)))),
    ]
    for scheme in [ColorScheme.light, .dark] {
        for (name, view) in screens {
            let framed = view.background(Color(nsColor: .windowBackgroundColor)).environment(\.colorScheme, scheme)
            let renderer = ImageRenderer(content: framed)
            renderer.scale = 2
            guard let image = renderer.nsImage, let tiff = image.tiffRepresentation,
                  let png = NSBitmapImageRep(data: tiff)?.representation(using: .png, properties: [:]) else { continue }
            try? png.write(to: URL(fileURLWithPath: dir).appendingPathComponent("\(name)-\(scheme == .dark ? "dark" : "light").png"))
        }
    }
}

if let i = CommandLine.arguments.firstIndex(of: "--render-app-previews"), i + 1 < CommandLine.arguments.count {
    _ = NSApplication.shared
    MainActor.assumeIsolated { renderAppPreviews(to: CommandLine.arguments[i + 1]) }
    exit(0)
}

if relocateIfNeeded() { exit(0) }

// ── first run (bundled mode) ─────────────────────────────────────────────────────
// A person who just opened the downloaded app must not be left with only a menu-bar
// icon: setup runs by itself and a window says what is happening and the one thing
// they have to do (approve this Mac in the browser, matching the code).
extension Controller {
    var runnerShim: URL? { runtimeDir?.appendingPathComponent("bin/canopy-runner") }

    // Cheap: setup is needed when there is no runner config, or when the installed
    // launchd jobs do not run THIS bundle's runtime (a first install, or a copy that
    // moved). `setup` itself is idempotent; this only avoids running it every launch.
    func needsSetup() -> Bool {
        guard let runtime = runtimeDir?.resolvingSymlinksInPath().path else { return false }
        if !FileManager.default.fileExists(atPath: configFile.path) { return true }
        for plist in [plistPath, updaterPlistPath] {
            guard let data = try? Data(contentsOf: plist),
                  let obj = try? PropertyListSerialization.propertyList(from: data, format: nil) as? [String: Any],
                  let argv = obj["ProgramArguments"] as? [String],
                  argv.contains(where: { URL(fileURLWithPath: $0).resolvingSymlinksInPath().path.hasPrefix(runtime) })
            else { return true }
        }
        return false
    }

    func startSetupIfNeeded() {
        guard !setupStarted, needsSetup() else { return }
        startSetup()
    }

    func startSetup() {
        guard let shim = runnerShim, setupProc == nil else { return }
        setupStarted = true
        setupExit = nil
        setupLastLine = ""
        let proc = Process()
        proc.executableURL = shim
        proc.arguments = ["setup"]
        let pipe = Pipe()
        proc.standardOutput = pipe
        proc.standardError = pipe
        pipe.fileHandleForReading.readabilityHandler = { [weak self] fh in
            let data = fh.availableData
            guard !data.isEmpty, let text = String(data: data, encoding: .utf8) else { return }
            DispatchQueue.main.async { self?.appendSetupOutput(text) }
        }
        proc.terminationHandler = { [weak self] p in
            DispatchQueue.main.async {
                pipe.fileHandleForReading.readabilityHandler = nil
                guard let self else { return }
                self.setupExit = p.terminationStatus
                self.setupProc = nil
                self.appendSetupOutput(p.terminationStatus == 0
                    ? "\nSetup finished.\n" : "\nSetup stopped (exit \(p.terminationStatus)).\n")
                self.rebuild()
            }
        }
        do {
            try proc.run()
            setupProc = proc
        } catch {
            setupExit = -1
            appendSetupOutput("Could not start \(shim.path): \(error)\n")
        }
        showFirstRun()
    }

    func appendSetupOutput(_ text: String) {
        if let last = text.split(whereSeparator: \.isNewline).last(where: { !$0.trimmingCharacters(in: .whitespaces).isEmpty }) {
            setupLastLine = String(last.prefix(80))
        }
        if let log = firstRunLog {
            log.textStorage?.append(NSAttributedString(string: text, attributes: [
                .font: NSFont.monospacedSystemFont(ofSize: 11, weight: .regular),
                .foregroundColor: NSColor.secondaryLabelColor]))
            log.scrollToEndOfDocument(nil)
        }
        refreshFirstRun()
    }

    @objc func retrySetup() { startSetup() }

    @objc func openPairing() {
        if let pairing = Pairing.load() { NSWorkspace.shared.open(pairing.verifyURL) }
    }

    @objc func showFirstRun() {
        if firstRunWindow == nil { buildFirstRun() }
        refreshFirstRun()
        NSApp.activate(ignoringOtherApps: true)
        firstRunWindow?.makeKeyAndOrderFront(nil)
    }

    func buildFirstRun() {
        let win = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 520, height: 420),
                           styleMask: [.titled, .closable, .miniaturizable, .resizable],
                           backing: .buffered, defer: false)
        win.title = "Set up Canopy Runner"
        win.isReleasedWhenClosed = false

        let heading = NSTextField(labelWithString: "Canopy Runner")
        heading.font = NSFont.boldSystemFont(ofSize: 18)
        let text = NSTextField(wrappingLabelWithString: "")
        text.preferredMaxLayoutWidth = 480
        let code = NSTextField(labelWithString: "")
        code.font = NSFont.monospacedSystemFont(ofSize: 28, weight: .semibold)
        code.isSelectable = true
        let button = NSButton(title: "Open the approval page", target: self, action: #selector(openPairing))
        button.bezelStyle = .rounded
        button.keyEquivalent = "\r"

        let log = NSTextView(frame: NSRect(x: 0, y: 0, width: 480, height: 160))
        log.isEditable = false
        log.isVerticallyResizable = true
        log.autoresizingMask = [.width]
        let scroll = NSScrollView(frame: NSRect(x: 0, y: 0, width: 480, height: 160))
        scroll.hasVerticalScroller = true
        scroll.borderType = .bezelBorder
        scroll.documentView = log
        scroll.translatesAutoresizingMaskIntoConstraints = false
        scroll.heightAnchor.constraint(greaterThanOrEqualToConstant: 140).isActive = true
        scroll.widthAnchor.constraint(greaterThanOrEqualToConstant: 480).isActive = true

        let stack = NSStackView(views: [heading, text, code, button, scroll])
        stack.orientation = .vertical
        stack.alignment = .leading
        stack.spacing = 12
        stack.edgeInsets = NSEdgeInsets(top: 20, left: 20, bottom: 20, right: 20)
        win.contentView = stack
        win.center()
        firstRunWindow = win
        firstRunText = text
        firstRunCode = code
        firstRunButton = button
        firstRunLog = log
    }

    // Called on every status tick (rebuild) and on setup output: the window follows
    // the files the runner writes (pairing.json, runner.json), not its own guesses.
    func refreshFirstRun() {
        let pairing = Pairing.load()
        // A pairing appearing is the moment the person is needed — bring the window up
        // even if they closed it, once per code.
        if let pairing, pairing.code != shownPairingCode {
            shownPairingCode = pairing.code
            if firstRunWindow?.isVisible != true { showFirstRun(); return }
        }
        guard let text = firstRunText else { return }
        firstRunCode?.stringValue = pairing?.code ?? ""
        firstRunCode?.isHidden = pairing == nil
        firstRunButton?.isHidden = pairing == nil
        if pairing != nil {
            text.stringValue = "Approve this Mac in your browser. A page has opened for you — "
                + "sign in to Canopy, check that the code it shows matches the one below, and approve. "
                + "If no page opened, use the button."
        } else if setupProc != nil {
            text.stringValue = "Setting up Canopy Runner on this Mac… This takes a minute. \(setupLastLine)"
        } else if let code = setupExit, code != 0 {
            text.stringValue = "Setup did not finish. The details are below. You can retry from the "
                + "Canopy Runner icon in the menu bar (right-click → Retry setup)."
        } else if FileManager.default.fileExists(atPath: configFile.path) {
            text.stringValue = "This Mac is set up and Canopy Runner is running. You can close this "
                + "window — the runner keeps working in the background, and the tree icon in the "
                + "menu bar shows its state."
        } else {
            text.stringValue = "Canopy Runner is not set up on this Mac yet."
        }
    }
}

// The last pairing code the first-run window was raised for (so a person who closes
// it is not interrupted again for the same code).
var shownPairingCode: String?

let app = NSApplication.shared
app.setActivationPolicy(.regular)  // Dock icon = always-visible "it's running" signal;
                                   // the notch clips the menu-bar tree, so the Dock icon
                                   // is the reliable running signal. Standard app: Dock +
                                   // Cmd-Tab + an app menu when focused.
let controller = Controller()
app.delegate = controller
app.run()
