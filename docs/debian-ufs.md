# 内置 UFS 存储启用与脱离 U 盘安装（`1d84000.ufshc`）

**验证日期：** 2026-12-12  
**目标硬件：** Samsung Galaxy Book Go 5G (`NP545XLA-KA1TT`, Qualcomm SC8180XP)  
**内置 UFS 器件：** Samsung `KLUEG8UHDC-B0E1`（rev `0004`，256 GB UFS 3.0，原生 4096 B 逻辑/物理扇区 4Kn）  
**内核基线：** Linux 7.0.0 (`Image-1e11af108e4c40edf1f485200995917da83dfbdc8954ca0bddd6159732f260ab`，`CONFIG_SCSI_UFSHCD` / `UFSHCD_PLATFORM` / `UFS_QCOM` / `PHY_QCOM_QMP_UFS` / `BLK_DEV_SD` / `EXT4_FS` / `VFAT_FS` 均已内置 `=y`，无需重编内核 `Image`)

## 1. 硬件电源轨与设备树修正（DSDT `PEP0.CPCC`）

旧版 `dts/sc8180xp-samsung-np545xla.dts` 沿用了 Lenovo Flex 5G（UFS 2.1 / `UFS1`）的电源映射（`vcc = LDO10_E 2.904 V`、`vccq2 = LDO7_E 1.8 V`、缺失 `vccq`），与三星本机不符。

从本机 ACPI dump（[dsdt.dsl](dump/NP545XLA-hw-dump/dsdt.dsl)，`STOR=1`、`PUS3=1`、`SUFS=0xFFFFFFFF`）核对 `\_SB.UFS0`（`0x01d84000`）在 `PEP0.BPMD -> CPCC` 中的实际供电配置：

| UFS 电源轨 | 实际 PMIC 通道 | 电压 | D0 活跃模式 / D3 休眠模式 | 实测 `regulator_summary` |
| --- | --- | --- | --- | --- |
| `vcc-supply` | `pmc8180c` `LDO9_C` (`vdd-l9-l10 = <&vreg_bob>`) | `2.504 V` (`0x263540`) | HPM (`750 mA`) / OFF (`0 mA`, `use=0`) | 活跃 `normal 2504mV 750mA`，空闲关闭 `use=0` |
| `vccq-supply` | `pmc8180c` `LDO2_C` (`vdd-l2-l3 = <&vreg_s6c_1p35>`) | `1.200 V` (`0x124F80`) | HPM (`700 mA`) / LPM (`1 mA`) | 活跃 `normal 1200mV 700mA`，空闲 `idle 1mA` |
| `vccq2-supply` | `pmc8180` `LDO15_E` (`vdd-l7-l12-l14-l15 = <&vreg_s5e_2p05>`) | `1.800 V` (`0x1B7740`) | HPM (`750 mA`) / LPM (`1 mA`) | 活跃 `normal 1800mV 750mA`，空闲 `idle 1mA` |
| `vdda-phy-supply` | `pmc8180` `LDO5_E` | `0.880 V` (`0x0D6D80`) | HPM (`90 mA`) / LPM | 与 `ufs_mem_phy` 既有配置一致 |
| `vdda-pll-supply` | `pmc8180c` `LDO3_C` | `1.200 V` (`0x124F80`) | HPM (`19 mA`) / OFF | 与 `ufs_mem_phy` 既有配置一致 |
| `reset-gpios` | `<&tlmm 190 GPIO_ACTIVE_LOW>` | — | 专用 `UFS_RESET` 引脚 | 与 `pinctrl-sc8180x.c` 一致 |

### 1.1 `HS_GEAR4` 链路错误定位与最终方案（CX OPP + `limit-hs-gear = <3>`）

在实机三轮渐进排查中定位了高速大块读报错的根因：

