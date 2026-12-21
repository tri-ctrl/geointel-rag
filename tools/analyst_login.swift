// Local development only. Run with swift tools/analyst_login.swift.
// No credential is printed, passed as an argument or sent over the network.
import AppKit
import Foundation

let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
let config = root.appendingPathComponent(".env")

func password(_ account: String) -> String? {
    let name = account == "analyst-a" ? "ANALYST_A_PASSWORD=" : "ANALYST_B_PASSWORD="
    guard let info = try? FileManager.default.attributesOfItem(atPath: config.path),
          info[.type] as? FileAttributeType == .typeRegular,
          (info[.ownerAccountID] as? NSNumber)?.uint32Value == getuid(),
          let mode = info[.posixPermissions] as? NSNumber, mode.intValue & 0o077 == 0,
          let file = try? String(contentsOf: config, encoding: .utf8) else { return nil }
    let matches = file.split(whereSeparator: \.isNewline).filter { $0.hasPrefix(name) }
    guard matches.count == 1 else { return nil }
    let value = String(matches[0].dropFirst(name.count))
    guard value.count == 64 && value.allSatisfy({ $0.isHexDigit }) else { return nil }
    return value
}

func copyLocally(_ value: String, to board: NSPasteboard) -> Int? {
    let item = NSPasteboardItem()
    item.setData(Data(), forType: NSPasteboard.PasteboardType("org.nspasteboard.ConcealedType"))
    item.setData(Data(), forType: NSPasteboard.PasteboardType("org.nspasteboard.TransientType"))
    item.setString(value, forType: .string)
    board.prepareForNewContents(with: .currentHostOnly)
    guard board.writeObjects([item]) else { return nil }
    return board.changeCount
}

if CommandLine.arguments.contains("--check") {
    // Exercise a private test pasteboard without reading or replacing the user's clipboard.
    let test = NSPasteboard.withUniqueName()
    guard password("analyst-a") != nil, password("analyst-b") != nil,
          let count = copyLocally("clipboard check", to: test),
          test.changeCount == count, test.string(forType: .string) == "clipboard check"
    else { exit(1) }
    test.releaseGlobally()
    print("Local analyst configuration and private pasteboard check passed.")
    exit(0)
}

let app = NSApplication.shared
app.setActivationPolicy(.accessory)
app.activate(ignoringOtherApps: true)
let prompt = NSAlert()
prompt.messageText = "GeoIntel · Development sign-in"
prompt.informativeText = """
Choose your username to copy its password on this Mac.
Paste only into your local Keycloak sign-in page.

The clipboard will clear after 60 seconds unless you copy something else. Other local apps may be able to read it.
"""
prompt.addButton(withTitle: "Copy for analyst-a")
prompt.addButton(withTitle: "Copy for analyst-b")
prompt.addButton(withTitle: "Cancel")
let choice = prompt.runModal()
guard choice == .alertFirstButtonReturn || choice == .alertSecondButtonReturn else { exit(0) }
let username = choice == .alertFirstButtonReturn ? "analyst-a" : "analyst-b"
let board = NSPasteboard.general
guard let value = password(username), let count = copyLocally(value, to: board) else {
    let error = NSAlert()
    error.messageText = "Could not copy your password"
    error.informativeText = "Check the generated local credentials and owner-only .env permissions."
    error.runModal()
    exit(1)
}
Thread.sleep(forTimeInterval: 60)
if board.changeCount == count { board.clearContents() }
