# NP545XLA documentation

Build guides, hardware acceptance records, and firmware research for Linux on the Samsung Galaxy Book Go 5G (NP545XLA / SC8180XP). The kernel, device trees, patches, and build tools are in this same repository.

For the hardware status as of **2026-12-16**, start with the [project README](../README.md). The NP545XLA-KA1TT now boots standalone from internal UFS (`1d84000.ufshc`, Samsung `KLUEG8UHDC-B0E1`, rebuilt 512 MiB 4Kn ESP + 237.7 GiB ext4 root with LUN 1–5 enforced read-only) into **Debian 13 - Latest (Samsung, Internal UFS)** (`--id ufs-latest`), combining the accelerated Debian desktop, built-in Audio (`qcadsp8180.mbn` + WCD9341/WSA881x), Wi-Fi, full daily Bluetooth (`np545xla-bluetooth 7.0.0-4` with read-only UFS DPP BD_ADDR automation, BLE/Classic HID, PipeWire A2DP/HFP `mSBC`/AVRCP audio, `s2idle` auto-reconnect, and cross-reboot persistence), 720p camera, MicroSD reader (`SDC2` / `sdhci_msm`), lid/backlight handling, dual USB-C kernel charging (`np545_charger` / `np545_battery`), bounded `s2idle` RTC + GPIO wake sleep charging with USB retention, UPower 1.90.9 writable charge thresholds, and `pmc8180c_lpg` RGB charging LEDs. The rescue USB remains intact with preserved rollback entries.

## Build and use

