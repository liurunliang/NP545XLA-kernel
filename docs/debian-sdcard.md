# MicroSD 读卡器（SDC2 / `sdhci_msm`）

本页记录 Samsung Galaxy Book Go 5G（NP545XLA / SC8180XP）内置 MicroSD 读卡器（ACPI `SDC2` / `QCOM2466`）的 DSDT/IORT 硬件核对、设备树适配、构建校验以及 2026-12-10 实机验收结果。

## 硬件核对（DSDT / IORT / Linux 7.0）

当前运行中的 Linux 7.0 Latest 内核（`Image-1e11af10…`）已内置 `CONFIG_MMC=y`、`CONFIG_MMC_BLOCK=y`、`CONFIG_MMC_SDHCI=y`、`CONFIG_MMC_SDHCI_PLTFM=y`、`CONFIG_MMC_SDHCI_MSM=y`，**无须重编内核 `Image`**，仅需在设备树中描述并启用 `mmc@8804000`。

上游 Linux 7.0 `arch/arm64/boot/dts/qcom/sc8180x.dtsi` 未定义 `sdhc_2` 节点，因此需在 `&soc` 下完整声明。各硬件资源均由 [dsdt.dsl](dump/NP545XLA-hw-dump/dsdt.dsl) 与 [iort.dsl](dump/NP545XLA-hw-dump/iort.dsl) 核对得到：

| 资源 | DSDT / IORT 来源 | DT 配置与说明 |
| --- | --- | --- |
| 寄存器与控制器 | `SDC2._CRS`：`Memory32Fixed 0x08804000 / 0x1000`，`_CCA = 0` | `compatible = "qcom,sc8180x-sdhci", "qcom,sdhci-msm-v5"`，不加 `dma-coherent`（实测 MCI 版本 `0x10000072`） |
| 中断 | `SDC2._CRS`：GSI `0xEC`（236）= `GIC_SPI 204`（`hc_irq`）；同代 SM8150 `pwr_irq` = `GIC_SPI 222`（GSI 254，DSDT 未占用） | `hc_irq` + `pwr_irq` 实机均正常握手，无 5 s `pwr_irq` 超时 |
| `vmmc-supply`（卡供电） | PEP0 `SDCC`：`PPP_RESOURCE_ID_LDO17_E`（`0x002D2A80` = **2.96 V**） | `regulators-2`（`pmc8180`, id `"e"`）`ldo17`，`2960000` µV，`vdd-l13-l16-l17-supply = <&vreg_bob>`，支持 `LPM/HPM` + `regulator-allow-set-load` |
| `vqmmc-supply`（IO 信号供电） | PEP0 `SDCC`：`PPP_RESOURCE_ID_LDO6_C`（`0x002D0370` = **2.95 V** / `0x001B7740` = **1.80 V** UHS-I） | `regulators-1`（`pmc8180c`, id `"c"`）补充 `vdd-l4-l5-l6-supply = <&vreg_bob>` 与 `ldo6`（`1800000–2960000` µV，`LPM/HPM` + `regulator-allow-set-load`） |
| Pinctrl（`default` / `sleep`） | PEP0 `TLMMPORT 0x009B2000`（EAST `0x500000` + `0x4b2000`）：D0 = `0x1FE4`，D3 = `0x0A00` | `default`：`sdc2_clk` 16 mA 无拉、`sdc2_cmd/data` 10 mA 上拉；`sleep`：`sdc2_clk` 2 mA 无拉、`sdc2_cmd/data` 2 mA 下拉；`gpio96` 2 mA 上拉 |
| 卡检测引脚 | `SDC2._CRS`：`GpioIO(96, PullUp)` + `GpioInt(192, PullUp, Edge, ActiveBoth, Wake)`；`GIO0._CRS` `IRQ[3]`（虚拟 pin 192）= `GIC_SPI 553` = PDC pin 73 = 物理 **TLMM GPIO96** | `cd-gpios = <&tlmm 96 GPIO_ACTIVE_LOW>`（实测插紧为低电平 `0`，拔出为高电平 `1`） |
| IOMMU | `iort.dsl`：`\_SB.SDC2` 非一致映射 `apps_smmu` SID `0x6a0`（另含 `0x6c0`） | `iommus = <&apps_smmu 0x6a0 0x0>`，实测 ADMA 64-bit 读写零 SMMU fault |
| 时钟、OPP 与 Interconnect | PEP0：`gcc_sdcc2_ahb_clk`、`gcc_sdcc2_apps_clk`（最高 `0x0C0A4680` = 202 MHz）、`ICBID_MASTER_SDCC_2 -> ICBID_SLAVE_EBI1`（400/200 MB/s） | `GCC_SDCC2_AHB_CLK`/`APPS_CLK`/`BCR` + `RPMH_CXO_CLK`，`rpmhpd SC8180X_CX` OPP（19.2 / 50 / 100 / 202 MHz）与 `aggre2_noc`/`config_noc` 带宽投票 |

