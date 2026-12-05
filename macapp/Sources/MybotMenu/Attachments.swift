import AppKit
import SwiftUI
import UniformTypeIdentifiers

/// A file handed to mybot with a question. The chat server runs on this Mac,
/// so — as hop does with a drop — a file that already exists is passed by its
/// own path, nothing copied. Only bytes with no file behind them (a pasted
/// screenshot, an image copied from a browser) are written out, to
/// ~/.mybot/attachments, and that path is passed instead.
struct ChatAttachment: Identifiable, Hashable {
    var id: String { path }
    let path: String

    var name: String { (path as NSString).lastPathComponent }
    var isImage: Bool {
        UTType(filenameExtension: (path as NSString).pathExtension)?.conforms(to: .image) ?? false
    }
}

enum Attachments {
    static let stagingDir = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent(".mybot/attachments", isDirectory: true)
    static let maxStagedBytes = 50 * 1024 * 1024

    /// The heading the question carries its files under. The same words the
    /// email bridge uses, so the answer agent reads both alike; history
    /// parsing keys on it to show a reopened chat's files as chips again.
    static let heading = "Attached files (on the owner's Mac; open them by path — Read shows images):"

    // MARK: pasteboard

    /// What a paste or drop carries as attachments, or nil when it is text and
    /// should paste as text. Files (copied in Finder) come first; then an
    /// image with no text alongside it (a screenshot, Copy Image). An image
    /// that arrives WITH text — a spreadsheet range, a rich-text selection —
    /// is the text's picture, so the text wins.
    static func from(pasteboard pb: NSPasteboard) -> [ChatAttachment]? {
        let urls = (pb.readObjects(forClasses: [NSURL.self],
                                   options: [.urlReadingFileURLsOnly: true]) as? [URL]) ?? []
        if !urls.isEmpty { return urls.map { ChatAttachment(path: $0.path) } }
        guard pb.string(forType: .string) == nil else { return nil }
        if let png = pb.data(forType: .png) ?? pngData(pb.data(forType: .tiff)),
           let staged = stage(png, ext: "png") {
            return [staged]
        }
        return nil
    }

    /// Drag-and-drop: files by path, image bytes staged.
    static func load(_ providers: [NSItemProvider], completion: @escaping ([ChatAttachment]) -> Void) {
        let group = DispatchGroup()
        let lock = NSLock()
        var found: [(Int, ChatAttachment)] = []
        func add(_ index: Int, _ att: ChatAttachment?) {
            guard let att else { return }
            lock.lock(); found.append((index, att)); lock.unlock()
        }
        for (i, provider) in providers.enumerated() {
            group.enter()
            if provider.hasItemConformingToTypeIdentifier(UTType.fileURL.identifier) {
                _ = provider.loadObject(ofClass: URL.self) { url, _ in
                    add(i, url.map { ChatAttachment(path: $0.path) })
                    group.leave()
                }
            } else if provider.hasItemConformingToTypeIdentifier(UTType.image.identifier) {
                provider.loadDataRepresentation(forTypeIdentifier: UTType.image.identifier) { data, _ in
                    add(i, pngData(data).flatMap { stage($0, ext: "png") })
                    group.leave()
                }
            } else {
                group.leave()
            }
        }
        group.notify(queue: .main) { completion(found.sorted { $0.0 < $1.0 }.map(\.1)) }
    }

    /// The file picker (the paperclip button).
    @MainActor static func choose(completion: @escaping ([ChatAttachment]) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = true
        panel.canChooseDirectories = true
        panel.canChooseFiles = true
        panel.message = "Attach files for mybot to read"
        NSApp.activate(ignoringOtherApps: true)
        panel.begin { response in
            guard response == .OK else { return }
            completion(panel.urls.map { ChatAttachment(path: $0.path) })
        }
    }

    // MARK: staging

    private static func pngData(_ data: Data?) -> Data? {
        guard let data, let rep = NSBitmapImageRep(data: data) else { return nil }
        return rep.representation(using: .png, properties: [:])
    }

