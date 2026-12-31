import Foundation
@preconcurrency import MeetingKit

/// Speech recognition in Swift for dictation: Apple on this Mac and the cloud engines. live.py asks with `speech`
/// events and gets `speech N {…}` back. A file is one phrase for any of these engines; a stream is one phrase spoken
/// into Apple's recognizer while it lasts, with captions on the way.
@MainActor
final class SpeechBridge {
    var send: (String) -> Void = { _ in }
    private let language: () -> String
    private var streams: [Int: OpenStream] = [:]
    private var answering: [Int: Task<Void, Never>] = [:]

    private struct OpenStream {
        let speech: AppleSpeechStream
        let captions: AsyncStream<String>.Continuation
        let reader: Task<Void, Never>
    }

    init(language: @escaping () -> String) {
        self.language = language
    }

    func handle(_ event: EngineEvent) {
        guard let request = event.request else { return }
        switch event.op {
        case "file": transcribe(event.file, with: event.engine, for: request)
        case "open": open(request)
        case "audio":
            if let pcm = event.pcm.flatMap({ Data(base64Encoded: $0) }) { streams[request]?.speech.append(pcm16: pcm) }
        case "commit": commit(request)
        case "drop": drop(request)
        default: break
        }
    }

    /// Forgets every request: the engine restarted and waits for none of them.
    func reset() {
        for request in Set(streams.keys).union(answering.keys) { drop(request) }
    }

    private func transcribe(_ path: String?, with id: String?, for request: Int) {
        guard let path, let id else { return answer(request, "error", "Speech request \(request) has no file or engine") }
        let keys = Keychain.shared.values()
        guard let engine = EngineFactory.swiftEngine(id: id, key: { keys[$0] }) else {
            let key = EngineFactory.options.first { $0.id == id }?.key
            return answer(request, "error", key.map { "No \(ApiKey.named($0)?.name ?? $0) key" } ?? "\(id) does not run in Swift")
        }
        let options = TranscriptionOptions(languageHint: language(), diarize: false)
        answering[request] = Task {
            do {
                let heard = try await engine.transcribe(fileURL: URL(fileURLWithPath: path), options: options,
                                                        progress: { _ in })
                finish(request, "text", DiarizationMerger.joinWords(heard.words))
            } catch {
                finish(request, "error", error.localizedDescription)
            }
        }
    }

    private func open(_ request: Int) {
        drop(request)
        // Holds only the newest caption while the reader waits out its 100 ms: at most one caption every 100 ms,
        // always the latest words.
        let (captions, feed) = AsyncStream.makeStream(of: String.self, bufferingPolicy: .bufferingNewest(1))
        let speech = AppleSpeechStream(languageHint: language()) { feed.yield($0) }
        let reader = Task {
            for await caption in captions {
                guard !Task.isCancelled else { return }
                answer(request, "caption", caption)
                try? await Task.sleep(for: .milliseconds(100))
            }
        }
        streams[request] = OpenStream(speech: speech, captions: feed, reader: reader)
    }

    private func commit(_ request: Int) {
        guard let stream = streams.removeValue(forKey: request) else {
            return answer(request, "error", "Speech request \(request) has no open Apple stream")
        }
        stream.reader.cancel()
        stream.captions.finish()
        let speech = stream.speech
        answering[request] = Task {
            do {
                let text = try await withTaskCancellationHandler {
                    try await speech.finish()
                } onCancel: {
                    speech.cancel()
                }
                finish(request, "text", text)
            } catch {
                finish(request, "error", error.localizedDescription)
            }
        }
    }

    private func drop(_ request: Int) {
        if let stream = streams.removeValue(forKey: request) {
            stream.reader.cancel()
            stream.captions.finish()
            stream.speech.cancel()
        }
        answering.removeValue(forKey: request)?.cancel()
    }

    /// The answer of a file or a committed stream, unless the request was dropped meanwhile.
    private func finish(_ request: Int, _ kind: String, _ value: String) {
        guard !Task.isCancelled else { return }
        answering[request] = nil
        answer(request, kind, value)
    }

    private func answer(_ request: Int, _ kind: String, _ value: String) {
        send("speech \(request) {\"\(kind)\":\(jsonString(value))}")
    }
}
