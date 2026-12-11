import SwiftUI

@main
struct iPadMonitorApp: App {
    @StateObject private var server = FrameServer(port: 5050)
    @Environment(\.scenePhase) private var scenePhase

    var body: some Scene {
        WindowGroup {
            ScreenView(server: server)
                .ignoresSafeArea()
                .statusBarHidden(true)
                .persistentSystemOverlays(.hidden)
                .onAppear {
                    UIApplication.shared.isIdleTimerDisabled = true  // keep the screen on
                    server.start()
                }
                .onChange(of: scenePhase) { phase in
                    // Lock / home button: close the link cleanly. Back: listen again,
                    // and the PC sender reconnects on its own within a second or two.
                    switch phase {
                    case .active: server.start()
                    case .background: server.stop()
                    default: break
                    }
                }
        }
    }
}
