import SwiftUI
import UIKit

struct ScreenView: View {
    @ObservedObject var server: FrameServer

    var body: some View {
        ZStack {
            Color.black
            if server.image != nil {
                FrameView(server: server)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                VStack(spacing: 12) {
                    Image(systemName: "display.2").font(.system(size: 64))
                    Text("iPad Monitor").font(.title)
                    Text(server.status).foregroundStyle(.secondary)
                    Text("Plug into the PC and run sender.py").font(.footnote).foregroundStyle(.secondary)
                }
                .foregroundStyle(.white)
            }
        }
    }
}

/// UIKit image view: cheaper than SwiftUI Image for 30+ fps, and gives us raw touches.
struct FrameView: UIViewRepresentable {
    @ObservedObject var server: FrameServer

    func makeUIView(context: Context) -> TouchImageView {
        let v = TouchImageView()
        v.setContentHuggingPriority(.defaultLow, for: .horizontal)
        v.setContentHuggingPriority(.defaultLow, for: .vertical)
        v.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
        v.setContentCompressionResistancePriority(.defaultLow, for: .vertical)
        v.contentMode = .scaleAspectFit
        v.backgroundColor = .black
        v.isUserInteractionEnabled = true
        v.onTouch = { [weak server] phase, p in server?.sendTouch(phase: phase, x: Float(p.x), y: Float(p.y)) }
        return v
    }

    func updateUIView(_ v: TouchImageView, context: Context) { v.image = server.image }
}

final class TouchImageView: UIImageView {
    var onTouch: ((UInt8, CGPoint) -> Void)?

    // Without this, SwiftUI sizes the view to the image's pixel size (2360x1640 points,
    // twice the iPad's 1180x820-point screen), which shows the frame zoomed 2x and cropped.
    override var intrinsicContentSize: CGSize {
        CGSize(width: UIView.noIntrinsicMetric, height: UIView.noIntrinsicMetric)
    }

    /// Map a touch to 0...1 coordinates of the displayed (aspect-fit) image.
    private func normalized(_ t: UITouch) -> CGPoint? {
        guard let img = image, img.size.width > 0 else { return nil }
        let scale = min(bounds.width / img.size.width, bounds.height / img.size.height)
        let w = img.size.width * scale, h = img.size.height * scale
        let ox = (bounds.width - w) / 2, oy = (bounds.height - h) / 2
        let p = t.location(in: self)
        let x = (p.x - ox) / w, y = (p.y - oy) / h
        guard (0...1).contains(x), (0...1).contains(y) else { return nil }
        return CGPoint(x: x, y: y)
    }

    private func emit(_ phase: UInt8, _ touches: Set<UITouch>) {
        if let t = touches.first, let p = normalized(t) { onTouch?(phase, p) }
    }

    override func touchesBegan(_ t: Set<UITouch>, with e: UIEvent?) { emit(0, t) }
    override func touchesMoved(_ t: Set<UITouch>, with e: UIEvent?) { emit(1, t) }
    override func touchesEnded(_ t: Set<UITouch>, with e: UIEvent?) { emit(2, t) }
    override func touchesCancelled(_ t: Set<UITouch>, with e: UIEvent?) { emit(2, t) }
}
