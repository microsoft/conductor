import Foundation

actor Host {
    private let model: any Model
    private var active: Task<Void, Never>?
    private var request: Request?
    private var failure: Failure?
    private var pending: [String: CheckedContinuation<String, any Error>] = [:]
    private var nextCall = 0

    init(model: any Model) { self.model = model }

    private func write(_ id: String, _ fields: [String: Any]) throws {
        var frame = fields
        frame["id"] = id
        frame["v"] = 1
        var data = try JSONSerialization.data(withJSONObject: frame, options: .withoutEscapingSlashes)
        guard data.count <= frameLimit else { throw Failure.wire }
        data.append(10)
        try FileHandle.standardOutput.write(contentsOf: data)
    }

    func receive(_ data: Data) async throws {
        let header = try Header.parse(data)
        if let request {
            guard header.id == request.id, failure == nil else { throw Failure.wire }
            if header.kind == "cancel" {
                abort(.cancelled)
                return
            }
            struct ToolReply: Decodable {
                let call_id: String
                let text: String?
                let code: String?
                let message: String?
            }
            let result = try JSONDecoder().decode(ToolReply.self, from: data)
            guard pending[result.call_id] != nil else { throw Failure.wire }
            switch header.kind {
            case "tool_result":
                guard let text = result.text else { throw Failure.wire }
                pending.removeValue(forKey: result.call_id)?.resume(returning: text)
            case "tool_error":
                guard result.code != nil, result.message != nil else { throw Failure.wire }
                abort(.tool)
            default: throw Failure.wire
            }
            return
        }
        switch header.kind {
        case "describe":
            // The host opens each invocation lease with a fresh handshake.
            await model.reset()
            try write(header.id, model.describe())
        case "generate", "count_tokens":
            let next: Request
            do {
                next = try Request.parse(data)
            } catch let error as Failure where error != .wire {
                await model.reset()
                try write(header.id, Reply.error(error).fields)
                return
            }
            request = next
            nextCall = 0
            active = Task { await run(next) }
        default: throw Failure.wire
        }
    }

    private func run(_ next: Request) async {
        let reply: Reply
        do {
            reply = try await model.execute(next, host: self)
            if !pending.isEmpty { abort(.wire) }
        } catch {
            abort(.classify(error))
            reply = .error(.generation)
        }
        if failure != nil { await model.reset() }
        do {
            try write(next.id, (failure.map(Reply.error) ?? reply).fields)
        } catch {
            exit(1)
        }
        active = nil
        request = nil
        failure = nil
    }

    func call(id: String, name: String, arguments: String, round: Int,
              batchSize: Int) async throws -> String {
        try Task.checkCancellation()
        guard let request, request.id == id, request.kind == "generate", failure == nil,
              !request.repair, request.tools.contains(where: { $0.name == name }),
              let object = try JSONSerialization.jsonObject(with: Data(arguments.utf8))
                as? [String: Any] else { throw Failure.tool }
        guard (1...request.max_iterations).contains(round) else { throw Failure.iterations }
        guard (1...32).contains(batchSize) else { throw Failure.wire }
        nextCall += 1
        let callID = "c\(nextCall)"
        try write(id, ["kind": "tool_call", "call_id": callID, "name": name,
                       "arguments": object, "round": round, "batch_size": batchSize])
        return try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { pending[callID] = $0 }
        } onCancel: {
            Task { await self.cancelCall(id: id, callID: callID) }
        }
    }

    private func cancelCall(id: String, callID: String) {
        if request?.id == id && pending[callID] != nil { abort(.cancelled) }
    }

    func abort(_ cause: Failure) {
        guard failure == nil else { return }
        failure = cause
        active?.cancel()
        for continuation in pending.values { continuation.resume(throwing: cause) }
        pending.removeAll()
    }

    func shutdown(_ cause: Failure) async {
        abort(cause)
        await active?.value
    }
}

func serve(_ model: any Model) async {
    signal(SIGPIPE, SIG_IGN)
    let host = Host(model: model)
    var frame = Data()
    do {
        for try await byte in FileHandle.standardInput.bytes {
            if byte == 10 {
                try await host.receive(frame)
                frame.removeAll(keepingCapacity: true)
            } else {
                guard frame.count < frameLimit else { throw Failure.wire }
                frame.append(byte)
            }
        }
        guard frame.isEmpty else { throw Failure.wire }
        await host.shutdown(.cancelled)
    } catch {
        await host.shutdown(.wire)
        exit(1)
    }
}
