# NP545XLA 充电控制内核化

2026-11-17，依据用户要求：先迁移现有日用充电控制和 power_supply，再处理
睡眠中持续充电；按 milestone 提交，离线验证通过后才进入真机阶段。
旧版本回退已移除，本轮不重新引入。其他会话的未提交文档保持原样。

## M0：复用与职责

目标构建树为 Linux 7.0。已检查 `drivers/mfd/bq257xx.c`、
`drivers/power/supply/bq257xx_charger.c`、`include/linux/mfd/bq257xx.h`：
该版本只匹配 BQ25703A，ChargeOption0/ChargeCurrent/MaxChargeVoltage 地址为
0x00/0x02/0x04，电压步长 16 mV。本机 BQ25710 为 0x12/0x14/0x15，电压步长
8 mV，不能通过追加 compatible 直接复用该驱动。

复用 Linux regmap-I2C、I2C client 地址所有权、GPIO descriptor/IRQ、
power_supply 和 PM 回调；复用现有只读 `np545_battery` 的 SBS 采样实现，
增加内核调用的统一快照，不从内核读取 sysfs。ChromeOS EC 有 BQ25710 驱动，
但依赖其 EC 任务和板级 API；参考寄存器定义，不移植它的初始化策略。

参考：[Linux bq257xx](https://github.com/torvalds/linux/blob/v7.0/drivers/mfd/bq257xx.c)、
[ChromeOS BQ25710](https://chromium.googlesource.com/chromiumos/platform/ec/+/94ff6ce4973eb1ec4189ee39cf5cb7287c947e88/driver/charger/bq25710.c)、
[TI BQ25710 Rev.B](https://www.ti.com/lit/ds/symlink/bq25710.pdf)。

本机模块负责 IC10 S2MM005（0x33）、IC20 BQ25710（0x09）以及 GPIO101。
SBS 电池仍由原电池驱动独占 0x0b。只连接原 IC10 口的一只充电器；其他端口
选源、OTG、DP/MUX、厂商电池写命令及完整 EmuEC 复刻不在这个 milestone 中。
固件继续完成 PD 协议，内核沿用已合格的 12 V/15 V 3 A 合约。5 V 时等待固件
2 秒，再使用原已验证的 S2MM005 固定 PDO 请求，单次接入只请求一次。

## 实现阶段

1. M1：将日用策略及硬件事务迁为可离线测试的 C 控制核心。覆盖满电100/95、
   80/75、30秒再充资格、温区迟滞、采样失败、故障、12/15 V、5 V 恢复、
   看门狗刷新和停充。原有效输入限流、电池电压和看门狗配置保持。
2. M2：接入 regmap/I2C/GPIO、只读 SBS 快照、power_supply 和 PM。所有寄存器
   写入由同一个模块串行执行。标准接口提供实时输入、实际电池状态、目标及
   可写限充上限；用户态只保留设置与显示。睡眠目前仍归零，唤醒重新核验。
3. M3：ARM64 编译、控制核心差分/故障测试、QEMU 模拟总线实际模块验证、
   软件包与切换手顺。安装时明确停止旧写入者及状态桥，不允许两个控制器并行。
4. 真机：先检查模块/标准状态，再持续充电、拔插、满电及再充。睡眠充电另行
   实现与验收，本轮不得以普通内核 workqueue 代替挂起中的维护能力。

## 保持的策略

* 电池侧最高 1024 mA，64 mA 量化；5–10°C、35–40°C 最多512 mA，回到12/33°C
  解除降流；超出5–40°C停充，回到10–35°C且新样本满足资格后恢复。
* 12 V 输入预算3000 mA，15 V预算2300 mA；已合格且较低的有效输入限流保留。
* 8696/8760 mV既有上限沿用；8400 mV复位值仅在停充且实时请求/输入核验后恢复。
* 每45秒刷新电流目标，保留硬件看门狗。满电等待不周期性写非零电流。
* 低容量/剩余时间通知允许充电；温度、电压、终止及通信故障仍按既有策略处理。
* 异常归零必须读回；无有效样本不延续充电；只有确认拔出后才解除硬件故障锁定。

离线测试不等于真实 IRQ、PD 协商、温控或持续充电通过；每阶段在下方追加结果。

### M1 离线结果

C 控制核心已完成：模拟总线执行 1057 个断言，C/Python 策略比较 40000 次
全部一致；在本地与 ARM64 Debian 分别通过。测试发现并修复协商超时被
调度间隔恢复延后的顺序问题。检查涵盖实际目标、读回失败、告警、故障锁定
及确认拔出后重试；IRQ 只在模拟线电平中验证，尚未接入真实设备。

### M2 内核接入结果

新增 `np545_charger`，独占 GPIO101、IC10 0x33、IC20 0x09；复用原电池驱动
快照及 Linux regmap、I2C、power_supply、freezable workqueue。
`np545-usb-c` 由内核直接发布；`charge_control_end_threshold` 支持80/100，
起充阈值只读75/95。数据过期或未核验时返回 ENODATA，不伪造充电状态。
挂起回调停充并读回，恢复后重新采样核验；没有实现睡眠持续充电。

ARM64 严格编译（W=1、KCFLAGS=-Werror）通过。QEMU 运行真实两个生产模块及
独立模拟总线模块，通过满电等待、30秒再充资格、限充设置、12/15 V接管、
5 V起始拔插、故障停充/拔出解除、设备阶段PM回调、卸载和重新加载。
正式通过记录：`output/kernel-charging-20261117/qemu-pm-link/result.json`。
发现并修复了 I2C adapter 获取/释放引用不配对，以及无绑定驱动的 adapter
误用 managed device link 两个问题；修复后无 WARNING/BUG/Oops。
模拟器没有发往真机的连接，结果不代表实际PD协商或系统睡眠验收。

### M3 软件包与离线验收

新包 `np545xla-kernel-charge_7.0.0-2_arm64.deb` 包含两个生产模块、设置/采样CLI、
加载服务及旧启动项名称的无写入兼容单元。原睡眠脚本由内核PM回调替代；
安装不改睡眠mask或EFI，不自动重启。原电池采样工具保留。

最终模块在基准、日用蓝牙使能、PM调试三个内核的QEMU模拟总线环境均通过；
模块SHA256一致。PM调试版另通过设备阶段suspend/resume。
C核心在宿主及ARM64均通过1067个断言和40000次原Python策略比较。
实际dpkg在独立ARM64根目录完成8个旧包替换、依赖检查、维护脚本和
systemd-analyze验证；替换加载中模块的操作被拒绝。10项安装器测试
（含6个失败子场景）确认非零交接、停止失败、卸载失败、包中断、校验失败、
状态故障不会自动恢复旧写入者或旧包。

打包工具核对包内模块与QEMU测试哈希、安装器/CLI测试哈希和离线结果，
交付目录包含包、源码、测试记录、清单与[手顺](kernel-charging-test.md)。
这些结果尚不代表真机持续充电、12/15 V拔插、满电再充或重启通过。

M3补验：GPIO电平读取的负错误码在ACK开始与清除前均直接返回，不会被当成
正常电平变化。新增两阶段读取失败注入；宿主和ARM64核心测试通过。
安装器通过APT只读规划确认依赖，再用dpkg执行本地替换；这避免了真机APT
在移除旧包后处理本地归档路径失败的问题。替换旧包依赖链已在独立根目录补验。

### M4 首轮真机接管（2026-11-17）

已部署 `np545xla-kernel-charge 7.0.0-2`，日用内核和启动项未更换、未重启，
睡眠mask保持原样。旧七个用户态充电/状态包已替换，旧睡眠桥已退役。
内核独占IC10/BQ地址，标准I2C_SLAVE访问均返回EBUSY；UPower识别外接电源
在线及电池正在充电。加载服务active(exited)、MainPID=0，已启用开机加载。

首个内核候选在15 V合约下连续记录600秒，121个样本均为正电流
（1070–1072 mA），容量增加185 mAh。随后补齐GPIO负错误码处理并完成
全部离线回归，重新部署最终模块；原PD合约、2300 mA输入限流及8760 mV
电池电压上限继续沿用。

最终版实际验证80/100上限与75/95起充阈值读写，设置已恢复100%。
切换上限后04:22:18进入再充确认、04:22:49恢复1024 mA目标；
200秒记录41个样本，34个正电流、7个零值（等待及初始恢复），容量增加53 mAh，
没有故障。04:28:56复查仍为15 V合约、实际1071 mA、电量44%。
没有把这些零值算成持续正电流通过，也没有把前版600秒结果冒充最终版600秒。
临时观察进程及idle/sleep inhibitor已退出；睡眠仍由内核回调停充/恢复核验。

截至M4提交时，真机拔插、12 V充电、满电/再充长周期、重启及真实睡眠尚待验证。
后续拔插结果见M5；不以QEMU结果替代真机验收。
最终模块SHA256：
`00aac68cad79440a869381c8b0c44775d35a5832eb93129a402554bbbb8f4b67`。
原始证据位于 `output/kernel-charging-20261117/device/`。

本地里程碑（M0–M3、GPIO 错误处理与安装器缓存修正）已合并为提交 `7ee971a`。

### M5 拔插恢复及无输入状态修正（2026-11-17）

`7.0.0-2` 真机拔出后目标归零，实际电流为−639至−756 mA，UPower转为
电池供电；插回原端口自动恢复15 V/3 A合约、1024 mA目标，无需重启服务。
其后300秒61个独立样本全部为正电流，容量增加93 mAh；同一boot和服务
InvocationID。用户将电流表初报的12 V更正为15 V/1 A，本轮不算12 V真机验收。

同时发现拔出后PD通信无应答时，`np545-usb-c`属性间歇返回ENODATA；无输入期间
日志还出现短暂EPERM。旧模块没有原始PD状态记录，尚不能确认该EPERM的具体
状态位，不能直接断言为DRP角色切换。

`7.0.0-3` 增加无输入核验：仅在未接管、没有协商期限且没有锁定故障时，允许
对PD无应答或未连接的source角色状态进行离线输入判断。先停充读回，核对BQ
配置，再在新SBS样本前后读取AC_PRESENT；两次均无输入且电池电流非正，才发布
新鲜的online=0与目标0。输入仍在、电池电流为正或读取失败时不伪造离线；
已锁定故障不因此解除，已接管的通信故障仍停充并锁定。
新增只读`/sys/devices/platform/np545-charger/pd_observation`记录原始状态及
读取错误，用于区分拔电后的实际状态。充电策略、12/15 V支持和睡眠回调不变。

本次宿主与ARM64均通过1534个核心断言及40000次原Python策略比较；
W=1/KCFLAGS=-Werror构建通过。基准、日用、PM调试三套内核的真实模块QEMU
测试全部通过，新增持续无PD应答及未连接source状态下的标准属性检查；
PM调试内核另通过设备阶段PM回调，没有WARNING/BUG/Oops。
ARM64实际dpkg替换/依赖/维护脚本测试通过；安装器和CLI未变，复用哈希相同的
10项安装器测试证据。离线结果在`output/kernel-charging-20261117/`下的
`core-detached-host-final`、`package-detached`、`package-test-detached`及
`qemu-detached-{baseline,pm,daily}`。

修正模块SHA256：
`02666894940f75478ef9241556f951753b88597ce6af12df341d7a1558a7307b`。
修补提交`7ee971a`时尚待真机部署和拔插复测；其后的验收见下文。
上文61样本属于此前的`7.0.0-2`。

M5真机补验：`7.0.0-3`已于05:10 UTC完成升级，没有重启；安装文件哈希与清单
完全一致，睡眠mask不变。接电后的5个独立样本均为15 V、实际+1071 mA。
再次拔出后约95秒20个样本全部online=0、目标0、实际放电，所有标准输入属性
都有有效值，没有fault-latched，boot和服务InvocationID保持不变。
PD原始观察均为无应答（read_error=-6）；本轮没有重现旧版的EPERM，因此未连接
source状态目前仍只有离线覆盖。UPower显示on-battery=yes、discharging。
原始证据：`device/records/detached-fix-unplug/`。用户确认插回后，内核自动恢复
15 V合约和正电流；系统boot及服务InvocationID与拔电前一致，未重启服务。
恢复后的持续观察另记于`device/records/detached-fix-replug/`。

M5插回补验完成：2026-11-17 13:22:51–13:27:51（Asia/Shanghai），当前
`7.0.0-3`连续采样300秒，61个样本全部正电流（1071–1073 mA），容量增加
92 mAh。所有样本均为online=1、15 V合约、1024 mA电池目标、2300 mA输入限流
和8760 mV电池上限；标准属性没有缺失，控制状态没有故障。UPower恢复外接电源
供电及charging；系统和充电服务均未重启。
观察进程已成功退出，临时idle/sleep inhibitor已释放，睡眠mask未变。
本版15 V持续充电和同端口拔插通过；12 V真机、满电/自动再充完整周期、重启
及真实睡眠仍未验收，睡眠持续充电仍未实现。原始样本、最终状态与逐项核验位于
`output/kernel-charging-20261117/device/records/detached-fix-replug/`和
`device/detached-fix-replug-final.json`。不要把此前包的充电时长计入本版。

## 12 V 持续充电真机验收（2026-11-19）

普通 Latest 使用 `np545xla-kernel-charge 7.0.0-3`，现场模块文件 SHA256
与上面的 `02666894…a7307b` 一致。北京时间 17:53:54–18:03:54 保持开盖、
使用已经建立的 12 V PD 合约。每 5 秒左右读取一次标准电源属性，结果如下。

| 项目 | 10 分钟观察结果 |
| --- | --- |
| 输入 | 121 个样本均在线、12 V，输入限流 3000 mA，电池目标 1024 mA |
| 实际充电 | 121 个样本全部为 +1072 至 +1074 mA，电量从 7% 到 11%，容量从 370 到 562 mAh，增加 192 mAh |
| 控制与温度 | 全程 `charging-normal`，`error=0`、`stop_error=0`，电池温度 26.6–27.2 °C |
| 运行连续性 | 启动编号和充电服务 InvocationID 一致，样本间隔最大 5.044 秒，结束后临时防休眠已释放 |

本轮通过普通 Latest 的 **12 V 清醒持续充电**。测试开始时机器已在充电；
12 V 物理拔插恢复和睡眠中的充电需分别验收。原始记录位于
`output/lid-charge-20261119-1752/12v-awake-samples.jsonl`，同目录的
`12v-awake-summary.json` 和 `12v-completion.txt` 保存独立核对结果及设备汇总。

### 从 12 V 换到 15 V 的故障记录（2026-11-19）

18:06 最后一次读到普通 Latest 在 12 V 正常充电。18:39:01 再次采集时，
同一启动上驱动已进入 `fault-latched error=-67 stop_error=0 target_mA=0`。
至 18:40:51 的 22 个样本均处于该状态，电池实际电流为 −727 至 −624 mA。
标准输入电压属性返回 ENODATA。18:39:35 的 PD 观测为
`state=0x19ff2415 read_error=0`。这两次采集之间没有覆盖拔插边沿，
现有数据无法确定最先触发 ENOLINK 的检查或当时的 PD 合约。

用户确认 15 V 电源已接稳后，正常重启进入已经安装的 USB retention 候选。
18:41:36 读到 15 V PD、2300 mA 输入限流、1024 mA 目标和 +1071 mA
电池实际电流，18:42:10 睡前采样仍正常。这次恢复发生在新启动上，
原启动中的自动换接恢复没有通过。证据在
`output/lid-charge-20261119-1752/` 的 `15v-switch.jsonl`、
`adapter-switch-fault.txt`、`full-cycle-candidate.json` 和 `full-lid-before.json`。

## M6 原厂 JEITA 快充策略与双入口同步（2026-11-24，离线验收）

关机约 30 W、进 Linux 仅约 15 W 的根因是此前内核策略把 BQ25710 `ChargeCurrent (0x14)`
硬限在 `1024 mA`（约 8.4 W 电池充电功率 + 约 6 W 整机功耗 ≈ 15 W），而 PD 合约本身已是
`12 V / 3 A`（输入限流 `3000 mA`，36 W）或 `15 V / 3 A`（输入限流 `2300 mA`，34.5 W）。

逆向原厂 Windows 驱动 `EmuEC.sys`（SHA-256 `70de2be234da9d34125b4409f1272f8e74b2a7f1f1c651f9f09548823cb58bb9`）
并与实采 WPP 日志交叉核验后，`np545xla-kernel-charge 7.0.0-4` 更新为原厂快充梯度，同时保留
Linux 侧更保守的 `5.0–40.0 °C` 电池停充边界（由于 Linux 设备树尚未接入主板 `SYS_THERM1` 热敏通道，
不在 `> 40 °C` 时改写 `MaxChargeVoltage` 继续高温充电）：

* 常温（`8760 mV` 档，`SDI 4432D53` `5320 mAh` × `0.72` 经 64 mA 量化）：上限 `3776 mA`（`charging-normal`）；
  固件预设 `8696 mV` 档上限 `2880 mA`。BQ25710 由硬件 `IIN_DPM`（12 V `3000 mA` / 15 V `2300 mA`）
  动态分配系统供电与电池充电电流，上述限流对应 USB-C 直流输入上限 34.5 W 或 36 W，墙插功率需用功率计测量。
* 低压预充：有效样本电压为 `6000–6199 mV` 时限流 `512 mA`（`charging-precharge`），低于 6000 mV 的采样触发校验错误。
* 低温 / 凉温 / 温热分级与迟滞：`5.0–10.0 °C` 限流 `512 mA`（`charging-cold`，`>= 12.0 °C` 升入凉温档）；
  `10.1–15.0 °C` 限流 `1216 mA`（`charging-cool`，沿用原厂 `CheckBatteryTemp` 迟滞，仅在 `>= 20.0 °C`
  升回常温快充）；`35.0–40.0 °C` 限流 `1856 mA`（`charging-warm`，`<= 33.0 °C` 回常温快充）；
  `< 5.0 °C` 或 `> 40.0 °C` 停充等待，回到 `10.0–35.0 °C` 并通过 30 秒双样本确认后按当前温区恢复。
* 同一份 `np545_charger_main.c` 通过构建宏 `NP545_S2IDLE_MAINTENANCE` 同时适配普通 Latest 内核与
  `sleep-usb-retention`（`Image-95894527662b8efa68b4f3a2a641487fb463e0278a84dd0a53eb55fe01d26eb9`）内核。
  统一安装器保留已审阅的 `95/96/97/98-sleep-*.conf` drop-in，并在已安装对应睡眠维护目录时原子同步更新
  `np545_battery.ko`、`np545_charger.ko`、`probe.py` 与 `runtime.json`。

11 月 24 日候选包的离线验收共 16 项全部通过（`output/fast-charge-20261124/`）：

* 宿主与 ARM64 C 核心各通过 `2374` 项总线/故障/睡眠断言及 `40000` 步随机差分策略比对；
  `12` 项安装器单测及独立 ARM64 根目录实际 `dpkg` 替换/`systemd-analyze` 验证通过。
* 普通 Latest 模块（`np545_charger.ko` SHA-256 `ceb0336d78dab560fa843657df777c5b5b1ab4434cdeb620698ff78700e7d292`）
  通过基准、PM 调试、日用三套内核的真实 `.ko` QEMU 测试（覆盖预充、四档温区、`8696 mV` 限流、拔插、故障锁定及 PM 回调）。
* USB retention 睡眠维护模块（`np545_charger.ko` SHA-256 `39f181c7949a006d2c50235ef4a62942e6103efb58a3242138e28ce944e02f59`）
  通过 `Image-95894527…` 上的协调器 7 场景、清醒基础回归及 `s2idle` 睡眠维护 `case 1..7` 全部 9 组 QEMU 测试。
* 封包产物：`output/fast-charge-20261124/np545xla-kernel-charge-20261124-fastcharge.tar.gz`
  （SHA-256 `84d98c90081ebd8cd50f17cf66e766958f2600a5885ab884f5228138e678bdd1`）。真机清醒与合盖快充功率尚待实测验收。

### 11 月 25 日升级整合

安装前核对 USB 维护入口的启动标记、内核身份和 systemd 配置，持有单次启动工具共用的锁。模块、探针与清单完成暂存后，安装器在目标电流读回为零的条件下更新 deb，再以目录交换发布整套睡眠运行文件。两步之间中断时可以使用同一个包续装。USB 内核启动服务后会核验实际加载模块的 build ID。交付包内的 `usb-boot` 配对新运行文件，继续使用已验证的 EFI 和内核。复测步骤见 [内核充电测试手顺](kernel-charging-test.md)。

### 12 V 开盖充电真机复测

2026-11-25，NP545XLA 在 `sleep-usb-retention` 入口升级到 `np545xla-kernel-charge 7.0.0-4`
（提交 `b75daac`），实际加载的充电模块 build ID 与交付包一致。电量自然降到 95% 后接回
12 V 充电器，北京时间 10:55:16 至 11:05:16 保持开盖，每 5 秒采样一次。

| 10 分钟开盖实测 | 结果 |
| --- | --- |
| 输入和驱动目标 | 121 个样本均为 12 V PD，输入限流 3000 mA。驱动始终处于 `charging-normal`，电池侧目标为 3776 mA。 |
| 电池实测电流 | 121 个样本均为正，范围 548–1393 mA，中位数 697 mA。其中 9 个样本超过旧策略的 1024 mA 上限。 |
| 电量和温度 | 电量从 95% 升至 97%，容量增加 114 mAh，电池温度为 27.5–28.1 °C。 |

本轮验证覆盖高电量下的持续充电。原始样本和汇总分别位于
`output/fast-charge-integrated-20261125/device/awake/samples.jsonl` 和同目录的 `result.json`。
随后两次合盖分别验证了连续 RTC 维护和充满后的持续停充。[合盖实测记录](kernel-sleep-charging.md#12-v-快充合盖复测)

## M7 电池老化、温区调压及单体电压保护（7.0.0-5）

原厂 `EmuEC.sys` 的 `SetChargerMain`（RVA `0x14990`）读设计容量和满充容量（FCC），
在 `0x14ad0–0x14b68` 计算主充电压、电流。`0x2b650` 的型号表给出基础电压与预充电流。
本机已识别的 SDI 4432D53 对应 8760 mV、512 mA。8696 mV 固件预设沿用 2880 mA 主充上限，
预充采用原厂低压型号行的 256 mA。[原厂驱动指纹、型号和 Windows 实测记录](charge-diagnostics.md)

以原厂整数算法计算健康度 `H = FCC / (设计容量 / 100)`，两次除法均向下取整。容量单位为 mAh。
实际编程电流还取温区限流、电池请求和固件限流中的最小值，并向下量化到 64 mA。

| 健康度 H | 主充电压上限 | 用于计算 72% 主充电流的容量 |
| --- | --- | --- |
| ≥88 | 固件档基础电压 | 设计容量 |
| 76–87 | 基础电压减去 `(100 − H) × 8 mV` | FCC |
| 11–75 | 基础电压减去 200 mV | FCC |
| ≤10 | 基础电压减去 200 mV | FCC 与设计容量十分之一中的较小值。Linux 在此档也按剩余可充容量限流。 |

例如，5320 mAh 设计容量、4028 mAh 满充容量对应 H=76。8760 mV 档的目标降到
**8568 mV / 2880 mA**。策略同时尊重 SBS 请求电压，主充目标向下量化到 8 mV。
低于 8496 mV 的有效请求使用 8304 mV，低于 8304 mV 的非零请求触发采样保护。
若整包电压已经达到新的降额目标，控制器以 0 mA 进入 `charge-voltage-wait`，
电压降到目标以下后重新评估。8400 mV 专用于识别固件复位预设。模块在降额电压下重新加载且无法识别原档时，按 8696 mV 档重新计算。

`CheckBatteryTemp`（`0x15370`）按温区选取原始电流值 532、1277、1915 mA，温热档同步写入
8304 mV。原厂约 41 °C 进入高温分支、39 °C 退出，低温分支约 5 °C 进入、10 °C 恢复。
Linux 将单体保护和温热调压应用到已经使用的温区，继续采用 5–40 °C 工作范围。

| Linux 进入条件 | 电池侧目标 | 恢复条件 |
| --- | --- | --- |
| 5.0–10.0 °C | 最高 512 mA，核验单体 | ≥12.0 °C 离开低温档 |
| 10.1–15.0 °C | 最高 1216 mA | ≥20.0 °C 回常温 |
| 常温 | 按上表确定电流、电压 | 进入相应温区时重新计算 |
| 35.0–40.0 °C | 8304 mV，最高 1856 mA，核验单体 | ≤33.0 °C 离开温热档 |
| <5.0 °C 或 >40.0 °C | 0 mA | 回到 10.0–35.0 °C，通过相隔至少 30 秒的两次采样 |
| 整包 6000–6199 mV | 在所在温区上再限到 512 mA 或 256 mA | 整包 ≥6200 mV |

原厂从表 `0x2b5d0` 取 SBS 命令 `0x3c–0x3f`，在 `0x2b00–0x2b24` 读入四个单体电压字，
`CheckBattSwellCellV`（`0x15318`）逐个比较 4099 mV。Linux 在低温和温热档使用本轮读数。
任一单体 ≥4100 mV、字读取失败或两串数据不完整时，进入 `cell-voltage-wait`，电流为零。
Linux 对这块两串电池另要求两个有效位置均 ≥2000 mV、其余位置为零，两节之和与整包读数相差 ≤100 mV。
这是 Linux 的采样一致性检查。下一次有效采样满足单体和温区条件时可恢复充电。

普通 Latest 和 USB retention 共享以上策略。改变充电电压前，控制器核验 BQ25710 的电流目标为零，
写入并读回电压，再次核对 PD 合约、寄存器和样本时效后才允许写正电流。
合盖维护日志逐轮记录实际编程电压。上节 12 V 真机记录对应 `7.0.0-4`。
本版老化、单体保护和温热调压的真机验收待做。

### 7.0.0-5 离线验收

宿主和 Debian ARM64 各通过 2657 项控制器断言及 40000 步电压、电流、状态差分比对。
宿主还通过 AddressSanitizer 和 UndefinedBehaviorSanitizer 检查。21 项安装器与探针单测通过。
ARM64 测试根目录完成 deb 替换和 systemd 单元校验。

普通模块通过基准、PM 调试、日用三套内核的 QEMU 测试。USB retention 模块通过基础回归、
协调器及七个睡眠场景。QEMU 的模拟电池实际经内核 I²C 驱动验证了温热档 8304 mV、
单体达到 4100 mV 时停充、健康度降额和回到常温后的电压恢复。

RTC 闹钟占用场景首次在进入维护回调前发生提前唤醒，漏掉预期的拒绝回调。相同模块和原断言
单独重跑后，捕获到预期的 `end resuming=0 cycles=0 ret=-16`，原有闹钟保持有效。
交付包的 `evidence/qemu_sleep_case5/` 保留首次与复跑日志。完整离线证据在交付包的 `OFFLINE.json`。

## M8 合盖后插入 12 V 电源（7.0.0-6）

2026-11-25 在 NP545XLA 的独立 `sleep-input-attach` 入口复测。电池供电合盖时，
驱动读回 BQ 充电目标为零，用 GPIO101 等待插线。仅归因到 IC10 的唤醒进入协商，
获得下一次 RTC 闹钟并复核 PD、BQ 输入通路和电池样本后才启动充电。
沿用 `7.0.0-5` 的温控、限充和电压策略。普通 Latest 仍是默认入口，原 USB retention
的内核和 `7.0.0-5` 模块保留在独立目录。

| 现场操作 | 适配器电表 | 内核和电池记录 |
|---|---|---|
| 电池供电合盖后第一次插线 | 12 V / 1.4 A | 插线前连续睡眠 63.3 秒。协商到 12 V，目标 8760 mV / 3776 mA，四轮电池实际 +1213、+1076、+1004、+953 mA。 |
| 保持合盖，拔线再插 | 再插后 12 V / 1.1 A | 拔线时目标 0 mA、电池 −363 mA，重新启用 GPIO 后连续睡眠 103.9 秒。再次协商到 12 V，三轮电池实际 +995、+903、+855 mA。 |
| 插线同时开盖 | 12 V / 0.5 A | 正常恢复桌面，USB 根盘 UUID、设备号一致，Wi-Fi 重新连接。此时满电，恢复后电池实际 0 mA。QEMU 另对同一轮内注入两个唤醒源做了归因测试。 |

上述两次合盖插线发生在同一段 `s2idle`。期间共 8 次 RTC 中断，包含一次拔线检测。
仅在最后开盖时恢复用户进程，挂起失败计数增量为 0。开盖后的 12 V 输入限流为
3000 mA，电池实测 8719 mV / +755 mA。原始记录见
`output/lid-attach-20261125/` 下的 `edge-after-journal.jsonl`、`edge-after-verdict.json`
和 `collision-after-verdict.json`。

同日较早的 `7.0.0-6` 修订在先接 12 V 再合盖的测试中记录了 114 轮维护。
前 45 轮充电，从第 46 轮起连续 69 轮保持 `full-wait`、目标 0 mA 和电池实际
0 mA。现场实际顺序是先开盖、后拔线。该次停充数据见 `full-after-verdict.json`。

最终单端口模块也完成了整夜复测。11 月 25 日 19:11 至 26 日 10:12（北京时间），
同一次 `s2idle` 从 96% 充到 100%，合盖前后相隔 15 小时 16 秒。原启动日志记录到
第 1742 轮。充电阶段留存了 53 轮，第 4 轮缺失。有记录的目标均为 8760 mV / 3776 mA，
电池实际 +264 至 +690 mA。第 55 轮进入 `full-wait`，直到第 1742 轮连续 1688 轮
均为 12 V 输入、目标 0 mA、电池实际 0 mA。

恢复采样为 `Full`、5263/5263 mAh、8667 mV、0 mA。约 5 秒后电池采样为 −755 mA，
控制器也记录了输入离线。本次挂起成功计数增加 1，失败计数增量为 0。Wi-Fi 重新绑定并联网。
该时段 USB 日志记录了设备 `1-2` 的 reset，设备号仍为 3，未记录 USB 断连或重新枚举。
逐轮证据和验收摘要分别保存在 `output/lid-attach-20261125/edge-full-after-journal.jsonl`
与 `output/lid-attach-20261125/edge-full-after-verdict.json`。

离线回归含宿主和 ARM64 各 2733 个控制器断言、各 40000 组策略对照、23 项安装
回归、12 项模块加载测试和 9 项 Wi-Fi 钩子测试。ARM64 QEMU 分别加载了三个
GRUB 入口所引用镜像的配套充电模块。候选还覆盖在一次睡眠内从 GPIO 等待切入
RTC 维护、拔线后回到 GPIO、再次插线并恢复维护的场景。

## 双口、睡眠维护、充电灯与 UPower 整合晋升 Latest（2026-12-10）

自 M8 之后（提交 `ffa7e0e` 至 `d3bc28a`），双 USB-C 仲裁、OEM 电池保护与桌面电源接口、
`pmc8180c_lpg` RGB 充电灯及 `s2idle` 主动拔插唤醒已合并为统一入口
`np545.latestcharge=1`，并于 2026-12-10 完成离线/实机验收并正式晋升为默认
**Debian 13 - Latest (Samsung)**（`--id latest-charging`）。原蓝牙+摄像头单口
Latest 完整保留为 **Previous Latest - before dual USB-C + sleep charging (Samsung)**
（`--id latest-media`）供 GRUB 直接回退。

### 核心能力与机制

* **双 USB-C 与动态 PD 预算**：在板级 DTS 与 `latestcharge.dtb` 中将 SAR1 的 `I2C5`
  引脚改回三星 PEP 原厂配置 `gpio121`/`gpio122`，释放 `GPIO119` 供第二口 IC19 中断使用。
  控制器支持任意 `<= 15 V` 固定 PDO、5 V 或次优档自动升级、按 OEM EmuEC 功率表动态编程
  BQ25710 `IIN_HOST`、备用口预协商及先断后通（break-before-make）双口切换，并通过标准
  Type-C 接口发布 `port0`/`port1` 及其 partner 状态；电池侧补充健康度、电芯与厂商状态守卫
  （`battery_guard`）。
* **UPower 1.90.9 桌面集成与冷启动加载**：将 `charge_control_end_threshold` 扩展至
  `50–100%`（关机由 `ExecStop save-limit` 持久化至 `/etc/np545-daily-power/charge-limit`），
  提供真实可写（`0644`）的 `charge_control_start_threshold`（`1–95%`，写 `0` 自动为
  `end - 5%`）和 `charge_behaviour`（`auto`/`inhibit-charge`），满足 Debian 13 UPower
  1.90.9 的 `60-upower-battery.rules` 与 `EnableChargeThreshold` D-Bus 调用。
  `np545-kernel-charge.service` 声明 `Before=upower.service np545-battery-sample.service`，
  `sleep_maintenance_load.py` 在 `holders/` 为空且未加载 `np545_charger` 时可安全热替换
  udev 预加载的旧版 `np545_battery`（build-id 摘要 `dbd467a6…`），加载失败时回退原模块。
* **`pmc8180c_lpg` 充电指示灯共存与故障区分**：在 `/soc@0/spmi@c440000/pmic@5/led-controller`
  新增独立兄弟节点（`qcom,pmc8180c-lpg`，由上游 `qcom-spmi-lpg` 绑定），驱动
  `red:charging`（`np545-charger-charging`）、`green:charging`（`np545-charger-full`）与
  `blue:status`（`np545-charger-idle`，默认常亮），与继续绑定 `pwm` 通道 4（`0xbc00`）的
  `np545-sleep-backlight` 互不干扰。休眠期间通过 `led_blink_set_nosleep` 保持充电/满电/故障灯；
  对拔线等输入链路丢失（`-ENOLINK`）抑制红灯误闪，同时在 `awake`/`irq`/`sleep` 路径输出
  `link failure` 结构化 `dev_warn` 诊断日志。
* **睡眠中主动拔插唤醒与拒绝重装**：`patches/linux-7.0-s2idle-active-input-wake.patch` 在
  `struct s2idle_maintenance_ops` 增加 `watch_active`/`unwatch_active` 回调，使主动充电期间的
  PD/拔线中断可立即唤醒维护回调而无需等待下一轮 30 秒 RTC 周期；离线插线被拒后最多允许
  `S2IDLE_INPUT_REARMS`（4 次）重装监听。

### 晋升产物摘要（2026-12-10）

| 产物 | SHA-256 |
| --- | --- |
| 内核 `Image` | `1e11af108e4c40edf1f485200995917da83dfbdc8954ca0bddd6159732f260ab` |
| 运行时 `/sys/kernel/notes` | `31aae884c26e40658d5658a2c4024716f6f146880e13b49cc66cf4bc94f4997b` |
| 设备树 `latestcharge.dtb` | `ef8ec2c1938ac97a87823197782ef20dab4138f90f3de0006f29222c5fa90943` |
| `np545_charger.ko`（文件 / build-id note） | `97768e18922a0575eb26f03098a5d0fad93afca2b2b40cd089dc38797f580d02` / `83cfb344b81d363369670117488d22001b4337a5fd1af2c509ba55eea8b6b569` |
| `np545_battery.ko`（文件 / build-id note） | `afb3adf206dfcf930487a7048e2469ad4ae3f406b799aadc7d3eedbde53bd501` / `d02fbaff6b29e2b4a665f78dfe29f404c6d8b7fdae99508605813cb667fb964a` |
| `rtc-pm8xxx.ko`（文件 / build-id note） | `58790344c41a9ee897a3862ebbf5732f3ee243bad3ece1c71daa3be1ac7c3970` / `46dc3a965394f8962373e014fa8a96881fa99082bbf8cc95e7758d449aa1e084` |
| 候选 `trial.EFI` | `b63347a6169cff04bae17b256aced29ac9dfe02b7872fbb1c67326c092366690` |
| 晋升后默认 `latest.EFI` | `7b8070281170141bf82e69f74d7667f3b0f76c82c3ccbf2e279a59ab90f82615` |
| 原基础 EFI 备份 | `cda008cc17c8d7c0c48019a14a4830a1c122eac645cf174841e40a719086f148` |

### 离线与实机验收结果（2026-12-10）

* **离线回归**：宿主机核心测试通过 `NC_CORE_PASS checks=3862` 与 40,000 组策略对照，
  加载器单测 20/20 通过；基于实机 `Image-1e11af10…` 的 12/12 套 ARM64 QEMU 充电与睡眠套件
  全部通过（含协调器 scenarios 0–15，其中 `scenario 14 cycles=1`、`scenario 15 cycles=2`），
  UEFI GRUB `--promoted` 菜单 QEMU 验证通过（默认进入 `Debian-latest-charging`，`np545_media_once=1`
  回退进入 `Debian-latest-media`）。
* **实机候选启动与双口快充**（启动 ID `78ab3e2e-6251-40c9-89aa-9f23056bbef3`）：
  `np545-kernel-charge` 首次冷启动即 `active` 且先于 `upower.service` 就绪；6 个模块 build-id
  全部一致，`dual_port=Y`，`i2c5-active-state` 为 `gpio121 gpio122`。充电器接在第二口 `ic19`
  （`port1-partner`，15 V / 2 A PD，输入实测 `14.592 V / 1.900 A`），自动切至 `charging-normal`
  （`target_mA=3776`、`error=0`、`stop_error=0`）。20 秒采样 `5/5` 为正电流（`2.551 → 2.637 A`，
  约 `19.7–20.4 W`，电量 `+15 mAh`）；整个验证窗口内电量从低电量 `2%`（`95 mAh` / `7.126 V`）
  持续充至 `42%`（`2233 mAh` / `8.055 V`）。
* **LPG 充电灯与 SPMI `0-05` 寄存器**：`pwm` 保持绑定 `np545-sleep-backlight`，`led-controller`
  绑定 `qcom-spmi-lpg`。通过 `os.pread` 抽读 `/sys/kernel/debug/regmap/0-05/registers` 核验：
  `charging-normal` 下 `red:charging=255`、`0xd046=80`；写入 `charge_behaviour=inhibit-charge`
  进入 `inhibit-wait`（`target_mA=0`）后 `green:charging=255`、`0xd046=40`；恢复 `auto` 回到
  `red:charging=255`、`0xd046=80`；全程背光通道 `0xbc00` 寄存器无任何变化。
* **UPower 1.90.9 与自定义阈值**：`charge_control_start_threshold` 与 `charge_control_end_threshold`
  权限均为 `0644`，`ChargeThresholdSupported=true`。`EnableChargeThreshold(true)` 生效为 `75/80`，
  `EnableChargeThreshold(false)` 恢复为 `95/100`；自定义写入 `60/80` 并写回 `end=100, start=0`
  恢复 `95/100`，`upower` 日志零报错。
* **有界 `s2idle` 维护与休眠拔插**：`probe.py` 完成 `preflight`、`platform` 与真实单周期 `rtc`
  （耗时 `32.74 s`，`rtc_irq_delta=1`，挂起成功计数 `1 → 2`、`fail=0`，背光占空比 `256 → 0 → 256`，
  录得 `sleep maintenance 1: charging-normal input=15000 mV target=3776 mA actual=2829 mA temp=280 error=0 stop=0 voltage=8760 mV`）。
  USB 根盘 `usb 2-1`（JMicron `152d:0580`，`busnum=2, devnum=2`）完整保持未复位；仅
  `np545.camera=1` 启用的内置摄像头 `usb 1-2`（Chicony `04f2:b72f`）在唤醒时执行正常的 UVC
  `reset-resume`。随后在 `10:41:19 UTC` 实机休眠中物理拔插 USB-C：触发主动唤醒并记录
  `sleep link failure: detach-current pd=0x19ff4215 expected_mV=15000 observed_mV=0 ac=-1 switches=-1 battery_mA=2753`，
  未出现红灯误闪，插回后自动切回 `ic19` 正常快充。
* **正式晋升与普通冷重启**（启动 ID `9aa755e8-55f2-4f2c-bb0e-0babaaadc534`）：执行
  `install-latest-charging-boot.py promote` 写入 `latest.EFI`（`7b807028…`），只读核验所有
  `/boot/np545-*.env` 一次性标记均为 `0` 后执行普通 `systemctl reboot`。机器默认直接进入
  **Latest (Samsung)**（`Image-1e11af10…`、`np545.latestcharge=1`），`np545-kernel-charge` 与
  `upower` 均自动 `active`，`ic19` 正常快充至 `54%`（`2871 mAh` / `8.203 V` / `2.648 A`），
  整次启动内核日志零 `link failure`、`fault-latched` 或 `EXT4-fs error`。
