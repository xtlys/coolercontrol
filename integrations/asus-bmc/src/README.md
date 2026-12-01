# ASUS BMC adapter on blackwell0

This local Python adapter replaces the command runner of the official Custom Device
plugin. It implements the official CoolerControl device-service gRPC protocol. It
is not an upstream ASUS or CoolerControl driver. Original plugin files are backed
up under `/var/lib/coolercontrol/bmc-backups/`.

## Installation

Source and generated protocol bindings: `/opt/cc-bmc-adapter/`.
Service: `cc-bmc-adapter.service`; CoolerControl orders startup after it.
Plugin manifest: `/var/lib/coolercontrol/plugins/custom-device/manifest.toml`.
Protocol bindings were generated from the official 0.2.1 protocol definitions.
Dependencies are Ubuntu `python3-grpcio`, `python3-protobuf`.

State/backups: `/var/lib/coolercontrol/bmc-adapter/`.
Web view: `/plugins/custom-device/ui/index.html` on the CoolerControl server.
Monitoring JSON: `/plugins/custom-device/ui/bmc-status.json` (authenticated).

## Hardware contract verified on BMC 2.01, board Pro WS W890E-SAGE SE

- `0x30 0x13 0x01 0`: PWM count.
- `0x30 0x13 0x03 0`: existence flags and display order.
- `0x30 0x13 0x00 <zone>`: 32-byte label, source, TCC max, current
  five-point curve, generic five-point curve (54 response bytes).
- `0x30 0x0f <zone>`: mode plus five temperature/duty pairs (11 bytes).
- `0x30 0x0e <mode> <zone> <five pairs>`: changes curve and SHARED board mode.
  Mode 0 = generic, 3 = full speed, 4 = custom. Never assume per-zone modes.
- The documented `0x30 0x13 0x02` curve setter returned length-invalid here;
  it is not used by this implementation.

CPU_FAN and CPU_OPT share zone 0. Only CPU_FAN is a writable owner.
Only mapped, present zones with a previously observed valid RPM are writable.
Unmapped, absent, or discrete-only channels remain read-only.

## Controls

Fixed duty range: integer 20–100%. The firmware curve is a plateau at the requested
value up to 65C, with full speed at 70C and above. The UI percent is a configured
setpoint, not a measured PWM. Firmware curves require exactly five increasing
temperature points, non-decreasing duty, and the same full-speed safety boundary.
Firmware temperature source is the BMC CPU temperature. Other temperature sources
must use software control; unsupported requests are rejected.

Every write is backed up, read back, and checked against other zones. Errors reach
the gRPC/REST client. Reset restores the baseline curve. Shared generic mode is
restored when the final managed zone is reset; other managed zones keep custom mode.
Hardware full-speed protection remains in the BMC if the process stops.

## Monitoring and alarms

Fans are discovered from IPMI SDR. All six RPM thresholds, BMC condition flags,
zero versus missing readings, and disappearance of previously readable sensors are
retained. Vendor-specific discrete masks are displayed as raw bitmasks with a warning,
not assigned an invented meaning. Polls run after a 10-second idle interval (a full
poll currently takes roughly 6 seconds). A 60-second-old sample is invalidated.

The built-in CoolerControl rules watch BMC hardware alarms, stale/failed collection,
and CPU temperature above 90C. They use 10-second trigger/recovery delays and
5-minute repeats. Desktop notifications and recovery notifications are enabled;
the browser/desktop client must permit notifications. No email, third-party messages,
automatic shutdown, or automatic changes to vendor alarm thresholds are configured.

Logs: `journalctl -u cc-bmc-adapter`; last 200 transitions also persist in events.json.

## Validation on 2026-12-01

11 unit cases: upper/lower critical parsing, hysteresis, missing vs zero, discrete
masks, nonfinite values, rejected duty/duplicate owner, readback failure propagation,
small-curve write/reset, shared mode handling, stale data, alarm recovery and read failure.

Hardware test via gRPC: original non-full-speed curve points +3 percentage points;
CPU_FAN 1560 -> 1680 -> 1560 RPM, CPU 29C; other curves unchanged; all modes/curves
restored exactly. Report: `verified-plus3.json`. A prior direct IPMI trial gave
1560 -> 1800 RPM at 30C, also restored. No 90% test was performed.

The native alert engine was tested with a temporary clearly labelled rule through
Active -> Inactive; that rule was deleted. Actual CHA_FAN2/CHA_FAN3 alarms remain.
No claim is made that every physical header has a working tachometer or independent
control, or that every vendor-specific discrete event meaning is decoded.

## PUMP calibration update (1.1.0)

This supersedes the PUMP range/full-speed details above. The user confirmed that
excessive duty can stall this pump due to its power limitation.

`calibration.json` configures CPU_FAN (display name PUMP): UI 100% = actual command
80%, with a linear mapping and rounding to integer hardware duty. UI 50% = actual
40%; UI 90% = actual 72%. Minimum UI duty is 25%, retaining an actual 20% minimum.
Other channels are unscaled. Native status reverses the mapping; the monitoring
page shows both the UI curve and hardware readback curve. RPM remains unscaled.

The 70C and 100C PUMP curve endpoints now command at most 80%, not hardware 100%.
Reset restores the original physical curve with values above 80% clipped to 80%.
The BMC therefore remains in its shared custom mode even with no user fixed-duty
selection; other zones keep their curves. Startup and polling reapply this limit
if a generic/full-speed mode or an over-limit PUMP curve is observed. External BMC
commands and autonomous firmware protections are outside this software's control.

15 isolated unit tests passed, including forward/reverse mapping, unchanged other
channels, capped reset and idempotent enforcement. A dry-run gRPC status check
confirmed UI 100% with an actual 80% command without running the pump at that value.
Hardware verification uses UI first point 29% -> actual 23% (only +3 physical
percentage points), then restores the capped default. See calibration-verification.json.

## Visibility and flowmeter supply (1.1.1)

Current no-RPM channels are disabled through CoolerControl's channel settings:
NCT6799 fan4/fan5; BMC CPU_OPT, CHA_FAN5, W_PUMP+, PSU1 FAN, PSU2 FAN,
PSU1 Slow FAN1, PSU2 Slow FAN1. The BMC monitor table uses visibility.json to
hide the same BMC entries. Explicit 0 RPM readings remain visible.

fixed-outputs.json pins CHA_FAN2 to actual 100% for its 12V flowmeter. It is
read-only in the normal UI. Startup and polling preserve this fixed supply;
reset does not restore its old 20% curve. Requests to lower it are rejected.
PUMP uses the capped default [20C:20%,45C:40%,65C:70%,70C:80%,100C:80%]
in hardware duty, with the existing UI scaling unchanged.

17 unit tests passed, including the fixed-supply reset and PUMP reset preserving
CHA_FAN2. REST verification confirmed all nine disabled channels are absent,
CHA_FAN2 rejects lowering, and both hardware curves match these settings.
