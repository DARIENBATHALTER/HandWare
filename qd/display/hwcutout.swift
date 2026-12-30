// hwcutout in.jpg out.png -- lift the main subject(s) out of a photo.
// Writes an 8-bit mask the size of the (EXIF-upright) picture; exit 2 = no subject.
import Foundation
import Vision
import CoreImage
import ImageIO
import UniformTypeIdentifiers
let a = CommandLine.arguments
guard a.count == 3, let ci = CIImage(contentsOf: URL(fileURLWithPath: a[1]), options: [.applyOrientationProperty: true]) else { exit(1) }
let h = VNImageRequestHandler(ciImage: ci), q = VNGenerateForegroundInstanceMaskRequest()
do {
    try h.perform([q])
    guard let r = q.results?.first, !r.allInstances.isEmpty else { exit(2) }
    let m = CIImage(cvPixelBuffer: try r.generateScaledMaskForImage(forInstances: r.allInstances, from: h))
    let ctx = CIContext()
    guard let g = ctx.createCGImage(m, from: m.extent, format: .L8, colorSpace: CGColorSpaceCreateDeviceGray()),
          let d = CGImageDestinationCreateWithURL(URL(fileURLWithPath: a[2]) as CFURL, UTType.png.identifier as CFString, 1, nil) else { exit(1) }
    CGImageDestinationAddImage(d, g, nil)
    exit(CGImageDestinationFinalize(d) ? 0 : 1)
} catch { exit(1) }
