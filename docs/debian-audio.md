# 内置音频实施文档（ADSP / Slimbus / WCD934x / SoundWire / ALSA UCM2）

> **文档状态：已完成实机试跑验收（2026-12-10 ~ 2026-12-11，`audio-trial` v4），尚未正式晋升为默认 `Latest (Samsung)`（等待确认转正）。**
> 本文基于 [dsdt.dsl](dump/NP545XLA-hw-dump/dsdt.dsl)、[iort.dsl](dump/NP545XLA-hw-dump/iort.dsl)、[qualcomm-drivers.txt](dump/NP545XLA-hw-dump/qualcomm-drivers.txt)、三星 Windows 驱动包（`NP545XLA.7z`）与 Linux 7.0.0 基线配置（`output/diag/kernel.config`）整理，并在 NP545XLA-KA1TT（SC8180XP）实机完成了 ADSP 启动、Slimbus/WCD9341/双 WSA881x 探测、内置扬声器/3.5mm 耳机出声、内置双数字麦采音、ALSA UCM2 / PipeWire `HiFi` 集成与 `s2idle` 休眠唤醒回归验收。

---

## 1. 目标范围与核心架构结论

### 1.1 目标能力
- **内置扬声器播放**（立体声输出与功放使能）
- **内置麦克风录音**（Windows 侧 `TopologyMicIn`，48 kHz 单声道）
- **3.5mm 耳机输出、耳麦输入与多键线控检测**（插拔热切换 + 播放/音量按键）
- **与现有 Latest 共存**：以增量 DTB + 私有模块 `.deb` + 一次性 trial GRUB 项方式试跑，不破坏当前默认 `Latest (Samsung)`（Adreno、Wi-Fi、Bluetooth、Camera、MicroSD、双口充电、LED、背光与 `s2idle`）。

### 1.2 先决架构结论（关键纠偏）

1. **ADSP 音频协议为经典 QDSP6 APR v2，不是 AudioReach / GPR**
   - 直接检索三星 `qcadsp8180.mbn` 二进制字符串、`qcadcm8180.inf` 及 `qcaudminiport_sec8180.inf` 证实：
     - GLink 通道为 **`apr_audio_svc`**（无 `adsp_apps`、`audioreach` 或 `apm`）；
     - 保护域（PD）为 `avs/audio` / **`msm/adsp/audio_pd`**（`qcsubsys8180.inf` 同步确认 `AUDIO_PD_NAME = "msm/adsp/audio_pd"`）；
     - 校准与流控使用经典 `POPP`/`COPP` + `.acdb`（`qcacsp_cls8180`），属于 SDM845 / SM8150 / SC8180X / SM8250 这一代 QDSP6 APR 架构，而非 SC8280XP / X1E80100 的 AudioReach（GPR + `q6apm` + `.tplg`）。
   - 因此：**无需编写或编译 AudioReach `.tplg` 二进制拓扑**，内核侧使用 **`qcom,apr-v2` + `q6core` / `q6afe` / `q6asm` / `q6adm` / `q6routing`**，声卡机驱直接复用主线 **`snd-soc-sdm845`（`qcom,sdm845-sndcard`）**，整套硬件拓扑与主线已支持的 `arch/arm64/boot/dts/qcom/sdm850-lenovo-yoga-c630.dts` 高度同构。

2. **内核态 `qcom_pd_mapper` 已原生支持 `qcom,sc8180x`**
   - Linux 7.0 `drivers/soc/qcom/qcom_pd_mapper.c` 已内置 `sc8180x_domains`（包含 `adsp_audio_pd`、`adsp_root_pd`、`adsp_charger_pd`、`cdsp_root_pd`、`mpss_root_pd_gps`、`mpss_wlan_pd`），直接匹配根节点的 `"qcom,sc8180x"`。
   - 因此：**无需**在 Debian 用户态部署 `pd-mapper` 守护进程或手工拼装 `.jsn` 映射文件，直接加载 `qcom_pd_mapper.ko` 即可。

3. **无需重编内核 `Image`**
   - 核对当前运行中的 Linux 7.0.0 基线配置（`output/diag/kernel.config`）：
     - 已内置（`=y`）：`CONFIG_REMOTEPROC`、`CONFIG_QCOM_BAM_DMA`、`CONFIG_QCOM_SMEM`、`CONFIG_QCOM_SMP2P`、`CONFIG_RPMSG`、`CONFIG_RPMSG_NS`、`CONFIG_RPMSG_QCOM_GLINK`、`CONFIG_REGMAP_IRQ`、`CONFIG_SND_JACK`、`CONFIG_SND_JACK_INPUT_DEV`。
     - 已配置为模块（`=m`）：`CONFIG_QCOM_Q6V5_PAS`、`CONFIG_RPMSG_QCOM_GLINK_SMEM`、`CONFIG_QRTR`、`CONFIG_QRTR_SMD`、`CONFIG_QCOM_PD_MAPPER`、`CONFIG_QCOM_PDR_HELPERS`、`CONFIG_QCOM_APR`、`CONFIG_SLIMBUS`、`CONFIG_SLIM_QCOM_NGD_CTRL`、`CONFIG_REGMAP_SLIMBUS`、`CONFIG_MFD_WCD934X`、`CONFIG_GPIO_WCD934X`、`CONFIG_SOUNDWIRE`、`CONFIG_SOUNDWIRE_QCOM`、`CONFIG_REGMAP_SOUNDWIRE`、`CONFIG_SND_SOC_WCD934X`、`CONFIG_SND_SOC_WCD_MBHC`、`CONFIG_SND_SOC_WCD_CLASSH`、`CONFIG_SND_SOC_WSA881X`、`CONFIG_SND_SOC_SIMPLE_AMPLIFIER`、`CONFIG_SND_SOC_QDSP6`（全套 `Q6CORE`/`Q6AFE`/`Q6ADM`/`Q6ASM`/`Q6ROUTING`）与 `CONFIG_SND_SOC_SDM845`。
   - 可以与蓝牙、摄像头一致，直接基于现有 `linux-7.0.0` 编译对象目录打包私有模块 `.deb`，配合增量 DTB 补丁器试跑。

---

## 2. 硬件核对与关键避坑清单

### 2.1 三星签名 ADSP 固件（`qcadsp8180.mbn`）

本地存档 `NP545XLA.7z`（SHA-256 `ec290dd56fc2844f48707751d769f6b425a8fa1cd7fdb56e5f3e4b4390900478`，同 [GPU 固件文档](debian-gpu-firmware.md)）包含两个版本的 `qcsubsys_ext_adsp8180` 扩展包，**优先使用 2023-03-13 新版**，保留 2021-06-21 版作对照：

| 版本 | `NP545XLA.7z` 内部路径 | 大小 | SHA-256 | ELF `PT_LOAD` 跨度 |
| --- | --- | --- | --- | --- |
| **首选（2023-03-13, `1.0.1530.0003`）** | `NP545XLA/qcsubsys_ext_adsp8180.inf_arm64_21309566e35451d1/qcadsp8180.mbn` | 10,744,632 B | `4ad21f21c7ee1962e492b1324f7562822e3c6e1d1d35895bb523f96b3c80ff14` | `0x8be00000..0x8e000000`（`0x2200000` = **34.00 MiB**，`reloc=True`） |
| 备选（2021-06-21） | `NP545XLA/qcsubsys_ext_adsp8180.inf_arm64_3a372ed0c7327287/qcadsp8180.mbn` | 10,744,632 B | `a1cb626f9cdcd1e4130e30267d646609684e7bf34d8f8f8e9128f101cb0e0616` | `0x8be00000..0x8e000000`（`0x2200000` = **34.00 MiB**，`reloc=True`） |

