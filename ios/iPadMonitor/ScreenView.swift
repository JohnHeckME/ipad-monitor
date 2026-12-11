import AVFoundation
import SwiftUI
import UIKit

struct ScreenView: View {
    @ObservedObject var server: FrameServer

    var body: some View {
        ZStack {
            Color.black
            switch server.mode {
            case .h264:
                VideoView(server: server)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            case .jpeg where server.image != nil:
                FrameView(server: server)
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            default:
                VStack(spacing: 12) {
                    Image(systemName: "display.2").font(.system(size: 64))
                    Text("iPad Monitor").font(.title)
                    Text(server.status).foregroundStyle(.secondary)
                    Text("Plug into the PC and run the sender").font(.footnote).foregroundStyle(.secondary)
                }
                .foregroundStyle(.white)
            }
        }
    }
}

// MARK: - Touch handling shared by both views

/// Maps touches to 0...1 coordinates of content shown aspect-fit in `bounds`.
protocol AspectFitTouchSource: UIView {
    var contentPixelSize: CGSize { get }
    var onTouch: ((UInt8, CGPoint) -> Void)? { get }
}

extension AspectFitTouchSource {
    func normalized(_ t: UITouch) -> CGPoint? {
        let size = contentPixelSize
        guard size.width > 0, size.height > 0 else { return nil }
        let scale = min(bounds.width / size.width, bounds.height / size.height)
        let w = size.width * scale, h = size.height * scale
        let ox = (bounds.width - w) / 2, oy = (bounds.height - h) / 2
        let p = t.location(in: self)
        let x = (p.x - ox) / w, y = (p.y - oy) / h
        guard (0...1).contains(x), (0...1).contains(y) else { return nil }
        return CGPoint(x: x, y: y)
    }

    func emit(_ phase: UInt8, _ touches: Set<UITouch>) {
        if let t = touches.first, let p = normalized(t) { onTouch?(phase, p) }
    }
}

private func lowPriorityLayout(_ v: UIView) {
    v.setContentHuggingPriority(.defaultLow, for: .horizontal)
    v.setContentHuggingPriority(.defaultLow, for: .vertical)
    v.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
    v.setContentCompressionResistancePriority(.defaultLow, for: .vertical)
}

// MARK: - H.264 (hardware decoded)

struct VideoView: UIViewRepresentable {
    @ObservedObject var server: FrameServer

    func makeUIView(context: Context) -> VideoLayerView {
        let v = VideoLayerView(videoLayer: server.videoLayer)
        lowPriorityLayout(v)
        v.onTouch = { [weak server] phase, p in server?.sendTouch(phase: phase, x: Float(p.x), y: Float(p.y)) }
        return v
    }

    func updateUIView(_ v: VideoLayerView, context: Context) { v.contentPixelSize = server.videoSize }
}

final class VideoLayerView: UIView, AspectFitTouchSource {
    var onTouch: ((UInt8, CGPoint) -> Void)?
    var contentPixelSize: CGSize = .zero
    private let videoLayer: AVSampleBufferDisplayLayer

    init(videoLayer: AVSampleBufferDisplayLayer) {
        self.videoLayer = videoLayer
        super.init(frame: .zero)
        backgroundColor = .black
        isMultipleTouchEnabled = false
        videoLayer.removeFromSuperlayer()
        layer.addSublayer(videoLayer)
    }

    required init?(coder: NSCoder) { fatalError("not used") }

    override var intrinsicContentSize: CGSize {
        CGSize(width: UIView.noIntrinsicMetric, height: UIView.noIntrinsicMetric)
    }

    override func layoutSubviews() {
        super.layoutSubviews()
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        videoLayer.frame = bounds
        CATransaction.commit()
    }

    override func touchesBegan(_ t: Set<UITouch>, with e: UIEvent?) { emit(0, t) }
    override func touchesMoved(_ t: Set<UITouch>, with e: UIEvent?) { emit(1, t) }
    override func touchesEnded(_ t: Set<UITouch>, with e: UIEvent?) { emit(2, t) }
    override func touchesCancelled(_ t: Set<UITouch>, with e: UIEvent?) { emit(2, t) }
}

// MARK: - JPEG fallback

/// UIKit image view: cheaper than SwiftUI Image for 30+ fps, and gives us raw touches.
struct FrameView: UIViewRepresentable {
    @ObservedObject var server: FrameServer

    func makeUIView(context: Context) -> TouchImageView {
        let v = TouchImageView()
        lowPriorityLayout(v)
        v.contentMode = .scaleAspectFit
        v.backgroundColor = .black
        v.isUserInteractionEnabled = true
        v.onTouch = { [weak server] phase, p in server?.sendTouch(phase: phase, x: Float(p.x), y: Float(p.y)) }
        return v
    }

    func updateUIView(_ v: TouchImageView, context: Context) { v.image = server.image }
}

final class TouchImageView: UIImageView, AspectFitTouchSource {
    var onTouch: ((UInt8, CGPoint) -> Void)?
    var contentPixelSize: CGSize { image?.size ?? .zero }

    // Without this, SwiftUI sizes the view to the image's pixel size (2360x1640 points,
    // twice the iPad's 1180x820-point screen), which shows the frame zoomed 2x and cropped.
    override var intrinsicContentSize: CGSize {
        CGSize(width: UIView.noIntrinsicMetric, height: UIView.noIntrinsicMetric)
    }

    override func touchesBegan(_ t: Set<UITouch>, with e: UIEvent?) { emit(0, t) }
    override func touchesMoved(_ t: Set<UITouch>, with e: UIEvent?) { emit(1, t) }
    override func touchesEnded(_ t: Set<UITouch>, with e: UIEvent?) { emit(2, t) }
    override func touchesCancelled(_ t: Set<UITouch>, with e: UIEvent?) { emit(2, t) }
}
