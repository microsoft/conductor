import Foundation
import FoundationModels

// Linked only in the test executable. No availability probe or model session.
@main
actor Fake: Model {
    private var session: String?
    private var results = BatchResults()

    static func main() async throws {
        let url = URL(fileURLWithPath: "../../tests/fixtures/apple/frames.json")
        let frames = try JSONSerialization.jsonObject(with: Data(contentsOf: url)) as! NSDictionary
        let guided = (frames["guided"] as! [NSDictionary])[0]
        let tool = (guided["tools"] as! [NSDictionary])[0]
        for raw in [guided["schema"]!, tool["parameters"]!] {
            let schema = try JSONDecoder().decode(GenerationSchema.self,
                from: JSONSerialization.data(withJSONObject: raw))
            let encoded = try JSONSerialization.jsonObject(with: JSONEncoder().encode(schema))
            precondition((encoded as! NSDictionary).isEqual(raw))
        }
        await serve(Fake())
    }

    nonisolated func describe() -> [String: Any] {
        ["kind": "result", "version": "fixture", "available": true, "reason": NSNull(),
         "os": "fixture", "variant": "fixture", "context_size": 692]
    }
    func reset() {
        session = nil
        results = BatchResults()
    }

    private func parallelLookup(_ item: Int, request: Request, host: Host) async throws -> String {
        let batch = Transcript.ToolCalls([2, 3].map {
            Transcript.ToolCall(id: String($0), toolName: "lookup",
                                arguments: GeneratedContent(properties: ["item": $0]))
        })
        let text = try await host.call(id: request.id, name: "lookup",
                                       arguments: #"{"item":\#(item)}"#, round: 1,
                                       batchSize: batch.count)
        let outputs = results.project(batch, adding: (String(item), text))
        var tokens = 52
        for entry in outputs {
            guard case .toolOutput(let output) = entry,
                  case .text(let segment) = output.segments.first else { throw Failure.tool }
            tokens += segment.content.utf8.count
        }
        try request.checkBudget(tokens: tokens, window: 692)
        return text
    }

    func execute(_ request: Request, host: Host) async throws -> Reply {
        if request.repair {
            guard session == request.session_id else { throw Failure.request }
        } else {
            reset()
        }
        let tokens = request.repair ? 180 : 52
        if request.kind == "count_tokens" { return .count(tokens) }
        try request.checkBudget(tokens: tokens, window: 692)
        if request.repair {
            return .generated(#"{"answer":"blue"}"#, Usage(input: 180, output: 11,
                                                         cached: 120, last: 180))
        }
        session = request.session_id
        if request.prompt == "sleep" { try await Task.sleep(for: .seconds(60)) }
        guard !request.tools.isEmpty else {
            return .generated("Hello", Usage(input: 52, output: 3, cached: 0, last: 52))
        }
        let name = request.prompt == "denied" ? "notGranted" : "lookup"
        @Sendable func lookup(_ item: Int, round: Int) async throws -> String {
            try await host.call(id: request.id, name: name, arguments: #"{"item":\#(item)}"#,
                                round: round, batchSize: 1)
        }
        if request.prompt == "parallel" {
            async let first = parallelLookup(2, request: request, host: host)
            async let second = parallelLookup(3, request: request, host: host)
            let combined = try await first + second
            return .generated(combined, Usage(input: 200, output: 40, cached: 0, last: nil))
        }
        let result = try await lookup(2, round: 1)
        if request.prompt == "repeat" { _ = try await lookup(3, round: 2) }
        guard result == "blue\nbook" else { throw Failure.tool }
        return .generated(#"{"answer":"blue book"}"#, Usage(input: 310, output: 30,
                                                           cached: 81, last: nil))
    }
}
