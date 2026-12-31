import Foundation

public struct AIModelChoice: Sendable, Equatable {
    /// groq, openrouter, anthropic or api
    public var provider: String
    public var model: String
    /// The OpenAI-style base URL (…/v1); Anthropic is called natively and ignores it.
    public var baseURL: URL
    /// The keychain id `MeetingConfig.key` reads.
    public var keyID: String
    /// The provider's name in messages, such as "Groq" or "Albastar".
    public var name: String

    public init(provider: String, model: String, baseURL: URL, keyID: String, name: String) {
        self.provider = provider
        self.model = model
        self.baseURL = baseURL
        self.keyID = keyID
        self.name = name
    }
}

enum IntelligenceFactory {
    static func provider(for choice: AIModelChoice, key: (String) -> String?) -> IntelligenceProvider? {
        guard let apiKey = key(choice.keyID), !apiKey.isEmpty else { return nil }
        if choice.provider == "anthropic" {
            return ClaudeProvider(apiKey: apiKey, model: choice.model)
        }
        return OpenAICompatibleProvider(baseURL: choice.baseURL, apiKey: apiKey, model: choice.model, name: choice.name)
    }
}