1. **v1（仅修正 CPCC 电源轨 + 沿用 `freq-table-hz`，未限档 `HS_GEAR4 Rate-B`）：** 正常枚举 6 个 LUN 与只读锁，但在 `dd iflag=direct` 64 MiB 连续读取时触发 `saved_err 0x4` / `saved_uic_err 0x2`（`PHY Adapter Layer errors: 253`、`Data Link Layer errors: 244`），错误恢复线程卡死；同时观测到 `pm_genpd_summary` 中 `cx` 性能角为 `0`（缺少 `operating-points-v2`）。
2. **v2（将 `freq-table-hz` 替换为 `operating-points-v2` `ufs_opp_table`，37.5 MHz -> `rpmhpd_opp_low_svs`、300 MHz -> `rpmhpd_opp_nom`，仍未限档 `HS_GEAR4`）：** 成功启动到桌面，但 `udev-trigger` 阶段仍立即触发 `saved_uic_err = 0x40`（`UFSHCD_UIC_PA_GENERIC_ERROR`，LINERESET）+ `0x2`（`UFSHCD_UIC_DL_NAC_RECEIVED_ERROR`）。根因在于上游 `drivers/phy/qualcomm/phy-qcom-qmp-ufs.c` 将 `qcom,sc8180x-qmp-ufs-phy` 直接复用到 `sm8150_ufsphy_cfg`，其 `sm8150_ufsphy_hs_g4_{tx,rx,pcs}` 均衡表针对 SM8150 手机短走线调校，在 SC8180XP 笔记本板卡上无法稳定运行 11.6 Gbps/lane 的 `HS_GEAR4 Rate-B` + M-PHY ADAPT。
3. **v3（保留 CX `operating-points-v2` + 增加 `limit-hs-gear = <3>`）：** 跳过 `sm8150_ufsphy_hs_g4_*` overlay，以 `HS_GEAR3 Rate-B`（双通道）运行，同时 `ufs_phy_gdsc` 与 `cx` 在 300 MHz 读写期间实测正确投票 `NOMINAL (256)`、`37.5 MHz <-> 300 MHz` 动态变频正常，累计超过 14 GiB 读写与 3 轮 `s2idle` 全程 **0 PA / 0 DL / 0 UIC / 0 PM / 0 重置错误**，原生直接顺序读达 **810–884 MB/s**、直接顺序写达 **388 MB/s**。

对应的增量 DTB 补丁器、单元测试与板级源码均已同步：
- 增量补丁器：[patch-ufs-dtb.py](../src/patch-ufs-dtb.py)（默认输出 `7df05d298d446ee40bb6049108b7070f76021b3d4a8977122ae587acd73584a0`，已通过 `dtc -s` 往返隔离验证）
- 主机单元测试：[test-ufs-dtb.py](../src/test-ufs-dtb.py)
- 板级设备树：[sc8180xp-samsung-np545xla.dts](../dts/sc8180xp-samsung-np545xla.dts)

## 2. 六个 LUN 布局与双层只读保护

实机枚举出的 6 个 LUN 如下（仅 LUN 0 为 OS 可写磁盘，LUN 1–5 存放高通启动链、平台固件、设备凭证及 5G 射频校准数据，严禁任何写入）：

| LUN | SCSI ID | 设备节点 | 容量 | 关键分区 | 保护策略 |
| --- | --- | --- | --- | --- | --- |
| LUN 0 | `0:0:0:0` | `/dev/sda` | `255,718,326,272 B` (238.16 GiB) | 重建为 `gpt1` 512 MiB ESP + `gpt2` 237.7 GiB Debian `/` | 可写 (`ro=0`) |
| LUN 1 | `0:0:0:1` | `/dev/sdb` | 8 MiB | `XBL`, `XBL_CONFIG` (slot A) | **强制只读 (`ro=1`)** |
| LUN 2 | `0:0:0:2` | `/dev/sdc` | 8 MiB | `XBL`, `XBL_CONFIG` (slot B) | **强制只读 (`ro=1`)** |
| LUN 3 | `0:0:0:3` | `/dev/sdd` | 4 MiB | `cdt`, `ddr` | **强制只读 (`ro=1`)** |
| LUN 4 | `0:0:0:4` | `/dev/sde` | 152 MiB | 33 个分区：`DPP`, `SMBIOS`, `PLAT`, `AOP`, `TZ`, `DEVCFG`, `HYP`, `QUP`, `TZAPPS`, `ADSP`, `LogFs`, `BACKUP_*` 等 | **强制只读 (`ro=1`)** |
| LUN 5 | `0:0:0:5` | `/dev/sdf` | 12 MiB | `modemst1`, `modemst2`, `fsg`, `fsc` | **强制只读 (`ro=1`)** |

