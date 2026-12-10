import Foundation
import CoreGraphics
import Vision
import ImageIO
import UniformTypeIdentifiers

// Usage: ocr_pdf INPUT.pdf OUTPUT_DIR DPI TILE_SIZE OVERLAP PAGES [preview]
// PAGES is a comma-separated list of 1-based page numbers or inclusive ranges.
// TILE_SIZE=0 recognizes the whole page. No external API or language model is used.

struct OCRLine: Codable {
    var text: String
    var confidence: Float
    var bbox: [Double] // [x0, y0, x1, y1], rendered pixels, top-left origin
}

struct PageResult: Codable {
    let schema_version: Int
    let source_file: String
    let page_id: Int
    let page_no: Int
    let page_text: String
    let lines: [OCRLine]
    let image_width: Int
    let image_height: Int
    let page_rotation: Int32
    let dpi: Double
    let tile_size: Int
    let tile_overlap: Int
    let ocr_engine: String
    let recognition_revision: Int
    let recognition_languages: [String]
    let language_correction: Bool
    let render_seconds: Double
    let ocr_seconds: Double
    let status: String
}

func render(_ page: CGPDFPage, dpi: Double) throws -> CGImage {
    let box = page.getBoxRect(.mediaBox)
    let swapped = abs(page.rotationAngle) % 180 == 90
    let width = Int(ceil((swapped ? box.height : box.width) * dpi / 72))
    let height = Int(ceil((swapped ? box.width : box.height) * dpi / 72))
    guard let context = CGContext(data: nil, width: width, height: height,
                                  bitsPerComponent: 8, bytesPerRow: 0,
                                  space: CGColorSpaceCreateDeviceRGB(),
                                  bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue)
    else { throw NSError(domain: "OCR", code: 1, userInfo: [NSLocalizedDescriptionKey: "Cannot allocate page bitmap"]) }
    let rect = CGRect(x: 0, y: 0, width: width, height: height)
    context.setFillColor(CGColor(gray: 1, alpha: 1))
    context.fill(rect)
    // CGPDFPage's fit transform does not enlarge a page beyond its point size.
    // Apply the raster scale explicitly, then fit/rotate in PDF point units.
    let scale = dpi / 72
    context.scaleBy(x: scale, y: scale)
    let pointRect = CGRect(x: 0, y: 0, width: Double(width) / scale, height: Double(height) / scale)
    context.concatenate(page.getDrawingTransform(.mediaBox, rect: pointRect, rotate: 0, preserveAspectRatio: true))
    context.drawPDFPage(page)
    guard let image = context.makeImage() else {
        throw NSError(domain: "OCR", code: 2, userInfo: [NSLocalizedDescriptionKey: "Cannot render PDF page"])
    }
    return image
}

func tileOrigins(length: Int, size: Int, overlap: Int) -> [Int] {
    if size <= 0 || length <= size { return [0] }
    var origins = [0]
    while origins.last! + size < length {
        let next = min(origins.last! + size - overlap, length - size)
        if next <= origins.last! { break }
        origins.append(next)
    }
    return origins
}

func intersectionRatio(_ a: [Double], _ b: [Double]) -> Double {
    let intersection = max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))
    let smaller = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return smaller > 0 ? intersection / smaller : 0
}

func deduplicate(_ lines: [OCRLine]) -> [OCRLine] {
    // Only merge matching text at the same physical position in overlapping tiles.
    // Different OCR readings are retained, so ambiguity is not silently discarded.
    var kept: [OCRLine] = []
    for line in lines.sorted(by: { $0.confidence > $1.confidence }) {
        let normalized = line.text.filter { !$0.isWhitespace }
        if kept.contains(where: {
            $0.text.filter { !$0.isWhitespace } == normalized && intersectionRatio($0.bbox, line.bbox) > 0.6
        }) { continue }
        kept.append(line)
    }
    return kept.sorted {
        if $0.bbox[1] != $1.bbox[1] { return $0.bbox[1] < $1.bbox[1] }
        return $0.bbox[0] < $1.bbox[0]
    }
}