### 已知上游细节
- **启动阶段 RCG 提示**：`sdhci_msm_probe()` 在 `clk_bulk_prepare_enable()` 之前调用 `dev_pm_opp_set_rate(INT_MAX)`，此时 `gpll9`（808 MHz）尚未使能，会打印一次 `gcc_sdcc2_apps_clk_src: rcg didn't update its configuration.` 警告；`core` 时钟开启后切频与卡枚举完全正常。
- **休眠插卡唤醒（PDC）**：上游 Linux 7.0 `pinctrl-sc8180x.c` 的 `sc8180x_pdc_map` 缺少 `{ 96, 73 }`。唤醒状态下的热插拔走 TLMM summary IRQ（`GIC_SPI 208`）完全正常；仅在 `s2idle` 睡眠态期间插拔卡不会直接唤醒系统。

## 设备树、构建与校验工具

- 基础板级 DTS：[sc8180xp-samsung-np545xla.dts](../dts/sc8180xp-samsung-np545xla.dts) 已同步加入 `ldo6`、`ldo17`、`sdhc_2` 及 `sdc2_default_state` / `sdc2_sleep_state`，通过 Linux 7.0 头文件 `cpp` + `dtc` 编译校验。
- 增量 DTB 补丁器：[patch-sdcard-dtb.py](../src/patch-sdcard-dtb.py) 可在任意既有 `latestcharge.dtb` 上用 `fdtput` 无损注入 MicroSD 节点，并自动执行 `dtc -s` 回退隔离证明与 phandle 冲突检测。
- 宿主机单测：[test-sdcard-dtb.py](../src/test-sdcard-dtb.py) 校验补丁器各项参数及与板级 `.dts` 编译结果的节点等价性。
- 试用与晋升打包器：[build-sdcard-trial.py](../src/build-sdcard-trial.py) 基于当前 ESP 的 `BOOTAA64.EFI` 与 `latestcharge-*.dtb` 生成：
  - `trial.EFI`：附加一次性 `--id sdcard-trial`（`np545-sdcard.env`，不改默认启动项）；
  - `latest.EFI`：将默认 `Latest (Samsung)`（`--id latest-charging`）升级到含 MicroSD 的 DTB，同时完整保留 `Previous Latest - before MicroSD (Samsung)`（`--id latest-pre-sdcard`）回退入口。
- 完整 Latest 打包器：[build-latest-charging-boot.py](../src/build-latest-charging-boot.py) 已增加 `--enable-sdcard` 开关。
- 真机探针：[probe-sdcard.sh](../src/probe-sdcard.sh)（默认只读；加 `--write-test <挂载目录>` 执行 16 MiB 写盘、清缓存与 SHA-256 校验）。

