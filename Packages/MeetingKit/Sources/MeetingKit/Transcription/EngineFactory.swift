import Foundation

public struct EngineOption: Identifiable, Sendable {
    public let id: String
    public let name: String
    public let key: String?
    public let diarizes: Bool
    public let local: Bool
    public let runsInPython: Bool
}

public enum EngineFactory {
    public static let options: [EngineOption] = [
        EngineOption(id: EngineID.apple, name: "Apple", key: nil, diarizes: false, local: true, runsInPython: false),
        EngineOption(id: EngineID.phonon2, name: "Phonon-2", key: nil, diarizes: false, local: true, runsInPython: true),
        EngineOption(id: EngineID.parakeet, name: "Parakeet", key: nil, diarizes: false, local: true, runsInPython: true),
        EngineOption(id: EngineID.tinyASR, name: "TinyASR", key: nil, diarizes: false, local: true, runsInPython: true),
        EngineOption(id: EngineID.api, name: "API", key: nil, diarizes: false, local: false, runsInPython: true),
        EngineOption(id: EngineID.elevenLabs, name: "ElevenLabs v2", key: "elevenlabs", diarizes: true, local: false, runsInPython: false),
        EngineOption(id: EngineID.elevenLabsV3, name: "ElevenLabs v3", key: "elevenlabs", diarizes: true, local: false, runsInPython: false),
        EngineOption(id: EngineID.assemblyAI, name: "AssemblyAI", key: "assemblyai", diarizes: true, local: false, runsInPython: false),
        EngineOption(id: EngineID.deepgram, name: "Deepgram", key: "deepgram", diarizes: true, local: false, runsInPython: false),
    ]

    public static func name(for id: String?) -> String {
        guard let id else { return "" }
        let current = EngineID.migrated(id)
        return options.first { $0.id == current }?.name ?? current
    }

    /// Apple, or a cloud engine when its key is stored; nil for the Python engines and for a missing key.
    public static func swiftEngine(id: String, key: @Sendable (String) -> String?) -> TranscriptionEngine? {
        if id == EngineID.apple { return SpeechAnalyzerEngine() }
        guard let name = options.first(where: { $0.id == id })?.key,
              let value = key(name), !value.isEmpty else { return nil }
        switch id {
        case EngineID.elevenLabs: return ElevenLabsEngine(apiKey: value, model: .v2)
        case EngineID.elevenLabsV3: return ElevenLabsEngine(apiKey: value, model: .v3)
        case EngineID.assemblyAI: return AssemblyAIEngine(apiKey: value)
        case EngineID.deepgram: return DeepgramEngine(apiKey: value)
        default: return nil
        }
    }

    static func resolvedEngine(for config: MeetingConfig) -> TranscriptionEngine {
        let id = EngineID.migrated(config.engineID)
        if options.contains(where: { $0.id == id && $0.runsInPython }) {
            return PythonEngine(id: id, transcriber: config.pythonTranscriber)
        }
        return swiftEngine(id: id, key: config.key) ?? SpeechAnalyzerEngine()
    }
}
