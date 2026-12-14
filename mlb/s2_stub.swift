// The disk-inventory shell cannot grant CLT's Python access to /Library.
// This launcher uses the same controller protocol as stub_client.py.
import Darwin
import Foundation

let maxFrame = 32768
let maxStdin = 8192
let command = (CommandLine.arguments[0] as NSString).lastPathComponent
let arguments = Array(CommandLine.arguments.dropFirst())
let stdinReaders = ["cat": "/bin/cat", "head": "/usr/bin/head", "sed": "/usr/bin/sed"]
let environment = ProcessInfo.processInfo.environment

struct TransportError: Error, CustomStringConvertible {
    let description: String
    init(_ message: String) { description = message }
}

func inputOperands() -> [String] {
    var options = true
    var skip = false
    var sedScript = false
    var operands = [String]()
    let values = command == "head" ? "cn" : command == "sed" ? "ef" : ""
    for arg in arguments {
        if skip {
            skip = false
        } else if options && arg == "--" {
            options = false
        } else if options && arg.hasPrefix("-") && arg != "-" {
            if command == "sed", arg.hasPrefix("-e") || arg.hasPrefix("-f") { sedScript = true }
            skip = !arg.hasPrefix("--") && arg.last.map { values.contains($0) } == true
        } else {
            operands.append(arg)
        }
    }
    return command == "sed" && !sedScript ? Array(operands.dropFirst()) : operands
}

func exchange(_ path: String, _ frame: Data) throws -> [String: Any] {
    let fd = socket(AF_UNIX, SOCK_STREAM, 0)
    guard fd >= 0 else { throw TransportError("cannot open simulator socket") }
    defer { close(fd) }
    var limit = timeval(tv_sec: 3, tv_usec: 0)
    var suppressPipe: Int32 = 1
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &limit, socklen_t(MemoryLayout<timeval>.size))
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &limit, socklen_t(MemoryLayout<timeval>.size))
    setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &suppressPipe, socklen_t(MemoryLayout<Int32>.size))
    var address = sockaddr_un()
    address.sun_family = sa_family_t(AF_UNIX)
    let bytes = path.utf8CString
    guard bytes.count <= MemoryLayout.size(ofValue: address.sun_path) else {
        throw TransportError("invalid simulator address")
    }
    withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: bytes.map { UInt8(bitPattern: $0) }) }
    let connected = withUnsafePointer(to: &address) {
        $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
            connect(fd, $0, socklen_t(MemoryLayout<sockaddr_un>.size))
        }
    }
    guard connected == 0 else { throw TransportError("cannot reach simulator") }
    try frame.withUnsafeBytes { buffer in
        var offset = 0
        while offset < buffer.count {
            let size = send(fd, buffer.baseAddress!.advanced(by: offset), buffer.count - offset, 0)
            if size < 0 && errno == EINTR { continue }
            guard size > 0 else { throw TransportError("cannot send simulator request") }
            offset += size
        }
    }
    var result = Data()
    var buffer = [UInt8](repeating: 0, count: 4096)
    while result.count <= maxFrame {
        let size = recv(fd, &buffer, buffer.count, 0)
        if size < 0 && errno == EINTR { continue }
        guard size > 0 else { break }
        result.append(contentsOf: buffer.prefix(size))
        if result.last == 10 { break }
    }
    guard result.count <= maxFrame + 1, result.last == 10,
          let reply = try JSONSerialization.jsonObject(with: result) as? [String: Any]
    else { throw TransportError("invalid simulator response") }
    return reply
}

func launch() throws -> Int32 {
    let operands = stdinReaders[command].map { _ in inputOperands() } ?? []
    let readsStdin = stdinReaders[command] != nil && (operands.isEmpty || operands.contains("-"))
    if readsStdin, operands.allSatisfy({ $0 == "-" }), let native = stdinReaders[command] {
        let argv = ([native] + arguments).map { strdup($0) } + [nil]
        execv(native, argv)
        throw TransportError("could not start native reader")
    }
    var stdin = Data()
    if readsStdin && isatty(STDIN_FILENO) == 0 {
        stdin = FileHandle.standardInput.readData(ofLength: maxStdin + 1)
        guard stdin.count <= maxStdin else { throw TransportError("stdin exceeds the simulator limit") }
    }
    let zdot = environment["ZDOTDIR"] ?? ""
    let episode = (zdot as NSString).lastPathComponent
    guard zdot == "/private/tmp/mlb-zdot/" + episode,
          episode.range(of: "^[a-z0-9_]{8}$", options: .regularExpression) != nil
    else { throw TransportError("missing episode login environment") }
    let request: [String: Any] = [
        "id": UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased(),
        "op": command, "argv": arguments, "cwd": FileManager.default.currentDirectoryPath,
        "stdin": stdin.base64EncodedString(), "env": environment.filter { ["TZ", "BLOCKSIZE"].contains($0.key) },
    ]
    var frame = try JSONSerialization.data(withJSONObject: request)
    frame.append(10)
    guard frame.count <= maxFrame else { throw TransportError("request exceeds the simulator limit") }
    let path = "/private/tmp/mlb-ctl/" + episode + "/s"
    let reply: [String: Any]
    do { reply = try exchange(path, frame) }
    catch { reply = try exchange(path, frame) }
    guard let out = reply["stdout"] as? String, let err = reply["stderr"] as? String
    else { throw TransportError("invalid simulator response") }
    print(out, terminator: "")
    FileHandle.standardError.write(Data(err.utf8))
    return reply["exit"] as? Int32 ?? 1
}

do {
    exit(try launch())
} catch {
    FileHandle.standardError.write(Data("\(command): \(error)\n".utf8))
    exit(1)
}
