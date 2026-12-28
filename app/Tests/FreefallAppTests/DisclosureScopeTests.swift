import Foundation
import Testing
@testable import FreefallApp
@testable import FreefallClient
@testable import FreefallCore

/// The disclosure's scope widened: it now names the text and controls of the
/// app you ask Freefall to use, even when another window covers it. Consent
/// is keyed on that scope as well as the companies. Someone who accepted the
/// older text sees the disclosure exactly once more, and until they accept
/// it no covered-window text is sent (ClientSession.coveredTextAllowed reads
/// `consent.coversScope`). An acceptance of the current text is not asked again.
@MainActor
struct DisclosureScopeTests {
    final class Calls { var disclosures = 0 }

    func state(_ consent: Disclosure.Consent) -> (AppState, Calls) {
        let s = onboardingState()
        let calls = Calls()
        s.onboarded = true
        s.provider = "Local"
        s.model = "qwen3-vl:4b-instruct"
        s.consent = consent
        s.showDisclosure = { calls.disclosures += 1 }
        s.ensureBrain = { _, _ in }  // never answers: no brain, no session
        return (s, calls)
    }

    @Test func anOldAcceptanceIsAskedOnceAndSendsNoCoveredTextUntilAccepted() {
        // Stored before scopes existed: no disclosureScope key.
        let old = Disclosure.Consent.load(stored: [], legacyAccepted: false, legacyRecipients: { [] })
        let (s, calls) = state(old)
        #expect(s.disclosureAccepted, "the session still runs as before")
        #expect(s.consent.acceptedNarrowerScope && !s.consent.coversScope)
        s.connect()
        s.connect()
        s.connect()
        #expect(calls.disclosures == 1, "exactly one re-ask")
        #expect(!s.consent.coversScope, "no covered text before the answer")
        s.acceptDisclosure()
        #expect(s.consent.coversScope && !s.consent.acceptedNarrowerScope)
        #expect(s.defaults.integer(forKey: "disclosureScope") == Disclosure.consentScope, "stored for the next launch")
        s.connect()
        #expect(calls.disclosures == 1)
    }

    @Test func anAcceptanceOfTheCurrentTextIsNotAskedAgain() {
        var now = Disclosure.Consent()
        now.accept([])
        let (s, calls) = state(now)
        s.connect()
        s.connect()
        #expect(calls.disclosures == 0)
        #expect(s.consent.coversScope)
    }

    @Test func theSessionReadsTheScopeLive() {
        let session = ClientSession(config: SessionConfig())
        var consent = Disclosure.Consent.load(stored: [], legacyAccepted: false, legacyRecipients: { [] })
        session.coveredTextAllowed = { consent.coversScope }
        #expect(!session.coveredTextAllowed())
        consent.accept([])
        #expect(session.coveredTextAllowed(), "accepting takes effect without a reconnect")
    }
}
