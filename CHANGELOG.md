# Changelog

## 0.8.4
- Strip ANSI terminal sequences before parsing accepted-share speed reports.
- Retry a missing PSU reading once when CPU is below 78°C and configured pump guard is healthy; no stale required temperatures.
- Distinguish sensor loss from critical heat: after 30 s cool healthy readings, preserve prior thermal caps and use normal ramp. Critical heat still requires slow thermal recovery.
- Read-only IT8688E SIV 60050607 fan, motherboard VRM and PCH telemetry; opt-in pump RPM guard, disabled by default.
- Parse valid sensor JSON even when an unrelated sensor reports a nonzero exit; count PSU retries.

## 0.8.3
- CPU soft reduction at 78°C; hard cap 82°C and stop 85°C unchanged.
- Require 120 s of continuous cool samples before restoring a thermal cap; repeated CPU retries back off to 600 s.
- 30 s cooldown after critical temperature or sensor loss; missing load measurement stops mining after 12 s.
- Recent accepted-share local speed mean, startup samples excluded; session restart counter and TERM fallback.

## 0.8.2
- Full read-only CPU/PSU telemetry including case temperature, output power and fan RPM.
- Standalone --status command.
- Explicit first-install payout menu with 30-second timeout and custom wallet/pool.
- Preserve existing config during upgrades; explicit --configure for payout changes.
- Migrate AMD64 and optional HX1000i fan helper out of ARM project.

## 0.8.1
- Recover legacy inline ccminer CLI arguments and active child process settings.
- Topology discovery, sensor label parsing, configuration validation and rollback.

## 0.8
- Adaptive mining levels, own-miner CPU accounting, thermal hysteresis, advisory game detection.
