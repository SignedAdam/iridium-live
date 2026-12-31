import Foundation
internal import FluidAudio

actor OfflineDiarizerService {
    static let shared = OfflineDiarizerService()
    private var manager: OfflineDiarizerManager?

    private func ensureLoaded() async throws -> OfflineDiarizerManager {
        if let manager { return manager }
        let manager = OfflineDiarizerManager(config: .default)
        try await manager.prepareModels()
        self.manager = manager
        return manager
    }

    func diarize(_ samples: [Float]) async throws -> [DiarizationSegment] {
        let manager = try await ensureLoaded()
        let result = try await manager.process(audio: samples)
        return result.segments.map {
            DiarizationSegment(speakerID: $0.speakerId,
                               start: TimeInterval($0.startTimeSeconds),
                               end: TimeInterval($0.endTimeSeconds))
        }
    }
}

struct FluidAudioDiarizer: SystemChannelDiarizing {
    func diarizeSystemChannel(fileURL: URL) async throws -> [DiarizationSegment] {
        let (samples, sampleRate) = try AudioPreparer().loadMonoFloats(fileURL)
        guard Double(samples.count) > sampleRate else { return [] }
        return try await OfflineDiarizerService.shared.diarize(samples)
    }
}
