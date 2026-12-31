import Foundation
import AVFoundation
import Speech

/// One dictated phrase through on-device speech: audio as it arrives, a caption on every result, the final text at
/// the end.
public final class AppleSpeechStream: @unchecked Sendable {
    private let format = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16_000, channels: 1, interleaved: true)!
    private let input: AsyncStream<AVAudioPCMBuffer>.Continuation
    private let task: Task<String, Error>

    public init(languageHint: String, onCaption: @escaping @Sendable (String) -> Void) {
        let (buffers, input) = AsyncStream.makeStream(of: AVAudioPCMBuffer.self)
        self.input = input
        task = Task {
            guard SpeechTranscriber.isAvailable else {
                throw AudioError("On-device speech recognition isn't available on this Mac.")
            }
            let locale = try await SpeechAnalyzerEngine.bestLocale(for: languageHint)
            let phrase = Phrase(onCaption: onCaption)
            let options = SpeechAnalyzer.Options(priority: .userInitiated, modelRetention: .lingering)
            try await LiveStreamTranscriber.analyze(buffers, locale: locale, options: options) {
                phrase.apply(String($0.text.characters), isFinal: $0.isFinal)
            }
            return phrase.text
        }
    }

    deinit {
        cancel()
    }

    /// 16 kHz mono 16-bit little-endian samples.
    public func append(pcm16: Data) {
        let frames = pcm16.count / MemoryLayout<Int16>.size
        guard frames > 0,
              let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frames)),
              let samples = buffer.int16ChannelData?[0] else { return }
        _ = pcm16.copyBytes(to: UnsafeMutableBufferPointer(start: samples, count: frames))
        buffer.frameLength = AVAudioFrameCount(frames)
        input.yield(buffer)
    }

    /// Finalizes the phrase once all its audio is in; the phrase's final text.
    public func finish() async throws -> String {
        input.finish()
        return try await task.value
    }

    public func cancel() {
        task.cancel()
        input.finish()
    }

    /// Installs the on-device speech assets for the language, ahead of the first phrase.
    public static func prepare(languageHint: String) async throws {
        guard SpeechTranscriber.isAvailable else {
            throw AudioError("On-device speech recognition isn't available on this Mac.")
        }
        let locale = try await SpeechAnalyzerEngine.bestLocale(for: languageHint)
        let probe = SpeechTranscriber(locale: locale, preset: .progressiveTranscription)
        if let request = try await AssetInventory.assetInstallationRequest(supporting: [probe]) {
            try await request.downloadAndInstall()
        }
    }
}

/// The phrase so far: finalized results, then the newest volatile one.
private final class Phrase: @unchecked Sendable {
    private let onCaption: @Sendable (String) -> Void
    private let lock = NSLock()
    private var finals: [String] = []
    private var volatile = ""
    private var caption = ""

    init(onCaption: @escaping @Sendable (String) -> Void) {
        self.onCaption = onCaption
    }

    var text: String {
        lock.lock()
        defer { lock.unlock() }
        return finals.joined(separator: " ")
    }

    func apply(_ result: String, isFinal: Bool) {
        let words = result.trimmingCharacters(in: .whitespacesAndNewlines)
        lock.lock()
        if isFinal {
            if !words.isEmpty { finals.append(words) }
            volatile = ""
        } else {
            volatile = words
        }
        let next = (volatile.isEmpty ? finals : finals + [volatile]).joined(separator: " ")
        let changed = next != caption
        caption = next
        lock.unlock()
        if changed { onCaption(next) }
    }
}
