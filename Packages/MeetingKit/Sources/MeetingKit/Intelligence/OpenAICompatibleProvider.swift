import Foundation

/// Chat completions at an OpenAI-style base URL: Groq, OpenRouter or the API of Settings.
public final class OpenAICompatibleProvider: IntelligenceProvider, @unchecked Sendable {

    public var id: String { baseURL.host ?? baseURL.absoluteString }
    public var displayName: String { name }

    private let baseURL: URL
    private let apiKey: String
    /// As Settings stores it: an OpenRouter model can carry its provider, `model@route`.
    private let model: String
    private let modelID: String
    private let route: String?
    private let name: String
    private let session: URLSession

    private static let transcriptCharLimit = 120_000
    private static let maxTokens = 2000

    public init(baseURL: URL, apiKey: String, model: String, name: String) {
        self.baseURL = baseURL
        self.apiKey = apiKey
        self.model = model
        let parts = model.split(separator: "@", maxSplits: 1, omittingEmptySubsequences: false)
        modelID = String(parts[0])
        route = parts.count == 2 && !parts[1].isEmpty ? String(parts[1]) : nil
        self.name = name
        self.session = .shared
    }

    public func summarize(transcript: Transcript, context: String?) async throws -> MeetingSummary {
        try requireSetup()

        var system = """
        You are an expert meeting note-taker. Read the speaker-labelled transcript \
        the user provides and produce a concise, accurate meeting summary.

        Respond with ONLY a single JSON object and nothing else — no prose, no \
        explanation, no Markdown code fences. The JSON MUST match this exact shape:

        {
          "tldr": "string — a 1-3 sentence high-level summary",
          "keyPoints": ["string", ...],
          "actionItems": [{"text": "string", "owner": "string or null", "due": "string or null"}, ...],
          "decisions": [{"text": "string"}, ...],
          "chapters": [{"title": "string", "start": 0.0}, ...]
        }

        Rules:
        - "start" in each chapter is the offset in SECONDS as a number (Double).
        - Omit "owner"/"due" or set them to null when unknown.
        - Keep it concise: prefer a handful of crisp items over exhaustive lists.
        - Use the empty array [] for any section with no content. Never omit a key.
        """
        if let context, !context.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            system += "\n\nAdditional context about this meeting:\n\(context)"
        }

        let userContent = Self.truncate(transcript.labelledText, to: Self.transcriptCharLimit)
        let text = try await sendChat(messages: [
            ChatCompletionMessage(role: "system", content: system),
            ChatCompletionMessage(role: "user", content: userContent),
        ], maxTokens: Self.maxTokens)

        guard
            let json = extractJSONObject(from: text),
            let data = json.data(using: .utf8),
            let payload = try? JSONDecoder().decode(SummaryPayload.self, from: data)
        else {
            return MeetingSummary(tldr: text, generatedBy: name)
        }

