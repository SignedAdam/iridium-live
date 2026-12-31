import Foundation

public struct TranscriptionOptions: Sendable {
    public var languageHint: String?
    public var diarize: Bool
    public var maxSpeakers: Int?

    public init(languageHint: String? = nil, diarize: Bool = true, maxSpeakers: Int? = nil) {
        self.languageHint = languageHint
        self.diarize = diarize
        self.maxSpeakers = maxSpeakers
    }

    /// The hint's language alone ("en" for "en-US"): ElevenLabs and AssemblyAI refuse region tags.
    public var languageCode: String? {
        guard let hint = languageHint?.trimmingCharacters(in: .whitespacesAndNewlines), !hint.isEmpty else { return nil }
        return Locale(identifier: hint).language.languageCode?.identifier ?? hint
    }
}

public struct RawTranscript: Sendable, Equatable {
    public var words: [TranscriptWord]
    public var speakerSegments: [DiarizationSegment]?
    public var language: String?

    public init(words: [TranscriptWord], speakerSegments: [DiarizationSegment]? = nil, language: String? = nil) {
        self.words = words
        self.speakerSegments = speakerSegments
        self.language = language
    }
}

public enum TranscriptionError: LocalizedError {
    case missingAPIKey(String)
    case network(String)
    case provider(String)
    case unsupported(String)
    case noAudio
    case cancelled

    public var errorDescription: String? {
        switch self {
        case let .missingAPIKey(name): return "Add your \(name) API key in Settings to use this engine."
        case let .network(message): return "Network error: \(message)"
        case let .provider(message): return message
        case let .unsupported(message): return message
        case .noAudio: return "There is no audio to transcribe."
        case .cancelled: return "Transcription was cancelled."
        }
    }
}

public protocol TranscriptionEngine: Sendable {
    var id: String { get }
    var displayName: String { get }
    var supportsDiarization: Bool { get }
    var isLocal: Bool { get }
    func transcribe(fileURL: URL, options: TranscriptionOptions, progress: @Sendable @escaping (Double) -> Void) async throws -> RawTranscript
}

public enum EngineID {
    public static let apple = "apple"
    public static let phonon2 = "phonon-2"
    public static let parakeet = "parakeet"
    public static let tinyASR = "tinyasr"
    public static let api = "api"
    public static let elevenLabs = "elevenlabs"
    public static let elevenLabsV3 = "elevenlabs-v3"
    public static let assemblyAI = "assemblyai"
    public static let deepgram = "deepgram"

    /// The id an earlier version stored, as the id above; any other id comes back unchanged.
    public static func migrated(_ id: String) -> String {
        switch id {
        case "apple.speechanalyzer": return apple
        case "fluidaudio.parakeet": return parakeet
        case "cloud.elevenlabs": return elevenLabs
        case "cloud.elevenlabs.v3": return elevenLabsV3
        case "cloud.assemblyai": return assemblyAI
        case "cloud.deepgram": return deepgram
        default: return id
        }
    }
}
