# NP545XLA Kernel

Linux bring-up for the Samsung Galaxy Book Go 5G (NP545XLA, Snapdragon 8cx Gen 2 / SC8180XP). This repository contains the board device tree, Linux 7.0 patches, USB boot builders, Debian integration, and hardware investigation records.

**Status as of 2026-12-19:** the NP545XLA-KA1TT runs a standalone Debian 13 desktop directly from its built-in 256 GB UFS 3.0 storage (`1d84000.ufshc`, rebuilt 512 MiB 4Kn ESP + 237.7 GiB ext4 root with Qualcomm LUN 1–5 strictly enforced read-only), with accelerated X11/Wayland sessions, built-in Audio (`qcadsp8180.mbn` + WCD9341/WSA881x), full daily Bluetooth (read-only UFS DPP BD_ADDR automation on a generic DTB, Classic/BLE HID peripherals, PipeWire A2DP/HFP 16 kHz `mSBC`/AVRCP audio, `s2idle` auto-reconnect, and cross-reboot bonding persistence), built-in keyboard and touchpad, Wi-Fi, on-demand power-gated 720p UVC camera (`0 mW` idle, zero `usb 1-2` `reset-resume`, FFmpeg 7.1 MJPEG fix, PipeWire/Portal + Chromium/Firefox WebRTC video conferencing), and MicroSD card reader (`SDC2` / `sdhci_msm`, UHS-I DDR50). The standalone internal UFS entry **Debian 13 - Latest (Samsung, Internal UFS)** (`--id ufs-latest`, `np545.ufs=1 np545.root_bus=ufs`) combines that desktop with lid-edge `s2idle` and backlight control, the dual-port kernel USB-C controller (`np545_charger` / `np545_battery` / `np545_dp_hpd` across IC10 and IC19 with automatic PDO selection, OEM JEITA/aging protections, QMP Combo PHY + `PS5169` + `SM5504` orientation/AltMode muxing, 5 V VBUS OTG control, `&mdss_dp0`/`&mdss_dp1` DP AltMode HPD bridging, and verified clean `rmmod` / `systemctl reboot` / `reboot -f` teardown), bounded `s2idle` RTC + attributed GPIO wake sleep charging, UPower 1.90.9 writable charge thresholds, and `pmc8180c_lpg` RGB charging LEDs. The persistent USB drive remains intact as an independent rescue medium. This remains a board bring-up project with a staged build process.

## Hardware status

These results describe the tested laptop and recorded configurations. They do not establish support for every NP545XLA variant or every peripheral combination. See the linked records for test windows, firmware, and rollback procedures.