**双层只读保护机制：**
1. **Initramfs 早期 fail-closed 锁死（[debian-init-ufs](../src/debian-init-ufs)）：** 打包为独立第三层 initramfs overlay（`ufs-init-1753098501857a2e51fd2f9a3541924eb86e5805847304e9e8df05da82593f2b.cpio.gz`），在 `switch_root` 进入 systemd 前遍历 `/sys/class/block/*`，对所有 `1d84000.ufshc` 且 `LUN != 0` 的整盘及分区执行 `blockdev --setro` 并回读 `/sys/class/block/*/ro == 1`，任一失败直接退回 RAM 救援壳（实机锁定 `disks=5 parts=43`）。
2. **用户态 udev 持久化规则（[60-np545xla-ufs-protect.rules](../src/60-np545xla-ufs-protect.rules)）：** 安装于 `/etc/udev/rules.d/60-np545xla-ufs-protect.rules`，在任何 `add|change` 事件中重复执行 `/usr/sbin/blockdev --setro /dev/%k`，并设置 `ENV{UDISKS_IGNORE}="1"`、`ENV{UDISKS_AUTO}="0"`，防止桌面文件管理器自动挂载或暴露 `PLAT`/`TZAPPS`/`LogFs`/`modemst1` 等分区。
3. **内核写拒绝实证：** 在真机内置盘系统下，即使以 `root` 对 `/dev/sdb`..`/dev/sdf`、`/dev/sdf2` 执行 0 字节 `write()`，内核 `blkdev_write_iter()` 的 `bdev_read_only()` 检查均直接返回 `errno=1 (Operation not permitted)`；只读探针 [probe-ufs.sh](../src/probe-ufs.sh)（安装为 `/usr/local/sbin/np545xla-ufs-probe`）全程报告 `UFS_LUN_COUNT=6 RO_VIOLATIONS=0`。

## 3. 离线全量固件备份（在改动 LUN 0 前完成）

所有离线备份均存于宿主机 ignored 目录 `output/ufs-backup-20261212/` 并完成双端 SHA-256 校验：

| 文件 | 大小 | SHA-256（已验证） | 内容 |
| --- | --- | --- | --- |
| `lun1-sdb.img` | 8 MiB | `d643e2734f2cea6639c446c00b119bbacd611280c9eaac7225d101e2748cc511` | LUN 1 (`XBL`, `XBL_CONFIG`) |
| `lun2-sdc.img` | 8 MiB | `49cc0314f277396943735a0ffaea41455cf32fdeb58e0f023e10a8e8ed9f684c` | LUN 2 (`XBL`, `XBL_CONFIG` B) |
| `lun3-sdd.img` | 4 MiB | `f78e8b2dcf4c912238f74f54f699180751a5c1e1f90c377d64529e465de7576f` | LUN 3 (`cdt`, `ddr`) |
| `lun4-sde.img` | 152 MiB | `7d0a32d96b89131b6336da894a7bad2454f883262f25f59ce5c462ff8293e4df` | LUN 4 (33 个平台/TZ/ADSP/DPP 分区) |
| `lun5-sdf.img` | 12 MiB | `47e9d5b848eac84318c97c27fd7c68f92392412afe8bc4b05e589e54db3d10ca` | LUN 5 (`modemst1/2`, `fsg`, `fsc`) |
| `lun0-sda-first2m.img` / `last2m.img` | 2 MiB × 2 | 已写入 `SHA256SUMS` | 原 Windows LUN 0 首尾 GPT 备份 |
| `lun0-sda1-esp.tar.gz` | 14 MiB | 已写入 `SHA256SUMS` | 原 260 MiB Windows ESP 完整归档 |
| `windows-qcom-firmware.tar.gz` | 78 MiB (129 文件 / 217 MiB) | 已写入 `SHA256SUMS` | 通过 `ntfsls`/`ntfscat` 纯只读从原 `sda3` 提取的全部高通/三星固件：`qcmpss8180*.mbn`、`qcadsp8180.mbn`、`qccdsp8180.mbn`、`qcslpi8180.mbn`、`qcwdsp8180.mbn`、`qcdxkmsuc8180.mbn`、`qcvss8180.mbn`、`ipa_fws.elf`、`wlanfw20.mbn`、`bdwlan.*`、`crbtfw21.tlv`、`*.acdb`、传感器 `*.json` 及 `HERMES_5G_PAKA/B.cap` BIOS capsule |