func recognize(_ image: CGImage, tileSize: Int, overlap: Int) throws -> ([OCRLine], Int) {
    var lines: [OCRLine] = []
    var revision = 0
    let xs = tileOrigins(length: image.width, size: tileSize, overlap: overlap)
    let ys = tileOrigins(length: image.height, size: tileSize, overlap: overlap)
    for (yi, y) in ys.enumerated() {
        for (xi, x) in xs.enumerated() {
            try autoreleasepool {
                let width = tileSize > 0 ? min(tileSize, image.width - x) : image.width
                let height = tileSize > 0 ? min(tileSize, image.height - y) : image.height
                let cropRect = CGRect(x: x, y: y, width: width, height: height)
                guard let tile = image.cropping(to: cropRect) else {
                    throw NSError(domain: "OCR", code: 3, userInfo: [NSLocalizedDescriptionKey: "Cannot crop OCR tile"])
                }
                let request = VNRecognizeTextRequest()
                request.recognitionLevel = .accurate
                request.recognitionLanguages = ["ko-KR", "en-US"]
                request.usesLanguageCorrection = false
                request.minimumTextHeight = 0.001
                revision = request.revision
                try VNImageRequestHandler(cgImage: tile, options: [:]).perform([request])
                for observation in request.results ?? [] {
                    guard let candidate = observation.topCandidates(1).first else { continue }
                    let text = candidate.string.trimmingCharacters(in: .whitespacesAndNewlines)
                    if text.isEmpty { continue }
                    let b = observation.boundingBox
                    let bbox = [Double(x) + b.minX * Double(width),
                                Double(y) + (1 - b.maxY) * Double(height),
                                Double(x) + b.maxX * Double(width),
                                Double(y) + (1 - b.minY) * Double(height)]
                    // Each overlap is split at its midpoint. Only its owner emits
                    // a line, avoiding duplicate and clipped readings from neighbors.
                    let centerX = (bbox[0] + bbox[2]) / 2
                    let centerY = (bbox[1] + bbox[3]) / 2
                    let ownLeft = xi == 0 ? 0 : Double(xs[xi - 1] + tileSize + x) / 2
                    let ownRight = xi == xs.count - 1 ? Double(image.width) : Double(x + tileSize + xs[xi + 1]) / 2
                    let ownTop = yi == 0 ? 0 : Double(ys[yi - 1] + tileSize + y) / 2
                    let ownBottom = yi == ys.count - 1 ? Double(image.height) : Double(y + tileSize + ys[yi + 1]) / 2
                    if centerX < ownLeft || centerX >= ownRight || centerY < ownTop || centerY >= ownBottom { continue }
                    lines.append(OCRLine(text: text, confidence: candidate.confidence, bbox: bbox))
                }
            }
        }
    }
    return (deduplicate(lines), revision)
}

func savePNG(_ image: CGImage, to url: URL) throws {
    guard let destination = CGImageDestinationCreateWithURL(url as CFURL, UTType.png.identifier as CFString, 1, nil) else {
        throw NSError(domain: "OCR", code: 4, userInfo: [NSLocalizedDescriptionKey: "Cannot create preview"])
    }
    CGImageDestinationAddImage(destination, image, nil)
    if !CGImageDestinationFinalize(destination) {
        throw NSError(domain: "OCR", code: 5, userInfo: [NSLocalizedDescriptionKey: "Cannot save preview"])
    }
}

