import AVFoundation
import CoreMedia
import Foundation
import Network
import UIKit

/// Listens on a TCP port. The PC reaches it over the USB cable through usbmux
/// (or over Wi-Fi for testing). Wire format: 1 byte type | 4 byte big-endian length | payload.
///
/// Two video formats:
///  - H.264 (type 5): decoded in hardware by AVSampleBufferDisplayLayer (VideoToolbox). 60 fps.
///  - JPEG (type 1): fallback for older PC senders.
final class FrameServer: ObservableObject {
    static let msgFrame: UInt8 = 1
    static let msgTouch: UInt8 = 2
    static let msgAck: UInt8 = 3       // "done with a frame": PC sends the next one (keeps latency low)
    static let msgHello: UInt8 = 4     // payload = protocol version; 2 means "I can decode H.264"
    static let msgH264: UInt8 = 5
    static let msgKeyframe: UInt8 = 6  // "decoder lost sync, send a keyframe"
    static let msgPen: UInt8 = 7       // Apple Pencil: phase, x, y, pressure 0...1, tiltX, tiltY (degrees)
    static let msgFinger: UInt8 = 9    // one of several fingers: id 0...4, phase, x, y
    static let msgHeartbeat: UInt8 = 8 // iPad -> PC once a second, so the PC can spot a dead link
    // 2 = H.264, 3 = heartbeats (PC may then drop the link after a few silent seconds)
    static let protocolVersion: UInt8 = 3

    enum Mode { case waiting, jpeg, h264 }

    @Published var image: UIImage?
    @Published var mode: Mode = .waiting
    @Published var videoSize: CGSize = .zero
    @Published var status = "Waiting for PC…"

    /// The layer the H.264 frames are decoded into. VideoView hosts it.
    let videoLayer: AVSampleBufferDisplayLayer = {
        let l = AVSampleBufferDisplayLayer()
        l.videoGravity = .resizeAspect
        l.backgroundColor = UIColor.black.cgColor
        return l
    }()

    private let port: NWEndpoint.Port
    private var listener: NWListener?
    private var connection: NWConnection?
    private let queue = DispatchQueue(label: "frame-server")
    private let decodeQueue = DispatchQueue(label: "frame-decode")
    private var decoding = false

    // H.264 state (only touched on `queue`)
    private var sps: Data?
    private var pps: Data?
    private var formatDescription: CMVideoFormatDescription?
    private var waitingForKeyframe = true

    init(port: UInt16) { self.port = NWEndpoint.Port(rawValue: port)! }

    private var heartbeat: DispatchSourceTimer?
    private var running = false

    /// Start (or restart) listening. Safe to call repeatedly, e.g. every time the app comes back.
    func start() {
        queue.async { self.running = true; self.startListener() }
    }

    /// Called when the app goes to the background or the iPad locks: close the link cleanly
    /// so the PC notices at once and keeps retrying until we're back.
    func stop() {
        queue.async {
            self.running = false
            self.heartbeat?.cancel()
            self.heartbeat = nil
            self.connection?.cancel()
            self.connection = nil
            self.listener?.cancel()
            self.listener = nil
            self.setStatus("Paused")
        }
    }

    private func startListener() {
        guard running, listener == nil else { return }
        do {
            let params = NWParameters.tcp
            params.allowLocalEndpointReuse = true
            let l = try NWListener(using: params, on: port)
            l.newConnectionHandler = { [weak self] conn in self?.accept(conn) }
            l.stateUpdateHandler = { [weak self] state in
                guard let self else { return }
                if case .failed(let err) = state {
                    // e.g. the port was taken back while we were suspended: try again shortly.
                    self.setStatus("Listener failed (\(err)), retrying…")
                    l.cancel()
                    if self.listener === l { self.listener = nil }
                    self.queue.asyncAfter(deadline: .now() + 1) { self.startListener() }
                }
            }
            l.start(queue: queue)
            listener = l
            setStatus("Waiting for PC…")
        } catch {
            setStatus("Could not listen (\(error)), retrying…")
            queue.asyncAfter(deadline: .now() + 1) { self.startListener() }
        }
        startHeartbeat()
    }

    private func startHeartbeat() {
        guard heartbeat == nil else { return }
        let t = DispatchSource.makeTimerSource(queue: queue)
        t.schedule(deadline: .now() + 1, repeating: 1)
        t.setEventHandler { [weak self] in
            guard let self, let c = self.connection, c.state == .ready else { return }
            self.send(Self.msgHeartbeat)
        }
        t.resume()
        heartbeat = t
    }

    // MARK: - Connection

