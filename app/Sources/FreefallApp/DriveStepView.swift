import FreefallCore
import SwiftUI

/// The one-time Drive step (DriveDefault): shown before tasks start
/// to a user who never picked a mode and has not allowed Drive. Drive starts
/// only after "Use Drive", the user's own yes; there is no keyboard shortcut
/// for it. "Use Background instead" picks Background. Closing the window
/// keeps Background (AppState.driveStepClosed).
struct DriveStepView: View {
    @ObservedObject var state: AppState
    var done: () -> Void = {}

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: 10) {
                DropMark(size: 28)
                Text(DriveDefault.title).font(T.title).foregroundStyle(P.ink)
            }
            .padding(.bottom, 14)
            ForEach(DriveDefault.lines, id: \.self) { line in
                Text(line).font(T.body).foregroundStyle(P.ink)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.bottom, 6)
            }
            Text(DriveDefault.switchHint).font(T.callout).foregroundStyle(P.ink2)
                .padding(.top, 4).padding(.bottom, 16)
            HStack(spacing: 10) {
                Button(DriveDefault.useDrive) {
                    state.answerDriveStep(useDrive: true)
                    done()
                }
                .buttonStyle(PrimaryButton())
                .accessibilityIdentifier("freefall.drive-step.use-drive")
                Button(DriveDefault.useBackground) {
                    state.answerDriveStep(useDrive: false)
                    done()
                }
                .buttonStyle(LinkButton())
                .accessibilityIdentifier("freefall.drive-step.use-background")
            }
            Spacer(minLength: 0)
        }
        .padding(28)
        .frame(width: 500, height: 290, alignment: .topLeading)
        .background(P.surface)
    }
}
