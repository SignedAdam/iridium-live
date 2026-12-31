import Foundation

/// Transcribes a 16 kHz mono WAV with a Python engine (`transcribe.py` in the app). Cancelling the task cancels the run.
public typealias PythonTranscriber = @Sendable (_ engine: String, _ file: URL,
                                                _ progress: @Sendable @escaping (Double) -> Void) async throws -> RawTranscript

struct PythonEngine: TranscriptionEngine {
    let id: String
    let transcriber: PythonTranscriber
    let supportsDiarization = false

    var displayName: String { EngineFactory.name(for: id) }
    var isLocal: Bool { id != EngineID.api }

    func transcribe(fileURL: URL, options: TranscriptionOptions, progress: @Sendable @escaping (Double) -> Void) async throws -> RawTranscript {
        try await transcriber(id, fileURL, progress)
    }
}
