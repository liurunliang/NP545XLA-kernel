# NP545XLA 的 USB-C 热插 12 V 测试项

本页按时间保留早期用户态轮询、清中断和 GPIO101 事件驱动试验（2026-11-09 曾进入当时的默认 Latest）。截至 2026-12-10，默认 **Latest (Samsung)** 已迁移至内核驱动 `np545_charger`（支持双 USB-C、自动 PDO 升级、睡眠维护、UPower 可写阈值与充电灯），文末记录的早期 5 V 启动限制也已由内核动态 PDO 升级取代。[当前内核充电与 Latest 晋升](kernel-charging.md)

2026-12-17 在内置 UFS **Latest** 上进一步完成双口 USB-C 完整能力接入（QMP Combo PHY 正反插与 AltMode 切换、`PS5169` 高速 redriver、`SM5504` USB2 开关、5 V VBUS OTG 对外供电以及 `&mdss_dp0`/`&mdss_dp1` + `np545_dp_hpd.ko` DisplayPort AltMode 桥接），详见文末 [2026-12-17 双口 USB-C 正反插 Mux、5 V OTG 与 DisplayPort AltMode](#双口-usb-c-正反插-mux5v-otg-供电与-displayport-altmode2026-12-17)。

Debian U 盘新增 **USB-C hotplug 12 V test (Samsung)**。使用已经验证的 IC10 充电口、一只 12 V / 3 A 充电器，集线器仅连接 U 盘和网络。带电开机后先读取原适配器的固定供电档位、BQ 的适配器输入状态和端口的受电开关。只有在本次启动观察到真实脱离状态及电池放电后，才对重新插入的电源执行恢复。

## 本机依据和控制范围

- 三星 NP545XLA 的 EmuEC.sys 在 RVA `0xda98` 的函数向 S2MM005 的 0x0010 发送选择 PDO 和改变接收端状态的两条命令。RVA `0xe44c` 的分支为新选择使用状态 19（Select_Capability）。适配程序从实时的 Source_Capabilities 中寻找与本次带电启动一致的固定 12 V / 3 A 档位，再从发出的请求和 Sink_Ready 回读确认结果。三星公开的 S2MM005 驱动也使用这一对命令。[本机三星驱动包](https://github.com/tordona/woa-device-drivers/releases/tag/samsung-np545xla-drivers) · [三星 S2MM005 实现](https://github.com/LineageOS/android_kernel_samsung_universal9810/blob/lineage-17.1/drivers/ccic/s2mm005_pd.c)
- 同一二进制的 RVA `0xc690` 查询供电和受电开关，RVA `0xca30` 设置开关，RVA `0xce88` 和 `0xe914` 处理短路与湿度状态。测试只操作原端口，核对稳定用电角色、干燥和短路状态。如果已协商 12 V 且输入路径仍关闭，只尝试接通受电方向一次，并核对开关和 BQ 的 AC_STAT。已发现充电芯片由其他路径供电时退出。
- BQ25710 在拔线后可能恢复输入电流寄存器的复位值 0x4100。恢复期间只允许将它降低到本机带电启动已测得的 0x3c00，并读回输入限流。随后沿用 8,760 mV 的原电压，按电池自身请求、温度和状态限幅，充电电流上限 1,024 mA，保留 175 秒看门狗。首次给电池恢复电流后限时检查实际电流是否转正。读取 ChargerStatus 会确认部分故障位，因此发现任何故障即停止本次尝试。[TI 手册 §9.6.2、§9.6.6](https://www.ti.com/lit/ds/symlink/bq25710.pdf)

## 构建和取证

```sh
work=/var/tmp/np545xla-diag
src/build-debian-battery.sh "$work/obj" "$work/artifacts" output/hotplug
src/build-keepcharge-boot.sh --hotplug output/keepcharge/boot output/hotplug/boot
python3 src/test-charge-keepalive.py
```

在当前三星 USB Debian 上安装生成的三个包，再运行 `sudo systemctl daemon-reload` 和 `sudo bash install-daily-boot.sh --battery-hotplug boot manifest.txt`。安装器复用原 DT，核对前一版 EFI 并保留 `EFI/BOOT/BOOTAA64.EFI.pre-battery-hotplug`。新增项沿用只读采样器，独立选择自己的写入服务。

```sh
sudo journalctl -b -t np545-hotplug -o cat
sudo journalctl -b -t np545-charge -o cat
```

测试查看同一启动中原口脱离、实际放电、重新接入、12 V / 3 A 就绪、芯片输入有效、恢复刷新，以及从恢复刷新计时超过 175 秒后的电池电流和剩余容量。

## 真机起始条件（2026-11-06）

启动 ID `7130ccda-6c19-4c99-b15b-53869f258ee6` 使用新的独立入口。开机第 19.597 秒看到原端口第 3 档 12 V / 3 A，受电开关为 1，BQ 的适配器输入有效；电池为 96%、5,096 mAh，实际电流 +790 mA。保持接线到第 275 秒时，充电设定已由看门狗清零，电池实际为 0 mA、5,123 mAh，协议仍在 12 V。起始阶段只记录状态，热插后的续充单独计时。

## 原口拔插和恢复结果

操作者确认只有原充电器供电，集线器没有另接电源。三星保持开盖，U 盘和网线全程连接。从读到原口已经脱离到重新接入间隔 58.99 秒，均在同一启动内。拔线期间电池实际电流为 −941 至 −832 mA，剩余容量从 5,123 降至 5,109 mAh。

| 重插阶段 | 当时的真机观测 |
| --- | --- |
| 重新接入 | 启动时钟 1,394.460 秒，IC10 先报告第 1 档 5 V / 3 A；充电器也公布了第 3 档固定 12 V / 3 A。 |
| 请求并确认 12 V | 1,394.471 秒发出选档命令，1,395.487 秒读回第 3 档 12 V / 3 A、Sink_Ready。从首次读到 5 V 计时为 1.027 秒。 |
| 接通充电芯片输入 | 12 V 就绪时，受电开关仍为 0，BQ 的 AC_STAT 也为 0。服务接通受电开关并核对回读，随后 AC_STAT 为 1，BQ 首次回读充电设定 1,024 mA。 |

下表从首次恢复电流设定（启动时钟 1,395.701 秒）计时。该时刻电量计仍报告 −835 mA，随后第一次独立采样就已转正。

| 恢复后经过时间 | 电池实际电流 | 剩余容量 | 电量 |
| --- | ---: | ---: | ---: |
| 1.25 秒 | +1,055 mA | 5,109 mAh | 96% |
| 176.05 秒 | +627 mA | 5,145 mAh | 97% |
| 277.70 秒 | +574 mA | 5,162 mAh | 97% |

137 条独立采样中，电池实际电流全部为正，最大采样间隔 2.06 秒以内。超过 175 秒后共有 51 条记录，电流范围 +574 至 +627 mA，中位数 +599 mA；该窗口中容量继续增长了 17 mAh。137 条采样全部报告 12 V / 3 A 协商档位、1,024 mA 充电设定和 175 秒看门狗。服务共成功刷新 7 次。此结果覆盖这台机器原口、原充电器的一次实体拔插。原始记录在构建机的 `output/hotplug/events.jsonl` 与 `output/hotplug/samples.jsonl`。

正常停止服务后，读回充电设定为 0 mA，测试开启的受电开关也已关闭。重启前再次独立读取 BQ 的充电设定，确认是 0 mA；四个一次性启动标记均为 0。

正常重启回原默认 Adreno 日用项，启动 ID 为 `a406ddd0-54da-4650-90ca-7ae3bda1a063`。同一个 U 盘根分区正常挂载，LightDM 活动、Adreno `separate_gpu_kms=N`；热插、续充和两个采样服务全部为 inactive。核对记录见 `output/hotplug/return.txt` 和 `output/hotplug/daily-confirmed.txt`。

## IC10 中断线独立观测项

**IC10 GPIO IRQ trace (Samsung)** 继承上面的热插项及其只读 PD 和电池采样器，增加 `np545.ic10irq=1` 和一个输入边沿记录器。`np545-pd-hotplug` 本身仍负责原有热插处理和约 45 秒的续充刷新。记录器只读取 IC10 的既有状态、源能力和请求寄存器，避开中断状态及清中断命令。GPIO 边沿订阅会在 Linux 一侧注册下降沿 IRQ；只订阅处于 GPIO 输入功能且未被占用的线，使用原有偏置，记录结束时释放。

EMEC 的六个 GpioInt 按资源顺序为 704、26、41、768、81、42。通过本机 GIO0 的中断资源表、DT 中 PDC 的范围和 SC8180x 引脚映射表，704 / 64 = 11 → GSI 588 → SPI 556 → PDC 76 → GPIO101；768 / 64 = 12 → GSI 599 → SPI 567 → PDC 87 → GPIO119。其余四条为直接编号。本机三星 EmuEC.sys 在 RVA `0x7ab8` 分两组注册中断；组内第一项的回调 `0x7d70` 经 `0x8ae8` 和 `0x1cfe8` 进入 PD 处理函数 `0xfec0`。这是定位 GPIO101 的固件依据，实际边沿另行对照。[板上 DSDT](dump/NP545XLA-hw-dump/redisasm/dsdt.dsl#L93774) · [Qualcomm 虚拟引脚说明](https://marc.info/?l=devicetree&m=178272904036845&w=3) · [Linux v7.0 SC8180x 引脚表](https://github.com/torvalds/linux/blob/v7.0/drivers/pinctrl/qcom/pinctrl-sc8180x.c) · [三星驱动包](https://github.com/tordona/woa-device-drivers/releases/tag/samsung-np545xla-drivers)

在 ARM64 构建机运行 `src/build-debian-battery.sh "$work/obj" "$work/artifacts" output/ic10irq` 和 `src/build-keepcharge-boot.sh --ic10irq output/hotplug/boot output/ic10irq/boot`。U 盘已安装上一版热插包时，仅需安装新增的 `np545xla-ic10-irq` 及其 Debian 依赖 `python3-libgpiod`，然后运行 `sudo systemctl daemon-reload` 和 `sudo bash install-daily-boot.sh --battery-ic10irq boot manifest.txt`。通过 `sudo journalctl -b -t np545-ic10-irq -o cat` 查看内核边沿时间、线电平、IRQ 计数及 IC10 状态，使用同一启动的 BOOTTIME 对齐 `np545-hotplug` 和 `np545-charge` 记录。

### 真机确认 GPIO101（2026-11-06）

原充电线拔出约 15 秒后插回原口，U 盘、集线器和以太网全程保持连接。启动 ID 为 `b0a7e65d-5c88-47df-b805-7a17dc7d18d9`。IC10 的 S2MM005 PD 中断对应 **TLMM GPIO101 / PDC76**，本次 Linux 分配 IRQ 177。开始监听时五条候选输入均为高电平，计数为零。GPIO119 已用于 894000.i2c 的 QUP5 功能，只记录了其复用和占用情况。

下表时间为本次开机以来的秒数。第一列为内核记录下降沿的时刻，最后一列是随后读完 IC10 状态的时刻；两者采用同一启动时钟。

| 下降沿（秒） | GPIO | 读到的 IC10 状态 | 读取完成（秒） |
| ---: | ---: | --- | ---: |
| 856.670 | 26 | 仍报告第 3 档 12 V / 3 A | 856.693 |
| 856.699 | **101** | 已脱离，未连接 | 856.719 |
| 871.680 | **101** | 已重新接入，用电端等待源能力 | 871.701 |
| 871.967 | **101** | Sink_Ready，第 1 档 5 V / 3 A | 871.989 |
| 872.482 | **101** | Sink_Ready，第 3 档 12 V / 3 A | 872.503 |

测试程序在 872.322 秒请求 12 V。此后线缆保持连接，GPIO101 出现第 4 个下降沿，随即读回 12 V；GPIO26 在这段协商期间没有新的计数。GPIO101、26、41、81、42 的内核计数增量分别为 **4、1、0、0、0**，与逐条边沿记录一致，事件序号连续。GPIO101 的四次边沿分别跟随脱离、重新接入、5 V 就绪、12 V 就绪，且与三星固件的中断资源顺序相符。GPIO26 的其他用途仅靠本次拔插无法确定。

原热插程序在 873.581 和 918.919 秒两次读回 1,024 mA，间隔 45.338 秒；第二次刷新时电池实测 +904 mA。保持 12 V 时，最后采到 GPIO101 为低电平；本轮记录器没有读清或写清 PD 中断，再触发及清中断流程仍需单独验证。停止监听后，五条输入均已释放，GPIO119 继续由原 I²C 设备占用。完整记录位于构建机的 `output/ic10irq/irq.jsonl`、`hotplug.jsonl`、`charge.jsonl` 和 `domains.txt`。

五个一次性引导标记均已清零，原热插程序和续充程序的文件摘要复核通过。机器已正常重启回默认 Adreno 日用项（启动 ID `97f6503b-3082-46dc-9511-171b7e2cede6`），LightDM 活动，五个测试服务均为 inactive。记录见 `output/ic10irq/return.txt` 和 `output/ic10irq/daily-confirmed.txt`。

### IC10 清中断与重新触发测试项

**IC10 IRQ clear and retrigger (Samsung)** 单独订阅 GPIO101 下降沿。原热插服务继续轮询和刷新 BQ25710；原 GPIO 只读观测项仍可单独选择。

三星的 S2MM005 驱动在 `process_cc_get_int_status` 中从 0x0030 读取 48 字节状态，随后 `s2mm005_int_clear` 向 0x0010 写一个字节 0x01。本机 EmuEC.sys 的 RVA `0xfca8` 与 `0xd5c0` 对应相同顺序，后者先经 `0xc648` 从 0x0008 读取五次以唤醒芯片。新服务在 IC10 地址 0x33 执行这一序列，把原始状态、下降沿序号、写入起止时刻和清除后的引脚电平记录到同一启动时钟上。它与选档和受电开关操作共用命令锁，低电平持续时只记录未确认释放，等待新的内核边沿。[三星中断状态处理](https://github.com/LineageOS/android_kernel_samsung_universal9810/blob/lineage-17.1/drivers/ccic/s2mm005_cc.c#L765-L785) · [三星清除命令](https://github.com/LineageOS/android_kernel_samsung_universal9810/blob/lineage-17.1/drivers/ccic/s2mm005.c#L283-L288) · [本机三星驱动包](https://github.com/tordona/woa-device-drivers/releases/tag/samsung-np545xla-drivers)

重建使用 `src/build-debian-battery.sh "$work/obj" "$work/artifacts" output/irqack` 和 `src/build-keepcharge-boot.sh --irqack output/ic10irq/boot output/irqack/boot`。在三星 U 盘上安装生成的热插、只读观测和清中断包后，可运行 `sudo systemctl daemon-reload` 和 `sudo bash install-daily-boot.sh --battery-irqack boot manifest.txt`。测试时合并对照 `journalctl -b -t np545-irq-ack -t np545-hotplug -o cat` 及 `np545-charge` 的独立采样。

首版真机在第一次拔插中记录到 4 次下降沿，4 次清除均回高，5 V 到 12 V 的恢复成功。第二次拔线时 GPIO101 仍正常清除，但热插程序在供电状态跳变时终止了充电循环。修正版把这类过渡先处理为停充，下一轮仍要求明确的断开证据和电池放电。专用测试项还会暂存清除前连续两次读到的硬件脱离状态；若清除后控制器已休眠，轮询可用该记录确认拔线。只接受晚于本轮连接的记录，并再次检查实时端口与电池电流；单独的无应答不会触发恢复。温度、输入故障、电压及电池保护条件和 45 秒刷新继续生效。首版启动 ID 为 `b1917c45-1ce8-4a0c-b691-a018e71d83d4`，记录保存在 `output/irqack/run1`。

**修正版连续拔插。** 在同一次启动 `127b86c9-bc37-4844-a3a2-15f8d625ea29` 中，GPIO101 的 Linux IRQ 为 186，监听开始时为高电平，IRQ 计数为零。以下轮次按 IC10 实际脱离与重接的记录划分。每次清除都有 48 字节状态快照，写前线为低，写后重新读到高电平。

| 轮次 | GPIO101 下降沿序号 | 插回先读到 5 V → 确认 12 V / 3 A（启动秒数） | 恢复后的电池实测 |
| --- | --- | --- | --- |
| 1 | 1–4 | 545.496 → 546.524 | 首个正电流 +1,047 mA；容量 5,092 → 5,106 mAh。两次刷新间隔 45.100 秒。 |
| 2 | 5–8 | 622.134 → 623.169 | 6 次正电流采样，首末为 +915、+835 mA；容量 5,102 → 5,105 mAh。接电约 12 秒后再次拔出，本轮未满一个 45 秒周期。 |
| 3 | 9–11 | 653.653 → 654.685 | 113 次正电流采样，首末为 +398、+614 mA；容量 5,100 → 5,146 mAh。末次采样距恢复 227.898 秒。 |

GPIO101 共收到 11 次下降沿，连续序号 1–11；11 次发送清除命令后都实测回高。前 10 次回高均早于下一次独立下降沿的内核时间戳，最后一次则保持高电平。没有假定每次协商都会产生固定数量的中断，第三轮实际为 3 次。三次恢复均读回 BQ 输入有效、充电设定 1,024 mA，随后由独立 SBS 电量计确认净充电。


第三轮共刷新 6 次，相邻间隔 45.036–45.226 秒。恢复 175.017 秒时实测 +641 mA、5,136 mAh；227.898 秒时仍为 +614 mA、5,146 mAh。超过 175 秒的全部 27 个采样均为正电流，协议仍为 12 V / 3 A，BQ 看门狗仍为 175 秒。

停止监听时 GPIO101 保持高电平，内核 IRQ 增量为 11，与编号连续的 11 个下降沿一致。确认 GPIO101 已释放、充电设定回读为 0 mA、受电开关已关闭，六个一次性引导标记均为零。修正版日志位于构建机的 `output/irqack/ack.jsonl`、`hotplug.jsonl`、`samples.jsonl` 和 `proof.txt`。

正常重启回默认 Adreno 日用项（启动 ID `0ec741ea-2984-4fff-b541-489a1c577468`），同一 USB 根分区正常挂载，LightDM 活动，六个测试服务均为 inactive。记录见 `output/irqack/return.txt` 和 `output/irqack/daily-confirmed.txt`。

## GPIO101 中断驱动的热插项

**GPIO101 interrupt-driven charge (Samsung)** 是单独的 GRUB 入口。选择此项时由一个服务独占 GPIO101，并串行处理状态快照、清中断、选档、受电开关和充电。带电启动时先核对原口、原电源的 12 V / 3 A 档位和 BQ 输入；随后同时阻塞等待 GPIO 输入事件和关机信号。空闲等待不设超时，开盖保持接入和拔线后等待再插入均不定时访问 IC10。

每次下降沿沿用已验证的 S2MM005 清除流程，双读确认脱离状态，并核对电池转为放电后才接受下一次插入。重新接入时，根据 GPIO 事件和实际 PD 请求确认 5 V 与 12 V；协商过程中设置一次 10 秒的截止时间以处理合并或丢失的就绪指示。恢复后复用已验证的输入限流、电池保护和约 45 秒刷新；充电期间的一秒保护检查仍然有效，新的拔线中断也能提前结束等待并停充。

此项保留五秒一次的独立电池电量计采样。原半秒热插轮询和两秒一次的 PD 诊断采样均未在启动参数中启用。使用 `journalctl -b -t np545-gpiocharge -o cat` 查看 GPIO 和控制事件，使用 `journalctl -b -t np545-battery -o cat` 对照实际电流与容量。关机信号与 GPIO 事件使用同一个阻塞等待，因此空闲时退出也不需要定时唤醒。

重建测试包使用 `src/build-debian-battery.sh "$work/obj" "$work/artifacts" output/gpiocharge`，追加菜单使用 `src/build-keepcharge-boot.sh --gpiocharge output/irqack/boot output/gpiocharge/boot`。依次安装生成的热插、GPIO 观测、IRQ 确认和事件驱动四个包，运行 `sudo systemctl daemon-reload` 和 `sudo bash install-daily-boot.sh --battery-gpiocharge boot manifest.txt`。

**NP545XLA 真机静置对照（2026-11-06）。** 在启动 `76eb9588-3434-4200-b004-e3161f4c091d` 上，IC10 总线自身的中断为 GIC 386（Linux IRQ 161），GPIO101 的中断为 Linux IRQ 219。读取两者的内核计数，并同时读取热插进程的等待位置和主动上下文切换次数。旧的热插轮询与定时 PD 采样服务均处于 inactive。独立电池采样在另一条总线上继续工作。

| 空闲状态 | 启动时间窗口（秒） | IC10 总线 IRQ 计数 | GPIO101 计数 | 热插进程主动上下文切换 |
| --- | ---: | ---: | ---: | ---: |
| 接电等待拔出 | 131.52–147.52 | 35 → 35 | 0 → 0 | 215 → 215 |
| 拔出后等待接入 | 273.22–289.22 | 64 → 64 | 1 → 1 | 306 → 306 |

两个窗口端点的进程等待位置均为 `do_select`，超时参数为空。结合服务实现与两段各 16 秒的实测，在这次启动的两种空闲状态下均没有半秒热插轮询。原始读数见 `output/gpiocharge/idle.txt` 和 `unplugged-idle.txt`。

**同一启动内三轮实体拔插。** 操作者保持开盖，原充电器每次插回 IC10 对应端口。IRQ 1、5、9 的状态快照均为真实脱离，清中断后 GPIO101 回高，且电量计确认放电；这三次脱离分别为后续一次接入提供了依据。各轮先读回第 1 档 5 V / 3 A，再从新的 GPIO101 事件和 S2MM005 状态读回第 3 档 12 V / 3 A。三轮中 5 V 到 12 V 确认均用了不到 0.75 秒。

| 轮次 | GPIO101 脱离 / 5 V / 12 V 序号 | 5 V → 12 V（启动秒数） | 电量计 |
| --- | --- | --- | --- |
| 1 | 1 / 3 / 4 | 307.569 → 308.305 | 正电流 +802、+749 mA，容量 5,185 → 5,186 mAh |
| 2 | 5 / 7 / 8 | 382.552 → 383.271 | 3 次正电流采样，首末 +866、+770 mA，容量 5,172 → 5,175 mAh |
| 3 | 9 / 11 / 12 | 460.614 → 461.305 | 首次恢复在 461.528 秒，容量为 5,161 mAh，此后持续接电 |

前两轮从恢复充电到再次拔出的实测时长分别约 12 秒、17 秒，均在下一次 45 秒刷新之前结束。每轮均核对了 BQ 输入有效、充电设定读回 1,024 mA，以及独立电量计的正电流与容量增长。

第三轮从首次恢复设定起独立采到 46 个正电流样本，容量从 5,161 增至 5,201 mAh。共刷新 6 次，间隔 45.150–45.336 秒。恢复后第 176.50 秒为 +546 mA、5,193 mAh；第 226.78 秒仍为 +520 mA、5,201 mAh。超过 175 秒后的全部 11 个样本电流均为正。第 213.94 秒另做的一次独立硬件读取确认 IC10 仍为 12 V / 3 A，BQ 电流设定 1,024 mA、看门狗 175 秒，电池实际电流 +526 mA。

共收到 12 次 GPIO101 下降沿，12 次清除后均实际读回高电平，前 11 次之后均收到下一次新的内核事件。结束时 GPIO 中断计数增量也为 12。正常停止服务后，充电目标读回 0 mA，受电开关关闭，GPIO101 已释放。逐轮证据在构建机 `output/gpiocharge/events.jsonl`、`battery.jsonl`、`proof.txt` 和 `last-monitor.txt`。

七个一次性启动标记均为零。正常重启回原默认 Adreno 日用项（启动 ID `e5e52d1a-c812-45ba-b5a5-8327896bf677`），同一 U 盘根分区正常挂载，LightDM 活动，七个测试服务均为 inactive。复核记录保存在构建机的 `output/gpiocharge/return.txt` 和 `output/gpiocharge/daily-confirmed.txt`。

## 默认启动最新版本

U 盘的三星默认项为 **Debian 13 - Latest (Samsung)**，使用已验证的 Adreno 桌面、合盖内核、电池驱动和 GPIO101 热插服务。旧 Adreno、单次诊断和 QEMU 入口仍可选择。摄像头的 GPIO166 设备树和服务仍在原 720p 入口。

已有 GPIO101 菜单时，在 ARM64 构建机执行 `src/build-keepcharge-boot.sh --latest output/gpiocharge/boot output/latest/boot`，然后在目标 U 盘执行 `sudo bash install-daily-boot.sh --latest boot manifest.txt`。安装器将切换前的 EFI 保存为同一 U 盘上的 `EFI/BOOT/BOOTAA64.EFI.pre-latest`。要临时回退，可在 GRUB 选择 **Adreno unified DRM trial (Samsung)**。

2026-11-06，在七个一次性标记均为零的情况下普通重启，三星从同一 USB 根分区进入最新版（启动 ID `9d4b67ae-53b8-407a-b1cc-e759196b44dc`）。LightDM 登录界面运行，Adreno 的 `separate_gpu_kms=N`。第 18.8 秒 GPIO101 服务开始等待拔线中断。UPower 的 `DisplayDevice` 显示 99%、正在充电；第 76.8 秒原口为 12 V / 3 A，电池实测 +393 mA。本次使用原充电器带电启动。充电服务仍按原实现核验启动时的 12 V 合约。

### 满电且以 5 V 启动的限制（2026-11-09）

后续蓝牙冷启动验收沿用同一 GPIO101 服务。原口已接电，但固件保持 5 V / 3 A，`boot_profile()` 因未等到 12 V 超时退出。电池 SBS 已含 Full 标志，请求电流和 BQ 目标电流均为 0，最终 sysfs 也报告 Full。满电停止充电符合读数，但没有证据证明满电一定导致固件选择 5 V。

确认原适配器仍公布同一 12 V / 3 A 档位、输入通路有效后，通过已有 `Sink.select()` 选择该 PDO，再重启原服务，恢复了 GPIO101 的 `ready-for-detach` 和 `idle-wait`。前后充电目标保持 0，没有强制续充。本次恢复需要额外操作，当前启动策略仍未自动覆盖“满电且 5 V”的组合，也不能将原充电器/原端口的结果推广到其他组合。[完整观察与恢复记录](debian-bluetooth-reverse.md)

## 双口 USB-C 正反插 Mux、5V OTG 供电与 DisplayPort AltMode（2026-12-17）

2026-12-17 结合本机 DSDT（`EMEC`、`UCME`、`POR0`/`POR1`）与原厂 `EmuEC.sys` 逆向证据，在不重编内核 `Image`（保持 `Image-1e11af10…` / `/sys/kernel/notes` `31aae884…` 不变）的前提下，通过纯设备树增量补丁与树外模块为双 USB-C 口补齐了直连正反插 Mux、无源外设 5 V VBUS OTG 供电与 DisplayPort AltMode 链路。

### 硬件拓扑与 DSDT 资源映射

| 资源项 | Port 0（主口 `USB-C0` / `IC10`） | Port 1（副口 `USB-C1` / `IC19`） |
| --- | --- | --- |
| S2MM005 PDIC & IRQ | `a84000.i2c` (`i2c-4`) `@ 0x33`，`GPIO 101` | `c84000.i2c` (`i2c-7`) `@ 0x33`，`GPIO 119` |
| SM5504 USB2 MUIC | `a84000.i2c` (`i2c-4`) `@ 0x14` | `c84000.i2c` (`i2c-7`) `@ 0x14` |
| Parade `PS5169` Redriver | `c90000.i2c` (`i2c14` / `i2c-9`, `GPIO 47/48`) `@ 0x28` | `a8c000.i2c` (`i2c11` / `i2c-5`, `GPIO 94/95`) `@ 0x30` |
| SC8180X QMP Combo PHY | `&usb_prim_qmpphy` (`88e8000.phy`) | `&usb_sec_qmpphy` (`88ed000.phy`) |
| 5 V VBUS OTG 升压开关 | `GPIO 13` + S2MM005 `0x91` Provider 门控 | `GPIO 14` + S2MM005 `0x91` Provider 门控 |
| DP AUX / SBU 外置开关 GPIO | `GPIO 58`（POL）、`GPIO 187`（EN） | `GPIO 27`、`GPIO 38`、`GPIO 134`、`GPIO 186` |
| DisplayPort 控制器与 DRM 连接器 | `&mdss_dp0` (`ae90000`) → `card0-DP-1` | `&mdss_dp1` (`ae98000`) → `card0-DP-2` |

- **TLMM 保留区间收窄**：原板级 DTB 将 `gpio-reserved-ranges` 设为 `<0 4 47 3>` 屏蔽了 `GPIO 47/48`，增量补丁收窄为 `<0 4 49 1>` 以释放 `i2c14` (`c90000.i2c`) 访问 Port 0 `PS5169 @ 0x28`。
- **持久化 DRM HPD 桥接（`np545_dp_hpd.ko`）**：独立平台驱动绑定 `/np545-dp-hpd-bridge`（`bridge@0` / `bridge@1`，均带 `DRM_BRIDGE_OP_HPD | DRM_BRIDGE_OP_DETECT`），开机由 `/etc/modules-load.d/np545-dp-hpd.conf` 提前加载，避免热重载 `np545_charger.ko` 时解绑 `msm_dp` 导致 `card0-eDP-1` 阻塞。
- **`np545_charger.ko` 双口 Type-C / OTG / DP VDM 引擎（`src/debian-battery/np545_typec_usbc.c`）**：
  - 按 S2MM005 实时 CC 极性与数据/供电角色同步切换 QMP Combo PHY（`typec_switch_set` / `typec_mux_set`）、`PS5169` 寄存器（校验芯片 ID `0x69`/`0x87` 并写入 EQ 调校）及 `SM5504` USB2 开关；
  - 检测到 `Attached.SRC`（无源 Type-C 外设直连）且对端无受电冲突时，启用 `GPIO 13`/`14` 5 V 升压并打开 S2MM005 `0x91` Provider 通路，与双口充电受电严格互斥，拔出/故障/休眠时立即关断；
  - 对支持 DisplayPort AltMode（SVID `0xff01`）的设备依次执行 S2MM005 VDM Discover Identity / SVIDs / Modes、Enter Mode、DP Status Update 与 DP Configure（按能力自动选择 4-lane Pin C/E 或 2-lane DP + USB3 Pin D），并将 Attention HPD / HPD IRQ 转发至 `np545_dp_hpd_set()` / `np545_dp_hpd_irq()`。

### 构建、离线回归与实机验收结果

- **源码与增量补丁器**：[dts/sc8180xp-samsung-np545xla.dts](../dts/sc8180xp-samsung-np545xla.dts)、[src/patch-usbc-dp-dtb.py](../src/patch-usbc-dp-dtb.py)、[src/test-usbc-dp-dtb.py](../src/test-usbc-dp-dtb.py)、[src/debian-battery/np545_dp_hpd.c](../src/debian-battery/np545_dp_hpd.c)、[src/debian-battery/np545_typec_usbc.c](../src/debian-battery/np545_typec_usbc.c)、[src/debian-battery/np545_typec_usbc_test.c](../src/debian-battery/np545_typec_usbc_test.c)、[src/debian-battery/np545_charger_main.c](../src/debian-battery/np545_charger_main.c)。
- **离线验证**：宿主机单测通过 `NC_CORE_PASS checks=3988`、`NP545_TYPEC_USBC_PASS checks=57` 与 `test-usbc-dp-dtb.py`（`dtc -s` 往返隔离校验通过）；远端打包机 `10.86.106.202` 以 `ARCH=arm64 W=1 KCFLAGS=-Werror` 零告警编译全部 5 个 `.ko` 模块，基于实机 `Image-1e11af10…` 的 5 套 ARM64 QEMU 回归（`qa-base`、`qa-dual`、`qa-dual-sleep`、`qa-coordinator` scenarios 0–15 以及 2026-12-19 新增的 `qa-usbc-shutdown`）全部通过。
- **内置 UFS 实机部署与验证**（证据日志 `output/usbc-dp-20261217/live-verification.log`）：
  - 产物：`ufs-a14ff57a6ae2c2a666785985271d588c8e0f23e5a1b13117e9f9de53116cd748.dtb`、`BOOTAA64.EFI`（`2d8cec29…`，同步写入 ESP `C6FE-5AA0` 的 `EFI/BOOT/BOOTAA64.EFI`、`EFI/debian/grubaa64.efi`、`EFI/Microsoft/Boot/bootmgfw.efi`）、`np545_dp_hpd.ko`（`9f350aff…`）、`np545_charger.ko`（2026-12-19 卸载/重启修复版 `a6566b8f9e3b92e1f3c6f4aba558ebb42a982ec867ee92a4d2d8a1463caa9f2f` / `note_sha256` `6ebc95ef…`）、`np545_battery.ko`（`afb3adf2…`，与既有版本比特一致）；旧 DTB `91c07398…` 保留为 `/boot/previous-ufs.dtb`（GRUB `--id ufs-previous` 可直接回退）。
  - **DRM 与 HPD 桥**：`card0-eDP-1` 保持 `connected/enabled`，`ae90000` (`card0-DP-1`) 与 `ae98000` (`card0-DP-2`) 均成功绑定 `msm_dpu`，`np545-dp-hpd-bridge` 注册 2 路 HPD 桥（`dp0_hpd=disconnected enabled=1`、`dp1_hpd=disconnected enabled=1`）。
  - **双口 Mux 与 I²C 器件**：`4-0014`/`7-0014` (`SM5504`) 与 `9-0028`/`5-0030` (`PS5169`，芯片 ID `0x69`/`0x87`) 零 I²C 报错初始化；`np545-charger` 报告 `USB-C mux/OTG/DP active (ports=2 hpd_bridge=1)`；实机在线读取 `usbc_status` 显示 `port0` 空闲安全态（`sm5504=0x00 ps5169=0x80 mux=safe`）、`port1` 15 V / 3 A 受电反插识别准确（`orient=reverse sm5504=0x24 ps5169=0xc0 mux=usb3`，`/sys/class/typec/port1/orientation=reverse`）。
  - **有界 `s2idle` 与全子系统共存**：单周期 `s2idle` 睡眠维护（`single_cycle_test=Y`）完整通过（`prepare returned 0` → `sleep maintenance 1: full-wait ... error=0 stop=0` → `end resuming=1 cycles=1 ret=0` → `PM: suspend exit`），唤醒后 `usbc_status`、DRM、背光（`256/511`）、音频（`card 0 SamsungNP545XLA`）、摄像头（`np545xla-camera.service`）、Wi-Fi（`wlp1s0`）、蓝牙（`hci0 UP RUNNING`）与 UFS LUN 1–5 只读保护（`UFS_LUN_COUNT=6 RO_VIOLATIONS=0`）均无退化。

### 诊断命令与已知边界

```sh
cat /sys/bus/platform/devices/np545-charger/usbc_status
cat /sys/devices/platform/np545-dp-hpd-bridge/dp0_hpd /sys/devices/platform/np545-dp-hpd-bridge/dp1_hpd
grep . /sys/class/typec/port{0,1}/{power_role,data_role,orientation,vconn_source}
```

- **已验证边界**：本轮实机验证了冷启加载、双口 `PS5169`/`SM5504`/QMP PHY 绑定、带电 PD 充电器反插方向切换、双路 `mdss_dp0`/`mdss_dp1` + HPD 桥注册及 `s2idle` 唤醒保持；**实体无源 Type-C 外设正反插 5 V OTG 枚举**与**实体 USB-C DisplayPort 外接显示器热插亮屏**尚待实际插入外设/显示器完成物理外设矩阵验收。
- **独立 UFS 冷启下的副口主机 PHY 边界**：脱离 U 盘从内置 UFS 冷启且开机时 Port 1 未接 USB 启动设备时，固件不初始化 `USB30_SEC`，内置 `phy-qcom-qmp-combo` 仍存在既有的 `88ed000.phy: phy initialization timed-out`（`a800000.usb` `-110`，独立于本轮改动；已验证单纯补写 `GCC` `0x10064`/`0x10038` RCG2 分频器无法解除 SerDes PLL 锁定超时）。在保持不重编内核 `Image` 的前提下，Port 0（`usb_prim`，`Bus 003` 480M / `Bus 004` 10G）USB 主机、双口 PD/Type-C Mux/5 V OTG 与双路 DP 控制器均保持就绪。

### 重启卡在 `Rebooting..` 根因修复与实机验收（2026-12-19）

2026-12-19 排查并修复了两处位于 `src/debian-battery/np545_charger_main.c`、导致重启卡死在 `Rebooting..` 的卸载/关机缺陷（保持零 `Image`/DTB 重编，仅更新 `np545_charger.ko` `a6566b8f…`）：

1. **普通重启 `modprobe -r np545_charger` 触发 UAF Oops 并死锁 `device_shutdown()`**：原实现将 `devm_add_action_or_reset(dev, stop_action, c)` 注册在 `usbc_init(c)` 之前；`remove_driver()` 调用 `stop_action(c)` 后，`devres_release_all()` 按 LIFO 顺序先释放 `tc_mux`/`tc_sw`/I²C dummy/GPIO，再二次执行 `stop_action(c)` → `usbc_quiesce(c)` → `typec_mux_set()` 触发 Use-After-Free Oops，`modprobe` 持 `board->dev.mutex` 异常死亡，随后 `systemd-shutdown` 在 `device_shutdown()` 永久阻塞。修复方式：将 `usbc_stop_action()` 在 `usbc_init()` 全部资源就绪后注册为最晚 devres action（保证 LIFO 最先静默硬件并清 `c->usbc_enabled`），以 `usbc_release_typec_handles()` 释放并置空 `tc_mux`/`tc_sw`/`tc_conn_np`，加固 `usbc_init()` 失败回滚，并通过 `c->stopped` 使 `stop_action()` 幂等。
2. **强制 `reboot -f` 在 `shutdown_driver()` 自死锁 `system_transition_mutex`**：原 `shutdown_driver()` 直接调用 `remove_driver()`，而 `remove_driver()` 中的 `s2idle_unregister_maintenance()` 会获取非递归锁 `lock_system_sleep()`（`system_transition_mutex`），该锁已被 `__do_sys_reboot()` 持有，导致内核重启线程永久处于 `D` 状态。修复方式：`shutdown_driver()` 与 `remove_driver()` 解耦，仅执行 `disable_input_irqs(c)`、`stop_action(c)` 与 `leds_quiesce(c)`（熄灯并刷完 LED 工作队列，不调用 `s2idle_unregister_maintenance()` / `led_trigger_unregister()`）。
3. **回归与实机验收**：
   - 新增 ARM64 QEMU 套件 `qa-usbc-shutdown`（`src/test-kernel-charging-qemu.py --dual-port --usbc` + `np545_charge_sim.c usbc_sim=1` 模拟 190-pin GPIO、SM5504 与 fake Type-C switch/mux），在 `Image-1e11af10…` 上一次性覆盖热卸载 `rmmod np545_charger`、单周期 `s2idle` 与带载 `reboot -f`（确认 `Restarting system` 且零 `Oops`/`BUG:`/`WARNING:`），并与其余 4 套 QEMU 套件全部通过。
   - 实机 `10.86.112.113:2223` 清除 `/dev/sda1` `np545_macos_once` 并部署 `np545_charger.ko`（`a6566b8f…` / `note_sha256` `6ebc95ef…`）后，连续通过实时 `systemctl restart np545-kernel-charge.service`（Boot A `a9cc6804…`）、正常 `systemctl reboot`（Boot A → Boot B `bad8e7a6…`，`journalctl -b -1 -k` 零 Oops/UAF）与带载强制 `reboot -f`（Boot B → Boot C `0bc7b798…`，~25 秒正常重启），且 UFS LUN 1–5 只读保护（`RO_VIOLATIONS=0`）及全子系统共存正常。
