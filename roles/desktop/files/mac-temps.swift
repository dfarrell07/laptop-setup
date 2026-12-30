// The GPU, SSD and SoC die temperatures for the bar (macOS, Apple Silicon), without root: the HID temperature sensors that
// macmon does not report. Prints "gpu N", "ssd N" and "soc N" in whole °C, each only when a sensor gives it.
import Foundation

@_silgen_name("IOHIDEventSystemClientCreate") func create(_ a: CFAllocator?) -> Unmanaged<AnyObject>?
@_silgen_name("IOHIDEventSystemClientSetMatching") func match(_ c: AnyObject, _ d: CFDictionary) -> Int32
@_silgen_name("IOHIDEventSystemClientCopyServices") func copyServices(_ c: AnyObject) -> Unmanaged<CFArray>?
@_silgen_name("IOHIDServiceClientCopyProperty") func property(_ s: AnyObject, _ k: CFString) -> Unmanaged<AnyObject>?
@_silgen_name("IOHIDServiceClientCopyEvent") func copyEvent(_ s: AnyObject, _ t: Int64, _ o: Int32, _ ts: Int64) -> Unmanaged<AnyObject>?
@_silgen_name("IOHIDEventGetFloatValue") func value(_ e: AnyObject, _ f: Int32) -> Double

let temperature: Int64 = 15
guard let client = create(kCFAllocatorDefault)?.takeRetainedValue() else { exit(1) }
_ = match(client, ["PrimaryUsagePage": 0xff00, "PrimaryUsage": 5] as CFDictionary)
var ssd: Double?, gpu: Double?, soc: Double?
for service in (copyServices(client)?.takeRetainedValue() as [AnyObject]?) ?? [] {
    guard let name = property(service, "Product" as CFString)?.takeRetainedValue() as? String,
          let event = copyEvent(service, temperature, 0, 0)?.takeRetainedValue() else { continue }
    let degrees = value(event, Int32(temperature) << 16)
    guard degrees > 0, degrees < 150 else { continue }
    if name.hasPrefix("NAND ") { ssd = max(ssd ?? 0, degrees) }
    if name.hasPrefix("SOC ") || name.hasPrefix("PMGR SOC ") { soc = max(soc ?? 0, degrees) }
    // a powered-down GPU reads a flat 30, which is not its temperature
    if name.hasPrefix("GPU "), degrees != 30 { gpu = max(gpu ?? 0, degrees) }
}
if let gpu { print("gpu", Int(gpu)) }
if let ssd { print("ssd", Int(ssd)) }
if let soc { print("soc", Int(soc)) }