对应目录中的 INF/CAT 校验值（首选 2023-03-13 版）：
- `qcsubsys_ext_adsp8180.inf`（44,904 B）：`e8da646e225a1e0697451fa758eac13586ada10557bfd8c99e94e1842d112a7e`
- `qcsubsys_ext_adsp8180.cat`（29,355 B）：`cc535a6fc92544e9abb1da327db36112ef40f6dcfa4c8f8e4edc92167f56f827`

Debian 目标安装路径（与板级 DTS `firmware-name` 一致）：
```text
/lib/firmware/qcom/sc8180x/SAMSUNG/NP545XLA/qcadsp8180.mbn
```

> **重要说明（避坑 1 — `adsp_mem` 容量不足）**：
> 当前 [sc8180xp-samsung-np545xla.dts](../dts/sc8180xp-samsung-np545xla.dts#L73-L76) 中的 `adsp_mem`（抄自 Lenovo Flex 5G）仅保留了 `0x90800000` 大小 `0x1c00000`（**28 MiB**），小于三星 `qcadsp8180.mbn` 的 `0x2200000`（**34 MiB**）内存跨度，直接启动必然导致 `qcom_mdt_load()` 报区域过小失败。
>
> 对照 `qcpil8180.inf` 的 PIL 通用保留池 `PGCM`（`0x8BD80000..0x9A500000`）及既有保留段：
> - `wlan_mem`: `0x8bc00000..0x8bd80000` (1.5 MiB)
> - `mpss_mem`: `0x8d800000..0x90800000` (48 MiB)
> - **`0x90800000..0x98715000` 完全空闲（约 127 MiB）**
> - `gpu_zap_shader`: `0x98715000..0x98717000` (8 KiB)
> - `cdsp_mem`: `0x98900000..0x99d00000` (20 MiB)
>
> 因此可将 `adsp_mem` 调整为 `reg = <0x0 0x90800000 0x0 0x2400000>;`（**36 MiB**，留足 2 MiB 余量）；若实机 TrustZone 拒绝重定位到 `0x90800000`，则备选测试其 ELF 原始基址 `0x8be00000`（需同步避开或延后 `mpss_mem`）。另外，在音频试跑阶段应将未放固件的 `remoteproc_mpss` 与 `remoteproc_cdsp` 置为 `status = "disabled"`，避免启动报错及拖住 `rpmhpd` `sync_state()`。

### 2.2 DSDT / IORT / Windows INF 硬件资源总表

| 模块 / 资源 | DSDT / IORT / INF 实证来源 | Linux 7.0 DT 配置与说明 |
| --- | --- | --- |
| **ADSP remoteproc** | `\_SB.ADSP` (`QCOM041D`, `SUB=C1A1144D`), `sc8180x.dtsi` `remoteproc@17300000` | `compatible = "qcom,sc8180x-adsp-pas"`（对应 `sm8150_adsp_resource`，`pas_id=1`, `auto_boot=true`, `ssr_name="lpass"`） |
| **APR 服务与 Q6ASM SMMU** | `qcadsp8180.mbn` (`apr_audio_svc`), `iort.dsl` `\_SB.ADSP.SLM1.ADCM` `07030000 -> 0x1b21` | `qcom,apr-v2` 下挂 `q6core`(3)、`q6afe`(4)、`q6asm`(7, **`iommus = <&apps_smmu 0x1b21 0x0>`**)、`q6adm`(8) |
| **Slimbus BAM (`BAM5`)** | `dsdt.dsl` `BAM5` (`0x17184000`, len `0x32000`, GSI `0xC4`=196 → `GIC_SPI 164`); `qcslimbus8180.inf` `MyEE=1`, `EEAssign={1,0,2,3}`; `iort.dsl` `07030001 -> 0x1b46` | `slimbam: dma-controller@17184000`, `compatible = "qcom,bam-v1.7.4", "qcom,bam-v1.7.0"`, `qcom,controlled-remotely`, `qcom,ee = <1>`, `qcom,num-ees = <4>`, **`iommus = <&apps_smmu 0x1b46 0x0>`** |
| **Audio Slimbus (`SLM1`)** | `dsdt.dsl` `SLM1` (`0x171c0000`, len `0x2c000`, GSI `0xC3`=195 → `GIC_SPI 163`); `qcslimbus8180.inf` `IsAudioInterface=1`, `MasterEA=00 00 A0 02 17 02` | `slim: slim-ngd@171c0000`, `compatible = "qcom,slim-ngd-v2.1.0"`, `dmas = <&slimbam 3>, <&slimbam 4>`, `dma-names = "rx", "tx"`, **`iommus = <&apps_smmu 0x1b46 0x0>`** |
| **BT/FM Slimbus (`SLM2`)** | `dsdt.dsl` `SLM2` (`0x17240000`, GSI `0x143`); `qcslimbus8180.inf` `NumChld=0` | BT/FM 专用，**内置音频不启用** |
| **LPASS Slimbus 引脚** | `pinctrl-sc8180x.c` `lpass_slimbus_groups` | `gpio149`, `gpio150`, `gpio151`, `gpio152`（`function = "lpass_slimbus"`），实机先检查固件默认 pinmux，按需加 pinctrl |
| **主音频编解码器（WCD934x）** | `ADCM\SAMM0822` + `AUDD\SAMM0823` (`qcauddev_sec8180.inf`: `MajorVersion=3, MinorVersion=2`, `mclk_speed=2`, `vdd_buck=1`, `IsMBHCReq=1`) | **Qualcomm WCD9340/WCD9341 ("Tavil")**，`slim@1` 下 `wcd9340_ifd: ifd@0,0` + `wcd9340: codec@1,0`（`compatible = "slim217,250"`） |
| **WCD934x 中断（IRQ）** | `AUDD._CRS` `GpioInt(256, PullDown, Level, ActiveHigh)` → `GIO0 IRQ[4]` (`GSI 603` = `GIC_SPI 571`) → `pdc` `571-480=91` → `sc8180x_pdc_map` `{123, 91}` | **`interrupts-extended = <&tlmm 123 IRQ_TYPE_LEVEL_HIGH>`**，pinctrl `gpio123` `bias-pull-down` |
| **WCD934x 外部时钟（MCLK）** | `dsdt.dsl` `PEP0` `AUDD` Component 0: `PPP_RESOURCE_ID_CXO_BUFFERS_BBCLK2_A`; `qcauddev_sec8180.inf` `mclk_speed=2` | `clocks = <&rpmhcc RPMH_LN_BB_CLK2>`（ID `2`），`clock-names = "extclk"`，`clock-frequency = <9600000>`，`clock-output-names = "mclk"` |
| **WCD934x 供电轨** | `qcauddev_sec8180.inf` `vdd_buck=1`; `sc8180xp-samsung-np545xla.dts` 已有 `vreg_s4a_1p8`（1.8 V always-on） | `vdd-buck/vdd-buck-sido/vdd-tx/vdd-rx/vdd-io-supply = <&vreg_s4a_1p8>` |
| **WCD934x 复位 / 控制 GPIO** | `AUDD._CRS` `GpioIO[0]` = **`GPIO 143`**（`0x8F`, `GPIOUID=0`, `IHGPIO=0`）；`PEP0` `AUDD` Component 4 = **`GPIO 163`**（`0xA3`, F0=高/F1=低） | 初稿设 `reset-gpios = <&tlmm 143 GPIO_ACTIVE_HIGH>`；**阶段 2 实机交叉验证 `GPIO 143` 与 `GPIO 163` 的实际角色** |
| **三星专属 `AMP_MODE_CON` GPIO** | `qcauddev_sec8180.inf`: `;SPEAKER_OUT. Control AMP_MODE_CON GPIO`（`DeviceID=0x45`, `GPIOUID=6`, `INDEX=1`, `STAGE=2`）→ `AUDD._CRS` `GpioIO[1]` = **`GPIO 165`**（`0xA5`） | 扬声器使能后拉高/切换功放模式的关键引脚；**阶段 3/4 实机重点验证 `GPIO 165` 电平对扬声器发声的影响** |
| **扬声器功放（SoundWire / 备选外置）** | `qcauddev_sec8180.inf`: `SlaveInfo=2`, `SwrSleep=0`, `SpkrProtLeftR0/T0`, `SpkrProtRightR0/T0` | 极大概率是 WCD934x 内部 `swm: soundwire@c85`（`qcom,soundwire-v1.3.0`, `interrupts-extended = <&wcd9340 20>`）挂载的双 **WSA8810/WSA8815**（`sdw10217211000`）；若 SoundWire 无 slave，则按备选排查 `LO1/LO2` + 外置模拟功放（`GPIO 165`） |
| **WDSP / SPI4** | `AUDD._CRS` `\_SB.SPI4` (`0x0088c000`) + `qcwdsp8180.mbn` | 仅用于 WCD934x 内置 WDSP 语音唤醒（SVA/Listen），Linux 常规音频播放/录音/MBHC **不需要启用** |
| **端点与格式参考** | `qcaudminiport_sec8180.inf` | `TopologySpeaker` (`0x45`, 48 kHz 24-bit)、`TopologySpeakerHeadset`、`TopologyMicIn` (`0x0B`, 48 kHz 16-bit **单声道**)、`TopologyMicHeadset` (`0x08`, 48 kHz 16-bit 单声道)、`TopologyExternalDisplay` (`0x12`, DP 音频，本期不含) |

---

## 3. 目标设备树（DTS / 增量 DTB）蓝图

> 注：上游 Linux 7.0 `sc8180x.dtsi` 仅定义了 `remoteproc_adsp` 及其空 `remoteproc_adsp_glink` 节点，**未定义** `apr`、`slimbam`、`slim`、`wcd9340`、`sound`。下列节点均可在增量 DTB 补丁器（`fdtput` / `dtso`）和板级 [sc8180xp-samsung-np545xla.dts](../dts/sc8180xp-samsung-np545xla.dts) 中完整声明。

```dts
#include <dt-bindings/clock/qcom,rpmh.h>
#include <dt-bindings/soc/qcom,apr.h>
#include <dt-bindings/sound/qcom,q6afe.h>
#include <dt-bindings/sound/qcom,q6asm.h>

/* 1. 修正 ADSP 保留内存（34 MiB ELF -> 预留 36 MiB） */
&adsp_mem {
	reg = <0x0 0x90800000 0x0 0x2400000>;
};

/* 试跑期间先禁用未部署固件的子系统，避免干扰 sync_state 与日志 */
&remoteproc_mpss {
	status = "disabled";
};

&remoteproc_cdsp {
	status = "disabled";
};

/* 2. ADSP GLink 下的 APR v2 与 QDSP6 音频服务 */
&remoteproc_adsp_glink {
	apr {
		compatible = "qcom,apr-v2";
		qcom,glink-channels = "apr_audio_svc";
		qcom,domain = <APR_DOMAIN_ADSP>;
		#address-cells = <1>;
		#size-cells = <0>;
		qcom,intents = <512 20>;

		service@3 {
			reg = <APR_SVC_ADSP_CORE>;
			compatible = "qcom,q6core";
			qcom,protection-domain = "avs/audio", "msm/adsp/audio_pd";
		};

		q6afe: service@4 {
			compatible = "qcom,q6afe";
			reg = <APR_SVC_AFE>;
			qcom,protection-domain = "avs/audio", "msm/adsp/audio_pd";

			q6afedai: dais {
				compatible = "qcom,q6afe-dais";
				#address-cells = <1>;
				#size-cells = <0>;
				#sound-dai-cells = <1>;
			};
		};

		q6asm: service@7 {
			compatible = "qcom,q6asm";
			reg = <APR_SVC_ASM>;
			qcom,protection-domain = "avs/audio", "msm/adsp/audio_pd";

			q6asmdai: dais {
				compatible = "qcom,q6asm-dais";
				#address-cells = <1>;
				#size-cells = <0>;
				#sound-dai-cells = <1>;
				iommus = <&apps_smmu 0x1b21 0x0>;

				dai@0 {
					reg = <MSM_FRONTEND_DAI_MULTIMEDIA1>;
				};

				dai@1 {
					reg = <MSM_FRONTEND_DAI_MULTIMEDIA2>;
				};

				dai@2 {
					reg = <MSM_FRONTEND_DAI_MULTIMEDIA3>;
				};
			};
		};

		q6adm: service@8 {
			compatible = "qcom,q6adm";
			reg = <APR_SVC_ADM>;
			qcom,protection-domain = "avs/audio", "msm/adsp/audio_pd";

			q6routing: routing {
				compatible = "qcom,q6adm-routing";
				#sound-dai-cells = <0>;
			};
		};
	};
};

/* 3. Slimbus BAM5 + SLM1 + WCD934x + 内部 SoundWire Master */
&soc {
	slimbam: dma-controller@17184000 {
		compatible = "qcom,bam-v1.7.4", "qcom,bam-v1.7.0";
		qcom,controlled-remotely;
		reg = <0 0x17184000 0 0x32000>;
		num-channels = <23>;
		interrupts = <GIC_SPI 164 IRQ_TYPE_LEVEL_HIGH>;
		#dma-cells = <1>;
		qcom,ee = <1>;
		qcom,num-ees = <4>;
		iommus = <&apps_smmu 0x1b46 0x0>;
	};

	slim: slim-ngd@171c0000 {
		compatible = "qcom,slim-ngd-v2.1.0";
		reg = <0 0x171c0000 0 0x2c000>;
		interrupts = <GIC_SPI 163 IRQ_TYPE_LEVEL_HIGH>;
		dmas = <&slimbam 3>, <&slimbam 4>;
		dma-names = "rx", "tx";
		iommus = <&apps_smmu 0x1b46 0x0>;
		#address-cells = <1>;
		#size-cells = <0>;
		status = "okay";

		slim@1 {
			reg = <1>;
			#address-cells = <2>;
			#size-cells = <0>;

			wcd9340_ifd: ifd@0,0 {
				compatible = "slim217,250";
				reg = <0 0>;
			};

			wcd9340: codec@1,0 {
				compatible = "slim217,250";
				reg = <1 0>;
				slim-ifc-dev = <&wcd9340_ifd>;
				#sound-dai-cells = <1>;

				interrupts-extended = <&tlmm 123 IRQ_TYPE_LEVEL_HIGH>;
				interrupt-controller;
				#interrupt-cells = <1>;

				/* 阶段 2 实机确认 GPIO 143 与 GPIO 163 各自职责 */
				reset-gpios = <&tlmm 143 GPIO_ACTIVE_HIGH>;

				clock-names = "extclk";
				clocks = <&rpmhcc RPMH_LN_BB_CLK2>;
				#clock-cells = <0>;
				clock-frequency = <9600000>;
				clock-output-names = "mclk";

				pinctrl-0 = <&wcd_intr_default>;
				pinctrl-names = "default";

				vdd-buck-supply = <&vreg_s4a_1p8>;
				vdd-buck-sido-supply = <&vreg_s4a_1p8>;
				vdd-tx-supply = <&vreg_s4a_1p8>;
				vdd-rx-supply = <&vreg_s4a_1p8>;
				vdd-io-supply = <&vreg_s4a_1p8>;

				qcom,micbias1-microvolt = <1800000>;
				qcom,micbias2-microvolt = <1800000>;
				qcom,micbias3-microvolt = <1800000>;
				qcom,micbias4-microvolt = <1800000>;

				/* 阶段 4 实机按 3.5mm 耳机线控实测微调 */
				qcom,mbhc-buttons-vthreshold-microvolt =
					<75000 150000 237000 500000 500000 500000 500000 500000>;
				qcom,mbhc-headset-vthreshold-microvolt = <1700000>;
				qcom,mbhc-headphone-vthreshold-microvolt = <50000>;

				#address-cells = <1>;
				#size-cells = <1>;

				wcdgpio: gpio-controller@42 {
					compatible = "qcom,wcd9340-gpio";
					gpio-controller;
					#gpio-cells = <2>;
					reg = <0x42 0x2>;
				};

				swm: soundwire@c85 {
					compatible = "qcom,soundwire-v1.3.0";
					reg = <0xc85 0x40>;
					interrupts-extended = <&wcd9340 20>;

					qcom,dout-ports = <6>;
					qcom,din-ports = <2>;
					qcom,ports-sinterval-low = /bits/ 8 <0x07 0x1f 0x3f 0x07 0x1f 0x3f 0x0f 0x0f>;
					qcom,ports-offset1 = /bits/ 8 <0x01 0x02 0x0c 0x06 0x12 0x0d 0x07 0x0a>;
					qcom,ports-offset2 = /bits/ 8 <0x00 0x00 0x1f 0x00 0x00 0x1f 0x00 0x00>;

					#sound-dai-cells = <1>;
					clocks = <&wcd9340>;
					clock-names = "iface";
					#address-cells = <2>;
					#size-cells = <0>;

					/* 阶段 3 实机核对 /sys/bus/soundwire/devices/ 的真实 reg 与 powerdown-gpios */
					left_spkr: speaker@0,3 {
						compatible = "sdw10217211000";
						reg = <0 3>;
						powerdown-gpios = <&wcdgpio 1 GPIO_ACTIVE_LOW>;
						#thermal-sensor-cells = <0>;
						sound-name-prefix = "SpkrLeft";
						#sound-dai-cells = <0>;
					};

					right_spkr: speaker@0,4 {
						compatible = "sdw10217211000";
						reg = <0 4>;
						powerdown-gpios = <&wcdgpio 2 GPIO_ACTIVE_LOW>;
						#thermal-sensor-cells = <0>;
						sound-name-prefix = "SpkrRight";
						#sound-dai-cells = <0>;
					};
				};
			};
		};
	};
};

/* 4. ASoC 声卡（复用主线 snd-soc-sdm845） */
/ {
	sound: sound {
		compatible = "qcom,sdm845-sndcard";
		model = "Samsung-NP545XLA";

		/* 阶段 4 按实机麦克风与功放探测结果补充/修正 */
		audio-routing =
			"RX_BIAS", "MCLK",
			"AMIC2", "MIC BIAS2",
			"SpkrLeft IN", "SPK1 OUT",
			"SpkrRight IN", "SPK2 OUT";

		mm1-dai-link {
			link-name = "MultiMedia1";
			cpu {
				sound-dai = <&q6asmdai MSM_FRONTEND_DAI_MULTIMEDIA1>;
			};
		};

		mm2-dai-link {
			link-name = "MultiMedia2";
			cpu {
				sound-dai = <&q6asmdai MSM_FRONTEND_DAI_MULTIMEDIA2>;
			};
		};

		mm3-dai-link {
			link-name = "MultiMedia3";
			cpu {
				sound-dai = <&q6asmdai MSM_FRONTEND_DAI_MULTIMEDIA3>;
			};
		};

		slim-dai-link {
			link-name = "SLIM Playback";
			cpu {
				sound-dai = <&q6afedai SLIMBUS_0_RX>;
			};
			platform {
				sound-dai = <&q6routing>;
			};
			codec {
				sound-dai = <&left_spkr>, <&right_spkr>, <&swm 0>, <&wcd9340 0>;
			};
		};

		slimcap-dai-link {
			link-name = "SLIM Capture";
			cpu {
				sound-dai = <&q6afedai SLIMBUS_0_TX>;
			};
			platform {
				sound-dai = <&q6routing>;
			};
			codec {
				sound-dai = <&wcd9340 1>;
			};
		};

		slim-wcd-dai-link {
			link-name = "SLIM WCD Playback";
			cpu {
				sound-dai = <&q6afedai SLIMBUS_1_RX>;
			};
			platform {
				sound-dai = <&q6routing>;
			};
			codec {
				sound-dai = <&wcd9340 2>;
			};
		};
	};
};

/* 5. TLMM pinctrl */
&tlmm {
	wcd_intr_default: wcd-intr-default-state {
		pins = "gpio123";
		function = "gpio";
		bias-pull-down;
		drive-strength = <2>;
	};
};
```

---

## 4. 内核模块闭包与隔离打包设计

延续 [build-bluetooth-drivers.sh](../src/build-bluetooth-drivers.sh) 与 [build-camera-drivers.sh](../src/build-camera-drivers.sh) 的隔离模式：
- 校验构建树 `kernel.release == 7.0.0`、`.config == output/diag/kernel.config`、`Image == output/diag/Image`；
- 将以下全部 `.ko` 安装至私有目录 `/usr/lib/np545xla-audio/lib/modules/7.0.0/kernel/`，执行 `depmod -e -F System.map` 验证零未解析符号；
- 由 systemd 服务 `np545xla-audio.service` 通过 `ConditionKernelCommandLine=np545.audio=1` 控制，仅在 `audio-trial`（或晋升后的 `Latest`）启动时按序 `modprobe -d /usr/lib/np545xla-audio` 加载，避免任何失败影响既有回退项。

### 模块闭包清单（按加载层划分）

| 层级 | 模块路径（相对内核编译目录 `O=`） | 作用 |
| --- | --- | --- |
| **L1：ADSP remoteproc + GLink + QRTR + PD-Mapper** | `drivers/soc/qcom/mdt_loader.ko`<br>`drivers/soc/qcom/qmi_helpers.ko`<br>`drivers/soc/qcom/qcom_pdr_msg.ko`<br>`drivers/soc/qcom/pdr_interface.ko`<br>`drivers/soc/qcom/qcom_pd_mapper.ko`<br>`drivers/rpmsg/qcom_glink_smem.ko`<br>`net/qrtr/qrtr.ko`<br>`net/qrtr/qrtr-smd.ko`<br>`drivers/remoteproc/qcom_pil_info.ko`<br>`drivers/remoteproc/qcom_common.ko`<br>`drivers/remoteproc/qcom_sysmon.ko`<br>`drivers/remoteproc/qcom_q6v5.ko`<br>`drivers/remoteproc/qcom_q6v5_pas.ko` | 启动并验签 `qcadsp8180.mbn`、建立 AP↔ADSP GLink/QRTR 通信、内核态提供 `avs/audio` → `msm/adsp/audio_pd` PDR 服务 |
| **L2：Slimbus + WCD934x + SoundWire + 功放** | `drivers/slimbus/slimbus.ko`<br>`drivers/slimbus/slim-qcom-ngd-ctrl.ko`<br>`drivers/base/regmap/regmap-slimbus.ko`<br>`drivers/mfd/wcd934x.ko`<br>`drivers/gpio/gpio-wcd934x.ko`<br>`drivers/soundwire/soundwire-bus.ko`<br>`drivers/soundwire/soundwire-qcom.ko`<br>`drivers/base/regmap/regmap-sdw.ko`<br>`sound/soc/codecs/snd-soc-wcd-common.ko`<br>`sound/soc/codecs/snd-soc-wcd-classh.ko`<br>`sound/soc/codecs/snd-soc-wcd-mbhc.ko`<br>`sound/soc/codecs/snd-soc-wcd934x.ko`<br>`sound/soc/codecs/snd-soc-wsa881x.ko`<br>`sound/soc/codecs/snd-soc-simple-amplifier.ko`<br>`sound/soc/codecs/snd-soc-rl6231.ko`<br>`sound/soc/codecs/snd-soc-rt5663.ko` | 驱动 `SLM1` Slimbus 控制器、探测 WCD934x（含 GPIO 与 MBHC）、驱动 WCD 内置 SoundWire Master 及 WSA881x（含外置功放备选驱动及 `snd-soc-sdm845` 静态引用的 `rt5663`/`rl6231` 依赖） |
| **L3：ALSA Core + APR + QDSP6 + SDM845 声卡** | `sound/soundcore.ko`<br>`sound/core/snd.ko`<br>`sound/core/snd-timer.ko`<br>`sound/core/snd-pcm.ko`<br>`sound/core/snd-pcm-dmaengine.ko`<br>`sound/core/snd-compress.ko`<br>`sound/soc/snd-soc-core.ko`<br>`drivers/soc/qcom/apr.ko`<br>`sound/soc/qcom/qdsp6/snd-q6dsp-common.ko`<br>`sound/soc/qcom/qdsp6/q6core.ko`<br>`sound/soc/qcom/qdsp6/q6afe.ko`<br>`sound/soc/qcom/qdsp6/q6afe-dai.ko`<br>`sound/soc/qcom/qdsp6/q6afe-clocks.ko`<br>`sound/soc/qcom/qdsp6/q6adm.ko`<br>`sound/soc/qcom/qdsp6/q6routing.ko`<br>`sound/soc/qcom/qdsp6/q6asm.ko`<br>`sound/soc/qcom/qdsp6/q6asm-dai.ko`<br>`sound/soc/qcom/snd-soc-qcom-common.ko`<br>`sound/soc/qcom/snd-soc-qcom-sdw.ko`<br>`sound/soc/qcom/snd-soc-sdm845.ko` | ALSA 核心框架、APR v2 总线、QDSP6 前端/路由/后端 DAI，以及 `qcom,sdm845-sndcard` 声卡 |

> 说明：如 `depmod` 提示额外间接依赖（如 `regmap-sdw-mbq` 或 `sound/soc/snd-soc-hdmi-codec` 等），以 `depmod -e` 输出为准补齐，确保模块闭包完全自包含。

---

## 5. 五阶段实施与验收路线

### 阶段 1：ADSP remoteproc 固件启动 + GLink + 内核态 PD-Mapper + APR
- **操作**：
  1. 提取首选版 `qcadsp8180.mbn`（SHA-256 `4ad21f21…`）并部署到 `/lib/firmware/qcom/sc8180x/SAMSUNG/NP545XLA/qcadsp8180.mbn`。
  2. 生成第一版 `audio-trial` DTB（仅注入 `adsp_mem` 扩容、`mpss/cdsp` disabled、`apr` + `q6core/q6afe/q6asm/q6adm`）与一次性 GRUB 项（`np545.audio=1`）。
  3. 仅加载 L1 + APR/Q6CORE 模块观察启动链路。
- **验收标准**：
  - `dmesg` 出现 `remoteproc remoteproc0: remote processor 17300000.remoteproc is now up`；
  - `qcom_pd_mapper` 成功注册且无 `no support for the platform`；
  - `q6core` 上线打印 ADSP 固件版本与服务列表，无 `APR timeout` 或 TrustZone `-EINVAL`/`-EACCES` 报错；
  - 既有 Wi-Fi / 显卡 / MicroSD / 充电 / 背光完全正常。
- **若失败重点排查**：
  - 若报 `memory region too small` → 核对生效 DTB 中 `adsp-region@90800000` 是否为 `0x2400000`；
  - 若 `pas_auth_and_reset` 报 `-EINVAL`/`-EIO` → 尝试将 `adsp_mem` 基址改为 ELF 原址 `0x8be00000`（并确保不与 `mpss_mem` 重叠），或切备选 2021-06-21 版 `qcadsp8180.mbn` 对照；
  - 若 ADSP 启动后很快 watchdog reset → 检查 `gcc` `protected-clocks` 是否需要保护 `GCC_LPASS_Q6_AXI_CLK` / `GCC_LPASS_SWAY_CLK`，以及是否误关了 `adsp` 需要的时钟/电源域。

### 阶段 2：Slimbus（`BAM5` + `SLM1`）与 WCD934x 编解码器探测
- **操作**：
  1. 在 `audio-trial` DTB 中补充 `slimbam@17184000`、`slim@171c0000`、`wcd9340_ifd`、`wcd9340`（`gpio123` 中断、`RPMH_LN_BB_CLK2`、`vreg_s4a_1p8`、`gpio143` 复位）。
  2. 加载 L2 中的 Slimbus 与 WCD934x 模块。
- **验收标准**：
  - `slim-qcom-ngd-ctrl` 收到 `avs/audio` PDR UP，完成与 ADSP Slimbus Manager 握手，无 `arm-smmu` fault（验证 SID `0x1b46`）；
  - `wcd934x-slim` 收到 Slimbus `report_present`，成功注册 `wcd934x-codec` 与 `wcd934x-gpio`；
  - `/proc/interrupts` 中可见 `GPIO 123` 对应的 WCD 中断控制器。
- **若失败重点排查**：
  - 若 Slimbus NGD 握手成功但 WCD934x 不 `report_present`：
    1. 实机读取 `GPIO 143`、`GPIO 163`、`GPIO 149–152`（`lpass_slimbus`）当前 pinmux 与电平；
    2. 交换测试 `reset-gpios = <&tlmm 163 GPIO_ACTIVE_HIGH>`（并将 `GPIO 143` 保持高/低对照）；
    3. 检查 `RPMH_LN_BB_CLK2` 在 `/sys/kernel/debug/clk/clk_summary` 是否已实际使能（19.2 MHz）。

### 阶段 3：SoundWire 总线与扬声器功放拓扑实证
- **操作**：
  1. 启用 `wcd9340` 下的 `swm: soundwire@c85`，加载 `soundwire-bus`、`soundwire-qcom`、`snd-soc-wsa881x`。
  2. 检查 `/sys/bus/soundwire/devices/` 与 `dmesg | grep -iE 'soundwire|sdw|wsa881'`。
- **分支判断与处理**：
  - **路径 A（预期：双 WSA8810/WSA8815）**：记录枚举出的真实 DevNum（如 `sdw:0:0:0217:2110:00:3` 和 `:4`），更新 DTB 中 `left_spkr` / `right_spkr` 的 `reg`，并实测 `powerdown-gpios`（`wcdgpio 1/2` 或 `TLMM GPIO 165`）。
  - **路径 B（备选：WCD934x 模拟输出 + 外置功放）**：若 SoundWire 上枚举不到任何 slave，则移除 `left_spkr`/`right_spkr` DAI，检查 WCD934x `LO1/LO2` 或 `SPK1/SPK2` 路径，并通过 `simple-audio-amplifier` 绑定 `enable-gpios = <&tlmm 165 GPIO_ACTIVE_HIGH>`。

### 阶段 4：挂接 `snd-soc-sdm845` 声卡与 4 条音频通路逐一调通
- **操作**：
  1. 启用 `sound` 节点（`compatible = "qcom,sdm845-sndcard"`）并加载 L3 模块，检查 `aplay -l`、`arecord -l` 与 `amixer scontrols`。
  2. **按“由简到繁”顺序逐通路验证并记录有效 `amixer` 序列**：
     - **通路 1：3.5mm 耳机播放（优先）**
       - 路由：`MultiMedia1` → `SLIMBUS_1_RX` → `RX INT1/2` → `HPHL/HPHR`；
       - 仅依赖 WCD934x 自身，不涉及外部功放与 `GPIO 165`，最先证明整条 ADSP→Slimbus→WCD 音频播放通路工作正常；
       - 命令：`speaker-test -D hw:0,0 -c 2 -r 48000 -F S16_LE -t sine`。
     - **通路 2：内置扬声器播放**
       - 路由：`MultiMedia1` → `SLIMBUS_0_RX` → `RX INT7/8`（或 `COMP7/8`）→ `WSA881x`（或 `LO`）；
       - 若有电流声或无声，立即用 `gpioset` 切换 **`TLMM GPIO 165`**（`AMP_MODE_CON`）验证功放使能逻辑，并核对左右声道极性。
     - **通路 3：内置麦克风录音**
       - 路由：`MultiMedia2` ← `SLIMBUS_0_TX` ← `TX0/TX1`；
       - 依次扫描 WCD934x 的 `DMIC0..5`（`Codec_cal.acdb` 含 `WDMICDFT`）与 `ADC1/ADC3/ADC4`（搭配 `MIC BIAS1/3/4`），用 `arecord -D hw:0,1 -c 1 -r 48000 -f S16_LE /tmp/mic.wav` 录 3 秒并检查 RMS 波形振幅（避免录出全零或纯底噪）。
     - **通路 4：3.5mm 耳机麦 + 插拔与多键线控检测（MBHC）**
       - 确认 `evtest` 下出现声卡 jack input 设备；
       - 实测插入三段耳机（TRS）与四段带麦耳机（TRRS），验证 `SW_HEADPHONE_INSERT` / `SW_MICROPHONE_INSERT` 上报；
       - 实测线控播放/暂停、音量+、音量- 按键事件，如识别偏移则根据 WCD934x MBHC ADC 读数微调 `qcom,mbhc-buttons-vthreshold-microvolt`；
       - 验证 `AMIC2` + `MIC BIAS2` 耳机麦录音正常。

### 阶段 5：ALSA UCM2 配置、PipeWire 桌面集成与 `s2idle` 回归
- **UCM2 配置**：
  - 参照上游 `alsa-ucm-conf` 的 `ucm2/Qualcomm/sdm845/Lenovo-YOGA-C630-13Q50`，在 Debian 侧创建：
    - `/usr/share/alsa/ucm2/Qualcomm/sdm845/Samsung-NP545XLA/Samsung-NP545XLA.conf`
    - `/usr/share/alsa/ucm2/Qualcomm/sdm845/Samsung-NP545XLA/HiFi.conf`
    - 软链 `/usr/share/alsa/ucm2/conf.d/sdm845/Samsung-NP545XLA.conf`
  - 将阶段 4 实测通过的 `EnableSequence` / `DisableSequence` 固化为 `Speaker`、`Headphones`、`Mic`、`Headset` 四个逻辑设备，绑定 `JackControl "Headphone Jack"` / `"Headset Mic Jack"`，并用 `alsaucm -c hw:0 reload` 校验零语法/控件名报错。
- **桌面与 `s2idle` 验收**：
  - 验证 `wpctl status`（PipeWire / WirePlumber）正常列出扬声器、耳机、内置麦、耳麦，插入 3.5mm 耳机自动切换输出/输入；
  - 执行至少 3 次 `rtcwake` + `systemctl suspend`（`s2idle`）与合盖休眠：验证唤醒后 ADSP 不崩溃、无需重新插拔、继续播放与录音正常、无爆音；
  - 全量复测既有 Latest 功能（背光、RGB 充电灯、双口充电、Wi-Fi、Bluetooth、Camera、MicroSD）无回归后，再打包晋升到默认 `Latest (Samsung)`，同时保留 `Previous Latest - before Audio (Samsung)` 回退入口。

---

## 6. 实机验收结果与开放问题结论（2026-12-10 ~ 2026-12-11）

### 6.1 六项开放问题的实机结论

1. **ADSP 重定位接受度 → 已证实接受 `0x90800000`（36 MiB）**：
   - 首选 2023-03-13 版 `qcadsp8180.mbn`（10,744,632 B，SHA-256 `4ad21f21…`）首次即通过 TrustZone 验签并重定位启动：`remoteproc remoteproc0: remote processor adsp is now up`、`PDR: Indication received from msm/adsp/audio_pd`、4 个 APR 服务（`4:3/4/7/8`）与 SLIMbus QMI 服务（`0x0301`）全部上线。
2. **`GPIO 143` vs `GPIO 163` 职责划分 → 已彻底明确**：
   - **`TLMM GPIO 143`**（`AUDD._CRS GpioIO[0]`）为 **WCD9341 `SYS_RST_N`**（`GPIO_ACTIVE_HIGH`），首次即探测出 `WCD934x chip id major 0x108, minor 0x1`（WCD9341 Tavil rev 1.1）。
   - **`TLMM GPIO 163`**（`PEP0 AUDD Component 4`, `0xA3`）为 **WSA881x 扬声器功放供电使能轨**。不拉高时扬声器完全无声（3.5mm 耳机不受影响）；将其配置为 `simple-audio-amplifier`（空闲拉低）会导致 WSA881x 在 SoundWire `pm_runtime_resume` 时 `-110` 超时；改为内核内置 `regulator-fixed`（`vreg_spkr_amp`，`enable-active-high` + `regulator-boot-on` + `regulator-always-on`，空闲由 WSA881x `SD_N` 硬件关断）后，扬声器实机正常出声且 SoundWire 零超时。
3. **`lpass_slimbus` pinmux 状态 → UEFI 已配置好**：
   - 无需额外覆盖 `GPIO 149–152` pinctrl，SLIMbus NGD v2.2.0（`0x02020000`）与 BAM5 DMA（`0x17184000`, SID `0x1b46`, pipes 3/4）零 SMMU 错误完成 `SLIM SAT: Rcvd master capability` 握手。
4. **扬声器功放形态与 `GPIO 165` 行为 → 双 WSA881x（`0,3` & `0,4`）**：
   - WCD9341 内置 SoundWire Master 枚举出两颗 WSA881x：`sdw:0:0:0217:2110:00:3`（`SpkrLeft`, `powerdown-gpios = <&wcdgpio 1 GPIO_ACTIVE_LOW>`）与 `sdw:0:0:0217:2110:00:4`（`SpkrRight`, `powerdown-gpios = <&wcdgpio 2 GPIO_ACTIVE_LOW>`），实机测试左右扬声器在 `GPIO 163=1`（无论 `GPIO 165` 高低）下均正常发声。
5. **内置麦克风物理输入引脚 → 双数字麦 `DMIC0` + `DMIC1`（`MCLK` + `MIC BIAS1`）**：
   - 扫描 `DMIC0..5` 与 `ADC1..4` 确认内置麦接入 `DMIC0`/`DMIC1`；在 `/sound` `audio-routing` 补齐 `"DMIC0", "MCLK"`, `"DMIC0", "MIC BIAS1"`, `"DMIC1", "MCLK"`, `"DMIC1", "MIC BIAS1"` 后，双声道 `hw:0,1` 采集到有效立体声输入波形（`MIC BIAS1` 与 `DMIC0/1` DAPM 全链路 `On`）。
6. **3.5mm 耳机与 MBHC 检测 → 插拔检测与立体声播放已实机验证，多键阈值待有线控耳机复测**：
   - 插入 3.5mm 四段耳机后，`GPIO 123`（`wcd934x_irq`）自动触发 MBHC 阻抗测量（`stereo plug type detected`），上报 `SW_HEADPHONE_INSERT=1`、`SW_MICROPHONE_INSERT=1` 与 ALSA `Headphone Jack=on` / `Headset Mic Jack=on`；`hw:0,2`（`SLIMBUS_1_RX` → `HPHL/HPHR`）立体声输出清晰可闻。本次所用测试耳机未触发线控按键事件，默认按钮电压阈值（`75 / 150 / 237 / 500 mV`）保留上游标准值，后续使用带线控 CTIA 耳机时可直接用 `evtest /dev/input/event*` 复核。

### 6.2 实机定位并修复的关键问题

1. **上游 `drivers/slimbus/qcom-ngd-ctrl.c` 探针竞态与重复使能卡死**：
   - Linux 7.0 原生 `qcom_slim_ngd_ctrl_probe()` 在调用 `of_qcom_slim_ngd_register()` 初始化 `ngd->base` 和 `ngd_up_work` 之前就注册了 `lpass` SSR 与 `audio_pd` PDR 通知，且 `QCOM_SSR_AFTER_POWERUP` 与 `SERVREG_SERVICE_STATE_UP` 双触发导致 `qcom_slim_ngd_enable(true)` 重入，首轮试跑在 `audio_pd` 上线瞬间整机冻死。
   - **修复**：在 [build-audio-drivers.sh](../src/build-audio-drivers.sh) 构建期对临时副本打入最小补丁（先算 `ngd->base` 再 `platform_device_add`、在 `of_qcom_slim_ngd_register()` 之后再注册 SSR/PDR、并对 `ctrl->qmi.handle` 加重复使能保护），构建期外挂编译 `slim-qcom-ngd-ctrl.ko`（不改内核 `Image`），彻底消除启动卡死。
2. **`fdtput -c` 子节点头插导致 `/sound` DAI link 逆序（ASoC `-19`）**：
   - `fdtput -c` 将新建节点插到父节点最前，导致 `slim-*`（引用 `q6routing`）排在 `mm1..mm4`（引用 `q6asmdai`）之前，`q6routing` 探针阶段找不到 `MM_DL1..8` 返回 `-ENODEV (-19)`。
   - **修复**：[patch-audio-dtb.py](../src/patch-audio-dtb.py) 改为逆序创建 `dai@3..0` 与 `/sound` 子节点，[test-audio-dtb.py](../src/test-audio-dtb.py) 强制校验 `/sound` 子节点顺序为 `mm1, mm2, mm3, mm4, slim, slimcap, slim-wcd, slimcap-wcd`。
3. **WSA881x 供电轨 `GPIO 163` 与冷启动 SoundWire 唤醒超时锁死**：
   - `GPIO 163` 改为内置 `regulator-fixed`（`vreg_spkr_amp`）替代 `simple-audio-amplifier`；同时针对冷启动时 `wsa881x_runtime_resume()` 偶发一次 `-ETIMEDOUT` 即被 `pm_runtime` 永久锁死在 `pm=error` 的问题，在 `snd-soc-wsa881x.ko` 中增加 15 ms `sd_n` 脉冲复位重试一次。
4. **KDE Firefox / PipeWire 无声与重准备崩溃（`S24_32LE` + `q6asm-dai` 状态机 Bug）**：
   - PipeWire 默认优先协商 `S24_32LE`（`SNDRV_PCM_FORMAT_S24_LE`），而 `sdm845` 后端固定为 `S16_LE / 48 kHz` 且 Q6ASM PCM V2 24-bit 对齐不一致，导致桌面播放完全无声；此外上游 `q6asm_dai_prepare()` 在 `SNDRV_PCM_TRIGGER_STOP`（`Q6ASM_STREAM_STOPPED`）后再次 `prepare()` 时漏掉 `CMD_CLOSE`、未重置 `queue_ptr`、未复位 `q6asm` 的 `dsp_buf`/`hw_ptr`，并在错误路径销毁 `audio_client`，触发 `Buffer already allocated` / `ADSP_EALREADY (0x9)` 与永久 `-EINVAL`。
   - **修复**：在 [build-audio-drivers.sh](../src/build-audio-drivers.sh) 外挂编译 `q6asm.ko` 与 `q6asm-dai.ko`（仅暴露 `SNDRV_PCM_FMTBIT_S16_LE`、所有非 `IDLE` 状态先 `CMD_CLOSE`+解映射+重置 `queue_ptr`/`dsp_buf`/`hw_ptr`、不在 `prepare()` 错误路径销毁 `audio_client`），并配套 [51-np545xla-audio.conf](../src/debian-audio/wireplumber/51-np545xla-audio.conf)（`S16LE / 48000 Hz / period-size=960 / period-num=8 / headroom=480`）。
5. **UCM2 硬件数字增益超调与 3.5mm 插拔重置音量到 100%**：
   - WCD9341 的 `RX1/2/7/8 Digital Volume` 与 `DEC0/1` 硬件范围高达 `-84 dB ~ +40 dB`，交给 PipeWire 直接控制会导致 50% 音量即达 `+22 dB` 严重失真；改为 UCM2 `EnableSequence` 固定安全硬件基准增益（`RX7/8=84 (0 dB)`、`RX1/2=80 (-4 dB)`、`DEC0/1=88 (+4 dB)`），由 PipeWire 32-bit 浮点软混音线性控音。
   - 原先 `Mic` 与 `Headset` 共用 `hw:0,1`（`SLIMBUS_0_TX`），导致 PipeWire 拆分为两个 `HiFi` Profile，插拔耳机触发整卡 Profile 切换、重建所有 sink 并触发 WirePlumber `state-routes.lua` 将音量覆写回 `100%`。改为在设备树新增 `MultiMedia4`（`hw:0,3`）与独立后端 `SLIMBUS_1_TX`（`wcd9340 3` / `AIF2_CAP` / `DEC2/DEC3`），并在 [HiFi-NP545XLA.conf](../src/debian-audio/ucm2/HiFi-NP545XLA.conf) 配置 `JackHWMute "Speaker"` / `JackHWMute "Mic"`，四路设备合并为**单一 `HiFi` Profile**，插拔无缝自动切换且各自持久化音量。
6. **3.5mm 耳机插拔瞬间误触 `KEY_PLAYPAUSE` 导致播放鬼畜**：
   - 上游 `wcd-mbhc-v2.c` 的 `MBHC_BUTTON_PRESS_THRESHOLD_MIN` 仅 250 ms 且在阻抗检测前打时间戳，插拔瞬间机械接触抖动产生大量 `Button Press detect` 中断并误报 `KEY_PLAYPAUSE`。在 [build-audio-drivers.sh](../src/build-audio-drivers.sh) 外挂编译 `snd-soc-wcd-mbhc.ko`，将插入后按键屏蔽窗口提高到 `1500 ms` 并在阻抗测量完成后刷新时间戳，彻底消除插拔误触发。

### 6.3 实机验收摘要（v6，2026-12-12，KDE Firefox 实测通过）

- **交付制品（2026-12-12，已验证）**：
  - 固件：`/lib/firmware/qcom/sc8180x/SAMSUNG/NP545XLA/qcadsp8180.mbn`（SHA-256 `4ad21f21c7ee1962e492b1324f7562822e3c6e1d1d35895bb523f96b3c80ff14`）
  - 驱动 + UCM2 + WirePlumber 包：`np545xla-audio_7.0.0-1_arm64.deb`（SHA-256 `0fe496d47eb66536cb478adc2727105b1064df0df24311e02093b84a3359de00`，48 个 `.ko`（含 5 个定点修复模块：`slim-qcom-ngd-ctrl.ko`、`q6asm.ko`、`q6asm-dai.ko`、`snd-soc-wcd-mbhc.ko`、`snd-soc-wsa881x.ko`）+ `np545xla-audio.service` + `np545xla-audio-probe` + UCM2 + WirePlumber 规则）
  - Audio DTB：`audio-d51890bc04709d3b12c855609726e85681d4218a31e6ac2346a10c80017eb521.dtb`（6/6 自动化测试 + 往返隔离校验通过，4 前端 `MultiMedia1..4` + 4 独立 SLIMbus 后端）
  - 一次性 trial EFI：`trial.EFI`（SHA-256 `30f05a141d57f58f7e4914fe28586c5435d2380f875e4a831271a7456d3f5b06`）
  - 已转正默认 EFI：`latest.EFI`（SHA-256 `350b1511d34dec2437241f9b71c7969574a6ee142e788a863aae1968ba61aeab`，2026-12-12 已写入 ESP `/EFI/BOOT/BOOTAA64.EFI`，保留 GRUB `--id latest-pre-audio` 回退项与 ESP 备份 `BOOTAA64.EFI.pre-audio-aaab52cdcfbb495d`）
- **实机桌面与 `s2idle` 验收**：
  - **KDE Firefox 音乐实测（v6）**：单一 `HiFi` Profile 下四路设备均为 `s16le 2ch 48000Hz`；外放与 3.5mm 耳机播放均正常清晰，插拔自动无缝切换、无播放鬼畜、各自独立记忆音量（`Headphones [0.40]` / `Speakers [0.25]`）不再重置为 100%；内置双数字麦 `pw-record` 立体声均衡采集（`L_rms=918.4 / R_rms=917.2`），`dmesg` 与 PipeWire/WirePlumber 均零报错。
  - **v6 真实 `s2idle` 休眠唤醒与共存回归（2026-12-12）**：`suspend_stats/success = 1`，唤醒后 `remoteproc0=running`、`card 0`、`pw-play`（扬声器 + 3.5mm 耳机）、`pw-record`（内置双麦 `L_rms=857.8 / R_rms=857.5`）及 Wi-Fi（`wlp1s0`）、Bluetooth（`hci0`）、Camera（`/dev/video0`）、MicroSD（`/dev/mmcblk0`）、Backlight（`np545_backlight`）、Battery/USB-C 充电全部完好且 `dmesg` 零报错。

---

## 7. 已落地交付物清单

| 文件路径 | 用途 |
| --- | --- |
| [src/stage-audio-firmware.sh](../src/stage-audio-firmware.sh) | 从 `NP545XLA.7z` 提取并校验 `qcadsp8180.mbn`（SHA-256） |
| [src/build-audio-drivers.sh](../src/build-audio-drivers.sh) | 基于 Linux 7.0.0 基线构建并打包私有 `np545xla-audio_7.0.0-1_arm64.deb`（含 `qcom-ngd-ctrl` 竞态修复、`depmod -e` 校验、`np545xla-audio.service`、`np545xla-audio-probe` 与 ALSA UCM2） |
| [src/debian-audio.service](../src/debian-audio.service) | `ConditionKernelCommandLine=np545.audio=1` 隔离加载服务 |
| [src/patch-audio-dtb.py](../src/patch-audio-dtb.py) | 增量 DTB 补丁器（基于 `sdcard-*.dtb` 注入 ADSP/APR/Slimbus/WCD9341/SoundWire/WSA881x/`vreg_spkr_amp`/`/sound` 并执行往返隔离校验） |
| [src/test-audio-dtb.py](../src/test-audio-dtb.py) | 6 项 DTB 自动化验证（含 `/sound` DAI link 顺序与 `vreg_spkr_amp` 校验） |
| [src/build-audio-trial.py](../src/build-audio-trial.py) | 生成一次性 `audio-trial` GRUB EFI 与待转正 `latest.EFI`（保留 `Previous Latest - before Audio`） |
| [src/probe-audio.sh](../src/probe-audio.sh) | 实机诊断探针（采集 `remoteproc`、`rpmsg`/`aprbus`/`slimbus`/`soundwire`、`gpio`、`aplay`/`arecord`、`dmesg`） |
| [src/debian-audio/ucm2/Samsung-NP545XLA.conf](../src/debian-audio/ucm2/Samsung-NP545XLA.conf) & [HiFi-NP545XLA.conf](../src/debian-audio/ucm2/HiFi-NP545XLA.conf) | ALSA UCM2 配置（单一 `HiFi` Profile：Speaker、Headphones、Mic、Headset 四路独立后端 + `JackHWMute` 自动插拔切换） |
| [src/debian-audio/wireplumber/51-np545xla-audio.conf](../src/debian-audio/wireplumber/51-np545xla-audio.conf) | WirePlumber ALSA 规则（`S16LE` / `48000 Hz` / `period-size=960` / `period-num=8` / `headroom=480`） |
| [dts/sc8180xp-samsung-np545xla.dts](../dts/sc8180xp-samsung-np545xla.dts) | 已同步全部实机验证音频节点并通过 Linux 7.0 `cpp + dtc` 编译检查 |