    private func accept(_ conn: NWConnection) {
        connection?.cancel()          // one PC at a time; newest wins
        connection = conn
        resetVideo()
        conn.stateUpdateHandler = { [weak self] state in
            switch state {
            case .ready:
                self?.setStatus("Connected")
                conn.send(content: Data([Self.msgHello, 0, 0, 0, 1, Self.protocolVersion]),
                          completion: .idempotent)
            case .failed, .cancelled:
                // Ignore the old link being closed because a newer one replaced it.
                guard let self, self.connection === conn || self.connection == nil else { return }
                if self.connection === conn { self.connection = nil }
                if self.running { self.setStatus("Reconnecting…") }
                DispatchQueue.main.async { [weak self] in
                    self?.image = nil
                    self?.mode = .waiting
                }
            default: break
            }
        }
        conn.start(queue: queue)
        readHeader(conn)
    }

    private func readHeader(_ conn: NWConnection) {
        conn.receive(minimumIncompleteLength: 5, maximumLength: 5) { [weak self] data, _, done, err in
            guard let self, let data, data.count == 5, err == nil else { conn.cancel(); return }
            let kind = data[data.startIndex]
            let len = data.dropFirst().reduce(0) { ($0 << 8) | Int($1) }
            guard len > 0, len < 64 << 20 else { conn.cancel(); return }
            self.readBody(conn, kind: kind, length: len)
            if done { conn.cancel() }
        }
    }

    private func readBody(_ conn: NWConnection, kind: UInt8, length: Int) {
        conn.receive(minimumIncompleteLength: length, maximumLength: length) { [weak self] data, _, _, err in
            guard let self, let data, data.count == length, err == nil else { conn.cancel(); return }
            switch kind {
            case Self.msgFrame: self.showJPEG(data)
            case Self.msgH264: self.showH264(data)
            default: break
            }
            self.readHeader(conn)
        }
    }

    private func send(_ kind: UInt8, _ payload: Data = Data()) {
        var msg = Data([kind])
        withUnsafeBytes(of: UInt32(payload.count).bigEndian) { msg.append(contentsOf: $0) }
        msg.append(payload)
        connection?.send(content: msg, completion: .idempotent)
    }

    private func sendAck() { send(Self.msgAck) }

    /// Send a touch back to the PC. The point is 0...1 of the streamed screen.
    /// Fingers go as msgFinger with their id (several at once, for pinch zoom);
    /// Pencil touches carry pressure and tilt and go as msgPen.
    func sendTouch(finger: UInt8?, phase: UInt8, point: CGPoint, pen: PenSample?) {
        var values = [Float(point.x), Float(point.y)]
        if let pen { values += [pen.pressure, pen.tiltX, pen.tiltY] }
        queue.async {
            var p = finger.map { Data([$0, phase]) } ?? Data([phase])
            for v in values { withUnsafeBytes(of: v.bitPattern.bigEndian) { p.append(contentsOf: $0) } }
            self.send(finger != nil ? Self.msgFinger : (pen == nil ? Self.msgTouch : Self.msgPen), p)
        }
    }

    // MARK: - JPEG

    /// Decode off the main thread; drop frames if the decoder is still busy so latency stays low.
    private func showJPEG(_ jpeg: Data) {
        if decoding { sendAck(); return }
        decoding = true
        decodeQueue.async { [weak self] in
            let img = UIImage(data: jpeg)?.preparingForDisplay()
            DispatchQueue.main.async {
                self?.mode = .jpeg
                self?.image = img
                self?.queue.async { self?.decoding = false; self?.sendAck() }
            }
        }
    }

    // MARK: - H.264

    private func resetVideo() {
        sps = nil
        pps = nil
        formatDescription = nil
        waitingForKeyframe = true
        DispatchQueue.main.async { self.videoLayer.flushAndRemoveImage() }
    }

    /// Split an Annex B buffer (00 00 01 / 00 00 00 01 start codes) into NAL units.
    private static func nalUnits(_ data: Data) -> [Data] {
        var starts: [(nal: Int, code: Int)] = []
        data.withUnsafeBytes { (raw: UnsafeRawBufferPointer) in
            let b = raw.bindMemory(to: UInt8.self)
            let n = b.count
            var i = 0
            while i + 3 <= n {
                if b[i] == 0 && b[i + 1] == 0 {
                    if b[i + 2] == 1 { starts.append((i + 3, 3)); i += 3; continue }
                    if i + 4 <= n && b[i + 2] == 0 && b[i + 3] == 1 { starts.append((i + 4, 4)); i += 4; continue }
                }
                i += 1
            }
        }
        var out: [Data] = []
        let base = data.startIndex
        for (k, s) in starts.enumerated() {
            let end = k + 1 < starts.count ? starts[k + 1].nal - starts[k + 1].code : data.count
            if end > s.nal { out.append(data.subdata(in: (base + s.nal)..<(base + end))) }
        }
        return out
    }