        return MeetingSummary(
            tldr: payload.tldr,
            keyPoints: payload.keyPoints ?? [],
            actionItems: (payload.actionItems ?? []).map { ActionItem(text: $0.text, owner: $0.owner, due: $0.due) },
            decisions: (payload.decisions ?? []).map { Decision(text: $0.text) },
            chapters: (payload.chapters ?? []).map { Chapter(title: $0.title, start: $0.start) },
            generatedBy: "\(name) (\(model))"
        )
    }

    public func chat(history: [ChatMessage], transcript: Transcript) async throws -> String {
        try requireSetup()

        let system = """
        You are an assistant answering questions about this meeting transcript. \
        Cite speakers when relevant.

        Transcript:
        \(Self.truncate(transcript.labelledText, to: Self.transcriptCharLimit))
        """

        var messages = [ChatCompletionMessage(role: "system", content: system)]
        messages += history.map { ChatCompletionMessage(role: $0.role == .assistant ? "assistant" : "user", content: $0.text) }
        return try await sendChat(messages: messages, maxTokens: Self.maxTokens)
    }

    public func complete(system: String, user: String, maxTokens: Int) async throws -> String {
        try requireSetup()
        return try await sendChat(messages: [
            ChatCompletionMessage(role: "system", content: system),
            ChatCompletionMessage(role: "user", content: user),
        ], maxTokens: maxTokens)
    }

    private func sendChat(messages: [ChatCompletionMessage], maxTokens: Int) async throws -> String {
        let openRouter = baseURL.host == "openrouter.ai"
        let routing = openRouter ? route.map { ChatCompletionRequest.Routing(order: [$0], allowFallbacks: true) } : nil
        // `auto` lets the API pick the model; only `auto` takes `requirements`, what the pick must do
        let requirements = modelID == "auto" ? ChatCompletionRequest.Requirements(reasoning: "off") : nil
        let body = ChatCompletionRequest(model: modelID, messages: messages, maxTokens: maxTokens,
                                         provider: routing, requirements: requirements)

        var request = URLRequest(url: baseURL.appendingPathComponent("chat/completions"))
        request.httpMethod = "POST"
        request.setValue("Bearer \(apiKey)", forHTTPHeaderField: "Authorization")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        if openRouter {
            request.setValue("https://github.com/SignedAdam/iridium-live", forHTTPHeaderField: "HTTP-Referer")
            request.setValue("Iridium Live", forHTTPHeaderField: "X-Title")
        }

        do {
            request.httpBody = try JSONEncoder().encode(body)
        } catch {
            throw TranscriptionError.provider("Failed to encode \(name) request: \(error.localizedDescription)")
        }

        var attempt = 0
        var data: Data
        var http: HTTPURLResponse
        repeat {
            let response: URLResponse
            do {
                (data, response) = try await session.data(for: request)
            } catch {
                throw TranscriptionError.network(error.localizedDescription)
            }
            guard let answer = response as? HTTPURLResponse else {
                throw TranscriptionError.network("Unexpected response from \(name).")
            }
            http = answer
            attempt += 1
            // free tiers limit tokens per minute: correction followed by the summary runs into it
            guard http.statusCode == 429, attempt < 4,
                  let wait = http.value(forHTTPHeaderField: "Retry-After").flatMap(Double.init), wait <= 60 else { break }
            try await Task.sleep(nanoseconds: UInt64((wait + 0.5) * 1_000_000_000))
        } while true
        guard (200..<300).contains(http.statusCode) else {
            if let apiError = try? JSONDecoder().decode(ChatCompletionErrorEnvelope.self, from: data) {
                throw TranscriptionError.provider("\(name) error (\(http.statusCode)): \(apiError.error.message)")
            }
            let raw = String(data: data, encoding: .utf8) ?? ""
            throw TranscriptionError.provider("\(name) error (\(http.statusCode)). \(raw)")
        }

        let decoded: ChatCompletionResponse
        do {
            decoded = try JSONDecoder().decode(ChatCompletionResponse.self, from: data)
        } catch {
            throw TranscriptionError.provider("Failed to decode \(name) response: \(error.localizedDescription)")
        }

        let text = (decoded.choices.first?.message.content ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard !text.isEmpty else {
            throw TranscriptionError.provider("\(name) returned an empty response.")
        }
        return text
    }

    private func requireSetup() throws {
        if apiKey.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            throw TranscriptionError.missingAPIKey(name)
        }
        if modelID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            throw TranscriptionError.provider("Choose a \(name) model in Settings.")
        }
    }

    private static func truncate(_ text: String, to limit: Int) -> String {
        guard text.count > limit else { return text }
        let end = text.index(text.startIndex, offsetBy: limit)
        return String(text[text.startIndex..<end]) + "\n…[transcript truncated]"
    }
}

private struct ChatCompletionRequest: Encodable {
    let model: String
    let messages: [ChatCompletionMessage]
    let maxTokens: Int
    let provider: Routing?
    let requirements: Requirements?
    enum CodingKeys: String, CodingKey {
        case model, messages, provider, requirements
        case maxTokens = "max_tokens"
    }

    struct Routing: Encodable {
        let order: [String]
        let allowFallbacks: Bool
        enum CodingKeys: String, CodingKey {
            case order
            case allowFallbacks = "allow_fallbacks"
        }
    }

    struct Requirements: Encodable {
        let reasoning: String
    }
}

private struct ChatCompletionMessage: Codable {
    let role: String
    let content: String
}

private struct ChatCompletionResponse: Decodable {
    let choices: [Choice]
    struct Choice: Decodable { let message: Message }
    struct Message: Decodable { let content: String? }
}

private struct ChatCompletionErrorEnvelope: Decodable {
    struct ErrorBody: Decodable { let message: String }
    let error: ErrorBody
}

private struct SummaryPayload: Decodable {
    let tldr: String
    let keyPoints: [String]?
    let actionItems: [ActionItemPayload]?
    let decisions: [DecisionPayload]?
    let chapters: [ChapterPayload]?
    struct ActionItemPayload: Decodable { let text: String; let owner: String?; let due: String? }
    struct DecisionPayload: Decodable { let text: String }
    struct ChapterPayload: Decodable { let title: String; let start: TimeInterval }
}
