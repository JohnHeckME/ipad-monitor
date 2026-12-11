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

/// A touch for the PC. x, y are 0...1 of the streamed screen. For the Apple Pencil,
/// `pen` carries pressure (0...1) and tilt in degrees (Windows convention: +x tilts the
/// top of the pen right, +y tilts it toward the user).
struct PenSample { var pressure: Float; var tiltX: Float; var tiltY: Float }
/// `finger` is 0...4 for fingers (several at once, for pinch zoom) and nil for the Pencil.
typealias TouchHandler = (_ finger: UInt8?, _ phase: UInt8, _ point: CGPoint, _ pen: PenSample?) -> Void

/// Maps touches to 0...1 coordinates of content shown aspect-fit in `bounds`.
protocol AspectFitTouchSource: UIView {
    var contentPixelSize: CGSize { get }
    var onTouch: TouchHandler? { get }
    var tracker: TouchTracker { get }
}

/// Follows up to five fingers and one Pencil. Fingers go to the PC as multi-touch
/// (so two fingers pinch to zoom), the Pencil as a pen.
final class TouchTracker {
    static let maxFingers = 5
    private var fingers: [UITouch: UInt8] = [:]
    private var pencil: UITouch?

    private func isTracked(_ t: UITouch) -> Bool { t === pencil || fingers[t] != nil }
    private func freeFingerID() -> UInt8? {
        let used = Set(fingers.values)
        return (0..<UInt8(Self.maxFingers)).first { !used.contains($0) }
    }

    func began(_ touches: Set<UITouch>, in v: AspectFitTouchSource) {
        for t in touches {
            if t.type == .pencil {
                guard pencil == nil, let p = normalized(t, in: v, clamp: false) else { continue }
                pencil = t
                v.onTouch?(nil, 0, p, pen(t, in: v))
            } else {
                guard let id = freeFingerID(), let p = normalized(t, in: v, clamp: false) else { continue }
                fingers[t] = id
                v.onTouch?(id, 0, p, nil)
            }
        }
    }

    func moved(_ touches: Set<UITouch>, with event: UIEvent?, in v: AspectFitTouchSource) {
        for t in touches where isTracked(t) {
            // Coalesced touches: the Pencil reports up to 240 Hz, the screen only 60/120.
            // Sending every sample gives smooth curves instead of polygons.
            let samples = event?.coalescedTouches(for: t) ?? [t]
            for s in samples.isEmpty ? [t] : samples {
                guard let p = normalized(s, in: v, clamp: true) else { continue }
                v.onTouch?(fingers[t], 1, p, t === pencil ? pen(s, in: v) : nil)
            }
        }
    }

    func ended(_ touches: Set<UITouch>, in v: AspectFitTouchSource) {
        for t in touches where isTracked(t) {
            let isPencil = t === pencil
            if let p = normalized(t, in: v, clamp: true) {
                v.onTouch?(fingers[t], 2, p, isPencil ? PenSample(pressure: 0, tiltX: 0, tiltY: 0) : nil)
            }
            if isPencil { pencil = nil } else { fingers[t] = nil }
        }
    }

    private func normalized(_ t: UITouch, in v: AspectFitTouchSource, clamp: Bool) -> CGPoint? {
        let size = v.contentPixelSize
        guard size.width > 0, size.height > 0 else { return nil }
        let b = v.bounds
        let scale = min(b.width / size.width, b.height / size.height)
        let w = size.width * scale, h = size.height * scale
        let ox = (b.width - w) / 2, oy = (b.height - h) / 2
        let p = t.preciseLocation(in: v)
        var x = (p.x - ox) / w, y = (p.y - oy) / h
        if clamp {
            x = min(max(x, 0), 1); y = min(max(y, 0), 1)
        } else if !(0...1).contains(x) || !(0...1).contains(y) {
            return nil
        }
        return CGPoint(x: x, y: y)
    }

    private func pen(_ t: UITouch, in v: UIView) -> PenSample {
        let maxForce = t.maximumPossibleForce > 0 ? t.maximumPossibleForce : 1
        let pressure = Float(min(max(t.force / maxForce, 0), 1))
        // altitude: 90° = upright, 0° = flat. Azimuth: direction the pen points, in view space.
        let tilt = min(Double.pi / 2 - Double(t.altitudeAngle), 1.4)   // cap near-flat at ~80°
        let az = Double(t.azimuthAngle(in: v))
        let tx = atan(tan(tilt) * cos(az)) * 180 / .pi
        let ty = atan(tan(tilt) * sin(az)) * 180 / .pi
        return PenSample(pressure: pressure, tiltX: Float(tx), tiltY: Float(ty))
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
        v.onTouch = { [weak server] finger, phase, p, pen in
            server?.sendTouch(finger: finger, phase: phase, point: p, pen: pen)
        }
        return v
    }

    func updateUIView(_ v: VideoLayerView, context: Context) { v.contentPixelSize = server.videoSize }
}

final class VideoLayerView: UIView, AspectFitTouchSource {
    var onTouch: TouchHandler?
    let tracker = TouchTracker()
    var contentPixelSize: CGSize = .zero
    private let videoLayer: AVSampleBufferDisplayLayer

    init(videoLayer: AVSampleBufferDisplayLayer) {
        self.videoLayer = videoLayer
        super.init(frame: .zero)
        backgroundColor = .black
        isMultipleTouchEnabled = true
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

    override func touchesBegan(_ t: Set<UITouch>, with e: UIEvent?) { tracker.began(t, in: self) }
    override func touchesMoved(_ t: Set<UITouch>, with e: UIEvent?) { tracker.moved(t, with: e, in: self) }
    override func touchesEnded(_ t: Set<UITouch>, with e: UIEvent?) { tracker.ended(t, in: self) }
    override func touchesCancelled(_ t: Set<UITouch>, with e: UIEvent?) { tracker.ended(t, in: self) }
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
        v.isMultipleTouchEnabled = true
        v.onTouch = { [weak server] finger, phase, p, pen in
            server?.sendTouch(finger: finger, phase: phase, point: p, pen: pen)
        }
        return v
    }

    func updateUIView(_ v: TouchImageView, context: Context) { v.image = server.image }
}

final class TouchImageView: UIImageView, AspectFitTouchSource {
    var onTouch: TouchHandler?
    let tracker = TouchTracker()
    var contentPixelSize: CGSize { image?.size ?? .zero }

    // Without this, SwiftUI sizes the view to the image's pixel size (2360x1640 points,
    // twice the iPad's 1180x820-point screen), which shows the frame zoomed 2x and cropped.
    override var intrinsicContentSize: CGSize {
        CGSize(width: UIView.noIntrinsicMetric, height: UIView.noIntrinsicMetric)
    }

    override func touchesBegan(_ t: Set<UITouch>, with e: UIEvent?) { tracker.began(t, in: self) }
    override func touchesMoved(_ t: Set<UITouch>, with e: UIEvent?) { tracker.moved(t, with: e, in: self) }
    override func touchesEnded(_ t: Set<UITouch>, with e: UIEvent?) { tracker.ended(t, in: self) }
    override func touchesCancelled(_ t: Set<UITouch>, with e: UIEvent?) { tracker.ended(t, in: self) }
}
