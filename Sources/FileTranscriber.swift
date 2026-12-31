import Foundation
@preconcurrency import MeetingKit

/// Meeting transcripts from the Python engines (Phonon-2, Parakeet, TinyASR, the API): transcribe.py reads the meeting's
/// 16 kHz WAV and answers in JSON lines, progress while it works, then the words or what went wrong. Cancelling the task
/// ends the process.
enum FileTranscriber {
    static func transcribe(asr: String, api: String?, file: URL,
                           progress: @Sendable @escaping (Double) -> Void) async throws -> RawTranscript {
        guard let command = AppResources.transcribeCommand(asr: asr, api: api, file: file) else {
            throw TranscriptionError.provider("uv was not found: install it from https://docs.astral.sh/uv")
        }
        let process = Process(), output = Pipe()
        process.executableURL = URL(fileURLWithPath: command[0])
        process.arguments = Array(command.dropFirst())
        process.environment = AppResources.engineEnvironment()
        process.currentDirectoryURL = AppResources.directory
        process.standardOutput = output
        if isatty(STDERR_FILENO) == 0, let log = Engine.openLog(Engine.transcribeLog) { process.standardError = log }
        try process.run()
        return try await withTaskCancellationHandler {
            var failure = "Transcription stopped without a transcript, see \(Engine.transcribeLog.path)"
            for try await line in output.fileHandleForReading.bytes.lines {
                guard let object = try? JSONSerialization.jsonObject(with: Data(line.utf8)) as? [String: Any] else { continue }
                switch object["kind"] as? String {
                case "progress":
                    progress(object["value"] as? Double ?? 0)
                case "done":
                    let words = (object["words"] as? [[String: Any]] ?? []).compactMap { word -> TranscriptWord? in
                        guard let text = word["text"] as? String, let start = word["start"] as? Double,
                              let end = word["end"] as? Double else { return nil }
                        return TranscriptWord(text: text, start: start, end: end)
                    }
                    return RawTranscript(words: words, language: object["language"] as? String)
                case "error":
                    failure = object["message"] as? String ?? failure
                default:
                    break
                }
            }
            try Task.checkCancellation()
            throw TranscriptionError.provider(failure)
        } onCancel: {
            if process.isRunning { process.terminate() }
        }
    }
}
