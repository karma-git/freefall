import AppKit
import ApplicationServices
import Foundation
import Testing
@testable import FreefallClient
@testable import FreefallCore

/// Batched AX reads: one call per node, the same table as one read per
/// attribute, and a password field's name and value never asked for.
@Suite struct AXBatchTests {
    func point(_ x: CGFloat, _ y: CGFloat) -> CFTypeRef {
        var p = CGPoint(x: x, y: y)
        return AXValueCreate(.cgPoint, &p)!
    }

    func size(_ w: CGFloat, _ h: CGFloat) -> CFTypeRef {
        var s = CGSize(width: w, height: h)
        return AXValueCreate(.cgSize, &s)!
    }

    func axError(_ e: AXError) -> CFTypeRef {
        var e = e
        return AXValueCreate(.axError, &e)!
    }

    @Test func aBatchKeepsValuesInOrderAndErrorsAreNoValue() throws {
        let values: [AnyObject] = ["AXButton" as NSString, axError(.attributeUnsupported), NSNull(), NSNumber(value: 3)]
        let out = try #require(AXNode.batchValues(err: .success, values: values, count: 4))
        #expect(AXNode.text(out[0]) == "AXButton")
        #expect(out[1] == nil)  // the element has no such attribute
        #expect(out[2] == nil)
        #expect(AXNode.text(out[3]) == "3")
    }

    @Test func aBatchTheAppCannotCompleteIsUnreadNotRetriedOneByOne() throws {
        let out = try #require(AXNode.batchValues(err: .cannotComplete, values: nil, count: 3))
        #expect(out.count == 3 && out.allSatisfy { $0 == nil })
    }

    @Test func aFailedOrShortBatchFallsBackToOneReadPerAttribute() {
        #expect(AXNode.batchValues(err: .failure, values: nil, count: 2) == nil)
        #expect(AXNode.batchValues(err: .illegalArgument, values: nil, count: 2) == nil)
        #expect(AXNode.batchValues(err: .success, values: ["AXButton" as NSString], count: 2) == nil)
        #expect(AXNode.batchValues(err: .success, values: nil, count: 2) == nil)
    }

    @Test func theFirstReadNeverAsksForANameOrValue() {
        #expect(NodeRead.first == [kAXRoleAttribute, kAXSubroleAttribute, kAXPositionAttribute, kAXSizeAttribute])
        for listed in [false, true] {
            for walk in [false, true] {
                let names = NodeRead.second(listed: listed, walk: walk)
                #expect(names.contains(kAXValueAttribute) == listed)
                #expect(names.contains(kAXChildrenAttribute) == walk)
                #expect(names.starts(with: [kAXTitleAttribute, kAXDescriptionAttribute]))
            }
        }
    }

    @Test func aPasswordFieldIsKnownFromTheFirstRead() {
        let r = NodeRead(first: ["AXTextField" as NSString, "AXSecureTextField" as NSString, point(10, 20), size(200, 24)])
        #expect(r.isSecure)
        #expect(r.frame == CGRect(x: 10, y: 20, width: 200, height: 24))
        #expect(r.title.isEmpty && r.label.isEmpty && r.value == nil && r.children.isEmpty)
        let plain = NodeRead(first: ["AXTextField" as NSString, axError(.noValue), point(0, 0), size(1, 1)])
        #expect(!plain.isSecure && plain.subrole.isEmpty)
    }

    @Test func theSecondReadFillsWhatTheWalkUses() {
        var r = NodeRead(first: ["AXButton" as NSString, nil, point(1, 2), size(3, 4)])
        r.fill(second: ["Save" as NSString, "save it" as NSString, "save-button" as NSString, nil, "Saves" as NSString,
                        NSNumber(value: 1), [] as NSArray],
               listed: true, walk: true)
        #expect(r.title == "Save" && r.label == "save it" && r.identifier == "save-button")
        #expect(r.placeholder.isEmpty && r.help == "Saves" && r.value == "1" && r.children.isEmpty)
        var group = NodeRead(first: ["AXGroup" as NSString, nil, nil, nil])
        group.fill(second: ["Toolbar" as NSString, nil, [] as NSArray], listed: false, walk: true)
        #expect(group.title == "Toolbar" && group.value == nil && group.frame == nil)
    }

    @Test func aSnapshotFromOneBatchMatchesTheOldFields() throws {
        let snap = try #require(ElementReader.snapshot(
            values: ["AXButton" as NSString, point(5, 6), size(70, 20), "Send" as NSString, nil, nil, "send" as NSString,
                     kCFBooleanFalse],
            pid: 42))
        #expect(snap == ElementSnapshot(role: "AXButton", name: "Send\u{1F}\u{1F}\u{1F}send", frame: [5, 6, 70, 20], enabled: false, pid: 42))
        let enabled = try #require(ElementReader.snapshot(
            values: ["AXButton" as NSString, point(0, 0), size(1, 1), nil, nil, nil, nil, axError(.attributeUnsupported)], pid: 1))
        #expect(enabled.enabled)  // no AXEnabled: enabled, as before
        #expect(ElementReader.snapshot(values: [nil, point(0, 0), size(1, 1), nil, nil, nil, nil, nil], pid: 1) == nil)
        #expect(ElementReader.snapshot(values: ["AXButton" as NSString, nil, size(1, 1), nil, nil, nil, nil, nil], pid: 1) == nil)
    }
}
