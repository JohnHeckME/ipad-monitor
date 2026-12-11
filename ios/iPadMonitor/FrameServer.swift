import Foundation
import Network
import UIKit

/// Listens on a TCP port. The PC reaches it over the USB cable through usbmux
/// (or over Wi-Fi for testing). Wire format: 1 byte type | 4 byte big-endian length | payload.
final class FrameServer: ObservableObject {
    static let msgFrame: UInt8 = 1
    static let msgTouch: UInt8 = 2
    static let msgAck: UInt8 = 3     // "done with a frame": PC sends the next one (keeps latency low)
    static let msgHello: UInt8 = 4   // tells the PC this app speaks the ack protocol

    @Published var image: UIImage?
    @Published var status = "Waiting for PC…"

    private let port: NWEndpoint.Port
    private var listener: NWListener?
    private var connection: NWConnection?
    private let queue = DispatchQueue(label: "frame-server")
    private let decodeQueue = DispatchQueue(label: "frame-decode")
    private var decoding = false

    init(port: UInt16) { self.port = NWEndpoint.Port(rawValue: port)! }

    func start() {
        guard listener == nil else { return }
        do {
            let params = NWParameters.tcp
            params.allowLocalEndpointReuse = true
            let l = try NWListener(using: params, on: port)
            l.newConnectionHandler = { [weak self] conn in self?.accept(conn) }
            l.stateUpdateHandler = { [weak self] state in
                if case .failed(let err) = state { self?.setStatus("Listener failed: \(err)") }
            }
            l.start(queue: queue)
            listener = l
            setStatus("Waiting for PC on port \(port.rawValue)…")
        } catch {
            setStatus("Could not listen: \(error)")
        }
    }

    private func accept(_ conn: NWConnection) {
        connection?.cancel()          // one PC at a time; newest wins
        connection = conn
        conn.stateUpdateHandler = { [weak self] state in
            switch state {
            case .ready:
                self?.setStatus("Connected")
                conn.send(content: Data([Self.msgHello, 0, 0, 0, 1, 1]), completion: .idempotent)
            case .failed, .cancelled:
                self?.setStatus("Waiting for PC…")
                DispatchQueue.main.async { self?.image = nil }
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
            if kind == Self.msgFrame { self.show(data) }
            self.readHeader(conn)
        }
    }

    /// Decode off the main thread; drop frames if the decoder is still busy so latency stays low.
    private func show(_ jpeg: Data) {
        if decoding { sendAck(); return }
        decoding = true
        decodeQueue.async { [weak self] in
            let img = UIImage(data: jpeg)?.preparingForDisplay()
            DispatchQueue.main.async {
                self?.image = img
                self?.queue.async { self?.decoding = false; self?.sendAck() }
            }
        }
    }

    private func sendAck() {
        connection?.send(content: Data([Self.msgAck, 0, 0, 0, 0]), completion: .idempotent)
    }

    /// Send a touch back to the PC. x, y are 0...1 of the streamed screen.
    func sendTouch(phase: UInt8, x: Float, y: Float) {
        guard let conn = connection else { return }
        var msg = Data([Self.msgTouch, 0, 0, 0, 9, phase])
        for v in [x, y] { withUnsafeBytes(of: v.bitPattern.bigEndian) { msg.append(contentsOf: $0) } }
        conn.send(content: msg, completion: .idempotent)
    }

    private func setStatus(_ s: String) { DispatchQueue.main.async { self.status = s } }
}
