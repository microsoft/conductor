import Foundation
import FoundationModels

private struct RemoteTool: Tool {
    let name: String
    let description: String
    let parameters: GenerationSchema
    let invoke: @Sendable (GeneratedContent) async throws -> String

    func call(arguments: GeneratedContent) async throws -> String {
        try await invoke(arguments)
    }
}

private actor AppleModel: Model {
    private let model = SystemLanguageModel.default
    private var session: LanguageModelSession?
    private var sessionID: String?
    private var claimed: Set<String> = []
    private var results = BatchResults()

    nonisolated func describe() -> [String: Any] {
        let reason: String?
        switch model.availability {
        case .available: reason = nil
        case .unavailable(let cause):
            switch cause {
            case .deviceNotEligible: reason = "deviceNotEligible"
            case .appleIntelligenceNotEnabled: reason = "appleIntelligenceNotEnabled"
            case .modelNotReady: reason = "modelNotReady"
            @unknown default: reason = "unknown"
            }
        }
        let variant = reason == nil ? model.variant.displayName : nil
        let window = reason == nil ? model.contextSize : nil
        return ["kind": "result", "version": buildVersion, "available": reason == nil,
                "reason": reason as Any, "variant": variant as Any,
                "os": ProcessInfo.processInfo.operatingSystemVersionString,
                "context_size": window as Any]
    }

    func reset() {
        session = nil
        sessionID = nil
        claimed.removeAll()
        results = BatchResults()
    }

    private func prepare(_ request: Request, host: Host) throws -> LanguageModelSession {
        if request.repair {
            guard let session, sessionID == request.session_id else { throw Failure.request }
            return session
        }
        reset()
        let tools = request.tools.map { descriptor in
            RemoteTool(name: descriptor.name, description: descriptor.description,
                       parameters: descriptor.parameters) { [weak self, weak host] arguments in
                guard let self, let host else { throw Failure.cancelled }
                do {
                    return try await self.invoke(request, name: descriptor.name,
                                                 arguments: arguments, host: host)
                } catch {
                    // One failed callback must also release its suspended siblings.
                    await host.abort(.classify(error))
                    throw error
                }
            }
        }
        // Keep even an empty instructions entry: otherwise the transcript counter
        // omits the system envelope that still appears in generation usage.
        let fresh = LanguageModelSession(model: model, tools: tools,
                                         instructions: Instructions(request.instructions))
        if request.kind == "generate" {
            session = fresh
            sessionID = request.session_id
        }
        return fresh
    }

    func execute(_ request: Request, host: Host) async throws -> Reply {
        switch model.availability {
        case .available: break
        case .unavailable(.modelNotReady): throw Failure.assets
        case .unavailable: throw Failure.unavailable
        }
        let current = try prepare(request, host: host)
        let options = GenerationOptions(
            temperature: request.temperature, maximumResponseTokens: request.max_tokens,
            toolCallingMode: request.repair || request.tools.isEmpty ? .disallowed : .allowed)
        let context = ContextOptions(includeSchemaInPrompt: request.schema != nil)
        let prompt = Transcript.Prompt(
            segments: [.text(.init(content: request.prompt))], options: options,
            responseFormat: request.schema.map(Transcript.ResponseFormat.init(schema:)),
            contextOptions: context)
        let tokens = try await model.tokenCount(for: Array(current.transcript) + [.prompt(prompt)])
        if request.kind == "count_tokens" { return .count(tokens) }
        try request.checkBudget(tokens: tokens, window: model.contextSize)
        try Task.checkCancellation()
        let before = current.usage
        let text: String
        if let schema = request.schema {
            let response = try await current.respond(to: request.prompt, schema: schema,
                                                     options: options, contextOptions: context)
            text = response.content.jsonString
        } else {
            let response = try await current.respond(to: request.prompt,
                                                     options: options, contextOptions: context)
            text = response.content
        }
        try Task.checkCancellation()
        // response.usage omits the calls that produced tool requests. Session usage
        // includes them, but also includes earlier generations on a repair.
        let after = current.usage
        let input = after.input.totalTokenCount - before.input.totalTokenCount
        let output = after.output.totalTokenCount - before.output.totalTokenCount
        let cached = after.input.cachedTokenCount - before.input.cachedTokenCount
        guard input >= 0, output >= 0, (0...input).contains(cached) else {
            throw Failure.generation
        }
        let last = request.repair || claimed.isEmpty ? input : nil
        return .generated(text, Usage(input: input, output: output, cached: cached, last: last))
    }

    private func invoke(_ request: Request, name: String, arguments: GeneratedContent,
                        host: Host) async throws -> String {
        try Task.checkCancellation()
        guard let session, sessionID == request.session_id else { throw Failure.tool }
        let entries = Array(session.transcript)
        let batches = entries.indices.filter {
            if case .toolCalls = entries[$0] { return true }
            return false
        }
        // One .toolCalls entry is a round, even for simultaneous or identical calls.
        guard let index = batches.last, case .toolCalls(let batch) = entries[index],
              let call = batch.first(where: {
                  $0.toolName == name && $0.arguments == arguments && !claimed.contains($0.id)
              }) else { throw Failure.tool }
        guard batches.count <= request.max_iterations else { throw Failure.iterations }
        claimed.insert(call.id)
        let prefix = Array(entries[...index])
        try await checkBatch(request, prefix: prefix, batch: batch)
        let text = try await host.call(id: request.id, name: name,
                                       arguments: arguments.jsonString, round: batches.count,
                                       batchSize: batch.count)
        try await checkBatch(request, prefix: prefix, batch: batch, adding: (call.id, text))
        return text
    }

    private func checkBatch(_ request: Request, prefix: [Transcript.Entry],
                            batch: Transcript.ToolCalls,
                            adding result: (id: String, text: String)? = nil) async throws {
        let outputs = results.project(batch, adding: result)
        let tokens = try await model.tokenCount(for: prefix + outputs)
        try Task.checkCancellation()
        try request.checkBudget(tokens: tokens, window: model.contextSize)
    }
}

@main
struct Helper {
    static func main() async { await serve(AppleModel()) }
}