## 4. 内置 LUN 0 分区、独立 ESP 引导与系统迁移

### 4.1 重建的 LUN 0 4Kn GPT 分区表

使用 `sfdisk` 以原生 4096 B 扇区对齐重建 LUN 0（保留原 ESP 起始扇区 `256s` 与原 PARTUUID `fe2324aa-0b32-480f-b25b-6e588db648b0`，使 AMI UEFI NVRAM 中既有的 `Boot0000` 可无缝匹配）：

- **`/dev/sda1`（`gpt1`，512 MiB，4Kn FAT32）：** `256s..131327s`（`1 MiB..513 MiB`），标签 `NP545ESP`，FAT UUID `C6FE-5AA0`，已用 55 MiB / 可用 457 MiB。
- **`/dev/sda2`（`gpt2`，237.7 GiB，ext4）：** `131328s..62430975s`（`513 MiB..243871 MiB`），标签 `np545-debian`，独立 UUID `4bc85ce1-ad4d-405b-b704-45c6b1361732`（与 U 盘 `aeb13805-ba45-4385-8a98-067b839ca579` 完全区分，双盘同时接入亦无 UUID 冲突），已用 9.2 GiB / 可用 212 GiB。

### 4.2 独立 UFS GRUB 构建与安装

- 一期 U 盘单次试用构建脚本：[build-ufs-trial.py](../src/build-ufs-trial.py)（U 盘原样保留作独立救援介质，`BOOTAA64.EFI.pre-ufs-350b1511d34dec24` 完整保留）。
- 独立内置 UFS ESP 构建脚本：[build-ufs-esp.py](../src/build-ufs-esp.py)，生成 `BOOTAA64.EFI`（SHA-256 `75e16d3d874aa125076a58b5063b6c356ba720f7167c42e07c9464dfbd3067b7`）：
  - 按 `C6FE-5AA0` 精确锁定内置 ESP，校验 `gpt1`/`gpt2` 拓扑、根分区 UUID `4bc85ce1-ad4d-405b-b704-45c6b1361732`，以及 `Image-1e11af10...`、`ufs-7df05d29...dtb`、`ufs-init-17530985...cpio.gz` 三重 SHA-256；
  - 默认启动项 **Debian 13 - Latest (Samsung, Internal UFS)**（`--id ufs-latest`，`np545.ufs=1 np545.root_bus=ufs np545.root_uuid=4bc85ce1-ad4d-405b-b704-45c6b1361732`），附带可选 `ufs-previous` 回退钩子，并在内置 ESP 上内置完整的 **RAM Diagnostic Rescue（DT / ACPI + RTL8153 SSH）**；
  - 同步安装至 `/EFI/BOOT/BOOTAA64.EFI`、`/EFI/debian/grubaa64.efi` 和 `/EFI/Microsoft/Boot/bootmgfw.efi`，实现零 UEFI 手动干预冷启。

