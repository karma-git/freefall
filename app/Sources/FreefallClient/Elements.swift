import AppKit
import FreefallCore

/// Reads the target app's element table (`ax.elements`) with the same walk
/// `ax.query` uses (`AXSearch`), and re-reads one element before acting.
///
/// Privacy: only the app the capture is bound to (pid plus start time) is
/// read, never another app; password fields are listed by role and frame
/// only and nothing under them is read; elements whose top-left is not on the frame are skipped.
public enum ElementReader {
    /// Roles the model acts on directly (listed first).
    static let actionable: Set<String> = AXNode.textRoles.union(AXNode.pressRoles).union(["AXCell", "AXRow", "AXSecureTextField"])

    static let snapshotAttributes = [kAXRoleAttribute, kAXPositionAttribute, kAXSizeAttribute, kAXTitleAttribute,
                                     kAXDescriptionAttribute, "AXPlaceholderValue", kAXIdentifierAttribute, kAXEnabledAttribute]

    /// What an element is now, in one batched read (no value: typing into a
    /// field does not make it stale).
    public static func snapshot(_ n: AXNode) -> ElementSnapshot? {
        snapshot(values: n.attrs(snapshotAttributes), pid: n.pid)
    }

    static func snapshot(values v: [CFTypeRef?], pid: pid_t) -> ElementSnapshot? {
        let role = AXNode.text(v[0]) ?? ""
        guard !role.isEmpty, let f = AXNode.rect(position: v[1], size: v[2]) else { return nil }  // gone, or not on screen
        let name = (3...6).map { AXNode.text(v[$0]) ?? "" }.joined(separator: "\u{1F}")
        return ElementSnapshot(role: role, name: name, frame: [Double(f.minX), Double(f.minY), Double(f.width), Double(f.height)],
                               enabled: (v[7] as? Bool) ?? true, pid: pid)
    }

    /// The numbered table for one frame: actionable and enabled first, at most `limit`.
    /// `keep` drops elements before they are numbered (whole-screen tables:
    /// ScreenTableFilter).
    public static func table(of app: NSRunningApplication?, mapping: Mapping?, limit: Int = ElementOrdering.defaultLimit,
                             keep: ((ElementSnapshot, AXElementInfo) -> Bool)? = nil)
        -> (entries: [ElementEntry<AXNode>], truncated: Bool)
    {
        let (_, found) = AXSearch.collect(of: app, mapping: mapping, limit: limit * 3, maxNodes: 4000)
        let entries: [ElementEntry<AXNode>] = found.compactMap { node, info in
            guard let snap = snapshot(node) else { return nil }
            if let keep, !keep(snap, info) { return nil }
            return ElementEntry(info: info, actionable: actionable.contains(info.role), snapshot: snap, ref: node)
        }
        let (numbered, cut) = ElementOrdering.numbered(entries, limit: limit)
        return (numbered, cut || found.count >= limit * 3)
    }
}