Follow the stages described in the [project build overview](../README.md#getting-started). Later builders depend on matching artifacts and menus from earlier stages; a clone does not include the ignored `output/` directory.

| Guide | Contents |
| --- | --- |
| [RAM diagnostic USB](usb-linux-diag.md) | Linux 7.0 baseline, native display, RTL8153 SSH, image verification, and recovery. |
| [Persistent Debian USB](usb-debian.md) | Debian 13 USB root filesystem, identity persistence, QEMU checks, and the base image. |
| [Daily desktop and lid](usb-daily.md) | Keyboard and touchpad mappings, desktop provisioning, Adreno integration, lid-edge fixes, and standard `/sys/class/backlight` brightness control + lid/sleep/DPMS blanking (`7.0.0-4`). |
| [Wi-Fi](debian-wifi.md) | QCA6390 firmware, PCIe0 single-lane PHY fix, and cold-boot observations. Association and browser acceptance are also recorded in the daily-desktop guide. |
| [GPU firmware](debian-gpu-firmware.md) | SQE, GMU, and signed ZAP firmware preparation. |
| [X11, Wayland, and Adreno](debian-graphics.md) | Rendering and presentation checks, physical desktop acceptance, and fallback sessions. |
| [Camera](debian-camera.md) | Separate GPIO166/UVC entry, repeated 720p capture, and known startup/decoder limits. |
| [MicroSD reader](debian-sdcard.md) | DSDT/IORT `SDC2` (`mmc@8804000`) analysis, `LDO17_E`/`LDO6_C` + `GPIO96` active-low DTB patching, UHS-I DDR50 R/W and `s2idle` acceptance, and 2026-12-10 promotion to Latest. |
| [Built-in audio](debian-audio.md) | Signed ADSP (`qcadsp8180.mbn`), APR QDSP6 (`q6asm`/`q6asm-dai` fixes), Slimbus (`SLM1`/`BAM5`, `qcom-ngd-ctrl` race fix), WCD9341/MBHC (1500 ms button debounce), dual SoundWire WSA881x (`GPIO 163` `vreg_spkr_amp` + resume retry), 4-PCM single-profile ALSA UCM2/PipeWire `HiFi` (`7.0.0-2` disjoint SLIMbus TX/RX isolation), KDE Firefox & `s2idle` acceptance, and 2026-12-12 promotion to Latest. |
| [Internal UFS storage](debian-ufs.md) | DSDT `PEP0.CPCC` power rails (`LDO9_C` 2.504 V, `LDO2_C` 1.200 V, `LDO15_E` 1.800 V), CX `operating-points-v2` + `limit-hs-gear = <3>` fix (810–884 MB/s read, 388 MB/s write, 0 PA/DL/UIC errors), double-layer LUN 1–5 read-only enforcement, offline LUN 1–5 + Windows firmware backup, 512 MiB 4Kn ESP rebuild, and USB-free internal UFS Debian 13 installation (2026-12-12). |
| [Battery](debian-battery.md) | Read-only power_supply module, discharge measurements, and timed s2idle energy measurement. |
| [Charging diagnostics](charge-diagnostics.md) | S2MM005 and BQ25710 read-only observations before active charging recovery. |
| [Charging keepalive](bq25710-keepalive.md) | Earlier isolated watchdog-refresh experiment and its acceptance results. |
| [USB-C hotplug and early Latest](usb-c-hotplug.md) | Progression from polling to GPIO101 interrupts, physical replug tests, and earlier promotion to Latest. |
| [Bluetooth](debian-bluetooth.md) | Full QCA6390 daily Bluetooth stack (`np545xla-bluetooth 7.0.0-4`), read-only UFS LUN 4 `DPP` `BT.PROVISION` BD_ADDR automation on generic DTB, patched BlueZ 5.82 `bluetoothd` Classic HID UAF fix, LightDM greeter audio isolation, BLE/Classic HID, PipeWire A2DP/HFP `mSBC`/AVRCP audio, `s2idle` auto-reconnect, and cross-reboot persistence (2026-12-16), plus earlier bring-up records. |
| [Bluetooth investigation](debian-bluetooth-reverse.md) | UART and firmware comparisons, GPIO170 ownership diagnosis, final automatic fix, and full-battery 5 V observations. |
| [Bluetooth and camera Latest](debian-latest-media.md) | 2026-11-09 integration of Bluetooth and UVC camera into Latest with `GPIO46` wakeup scoping and `Previous Latest` rollback. |
| [Power-supply & firmware input](power-supply.md) | Userspace power-supply bridge and early charging-control milestones ([firmware input](firmware-input.md), [daily power](daily-power.md), [daily power testing](daily-power-testing.md), [rollback removal](power-rollback-removal.md)). |
| [Sleep charging investigation](charge-sleep.md) | Early sleep-charging experiments ([passive charge](passive-charge.md), [charge maintenance](charge-maintenance.md), [charge startup PM](charge-startup.md), [daily suspend](daily-suspend.md)). |
| [Kernel charging & Latest promotion](kernel-charging.md) | Kernel `np545_charger` controller, OEM JEITA/aging/battery-guard policy, dual USB-C IC10/IC19 arbitration, UPower 1.90.9 writable thresholds, sibling `pmc8180c_lpg` RGB LEDs, and 2026-12-10 promotion to Latest. |
| [Kernel sleep charging](kernel-sleep-charging.md) | Bounded `s2idle` RTC (`rtc-pm8xxx`) maintenance, SC8180X USB retention, Wi-Fi sleep hook, overnight full-stop runs, and active-charging input wake. |
| [Kernel charging test guide](kernel-charging-test.md) | Build/install/promote procedures, atomic module refresh, runtime checks, LED/UPower verification, and `s2idle` test playbooks. |

## Reading the acceptance records

The guides preserve dated experiments, including failures and earlier default boot entries. Statements inside those records describe that experiment, not necessarily the currently installed menu. Current instructions identify Latest separately from the older Adreno, lid, battery, and charging tests.

Hardware claims are limited to the documented checks. For example, s2idle wake does not establish low idle power; Bluetooth pairing/audio acceptance does not enable Bluetooth-initiated system wake from `s2idle` or LE Audio/BAP; internal UFS `s2idle` R/W verification was recorded on battery while sleep-charging with an AC charger on internal UFS remains an optional follow-up check. QEMU tests cover boot packaging and recovery behavior, not Samsung peripherals.

Paths such as `output/bluetooth/enable/` identify local evidence retained during bring-up. They are not files shipped by a Git clone. The dated summaries, scripts, and patches are tracked here.

## Hardware research and historical plans

These documents retain the original investigation and planning context. Their old status lists and proposed mappings should not be used as the current hardware support matrix.

| Document | Scope |
| --- | --- |
| [Hardware overview](overview.md) | Original Ubuntu/ACPI boot investigation, debug UART, and firmware notes. |
| [ACPI analysis](acpi-analysis.md) | Firmware resource descriptions and subsystem hypotheses. |
| [Device-tree boot plan](dt-boot-plan.md) | Early bring-up strategy and task list. |
| [PXE boot plan](pxe-boot-plan.md) | Original PXE and USB-to-HTTP development path. |
| [ACPI-to-DTS map](dump/acpi-dts-map.md) | Resource-mapping reference; use later device-specific guides for verified corrections. |
| [Open DTS questions](../dts/QUESTIONS.md) | Historical mapping questions. |
| [Hardware dumps](dump/NP545XLA-hw-dump/) | ACPI tables, disassembly, and Windows device enumeration. |

## Related projects

- [Original NP545XLA-kernel repository](https://github.com/potassium-os/NP545XLA-kernel)
- [Surface Pro X Linux work](https://github.com/linux-surface/surface-pro-x)
- [aarch64-laptops](https://github.com/aarch64-laptops/build)
- [Kernel bugzilla #218512](https://bugzilla.kernel.org/show_bug.cgi?id=218512)

## License

GPL-2.0. See [LICENSE](../LICENSE).