```sh
# 宿主机校验补丁器与板级 DTS 等价性
python3 src/test-sdcard-dtb.py --base-dtb path/to/latestcharge.dtb

# 基于当前 ESP 生成试用与晋升引导包（需 ARM64 Linux 环境 / grub-mkstandalone）
python3 src/build-sdcard-trial.py \
  --efi path/to/BOOTAA64.EFI \
  --dtb path/to/latestcharge-<sha256>.dtb \
  --output output/sdcard-bundle

# 真机检查（只读 / 16 MiB 读写校验）
sudo src/probe-sdcard.sh
sudo src/probe-sdcard.sh --write-test /mnt/sdcard
```

## 实机验收记录（2026-12-10）

在运行 `Latest`（`Image-1e11af108e4c40ed…`）的 NP545XLA-KA1TT 上，基于当前 ESP（`BOOTAA64.EFI` `7b807028…`，`latestcharge-ef8ec2c1…dtb`）生成并验证 `sdcard-e7fb22224587532af7fe78e5bb21989411f34997bfcd98758ac0aac7bbadbb15.dtb`：

1. **卡检测极性与控制器握手**：
   - 插入 SanDisk `SS08G`（7.40 GiB vfat）并压紧到位后，`gpio96` 由 `high` 稳定拉低为 `low`（确认 `GPIO_ACTIVE_LOW`）；
   - `sdhci_msm` 成功绑定 `8804000.mmc`（ADMA 64-bit，`iommu group 0`），`hc_irq`（GSI 236）与 `pwr_irq`（GSI 254）正常触发无超时；
   - 实时采样 `0x039B2000` 验证工作态 `0x1FE4`、休眠态 `0x0A00`，与 DSDT 逐位一致。
2. **UHS-I 1.8 V 切换与供电轨**：
   - `mmc0: new UHS-I speed DDR50 SDHC card at address aaaa`，`/dev/mmcblk0` 与 `/dev/mmcblk0p1` 自动创建；
   - `/sys/kernel/debug/mmc0/ios`：`clock = 50000000 Hz`（`actual clock = 50000000 Hz`）、`bus width = 4 bits`、`timing spec = sd uhs DDR50`、`signal voltage = 1.80 V`；
   - `regulator_summary`：`bob (3320 mV)` 下 `ldo17 (2960 mV, 800 mA normal)` 与 `ldo6 (1800 mV, 325 mA normal)` 正常受控。
3. **读写完整性与错误统计**：
   - 挂载 `/dev/mmcblk0p1`，写入 16 MiB 随机文件（`conv=fsync`，3.8 MB/s）后 `echo 3 > /proc/sys/vm/drop_caches` 冷回读 **39.1 MB/s**，写入与回读 SHA-256（`26f9e0bc…`）完全一致；
   - `/sys/kernel/debug/mmc0/err_stats` 全部 15 项错误计数均为 `0`，无 SMMU fault。
4. **`s2idle` 休眠唤醒与既有功能共存**：
   - 挂载 MicroSD 执行 6 秒 `rtcwake -d rtc0 + systemctl suspend`（`suspend_stats`: `success=1, fail=0`）；
   - 唤醒后 `mmc0` 保持 UHS-I DDR50（50 MHz / 1.80 V）无掉盘，清缓存冷回读卡上 4 MiB 测试文件与 `pieeprom.bin` 均校验通过，`err_stats` 全 `0`；
   - 同次启动与唤醒全程确认 `/sys/class/backlight/np545_backlight`（占空比 256 保存/恢复）、`red:charging` / `green:charging` / `blue:status` LED、`np545-charger` 及 Wi-Fi（`wlp1s0`）均未受影响。
5. **晋升与回退保留**：
   - 已将 `latest.EFI`（`aaab52cd…`）晋升安装至 ESP `/EFI/BOOT/BOOTAA64.EFI`，保留 `BOOTAA64.EFI.pre-sdcard-7b8070281170141b`、原 `latestcharge-ef8ec2c1…dtb` 及 GRUB 内的 `Previous Latest - before MicroSD (Samsung)`（`--id latest-pre-sdcard`）回退入口。
