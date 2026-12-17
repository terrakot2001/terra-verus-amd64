# Terra Verus AMD64 — v0.8.4

Adaptive Verus CPU mining controller for Linux desktops, designed for AMD Ryzen 9 5950X (two eight-core L3 domains) and Corsair HX1000i PSU telemetry. The separate ARM64 project is [verus-arm-installer](https://github.com/terrakot2001/verus-arm-installer).

[Polish instructions](README.pl.md)

## Update (existing installation)

As the desktop user, NOT root:

```sh
git clone https://github.com/terrakot2001/terra-verus-amd64.git
cd terra-verus-amd64
bash install.sh --check
bash install.sh
```

If already cloned, use `git pull --ff-only` instead. The installer preserves existing pool, wallet, miner path, unit and autostart. If configuration is missing, it attempts static recovery from old Python source or a running ccminer child; ambiguous settings require explicit configuration. It backs up the old files before an update and attempts rollback if startup fails.

## Fresh install (explicit mining opt-in)

Requirements: x86-64 Linux, Python 3.10+, systemd user session, util-linux/taskset, lm-sensors/sensors, AMD k10temp and Corsair corsairpsu sensors. Optional nvidia-smi. Auto topology requires two L3 groups of eight physical cores; a manual list of eight physical-core threads is supported. A compatible ccminer is required. Use your existing binary or inspect and run `bash setup-miner.sh` (pinned upstream AVX2 release, requires upstream SHA256; refuses ambiguous assets and never replaces an existing binary). No binary is bundled.

Run `bash install.sh`. The interactive prompt clearly identifies the project owner's public wallet and pool:

- 0 (or 30-second timeout): project owner's wallet, verus.farm:9999. **Mining payouts go to the project owner.**
- 1: enter your own VRSC wallet, pool URL and optional worker name. Payouts follow your chosen settings.

The default is only used on first install or explicitly requested reconfiguration; updates never silently change payouts. A non-interactive fresh install requires `--config` or explicit `--use-default`. To change an existing wallet, run `bash install.sh --configure` or provide your private JSON via `--config`. Config lives in ~/.local/share/terra-verus-amd64/config.json; never commit private settings. Password is x for the interactive options; a JSON config permits a different password.

The service is installed but NOT started automatically on first install. After checking configuration, explicitly enable mining:

```sh
systemctl --user enable --now terra-verus-amd64.service
```

## Telemetry and operation

```sh
python3 controller.py --status
journalctl --user -u terra-verus-amd64.service -f
systemctl --user status terra-verus-amd64.service
systemctl --user disable --now terra-verus-amd64.service
bash install.sh --rollback
```

The status command reads sensors only; it does not start mining and needs no wallet. The running controller reports CPU Tctl, PSU VRM, PSU case temperature, PSU DC output watts, fan RPM, mining thread count, foreground CPU demand and game/GPU state every 20 seconds and on thread-count changes. Missing optional sensors show n/a. Missing required CPU/VRM sensors stop mining; recovery needs valid cool readings. PSU DC power is output, not wall power. Temperature checks are periodic and are not a substitute for firmware protections.

| Sensor | Reduce | Cap at two | Stop | Recovery |
| --- | --- | --- | --- | --- |
| CPU Tctl | >=78°C, step every 10 s | >=82°C | >=85°C | <=72°C |
| PSU VRM | — | >=62°C | >=65°C | <=60°C |

Thermal cap recovery requires 120 seconds of continuous cool readings (CPU <=72°C, VRM <=60°C respectively); CPU failed retries back off up to 600 s. Hard stop or missing required sensors require 30 seconds of continuous cool valid readings before restarting at two threads. A missing PSU reading gets one immediate retry if CPU is below 78°C and an enabled pump guard is healthy; if retry fails, mining stops. No stale required sensor values are substituted. Recovery from sensor loss preserves previous thermal caps rather than imposing new thermal caps, while critical temperature retains the slow recovery. Missing foreground-load measurements for 12 seconds stop mining. Status includes a mean of reported accepted-share local speeds over the last 120 seconds (first 10 seconds after each launch excluded), not pool-side effective speed, plus successful restarts in the current controller session. No samples means n/a.

Optional read-only motherboard monitoring: exact Gigabyte SIV 60050607 IT8688E mapping (CPU_FAN, SYS_FAN1/2/3, CPU_OPT; motherboard VRM and PCH). Unrecognized/ambiguous boards are not guessed. `pump_guard` is disabled by default (null or absent). Only after physically confirming the pump channel and its normal minimum RPM, set `"pump_guard": {"channel": 1, "min_rpm": 1000}` in the private config as an example (not a universal safe threshold); restart the service. Missing or below-threshold configured RPM stops mining immediately; recovery requires 30 s of cool valid healthy readings. RPM is not proof of coolant flow. The controller does not change PWM, pump speed or BIOS settings. Mapping: [upstream IT87 SIV configuration](https://github.com/frankcrawford/it87/blob/master/Sensors%20configs/Gigabyte/configs/gigabyte-it87-amd.conf).

One logical thread per physical core in one L3 domain; 2/4/6/8-thread ramp and own-miner CPU accounting. Steam/Proton/Wine and NVIDIA activity are advisory. Idle scheduling helps preserve desktop responsiveness; no guarantee of zero FPS impact.

The separately migrated `install-hx1000i-fan.sh` is an optional **root** installer for an independent fan-control service. It changes physical fan settings. Inspect it before using; do not reinstall a working fan service merely to update the mining controller. The mining controller never calls liquidctl or writes fan settings. No changes to ARM mining, the node, OpenPort or OMV.

## Testing

```sh
python3 controller.py --self-test
python3 -m unittest discover -s tests -v
for f in install.sh setup-miner.sh install-hx1000i-fan.sh; do bash -n "$f" || exit 1; done
```

Tests use synthetic data, not live mining. Physical Ryzen 5950X/HX1000i validation and accepted-share verification remain necessary. Startup checks do not verify pool connectivity. Source-only; no third-party binaries bundled. No license grant selected yet.