    private func showH264(_ accessUnit: Data) {
        var slices: [Data] = []
        var hasIDR = false
        for nal in Self.nalUnits(accessUnit) {
            guard let first = nal.first else { continue }
            switch first & 0x1F {
            case 7: sps = nal
            case 8: pps = nal
            case 9: continue          // access unit delimiter: not needed
            case 5: hasIDR = true; slices.append(nal)
            default: slices.append(nal)
            }
        }
        if hasIDR, let sps, let pps { makeFormatDescription(sps: sps, pps: pps) }

        guard let fd = formatDescription, !slices.isEmpty, !(waitingForKeyframe && !hasIDR) else {
            sendAck()
            return
        }
        waitingForKeyframe = false

        guard let sample = Self.sampleBuffer(slices, format: fd) else { sendAck(); return }
        DispatchQueue.main.async {
            let layer = self.videoLayer
            if layer.status == .failed {
                layer.flush()
                self.queue.async {
                    self.waitingForKeyframe = true
                    self.send(Self.msgKeyframe)
                    self.sendAck()
                }
                return
            }
            if self.mode != .h264 { self.mode = .h264 }
            layer.enqueue(sample)
            self.queue.async { self.sendAck() }
        }
    }

    private func makeFormatDescription(sps: Data, pps: Data) {
        let s = [UInt8](sps), p = [UInt8](pps)
        var fd: CMFormatDescription?
        let status = s.withUnsafeBufferPointer { sp in
            p.withUnsafeBufferPointer { pp in
                let pointers: [UnsafePointer<UInt8>] = [sp.baseAddress!, pp.baseAddress!]
                let sizes: [Int] = [s.count, p.count]
                return CMVideoFormatDescriptionCreateFromH264ParameterSets(
                    allocator: kCFAllocatorDefault, parameterSetCount: 2,
                    parameterSetPointers: pointers, parameterSetSizes: sizes,
                    nalUnitHeaderLength: 4, formatDescriptionOut: &fd)
            }
        }
        guard status == noErr, let fd else { return }
        if let old = formatDescription, CMFormatDescriptionEqual(old, otherFormatDescription: fd) { return }
        formatDescription = fd
        let dims = CMVideoFormatDescriptionGetDimensions(fd)
        DispatchQueue.main.async {
            self.videoSize = CGSize(width: CGFloat(dims.width), height: CGFloat(dims.height))
        }
    }

    /// Annex B slices -> one AVCC (4-byte length prefixed) sample, shown as soon as decoded.
    private static func sampleBuffer(_ nals: [Data], format: CMFormatDescription) -> CMSampleBuffer? {
        var avcc = Data()
        for nal in nals {
            withUnsafeBytes(of: UInt32(nal.count).bigEndian) { avcc.append(contentsOf: $0) }
            avcc.append(nal)
        }
        let count = avcc.count
        var block: CMBlockBuffer?
        guard CMBlockBufferCreateWithMemoryBlock(
            allocator: kCFAllocatorDefault, memoryBlock: nil, blockLength: count,
            blockAllocator: kCFAllocatorDefault, customBlockSource: nil, offsetToData: 0,
            dataLength: count, flags: 0, blockBufferOut: &block) == kCMBlockBufferNoErr,
              let block else { return nil }
        let copied = avcc.withUnsafeBytes { raw in
            CMBlockBufferReplaceDataBytes(with: raw.baseAddress!, blockBuffer: block,
                                          offsetIntoDestination: 0, dataLength: count)
        }
        guard copied == kCMBlockBufferNoErr else { return nil }

        var sample: CMSampleBuffer?
        var size = count
        guard CMSampleBufferCreateReady(
            allocator: kCFAllocatorDefault, dataBuffer: block, formatDescription: format,
            sampleCount: 1, sampleTimingEntryCount: 0, sampleTimingArray: nil,
            sampleSizeEntryCount: 1, sampleSizeArray: &size, sampleBufferOut: &sample) == noErr,
              let sample else { return nil }

        if let attachments = CMSampleBufferGetSampleAttachmentsArray(sample, createIfNecessary: true),
           CFArrayGetCount(attachments) > 0 {
            let dict = unsafeBitCast(CFArrayGetValueAtIndex(attachments, 0), to: CFMutableDictionary.self)
            CFDictionarySetValue(dict,
                                 Unmanaged.passUnretained(kCMSampleAttachmentKey_DisplayImmediately).toOpaque(),
                                 Unmanaged.passUnretained(kCFBooleanTrue).toOpaque())
        }
        return sample
    }

    private func setStatus(_ s: String) { DispatchQueue.main.async { self.status = s } }
}
