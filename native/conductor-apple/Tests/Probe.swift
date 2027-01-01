import Foundation
import FoundationModels

private actor Observer {
    weak var session: LanguageModelSession?
    private var fruits: Set<String> = []
    private var first: LanguageModelSession.Usage?
    private var projected: Int?

    func observe(_ session: LanguageModelSession) { self.session = session }

    func lookup(_ arguments: GeneratedContent) async throws -> String {
        guard let session, case .toolCalls(let calls) = session.transcript.last,
              calls.count == 2 else { throw CancellationError() }
        let fruit = try arguments.value(String.self, forProperty: "fruit")
        precondition(fruits.insert(fruit).inserted)
        first = session.usage
        let withResults = Array(session.transcript) + calls.map { call in
            Transcript.Entry.toolOutput(.init(id: call.id, toolName: call.toolName,
                segments: [.text(.init(content: "violet"))]))
        }
        projected = try await SystemLanguageModel.default.tokenCount(for: withResults)
        try await Task.sleep(for: .milliseconds(100))
        return "violet"
    }

    func check(final: LanguageModelSession.Usage, total: LanguageModelSession.Usage) {
        guard let first, let projected else { preconditionFailure("No callback") }
        precondition(fruits == ["apple", "pear"])
        precondition(abs(projected - final.input.totalTokenCount) <= 128)
        precondition(first.input.totalTokenCount + final.input.totalTokenCount
                     == total.input.totalTokenCount)
        precondition(first.input.cachedTokenCount + final.input.cachedTokenCount
                     == total.input.cachedTokenCount)
        precondition(first.output.totalTokenCount + final.output.totalTokenCount
                     == total.output.totalTokenCount)
        print("Round 1:", first, "projected input:", projected, "final:", final, "session:", total)
    }
}

private struct Lookup: Tool {
    let name = "lookup"
    let description = "Look up the secret color of a named fruit."
    let parameters: GenerationSchema
    let observer: Observer
    func call(arguments: GeneratedContent) async throws -> String {
        try await observer.lookup(arguments)
    }
}

@main
struct Probe {
    static func main() async throws {
        let model = SystemLanguageModel.default
        print(model.availability, model.variant.displayName, model.contextSize)
        guard model.availability == .available else { exit(1) }
        let observer = Observer()
        let parameters = try JSONDecoder().decode(
            GenerationSchema.self,
            from: Data(#"{"type":"object","properties":{"fruit":{"type":"string"}},"required":["fruit"],"additionalProperties":false}"#.utf8))
        let schema = try JSONDecoder().decode(
            GenerationSchema.self,
            from: Data(#"{"type":"object","properties":{"color":{"type":"string"}},"required":["color"],"additionalProperties":false}"#.utf8))
        let tool = Lookup(parameters: parameters, observer: observer)
        let session = LanguageModelSession(
            model: model, tools: [tool],
            instructions: "Always use lookup to answer secret color questions.")
        await observer.observe(session)
        let prompt = "Use lookup for apple and pear, in parallel. Return the color they have in common."
        let options = GenerationOptions(temperature: 0, maximumResponseTokens: 256,
                                        toolCallingMode: .allowed)
        let expected = Array(session.transcript) + [.prompt(.init(
            segments: [.text(.init(content: prompt))], options: options,
            responseFormat: .init(schema: schema),
            contextOptions: .init(includeSchemaInPrompt: true)))]
        print("Preflight:", try await model.tokenCount(for: expected),
              "schema:", try await model.tokenCount(for: schema),
              "tools:", try await model.tokenCount(for: [tool]))
        let response = try await session.respond(to: prompt, schema: schema, options: options,
                                                 contextOptions: .init(includeSchemaInPrompt: true))
        let color = try response.content.value(String.self, forProperty: "color")
        precondition(color == "violet")
        let before = session.usage
        await observer.check(final: response.usage, total: before)
        let text = try await session.respond(
            to: "Repeat the answer. No tool calls.",
            options: .init(temperature: 0, maximumResponseTokens: 32, toolCallingMode: .disallowed))
        precondition(text.content.contains("violet"))
        precondition(session.usage.input.totalTokenCount - before.input.totalTokenCount
                     == text.usage.input.totalTokenCount)
        precondition(session.usage.output.totalTokenCount - before.output.totalTokenCount
                     == text.usage.output.totalTokenCount)
        print("Repair delta:", text.usage)

        let cancellable = LanguageModelSession(model: model)
        let generation = Task {
            try await cancellable.respond(
                to: "Count from one to one thousand in words.",
                options: .init(temperature: 0, maximumResponseTokens: 512,
                               toolCallingMode: .disallowed))
        }
        let deadline = ContinuousClock.now + .seconds(5)
        while !cancellable.isResponding && ContinuousClock.now < deadline {
            try await Task.sleep(for: .milliseconds(5))
        }
        precondition(cancellable.isResponding)
        generation.cancel()
        do {
            _ = try await generation.value
            preconditionFailure("Cancelled generation returned a response")
        } catch is CancellationError {
            precondition(!cancellable.isResponding)
            print("Cancelled active native generation")
        }
    }
}
