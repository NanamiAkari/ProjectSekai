import Foundation
import Vision
import CoreGraphics
import ImageIO

struct OCRBox: Codable {
    let text: String
    let confidence: Float
    let x: Double
    let y: Double
    let w: Double
    let h: Double
}

struct OCRRequest: Codable {
    let path: String
    let crop: [Double]?
    let languages: [String]?
    let fast: Bool?
}

struct OCRResponse: Codable {
    let ok: Bool
    let boxes: [OCRBox]
    let error: String?
}

func runOCR(path: String, crop: [Double]?, languages: [String], fast: Bool) -> OCRResponse {
    let url = URL(fileURLWithPath: path)
    guard let src = CGImageSourceCreateWithURL(url as CFURL, nil),
          var img = CGImageSourceCreateImageAtIndex(src, 0, nil) else {
        return OCRResponse(ok: false, boxes: [], error: "Failed to load image: \(path)")
    }

    var offX = 0.0
    var offY = 0.0
    var scaleW = 1.0
    var scaleH = 1.0

    if let c = crop, c.count == 4 {
        let cx = max(0.0, min(1.0, c[0]))
        let cy = max(0.0, min(1.0, c[1]))
        let cw = max(0.01, min(1.0 - cx, c[2]))
        let ch = max(0.01, min(1.0 - cy, c[3]))
        let iw = Double(img.width)
        let ih = Double(img.height)
        let rect = CGRect(
            x: floor(cx * iw),
            y: floor(cy * ih),
            width: max(4.0, floor(cw * iw)),
            height: max(4.0, floor(ch * ih))
        )
        if let cropped = img.cropping(to: rect) {
            offX = rect.origin.x / iw
            offY = rect.origin.y / ih
            scaleW = Double(cropped.width) / iw
            scaleH = Double(cropped.height) / ih
            img = cropped
        }
    }

    let req = VNRecognizeTextRequest()
    req.recognitionLevel = fast ? .fast : .accurate
    req.recognitionLanguages = languages
    req.usesLanguageCorrection = false

    let handler = VNImageRequestHandler(cgImage: img, options: [:])
    do {
        try handler.perform([req])
    } catch {
        return OCRResponse(ok: false, boxes: [], error: "Vision error: \(error.localizedDescription)")
    }

    var out: [OCRBox] = []
    for obs in req.results ?? [] {
        guard let top = obs.topCandidates(1).first else { continue }
        let bb = obs.boundingBox
        let lx = Double(bb.origin.x)
        let ly = Double(1.0 - bb.origin.y - bb.size.height)
        let lw = Double(bb.size.width)
        let lh = Double(bb.size.height)
        out.append(OCRBox(
            text: top.string,
            confidence: top.confidence,
            x: offX + lx * scaleW,
            y: offY + ly * scaleH,
            w: lw * scaleW,
            h: lh * scaleH
        ))
    }

    out.sort { a, b in
        if abs(a.y - b.y) > 0.015 { return a.y < b.y }
        return a.x < b.x
    }
    return OCRResponse(ok: true, boxes: out, error: nil)
}

let args = CommandLine.arguments
let encoder = JSONEncoder()

if args.count >= 2 && args[1] == "--daemon" {
    let decoder = JSONDecoder()
    while let line = readLine() {
        let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
        if trimmed.isEmpty { continue }
        if trimmed == "QUIT" { break }
        guard let data = trimmed.data(using: .utf8),
              let req = try? decoder.decode(OCRRequest.self, from: data) else {
            let errResp = OCRResponse(ok: false, boxes: [], error: "Invalid JSON request")
            if let outData = try? encoder.encode(errResp), let outStr = String(data: outData, encoding: .utf8) {
                print(outStr)
                fflush(stdout)
            }
            continue
        }
        let langs = (req.languages?.isEmpty == false) ? req.languages! : ["ja-JP", "en-US"]
        let resp = runOCR(path: req.path, crop: req.crop, languages: langs, fast: req.fast ?? false)
        if let outData = try? encoder.encode(resp), let outStr = String(data: outData, encoding: .utf8) {
            print(outStr)
            fflush(stdout)
        }
    }
    exit(0)
}

guard args.count >= 2 else {
    fputs("Usage: pjsk_vision_ocr --daemon | pjsk_vision_ocr <image_path> [crop_x crop_y crop_w crop_h]\n", stderr)
    exit(1)
}

var crop: [Double]? = nil
if args.count >= 6,
   let cx = Double(args[2]), let cy = Double(args[3]),
   let cw = Double(args[4]), let ch = Double(args[5]) {
    crop = [cx, cy, cw, ch]
}

let resp = runOCR(path: args[1], crop: crop, languages: ["ja-JP", "en-US"], fast: false)
if let outData = try? encoder.encode(resp), let outStr = String(data: outData, encoding: .utf8) {
    print(outStr)
}
exit(resp.ok ? 0 : 2)
