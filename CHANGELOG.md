# Changelog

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
