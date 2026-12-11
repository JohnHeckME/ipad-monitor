import SwiftUI

@main
struct iPadMonitorApp: App {
    @StateObject private var server = FrameServer(port: 5050)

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
        }
    }
}