### 4.3 根文件系统克隆

使用 `rsync -aHAX --numeric-ids` 克隆 198,523 个文件（9.42 GB）到 `/dev/sda2`，更新 `/etc/fstab` 为 `UUID=4bc85ce1-ad4d-405b-b704-45c6b1361732`，卸载后 `fsck.fat -n /dev/sda1` 与 `e2fsck -fn /dev/sda2` 均零错误通过。

## 5. 实机验收汇总

| 验收项 | 实测结果 | 证据 |
| --- | --- | --- |
| 供电轨与 CX OPP | 活跃 `ldo9=2504mV/750mA`、`ldo2=1200mV/700mA`、`ldo15=1800mV/750mA`，`ufs_phy_gdsc`/`cx` = `256 (NOM)`；空闲 `ldo9` 关闭、`ldo2`/`ldo15` 切 LPM `1mA` | `output/ufs-trial-20261212/probe-phase1-v3.log` |
| 顺序吞吐与错误计数 | 原生直读 **810–884 MB/s**，原生直写 **388 MB/s**；全过程（>14 GiB 读写 + 9.42 GB 克隆）PA/DL/NL/TL/DME/Auto-H8/Fatal/PM/Reset/Abort 错误全部为 **0** | `/sys/kernel/debug/ufshcd/1d84000.ufshc/stats` |
| 跨 `s2idle` 只读与读写可靠性 | 3 轮 20–25 秒 `rtcwake` + `s2idle`：第 1 轮只读 256 MiB 读校验一致（唤醒后直读 884 MB/s）；第 2 轮 `sda2` 写 512 MiB -> `s2idle` -> 清缓存读校验一致 + 唤醒写 128 MiB 一致 + `e2fsck -fn` 通过；第 3 轮真内置盘 `/` 上写 256 MiB -> `s2idle` -> 清缓存读校验一致 + 唤醒写 128 MiB 一致，全部错误为 **0** | 实机 `sha256sum` 与 `dmesg` |
| 脱离 U 盘冷启 | 拔除 U 盘后一次冷启直接进入内置 UFS Debian 13 桌面并自动连上 Wi-Fi，`/` 挂载于 `1d84000.ufshc/0:0:0:0` (`/dev/sda2`, 212 GiB 可用) | `output/ufs-trial-20261212/probe-standalone-ufs-boot.log` |
| LUN 1–5 只读保护 | `UFS_LUN_COUNT=6 RO_VIOLATIONS=0`；`sdb`–`sdf`/`sdf2` 0 字节写入均被内核拒绝 (`EPERM`)；受保护整盘与分区均带 `UDISKS_IGNORE=1 UDISKS_AUTO=0` | `np545xla-ufs-probe` + `udevadm` |
| 全子系统共存 | Audio (`card 0` 3 PCM)、MicroSD (`mmcblk0`)、Wi-Fi (`wlp1s0`)、Bluetooth (`hci0`)、Camera (`video0`)、Backlight (`np545_backlight`)、DRM (`card0`/`renderD128`)、RGB LEDs、`np545-battery`/`np545-usb-c`、`upower` 全部活跃无退化 | `probe-standalone-ufs-boot.log` |

**已知边界与后续可选项：**
- 本次 3 轮 `s2idle` 实测在纯电池状态下完成（`np545-battery` 53% → 49%）；若需进一步验证插着 USB-C 充电器进入内置盘 `s2idle` 睡眠充电周期，可直接插上充电器执行一次常规合盖/定时 `s2idle` 并检查 `/sys/kernel/debug/ufshcd/1d84000.ufshc/stats` 与 `journalctl`。
- 目前以 `limit-hs-gear = <3>`（810–884 MB/s）保证 0 链路错；后续如针对 SC8180XP 实测提取专属 `HS-G4` QMP PHY 均衡表，可通过 `patch-ufs-dtb.py --limit-hs-gear 0` 重新评估 `HS_GEAR4`。
