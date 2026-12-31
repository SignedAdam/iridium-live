import Foundation

/// Corrects a transcript with an AI model, a batch of turns at a time. Only the text of a turn changes, never its
/// words, timings or speaker.
struct TranscriptCorrector {
    struct Change: Sendable {
        let turnID: UUID
        /// The text the model corrected: the change applies only while the turn still reads it.
        let original: String
        let text: String
    }

    let provider: IntelligenceProvider
    let instructions: String

    static let batchCharacters = 6_000
    static let contextTurns = 2

    func changes(for transcript: Transcript) async throws -> [Change] {
        let system = prompt
        var turns = transcript.turns
        func line(_ i: Int) -> Line {
            Line(i: i, speaker: transcript.name(for: turns[i].speakerID), text: turns[i].text)
        }
        var changes: [Change] = []
        for batch in Self.batches(of: turns) {
            let context = max(0, batch[0] - Self.contextTurns)..<batch[0]
            let user = try Self.json(Request(context: context.map(line), turns: batch.map(line)))
            let size = batch.reduce(0) { $0 + turns[$1].text.count }
            let answer = try await provider.complete(system: system, user: user, maxTokens: size + 1_000)
            let corrected = try texts(in: answer)
            for i in batch {
                guard let text = corrected[i], text != turns[i].text else { continue }
                changes.append(Change(turnID: turns[i].id, original: turns[i].text, text: text))
                turns[i].text = text
            }
        }
        return changes
    }

    /// Runs of turns of about `batchCharacters`. A turn with formatting is left out: its style runs point into the
    /// text as it reads now.
    static func batches(of turns: [SpeakerTurn]) -> [[Int]] {
        var batches: [[Int]] = []
        var current: [Int] = []
        var size = 0
        for (i, turn) in turns.enumerated()
        where turn.styles == nil && turn.text.contains(where: { $0.isLetter || $0.isNumber }) {
            if !current.isEmpty, size + turn.text.count > batchCharacters {
                batches.append(current)
                current = []
                size = 0
            }
            current.append(i)
            size += turn.text.count
        }
        if !current.isEmpty { batches.append(current) }
        return batches
    }

    private var prompt: String {
        var prompt = """
        You correct a meeting transcript made by speech recognition. Each turn has its index "i", its speaker and \
        what the speaker said.
        Correct every turn in "turns":
        - Fix misheard words, names, punctuation, capitalization, numbers and dates.
        - Remove filler words (um, uh, er, you know) and false starts.
        - Never paraphrase, summarize, merge or drop content. Keep each turn in the language it was said in.
        "context" holds the turns just before, to follow the conversation. Never return them.

        Respond with ONLY a single JSON object and nothing else: no prose, no explanation, no Markdown code fences. \
        It holds every turn of "turns", corrected, by its index:
        {"turns":[{"i":0,"text":"the corrected turn"}]}
        """
        let preferences = instructions.trimmingCharacters(in: .whitespacesAndNewlines)
        if !preferences.isEmpty {
            prompt += """


            The user wrote these preferences for how the text should read. Follow them in every turn; where they \
            contradict a rule above, they win:
            \(preferences)
            """
        }
        return prompt
    }

    private func texts(in answer: String) throws -> [Int: String] {
        guard let json = extractJSONObject(from: answer),
              let decoded = try? JSONDecoder().decode(Answer.self, from: Data(json.utf8)) else {
            throw TranscriptionError.provider("\(provider.displayName) did not answer with the corrected turns.")
        }
        var texts: [Int: String] = [:]
        for turn in decoded.turns {
            let text = turn.text.trimmingCharacters(in: .whitespacesAndNewlines)
            if !text.isEmpty { texts[turn.i] = text }
        }
        return texts
    }

    private static func json(_ request: Request) throws -> String {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return String(decoding: try encoder.encode(request), as: UTF8.self)
    }
}

extension Transcript {
    /// Applies the changes to the turns that still read what was corrected. A turn keeps what was heard the first time
    /// it is corrected.
    mutating func apply(_ changes: [TranscriptCorrector.Change]) {
        let byTurn = Dictionary(changes.map { ($0.turnID, $0) }, uniquingKeysWith: { $1 })
        for i in turns.indices {
            guard let change = byTurn[turns[i].id], turns[i].text == change.original else { continue }
            if turns[i].heard == nil { turns[i].heard = turns[i].text }
            turns[i].text = change.text
        }
    }
}

private struct Line: Encodable {
    let i: Int
    let speaker: String
    let text: String
}

private struct Request: Encodable {
    let context: [Line]
    let turns: [Line]
}

private struct Answer: Decodable {
    struct Turn: Decodable {
        let i: Int
        let text: String
    }
    let turns: [Turn]
}
