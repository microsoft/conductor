import Foundation
import FoundationModels

let frameLimit = 4 * 1024 * 1024

enum Failure: String, Error {
    case cancelled, refusal, timeout, unavailable
    case tool = "tool_failed"
    case overflow = "context_overflow"
    case iterations = "iteration_limit"
    case request = "invalid_request"
    case schema = "invalid_schema"
    case wire = "protocol_error"
    case generation = "generation_failed"
    case rate = "rate_limited"
    case language = "unsupported_language_or_locale"
    case assets = "assets_unavailable"

    var message: String {
        switch self {
        case .cancelled: "Cancelled"
        case .refusal: "Request refused"
        case .timeout: "Request timed out"
        case .unavailable: "On-device model unavailable"
        case .tool: "Tool unavailable"
        case .overflow: "Input too large"
        case .iterations: "Tool round limit reached"
        case .request: "Invalid generation request"
        case .schema: "Unsupported schema"
        case .wire: "Invalid helper protocol frame"
        case .generation: "On-device generation failed"
        case .rate: "On-device model rate limited"
        case .language: "Unsupported language or locale"
        case .assets: "On-device model assets unavailable"
        }
    }

    static func classify(_ error: any Error) -> Failure {
        switch error {
        case let failure as Failure: failure
        case is CancellationError: .cancelled
        case let call as LanguageModelSession.ToolCallError: classify(call.underlyingError)
        case LanguageModelError.contextSizeExceeded: .overflow
        case LanguageModelError.refusal, LanguageModelError.guardrailViolation: .refusal
        case LanguageModelError.timeout: .timeout
        case LanguageModelError.rateLimited: .rate
        case LanguageModelError.unsupportedGenerationGuide: .schema
        case LanguageModelError.unsupportedLanguageOrLocale: .language
        case SystemLanguageModel.Error.assetsUnavailable: .assets
        default: .generation
        }
    }
}

struct Header: Decodable {
    let v: Int
    let id: String
    let kind: String

    static func parse(_ data: Data) throws -> Header {
        guard !data.contains(0), String(data: data, encoding: .utf8) != nil,
              let fields = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw Failure.wire
        }
        let header = try JSONDecoder().decode(Header.self, from: data)
        guard header.v == 1, !header.id.isEmpty else { throw Failure.wire }
        let expected: Set<String>
        switch header.kind {
        case "describe", "cancel": expected = []
        case "tool_result": expected = ["call_id", "text"]
        case "tool_error": expected = ["call_id", "code", "message"]
        case "generate", "count_tokens":
            expected = ["session_id", "repair", "instructions", "prompt", "schema", "tools",
                        "temperature", "max_tokens", "max_iterations", "margin"]
            guard fields["schema"] is NSNull || fields["schema"] is [String: Any],
                  let tools = fields["tools"] as? [[String: Any]],
                  tools.allSatisfy({ Set($0.keys) == ["name", "description", "parameters"] })
            else { throw Failure.wire }
        default: throw Failure.wire
        }
        guard Set(fields.keys) == expected.union(["v", "id", "kind"]) else { throw Failure.wire }
        return header
    }
}

struct Request: Decodable {
    struct Descriptor: Decodable {
        let name: String
        let description: String
        let parameters: GenerationSchema
    }
    let id: String
    let kind: String
    let session_id: String
    let repair: Bool
    let instructions: String
    let prompt: String
    let schema: GenerationSchema?
    let tools: [Descriptor]
    let temperature: Double?
    let max_tokens: Int
    let max_iterations: Int
    let margin: Int

    static func parse(_ data: Data) throws -> Request {
        let request: Request
        do {
            request = try JSONDecoder().decode(Self.self, from: data)
        } catch DecodingError.typeMismatch(_, let context) {
            let inSchema = context.codingPath.contains {
                $0.stringValue == "schema" || $0.stringValue == "parameters"
            }
            throw inSchema ? Failure.schema : Failure.wire
        } catch {
            throw Failure.schema
        }
        let names = request.tools.map(\.name)
        guard !request.session_id.isEmpty, request.max_tokens > 0, request.margin > 0,
              request.max_iterations > 0, (0...1).contains(request.temperature ?? 0),
              !names.contains(""), Set(names).count == names.count,
              !request.repair || names.isEmpty else { throw Failure.request }
        return request
    }

    func checkBudget(tokens: Int, window: Int) throws {
        guard tokens >= 0, tokens <= window, margin <= window - tokens,
              max_tokens <= window - tokens - margin else { throw Failure.overflow }
    }
}

struct BatchResults {
    private var textByID: [String: String] = [:]

    // Record each result and snapshot the whole round on the session actor,
    // before token counting suspends and a sibling callback can finish.
    mutating func project(_ batch: Transcript.ToolCalls,
                          adding result: (id: String, text: String)? = nil) -> [Transcript.Entry] {
        if let result { textByID[result.id] = result.text }
        return batch.map { call in
            .toolOutput(.init(id: call.id, toolName: call.toolName,
                              segments: [.text(.init(content: textByID[call.id] ?? ""))]))
        }
    }
}

struct Usage: Sendable {
    let input: Int
    let output: Int
    let cached: Int
    let last: Int?

    var fields: [String: Any] {
        ["input_tokens": input, "output_tokens": output,
         "cache_read_tokens": cached, "last_call_input_tokens": last as Any]
    }
}

enum Reply: Sendable {
    case count(Int)
    case generated(String, Usage)
    case error(Failure)

    var fields: [String: Any] {
        switch self {
        case .count(let tokens): ["kind": "result", "tokens": tokens]
        case .generated(let text, let usage):
            ["kind": "result", "text": text, "usage": usage.fields]
        case .error(let failure):
            ["kind": "error", "code": failure.rawValue, "message": failure.message]
        }
    }
}

protocol Model: Actor {
    nonisolated func describe() -> [String: Any]
    func execute(_ request: Request, host: Host) async throws -> Reply
    func reset()
}