func main() throws {
    let args = CommandLine.arguments
    if args.count == 3 && args[1] == "--info" {
        guard let document = CGPDFDocument(URL(fileURLWithPath: args[2]) as CFURL) else {
            throw NSError(domain: "OCR", code: 7, userInfo: [NSLocalizedDescriptionKey: "Cannot open PDF"])
        }
        print("{\"page_count\":\(document.numberOfPages)}")
        return
    }
    guard args.count >= 7, let dpi = Double(args[3]), dpi > 0,
          let tileSize = Int(args[4]), tileSize >= 0,
          let overlap = Int(args[5]), overlap >= 0,
          tileSize == 0 || overlap < tileSize else {
        throw NSError(domain: "OCR", code: 6, userInfo: [NSLocalizedDescriptionKey: "Usage: ocr_pdf INPUT.pdf OUTPUT_DIR DPI TILE_SIZE OVERLAP PAGES [preview]"])
    }
    let source = URL(fileURLWithPath: args[1])
    let output = URL(fileURLWithPath: args[2], isDirectory: true)
    guard let document = CGPDFDocument(source as CFURL) else {
        throw NSError(domain: "OCR", code: 7, userInfo: [NSLocalizedDescriptionKey: "Cannot open PDF"])
    }
    let probe = VNRecognizeTextRequest()
    probe.recognitionLevel = .accurate
    let languages = try probe.supportedRecognitionLanguages()
    guard languages.contains("ko-KR") else {
        throw NSError(domain: "OCR", code: 8, userInfo: [NSLocalizedDescriptionKey: "Korean OCR is unavailable on this macOS version"])
    }
    var pages: [Int] = []
    for part in args[6].split(separator: ",") {
        let bounds = part.split(separator: "-")
        if bounds.count == 1, let page = Int(bounds[0]) {
            pages.append(page)
        } else if bounds.count == 2, let first = Int(bounds[0]), let last = Int(bounds[1]), first <= last {
            pages.append(contentsOf: first...last)
        } else {
            throw NSError(domain: "OCR", code: 9, userInfo: [NSLocalizedDescriptionKey: "Invalid page range"])
        }
    }
    guard pages.allSatisfy({ $0 >= 1 && $0 <= document.numberOfPages }) else {
        throw NSError(domain: "OCR", code: 10, userInfo: [NSLocalizedDescriptionKey: "Page outside PDF bounds"])
    }
    try FileManager.default.createDirectory(at: output, withIntermediateDirectories: true)
    let encoder = JSONEncoder()
    encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
    var failed = false
    for pageNo in pages {
        do {
            try autoreleasepool {
                guard let page = document.page(at: pageNo) else {
                    throw NSError(domain: "OCR", code: 11, userInfo: [NSLocalizedDescriptionKey: "Missing page"])
                }
                let started = Date()
                let image = try render(page, dpi: dpi)
                let rendered = Date()
                let (lines, revision) = try recognize(image, tileSize: tileSize, overlap: overlap)
                let finished = Date()
                let result = PageResult(schema_version: 1, source_file: source.lastPathComponent,
                    page_id: pageNo, page_no: pageNo, page_text: lines.map(\.text).joined(separator: "\n"), lines: lines,
                    image_width: image.width, image_height: image.height, page_rotation: page.rotationAngle,
                    dpi: dpi, tile_size: tileSize, tile_overlap: overlap, ocr_engine: "Apple Vision VNRecognizeTextRequest",
                    recognition_revision: revision, recognition_languages: ["ko-KR", "en-US"], language_correction: false,
                    render_seconds: rendered.timeIntervalSince(started), ocr_seconds: finished.timeIntervalSince(rendered),
                    status: "ok")
                let name = String(format: "page-%04d", pageNo)
                try encoder.encode(result).write(to: output.appendingPathComponent(name + ".json"), options: .atomic)
                if args.dropFirst(7).contains("preview") {
                    try savePNG(image, to: output.appendingPathComponent(name + ".png"))
                }
                print("page=\(pageNo) lines=\(lines.count) seconds=\(String(format: "%.2f", finished.timeIntervalSince(started)))")
                fflush(stdout)
            }
        } catch {
            failed = true
            fputs("ERROR page=\(pageNo): \(error)\n", stderr)
        }
    }
    if failed { exit(1) }
}

do { try main() }
catch { fputs("\(error)\n", stderr); exit(1) }