| Subsystem | Verified result | Scope and remaining work |
| --- | --- | --- |
| Boot and root filesystem | Linux 7.0; standalone Debian 13 on internal UFS LUN 0 (`gpt1` 512 MiB 4Kn FAT32 ESP + `gpt2` 237.7 GiB ext4 root) verified with USB-free cold boot, persistence, and SSH; rescue USB retained. | Internal UFS uses `src/build-ufs-esp.py` + `/debian-init-ufs` with SHA-256 verification and onboard RAM diagnostic rescue. [Internal UFS](docs/debian-ufs.md) · [USB guide](docs/usb-debian.md) |
| Internal display and GPU | Native 1920x1080 eDP; Mesa Freedreno FD680 acceleration in Xfce X11 and Wayland, with pixel and presentation checks. | Uses A680 GBIF/GMEM fixes and unified DRM. The recorded continuous GPU workload was 100 seconds. [Graphics](docs/debian-graphics.md) |
| Built-in keyboard and touchpad | Physical typing, pointer movement, and clicks verified. | Requires the corrected GPIO125/GPIO104 mappings, keyboard module, and input classification rule. [Daily desktop](docs/usb-daily.md) |
| Wi-Fi | QCA6390 PCIe enumeration, 5 GHz association, automatic reconnection across `s2idle` via `np545xla-usb-retention-wifi-sleep 1.0-5`, and wireless HTTPS verified. | Requires the PCIe0 single-lane PHY fix and firmware. [Wi-Fi](docs/debian-wifi.md) · [Sleep charging](docs/kernel-sleep-charging.md) |
| USB Ethernet | RTL8153 networking and SSH verified. | Used for bring-up and recovery. [Diagnostics](docs/usb-linux-diag.md) |
| Lid and backlight | Repeated lid-close `s2idle` and lid-open wake (`GPIO50` alternating PDC edges); immediate lid-driven blanking, DRM DPMS Turn-off-screen blanking via `drm_panel_follower` (`pmic@5/pwm` `panel = <&edp_panel>`), `s2idle` PWM ch4 (`0xbc00`) save/restore, and standard `/sys/class/backlight/np545_backlight` (`0–511` linear, `bl_power`, `systemd-logind` / Plasma Wayland PowerDevil / `systemd-backlight`) verified in `np545xla-sleep-backlight 7.0.0-4`. | Zero kernel rebuild (`drm_panel_follower` built into 7.0.0); `panel-edp` stays independent of backlight driver (no probe-defer black screen); coexists with sibling `led-controller` RGB LEDs. [Lid and backlight](docs/usb-daily.md#合盖开关和睡眠) |
| Battery and UPower | Kernel `np545_battery` read-only SBS gauge reporting, health/cell/MFR guard telemetry, and writable `charge_control_start_threshold` (`1–95%` / `0` auto) + `charge_control_end_threshold` (`50–100%`, persisted across reboot) + `charge_behaviour` verified with Debian 13 UPower 1.90.9 `EnableChargeThreshold`. | Cold-boot service ordering (`Before=upower.service`) and stock module replacement verified in Latest. [Kernel charging](docs/kernel-charging.md) · [Battery](docs/debian-battery.md) |
| USB-C charging, mux, OTG, and sleep maintenance | Dual USB-C kernel charging (`np545_charger` on IC10/GPIO101 and IC19/GPIO119, with SAR1 `I2C5` moved to `GPIO121/122`), dynamic Fixed PDO `<= 15 V` + automatic 5 V/suboptimal PDO upgrade, OEM JEITA/aging profiles, Type-C `port0`/`port1` reporting, bounded `s2idle` RTC (`rtc-pm8xxx`) + attributed offline/active GPIO wake maintenance, and SC8180X USB root retention verified and promoted to Latest on 2026-12-10. Upgraded on 2026-12-17 (zero kernel `Image` rebuild, `ufs-a14ff57a…dtb` + `np545_dp_hpd.ko` + `np545_charger.ko`) with dual QMP Combo PHY `orientation-switch`/`mode-switch`, Parade `PS5169` redrivers (`i2c14 @ 0x28`, `i2c11 @ 0x30`, chip ID `0x69`/`0x87`), `SM5504` USB2 switches (`4-0014`, `7-0014`), 5 V VBUS OTG (`GPIO 13`/`14` + `S2MM005 0x91`), and S2MM005 `0xff01` DP AltMode VDM negotiation. Updated on 2026-12-19 (`np545_charger.ko` `a6566b8f…`) to fix LIFO devres `modprobe -r` UAF (`typec_mux_set`) and `reboot -f` `shutdown_driver()` `system_transition_mutex` deadlock, verified via `qa-usbc-shutdown` QEMU + live `systemctl restart`, `systemctl reboot`, and `reboot -f`. | Live UFS boot verified `port1` PD muxing (`sm5504=0x24 ps5169=0xc0/0xd0 mux=usb3`), dual `PS5169`/`SM5504`/QMP binding, 1-cycle `s2idle` resume, live module unload/reload, and clean normal + forced reboots (`RO_VIOLATIONS=0`). Physical passive Type-C OTG CC1/CC2 plug-in tests and a pre-existing standalone-UFS cold-boot `88ed000.phy`/`a800000.usb` timeout (when UEFI skips `USB30_SEC` without a boot-time USB device on Port 1) remain outside the verified matrix. [USB-C mux/OTG/DP](docs/usb-c-hotplug.md#双口-usb-c-正反插-mux5v-otg-供电与-displayport-altmode2026-12-17) · [Kernel charging](docs/kernel-charging.md) · [Sleep charging](docs/kernel-sleep-charging.md) |
| Charging LEDs | `pmc8180c_lpg` RGB charging indicators (`red:charging`, `green:charging`, `blue:status`) bound via sibling `/soc@0/spmi@c440000/pmic@5/led-controller` (`qcom-spmi-lpg`) coexisting with `np545-sleep-backlight` (`0xbc00` untouched); `-ENOLINK` unplug suppresses false red blink and logs `link failure`. | Verified via sysfs triggers and PMIC `0-05` TRILED `0xd046` register transitions (`80`/`40`). [Kernel charging](docs/kernel-charging.md) |
| Bluetooth | Full daily stack verified on 2026-12-16 (`np545xla-bluetooth 7.0.0-4`, generic UFS DTB without hardcoded `local-bd-address` + read-only UFS LUN 4 `DPP` `BT.PROVISION` BD_ADDR loader): concurrent Classic HID keyboard (`Logitech K380`), BLE HoG mouse (`Xiaomi Mi DMMS2` via `/dev/uhid` + UPower `Battery1`), and headphones (`Apple AirPods Max`), PipeWire A2DP playback + HFP 16 kHz `mSBC` wideband mic capture over QCA6390 HCI UART eSCO + AVRCP `/dev/uinput` controls, patched BlueZ 5.82 `bluetoothd` fixing Classic HID `idev->rec` discovery UAF, `s2idle` auto-reconnect, and cross-reboot bonding persistence. | Requires `GPIO170` APSS eGPIO ownership and zero kernel `Image` rebuild; `GPIO46` Bluetooth-initiated system wake from `s2idle` remains intentionally disabled, Debian `trixie/main` omits FDK-AAC, and LE Audio/BAP remains disabled. [Bluetooth](docs/debian-bluetooth.md) · [Latest media](docs/debian-latest-media.md) |
| Camera | Built-in USB UVC camera (`GPIO166`, Chicony `04f2:b72f`) upgraded on 2026-12-16 (`np545xla-camera 7.0.0-4`, zero kernel `Image` rebuild): DTB `/camera-power` + `np545_camera_power.ko` on-demand refcounted power gating (`0 mW` idle, 380 ms cold power-on, **0** `usb 1-2` `reset-resume` across `s2idle` & plugged-in sleep charging); out-of-tree `uvcvideo.ko` `np545_fix_mjpeg_app=Y` in-place `APP1 -> COM` sanitizer fixing FFmpeg 7.1 MJPEG (`-err_detect explode` 300 frames, 0 errors); permanent PipeWire `Video/Source` daemon (`np545xla-camera-pw`, ~1.3 MiB idle, WirePlumber single-source dedup, `30.03 fps` 720p30 `pipewiresrc`), ARM64 `np545xla-pw-v4l2` preload shim, and full-duplex 720p video+audio WebRTC verified in Chromium 156 & Firefox ESR 153. | Legacy tools calling `stat("/dev/video0")` before `open()` should run via `np545xla-camera-ctl run -- <cmd>` (or set `policy=always-on`), and PipeWire V4L2 apps on ARM64 Debian 13 should use `np545xla-pw-v4l2` to bypass upstream `pipewire-v4l2 1.4.2-1` `pthread_once` recursion. [Camera](docs/debian-camera.md) · [Latest media](docs/debian-latest-media.md) |
| MicroSD reader | Built-in `SDC2` (`mmc@8804000`, upstream `sdhci_msm`, `LDO17_E` 2.96 V `vmmc`, `LDO6_C` 1.80/2.96 V `vqmmc`, `GPIO96` active-low CD, `GIC_SPI 204/222`, SID `0x6a0`) enumerated SanDisk 7.40 GiB SDHC in UHS-I DDR50 (`50 MHz`, 4-bit, `1.80 V`) with 16 MiB SHA-256 read/write (39.1 MB/s cold read, 0 `err_stats`) and `s2idle` resume verified; promoted to Latest on 2026-12-10. | Requires no kernel `Image` rebuild (`CONFIG_MMC_SDHCI_MSM=y` built-in); upstream `sc8180x_pdc_map` lacks `{96, 73}` so `s2idle` insertion does not wake the AP, and `gcc_sdcc2_apps_clk_src` logs one harmless probe-time RCG warning before `gpll9` enable. [MicroSD](docs/debian-sdcard.md) |
| Internal UFS | Built-in `1d84000.ufshc` (Samsung `KLUEG8UHDC-B0E1`, 4Kn) enabled with DSDT `CPCC` rails (`LDO9_C` 2.504 V, `LDO2_C` 1.200 V, `LDO15_E` 1.800 V), CX `operating-points-v2`, and `limit-hs-gear = <3>`; 810–884 MB/s direct read, 388 MB/s direct write, 0 PA/DL/UIC/PM errors across >14 GiB R/W and 3 `s2idle` cycles; LUN 1–5 enforced read-only (`BLKROSET` + `UDISKS_IGNORE=1`, `EPERM` write rejection); USB-free Debian 13 boot verified on 2026-12-12. | Uses `HS_GEAR3 Rate-B` because upstream `sm8150` HS-G4 PHY tables cause M-PHY PA/DL NAC errors on SC8180XP traces; LUN 1–5 + Windows firmware offline backup completed before repartitioning LUN 0. [Internal UFS](docs/debian-ufs.md) |
| Built-in audio | Signed ADSP (`qcadsp8180.mbn`), APR QDSP6, Slimbus (`SLM1`), WCD9341/MBHC, and dual WSA881x speakers with 4-PCM ALSA UCM2/PipeWire `HiFi`, Firefox playback, and `s2idle` resume verified and promoted to Latest on 2026-12-12; `np545xla-audio 7.0.0-2` (2026-12-16) adds disjoint SLIMbus TX/RX UCM2 isolation (`HiFi-NP545XLA.conf`) for clean coexistence with Bluetooth audio. | Requires signed `qcadsp8180.mbn` + `np545xla-audio.service` and `GPIO 163` speaker amp enable. [Built-in audio](docs/debian-audio.md) |
| External display (USB-C DisplayPort) | `&mdss_dp0` (`ae90000`, `card0-DP-1`) and `&mdss_dp1` (`ae98000`, `card0-DP-2`) enabled and bound to `msm_dpu` alongside `card0-eDP-1` via persistent `np545_dp_hpd.ko` DRM HPD bridges (`dp0_hpd`/`dp1_hpd` enabled), S2MM005 `0xff01` DP AltMode VDM state machine, AUX/SBU GPIO muxes, and `PS5169` / QMP Combo PHY lane switching (2026-12-17). | Driver binding, DRM connectors, HPD bridge registration, and `s2idle` coexistence are verified on hardware; physical external DP monitor hotplug and modeset output await user monitor testing. [USB-C mux/OTG/DP](docs/usb-c-hotplug.md#双口-usb-c-正反插-mux5v-otg-供电与-displayport-altmode2026-12-17) |
| WWAN, debug UART | No successful end-to-end acceptance is recorded in the current bring-up. | Hardware descriptions and enabled device-tree nodes alone are not proof of working support. |

## Boot entries and known limits

The following names apply to the upgraded test USB. A freshly built base Debian image has an earlier menu until the corresponding upgrades are installed. Debian entries share the USB root filesystem and accounts; selecting another entry changes its kernel, device tree, and enabled services.

| Entry | Purpose |
| --- | --- |
| **Latest (Samsung)** (`--id latest-charging`) | Current default (promoted 2026-12-10, `Image-1e11af10…`, `sdcard-e7fb2222…dtb`, `np545.latestcharge=1 np545.sdcard=1`): accelerated Adreno desktop, Wi-Fi, Bluetooth, camera, MicroSD (`SDC2` UHS-I DDR50), lid-edge + backlight, dual USB-C kernel charging (IC10/IC19), `s2idle` RTC + offline/active GPIO wake charging maintenance with USB retention, UPower writable thresholds, and `pmc8180c_lpg` RGB charging LEDs. |
| **Previous Latest - before MicroSD (Samsung)** (`--id latest-pre-sdcard`) | Preserved byte-identical pre-MicroSD Latest rollback (`latestcharge-ef8ec2c1…dtb`). |
| **Previous Latest - before dual USB-C + sleep charging (Samsung)** (`--id latest-media`) | Preserved byte-identical rollback (`Image-163b71d2…`): Adreno desktop with Bluetooth, camera, and single-port charging. |
| **Previous Latest - before Bluetooth + camera (Samsung)** | Earlier Latest rollback retained from the 2026-11-09 media integration. |
| **Adreno unified DRM trial (Samsung)** / **daily desktop (Samsung)** | Earlier accelerated and software-rendered desktop fallbacks. |
| **Standalone feature trials** (`dual-input-wake`, `dual-port-charging`, `sleep-input-attach`, `sleep-usb-retention`, `QCA6390 Bluetooth test`, `Camera 720p test`) | Isolated one-shot comparison entries preserved for regression testing. |
| **Samsung DT + native display** | RAM diagnostics and wired SSH recovery. |

Bluetooth and the built-in camera were integrated into Latest on 2026-11-09 ([Latest media](docs/debian-latest-media.md)). On 2026-12-10, dual USB-C kernel charging, automatic 5 V / suboptimal PDO upgrade, `s2idle` RTC + active/offline GPIO wake charging maintenance, USB root retention, UPower 1.90.9 writable start/end thresholds, and `pmc8180c_lpg` RGB charging LEDs were verified on hardware and promoted to **Latest (Samsung)** ([Kernel charging](docs/kernel-charging.md#双口睡眠维护充电灯与-upower-整合晋升-latest2026-12-10)). Earlier fallback entries and ESP EFI backups remain preserved.

Remaining limits: WWAN and debug UART remain unvalidated; physical passive Type-C OTG CC1/CC2 peripheral plug-in and physical USB-C DisplayPort monitor hotplug await peripheral testing, and Port 1 (`88ed000.phy`/`a800000.usb`) retains a pre-existing standalone-UFS cold-boot PHY timeout when UEFI skips `USB30_SEC`; Bluetooth-initiated system wake from `s2idle` is intentionally disabled (`GPIO46` system wakeup off) and LE Audio/BAP + FDK-AAC are not enabled in Debian `trixie/main`; internal UFS `s2idle` R/W tests were recorded on battery (plugged-in sleep-charging R/W on internal UFS is an optional follow-up).

## Getting started

Use this fork for the Debian USB bring-up:

```sh
git clone --branch dev https://github.com/liurunliang/NP545XLA-kernel.git
cd NP545XLA-kernel
```

Feature work may be ahead of `dev` on a topic branch (e.g. `dev-clean`). Use a revision containing the scripts and patches required by the selected guide; the 2026-12-10 unified Latest promotion builds on `d3bc28a`.

The active packaging environment is the remote Debian 13 (`trixie`) host `liurunliang@10.86.106.202` (`x86_64` host running an ARM64 Debian 13 container/chroot via `qemu-user-binfmt` for `src/build-*.sh` scripts that enforce `arm64`/`aarch64`, replacing the earlier local Apple Silicon Lima VM due to local disk space constraints); a native ARM64 Debian 13 environment also works. Keep the kernel source, object directory, and matching artifacts from the diagnostic/Latest build synced on the packaging host: later module and Image builders check that exact Linux 7.0.0 baseline. Follow the staged guides below.

| Stage | Guide and result |
| --- | --- |
| 1. RAM diagnostics | [Build and verify the diagnostic USB](docs/usb-linux-diag.md), including native display modules, the build manifest, and an SSH public key. |
| 2. Persistent Debian | [Build and verify the Debian USB](docs/usb-debian.md) using those artifacts and the same public key. |
| 3. Desktop and input | [Daily device tree, keyboard, touchpad, and desktop provisioning](docs/usb-daily.md), plus the [Wi-Fi modules, firmware, and PHY fix](docs/debian-wifi.md). |
| 4. Graphics and lid | [Adreno firmware](docs/debian-gpu-firmware.md), [accelerated graphics](docs/debian-graphics.md), and the [lid-edge kernel and backlight integration](docs/usb-daily.md). |
| 5. Camera, battery, and early charging menus | Add the [camera menu](docs/debian-camera.md), then [battery reporting](docs/debian-battery.md), [charging diagnostics](docs/charge-diagnostics.md), [keepalive](docs/bq25710-keepalive.md), and [GPIO101 recovery](docs/usb-c-hotplug.md). |
| 6. Bluetooth trial | Follow the [Bluetooth guide](docs/debian-bluetooth.md) and its final GPIO170/address build steps. Obtain the Bluetooth address from the target machine's own Windows or firmware record. |
| 7. Unified Bluetooth + camera Latest | Combine Bluetooth and camera into Latest with `GPIO46` wakeup scoping: [Latest media guide](docs/debian-latest-media.md). |
| 8. Dual USB-C kernel charging, sleep maintenance, LEDs, and Latest promotion | Migrate to `np545_charger`, `s2idle` RTC + GPIO wake maintenance, USB retention, `pmc8180c_lpg` RGB LEDs, and UPower writable thresholds, then build/install/promote with `src/build-latest-charging-boot.py` and `src/install-latest-charging-boot.py`: [Kernel charging](docs/kernel-charging.md) · [Sleep charging](docs/kernel-sleep-charging.md) · [Test guide](docs/kernel-charging-test.md). |

These are incremental upgrades of verified media, not a single fresh-image command. Some builders require an earlier menu, manifest, or exact artifact hash. In particular, the Bluetooth enable packager expects the recorded base EFI and DTB. Files under `output/` are ignored by Git, so cloning the repository does not provide those artifacts or the raw test logs. Do not substitute unrelated kernels or remove integrity checks to skip a missing build stage. See the [documentation index](docs/README.md) for the complete set of records.

## Legacy kernel / ISO workflow

The original Docker workflow remains available for basic kernel, DTB, module, ISO, and network-boot builds. **`src/build.sh all` does not assemble the verified Debian desktop or apply the later feature-specific integration.** The Ubuntu live-image path has not replaced the validated Debian USB path.

```sh
# Run from this repository after cloning it.
git clone --depth 1 --branch v7.0 https://github.com/torvalds/linux.git linux
docker build --platform linux/arm64 -t np545xla-kernel-build .
docker run --platform linux/arm64 --rm --privileged \
  -v "$PWD":/work -v /dev:/dev np545xla-kernel-build /work/src/build.sh all
```

| Target | Result |
| --- | --- |
| `kernel` | `Image.gz` copied to `output/vmlinuz-np545xla`. |
| `dtbs` | Device trees in `output/dtbs/`, including the base Samsung board DTB. |
| `modules` | Loadable modules in `output/modules/`. |
| `debs` | Kernel Debian packages in `output/linux-*.deb` via `bindeb-pkg`; this target exists independently of apt publishing. |
| `iso` | `build/np545xla-boot.iso`; consumes existing artifacts and can extract an initrd from the Ubuntu ARM64 ISO. |
| `pxe` | `pxe/tftp/BOOTAA64.EFI`. |
| `usb` | `pxe/usb-http-stick.iso`, the USB-to-HTTP bootstrap, not the persistent Debian image. |
| `all` | Kernel, DTBs, modules, ISO, PXE, and USB-to-HTTP bootstrap; does not invoke `debs`. |
| `clean` | Runs `make clean` and removes contents of `output/` and `build/`, including saved local artifacts there. |

The ISO builder needs loop-device access (`--privileged` and `-v /dev:/dev`). Its optional Ubuntu ISO argument can be passed directly to `/work/src/build-iso.sh` inside the same container.

## Configuration and repository layout

| Path | Role |
| --- | --- |
| `configs/diag-v7.0.config` | Configuration fragment for the diagnostic kernel used as the Debian USB baseline. |
| `configs/np545xla_defconfig` | Configuration for the legacy `build.sh` path. |
| `dts/sc8180xp-samsung-np545xla.dts` | Base board description; later builders correct input mappings, disable UFS for Debian, and add feature-specific nodes. It is not the final Latest device tree by itself. |
| `dts/*.dtso` | Wi-Fi and Bluetooth overlays. |
| `patches/` | Board and GPU fixes, plus explicitly scoped diagnostic patches. Feature builders select the patches they need. |
| `src/` | Build/install scripts, boot configurations, device probes, Debian services, and board modules. |
| `docs/` | Build guides, dated acceptance results, and historical research. |
| `docs/dump/` | ACPI dumps, resource decoders, and Windows hardware collectors. |
| `linux/`, `output/`, `build/`, `pxe/` | Local sources or generated artifacts, ignored by Git. |

## GitHub Actions

[build.yml](.github/workflows/build.yml) runs the legacy `build.sh` workflow on non-documentation pushes to `main`, pull requests targeting `main`, and manual dispatch. It uploads the applicable kernel, DTB, module, ISO, PXE, and USB-to-HTTP artifacts. Pushes to `dev` or feature branches do not trigger that push rule, and this workflow does not validate the full Debian/Latest stack on hardware.

[publish-apt.yml](.github/workflows/publish-apt.yml) is a commented-out scaffold. Apt repository publishing is not enabled; local Debian package builders and feature packages are separate from it.

## License

GPL-2.0. See [LICENSE](LICENSE).