    /// Write pasted bytes to ~/.mybot/attachments (owner-only: 0700 folder,
    /// 0600 file — screenshots can hold anything).
    static func stage(_ data: Data, ext: String) -> ChatAttachment? {
        guard !data.isEmpty, data.count <= maxStagedBytes else { return nil }
        let fm = FileManager.default
        do {
            try fm.createDirectory(at: stagingDir, withIntermediateDirectories: true,
                                   attributes: [.posixPermissions: 0o700])
            let stamp = DateFormatter()
            stamp.dateFormat = "yyyyMMdd-HHmmss"
            let base = "pasted-\(stamp.string(from: Date()))"
            var url = stagingDir.appendingPathComponent("\(base).\(ext)")
            var n = 2
            while fm.fileExists(atPath: url.path) {
                url = stagingDir.appendingPathComponent("\(base)-\(n).\(ext)"); n += 1
            }
            guard fm.createFile(atPath: url.path, contents: data,
                                attributes: [.posixPermissions: 0o600]) else { return nil }
            return ChatAttachment(path: url.path)
        } catch {
            return nil
        }
    }

    // MARK: message text

    /// The question as sent: the typed text, then the files by path.
    static func compose(_ text: String, _ attachments: [ChatAttachment]) -> String {
        guard !attachments.isEmpty else { return text }
        let list = attachments.map { "- \($0.name): \($0.path)" }.joined(separator: "\n")
        let body = text.isEmpty ? "(See the attached files.)" : text
        return "\(body)\n\n\(heading)\n\(list)"
    }

    /// A stored question split back into typed text and files.
    static func split(_ message: String) -> (text: String, attachments: [ChatAttachment]) {
        guard let range = message.range(of: "\n\n\(heading)\n", options: .backwards) else {
            return (message, [])
        }
        var paths: [String] = []
        for line in message[range.upperBound...].split(separator: "\n") {
            guard line.hasPrefix("- "), let sep = line.range(of: ": /") else { return (message, []) }
            paths.append(String(line[line.index(before: sep.upperBound)...]))
        }
        var text = String(message[..<range.lowerBound])
        if text == "(See the attached files.)" { text = "" }
        return (text, paths.map { ChatAttachment(path: $0) })
    }
}

/// One attached file as a small chip: a thumbnail for an image, an icon
/// otherwise. Click opens it; the × (composer only) removes it.
struct AttachmentChip: View {
    let attachment: ChatAttachment
    var onRemove: (() -> Void)? = nil
    var onDark = false

    var body: some View {
        HStack(spacing: 5) {
            thumbnail.frame(width: 22, height: 22)
                .clipShape(RoundedRectangle(cornerRadius: 4, style: .continuous))
            Text(attachment.name).font(.system(size: 10.5)).lineLimit(1).truncationMode(.middle)
                .frame(maxWidth: 150, alignment: .leading)
            if let onRemove {
                Button(action: onRemove) {
                    Image(systemName: "xmark.circle.fill").font(.system(size: 10))
                }
                .buttonStyle(.plain).foregroundStyle(.secondary).help("Remove")
            }
        }
        .foregroundStyle(onDark ? Color.white : Color.primary)
        .padding(.leading, 3).padding(.trailing, 7).padding(.vertical, 3)
        .background(RoundedRectangle(cornerRadius: 6, style: .continuous)
            .fill(onDark ? Color.white.opacity(0.18) : Color.primary.opacity(0.07)))
        .contentShape(Rectangle())
        .onTapGesture { NSWorkspace.shared.open(URL(fileURLWithPath: attachment.path)) }
        .help(attachment.path)
    }

    @ViewBuilder private var thumbnail: some View {
        if attachment.isImage, let image = NSImage(contentsOfFile: attachment.path) {
            Image(nsImage: image).resizable().aspectRatio(contentMode: .fill)
        } else {
            Image(nsImage: NSWorkspace.shared.icon(forFile: attachment.path)).resizable()
        }
    }
}
