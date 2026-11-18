# NP545XLA 睡眠中持续充电

2026-11-17 开始。当前真机为内核控制 `7.0.0-3`，已完成15 V持续充电及拔插；
现有挂起回调停充。用户要求继续实现睡眠充电，按milestone提交，离线验证后再上真机。
不恢复旧用户态写入者或旧回退入口。

## 硬件职责与已知证据

* 固件负责S2MM005 PD协商，BQ25710完成电流/电压调节及硬件看门狗；沿用已验证
  的12/15 V合约、输入参数、1024 mA电池目标上限和8696/8760 mV电池电压配置。
* Windows手动Sleep的WPP已确认EmuEC持续执行充电维护，DRIPS为0；没有独立控制者
  在主机停工后完整接管的证据。无Linux控制服务的实验也不能维持充电及拔插恢复。
* SBS广播当前关闭，启用它可能直接采用高于现有策略的电池请求，不能当作受控委托。
* 继续使用同一个内核策略执行温控、满电等待、80/100上限、自动再充和故障停充。
  不关闭175秒看门狗，不使用陈旧温度反复刷新，不在已挂起的GENI总线上访问硬件。

证据见[充电硬件边界](charge-diagnostics.md)与[内核充电](kernel-charging.md)。
参考：[BQ25710手册](https://www.ti.com/lit/ds/symlink/bq25710.pdf)、
[Linux睡眠模式](https://docs.kernel.org/admin-guide/pm/sleep-states.html)、
[v7.0挂起控制流](https://github.com/torvalds/linux/blob/v7.0/kernel/power/suspend.c)。

## Milestone

1. **M0，职责和验收边界**：本文件；先核实可持续工作的唤醒时钟，再扩展充电PM路径。
2. **M1，复用上游RTC及唤醒基础**：独立构建保留现有GPIO50/蓝牙修复的内核与
   `rtc-pm8xxx`模块。PMIC计数目前不是Unix时间，因此关闭候选内核HCTOSYS/SYSTOHC，
   只用相对闹钟，不写PMIC计数、EFI偏移或系统时间。先在QEMU使用上游RTC验证
   定时唤醒与时间基准，再在真机清醒状态验证PMIC IRQ，最后验证一次s2idle唤醒。
3. **M2，内核睡眠维护**：在总线恢复后执行现有策略，保留固件PD状态和BQ参数；
   完成定时维护后自动返回s2idle。用户或其他设备唤醒必须结束该循环。不能把普通
   hrtimer、冻结的workqueue或一次RTC唤醒视为已完成持续充电。
4. **M3，离线整体验证与交付**：生产C核心、严格ARM64编译、实际模块/PM顺序、
   RTC/外部唤醒竞争、故障停充、满电及再充、12/15 V回归、包安装与统一手顺。
5. **M4，真机分步验收**：清醒RTC、单次睡眠唤醒、充电中多个维护周期、满电等待、
   物理开盖/按键退出、拔插和恢复。每个物理操作单独安排并核对日志与电流表。

## 当前状态

M0、M1完成：独立内核、离线RTC/充电回归、真机清醒闹钟和一次真实s2idle自动唤醒均通过。
用户确认M1启动及自动唤醒后的画面和操作正常。M2及M3离线验证完成；M3真机
启动、15 V满电等待及清醒RTC闹钟通过，但首次桌面睡眠后无法唤醒，M4验收失败。
用户已强制关机并恢复普通Latest，原充电模块及15 V满电等待已复核正常。
M3不能作为已通过真机验收的睡眠充电方案，不继续重复长时间睡眠测试。


## M1 离线结果

`build-sleep-charging-image.sh`在隔离构建目录保留GPIO50开盖及GPIO170蓝牙补丁，
开启PM_DEBUG/PM_SLEEP_DEBUG，关闭RTC_HCTOSYS/RTC_SYSTOHC及其设备选项，
没有其他配置变化。原有内核导出符号和签名、UTS版本不变，基线Image/配置/
符号表/源文件哈希复核未变。`rtc-pm8xxx`直接使用上游v7.0源代码，W=1且
KCFLAGS=-Werror编译通过，没有重新实现RTC寄存器或IRQ处理。

新Image SHA256：`dcc437be7145c884e1d5c196a2eb76ac7d9bd01ffc2072d02b7957588654aaec`。
RTC模块SHA256：`58790344c41a9ee897a3862ebbf5732f3ee243bad3ece1c71daa3be1ac7c3970`。
内核notes SHA256：`be6dfdd48c86911d8d14ebb4abed601fe5b93a7b05c90959e92dc20e7e50ce08`。

QEMU使用实际上游PL031 RTC执行三轮s2idle，每轮均在5秒后由RTC中断唤醒，
共3个RTC IRQ。虚拟RTC保持2026年时间，虚拟系统启动时仍为epoch附近，验证
HCTOSYS已关闭；试验中单独设置虚拟系统时间后，三轮恢复均没有用RTC改写系统
时间，结束时闹钟清除。首次测试修正了name属性包含设备地址的断言，第二次
补齐内核INFO日志输出；最终结果为`qemu-rtc-m1-v3/result.json`，前次记录保留。
这些结果不等于本机PMIC IRQ已通过。

同一Image还通过当前`7.0.0-3`真实充电模块的QEMU回归：满电等待、再充资格、
80/100阈值、无输入标准状态、12/15 V及5 V恢复、设备PM回调、故障和卸载重载。
生产充电模块哈希与真机版本一致，无WARNING/BUG/Oops。证据位于
`output/sleep-charging-20261117/`。本阶段尚未修改真机的睡眠充电策略。


M1启动交付：新增独立`Sleep charging - RTC validation`入口，按当前真机EFI逐字
追加，不改Latest、设备树、充电参数或睡眠mask。一次性选择只消费本入口的标记。
真实GRUB/FAT的两次QEMU启动确认：首次选择RTC入口、标记归零；再次按原默认
选择Latest，充电启动参数保持。它仅验证菜单和环境块，不冒充真机启动。
安装器仅提供check/install/arm，不加载RTC、不重启、不执行睡眠，也不恢复旧包。
RTC模块暂存在测试包中，必须在新内核notes匹配后再加载；旧内核HCTOSYS仍开启，
不能在旧内核加载它。先验收清醒闹钟，再安排一次真实s2idle，最后才推进M2。


## M1 真机结果（2026-11-17）

用户授权安装并重启独立入口；启动后的notes与M1匹配，Wi-Fi、15 V充电正常，
用户确认画面、键盘/触控板操作正常。只读RTC诊断确认PMIC计数正常递增，随后
加载未经修改的上游`rtc-pm8xxx`：清醒状态8秒相对闹钟触发IRQ 222一次，
清除后无残留闹钟；加载及闹钟期间系统时间相对boottime无跳变。

单次20秒s2idle在用户明确授权后执行。首次采集器读取尚无历史记录的
`pm_wakeup_irq`遇到ENODATA，在设置闹钟/写入睡眠前退出；修正为记录null，
只读预检通过后按用户要求重试。重试结果：

* 15:35:12进入，15:35:34退出（北京时间）。boottime增量22.514秒，
  monotonic增量2.711秒，实际冻结时间约19.803秒。
* PMIC RTC IRQ总数由1增到2，`pm_wakeup_irq=222`，闹钟已清除；
  内核记录了实际s2idle进入/退出。期间没有远程连接设备。
* 充电遵循现有PM逻辑：刚恢复时目标0，约6秒后恢复1024 mA目标，
  15 V合约、2300 mA输入限制与8760 mV电池电压限制未变。
  随后的6个样本电池电流均为正（409–454 mA，电量98%，恒压阶段）。
* 用户确认自动唤醒后的画面、键盘/触控板均正常。

本轮没有新的WARNING/BUG/Oops；恢复时存在USB控制器重初始化和设备reset日志，
尚未证明它适合每30秒完整恢复所有设备。启动时两条SPMI probe告警在前一启动
也有相同寄存器和设备记录，且均发生在RTC模块加载前，不计为本次RTC新增问题。
M2需评估维护时仅恢复必要总线/设备的路径，避免周期性唤醒桌面及重置USB。

证据：`output/sleep-charging-20261117/device/m1-rtc-awake.json`、
`m1-single-sleep-exit.json`、`m1-single-sleep-v2-preflight.json`、
`m1-single-sleep-v2-result.json`、`m1-spmi-baseline-comparison.json`。
这些结果证明本机可用RTC定时退出s2idle，不证明持续充电或自动再次挂起。


## M2a 可移植维护核心（离线）

新增`nc_sleep_prepare/service/finish`，每次通过同一生产策略读取新SBS样本、核验
PD合约和BQ输入参数后，刷新当前电流目标。只为已建立的睡眠维护会话允许较长
采样间隔；普通轮询仍保留10秒间隔恢复逻辑。计划30秒维护一次，超过60秒不再
刷新非零目标，停止并记录故障。退出维护、错误、拔电或普通挂起会清除维护状态。

满电等待、自动再充、温控迟滞、80/100上限与累计充电时间继续使用同一策略；
满电期间不反复写零。主机与ARM64均通过2,047项断言和40,000次策略对比，
包括12/15 V各20轮维护、满电/再充、温控、参数漂移、时间倒退、超时和总线故障。
证据为`core-m2a-host/result.json`及`core-m2a-arm64/result.json`。
这只是核心能力，尚未接入生产PM回调、RTC维护循环或部署真机。


## M2b 内核协调与PM接入（离线）

候选新增局部s2idle维护协调接口，在noirq/early恢复后复用RTC core timer队列
和生产充电核心；普通设备resume及用户进程仍保持暂停，只有结束会话才完整恢复。
这依赖本机GENI在resume_noirq解除adapter suspended，并在early阶段恢复runtime PM；
其他必须等普通resume才能使用的总线不适用。候选构建要求RTC_CLASS=y。

每轮只消费一个已完成的RTC源事件和对应IRQ；事件计数、活动源、第二IRQ、
直接系统唤醒或维护期间新增事件不匹配时，退出到正常恢复。其他已排队RTC
定时器阻止进入/继续维护。所有定时器取消只操作本功能自己的RTC timer。
未能建立RTC维护时，现有充电逻辑停充后正常挂起；停充失败则中止挂起。
驱动已经接入该接口，但本候选尚未上真机。

严格ARM64模块编译通过，基线和候选的Makefile、Module.symvers、vmlinux.symvers
及Image均经构建前后哈希校验。QEMU真实RTC/s2idle七场景通过：连续三个维护周期、
直接唤醒、其他唤醒源、维护中直接唤醒、维护中新源事件、仍活跃的源、RTC额外事件。
每会话普通设备suspend/resume仅各一次，退出闹钟清空，无WARNING/BUG/Oops。
同一Image与实际生产模块的既有QEMU回归也通过满电等待/再充、80/100阈值、
12/15 V及5 V恢复、拔电标准状态、PM、故障和卸载重载。

证据：`qemu-pm-m2b/result.json`、`qemu-charger-m2b/result.json`。候选Image SHA256
为`550a2cd0ff6460db33a36dcfff699f99a758c0bf893e37155ea0ca7f6e723d19`，
notes为`24e66bf2c70c4db2b9ac570785e7628f5018b2e9701b4014ec0d33c7316453df`。
尚需M3把实际充电模块与多个真实睡眠周期组合验证，并补统一包和手顺；
这些通用PM结果不能替代真机GENI/SPMI恢复、物理用户唤醒和电流表验收。


## M3 组合验证和统一包（2026-11-17）

实际生产充电模块与上游RTC/s2idle组合通过四场景：15 V三个睡眠周期保持
1024 mA目标、12 V满电等待后降到95%并自动再充、维护时BQ故障停充、
外部唤醒事件结束维护。虚拟总线在noirq阶段明确标记suspended，测试期间
普通设备suspend/resume各一次；没有周期停充或重写PD合约、BQ选项寄存器。

补齐普通桌面入口：systemd常规睡眠直接写power/state，不保证预先保存
wakeup_count（[上游实现](https://github.com/systemd/systemd/blob/main/src/sleep/sleep.c)）。
协调层现在在冻结前、仅当调用者没有启用计数检查时建立初始基线；已有用户态
基线不会被重设。所有维护中出现的新事件继续导致正常恢复。最终候选重新通过
七种真实RTC场景（交替测试直接写入与预存计数）、四种完整睡眠充电组合和
原有充电模块回归。首次菜单测试捕获了参数重命名顺序错误，已修复并完成两次
真实GRUB启动复测；失败产物保留作证据，没有部署。

最终Image SHA256：`ea78d7e67848bca03792a167011b50e9466dde5d19881d7f2b886323ccbbeb9b`。
notes SHA256：`1fa8a1b29976929937c8ca4d299faae7cd46d8668f1d0cddbda138d9dc7e863f`。
候选充电模块SHA256：`2aca33fe0079e18041eaccadabe8206fa76d5ef8f6ad674da19602313c859dc6`。

包位于`output/sleep-charging-20261117/boot-m3-v2`，包含配对Image/RTC/充电模块、
当前EFI与候选EFI、校验清单、安装器、条件加载器、离线结果及START-HERE手顺。
只在`np545.sleepcharge=1`独立入口加载候选，核对内核notes、模块文件及已加载
build-id；加载器八项测试通过。现有dpkg包不替换，当前默认入口不改变，不恢复
旧回退脚本。安装和启动均不自动发起睡眠。

最终证据：`qemu-pm-m3-direct`、`qemu-charger-m3-direct-base`、
`qemu-sleep-charge-m3-direct-case1`到`case4`、`qemu-menu-m3-v2`。
M4仍需真机验证GENI/SPMI部分恢复、连续充电、电流表、满电/再充及用户唤醒。


## M4 启动及清醒检查（2026-11-17）

用户授权后于16:31:27（北京时间）重启。首次SSH连接超时，后续连接恢复，
没有再次重启。当前boot ID为`18f65089-65bb-46a3-8123-968fe875304c`，
内核notes与最终M3匹配，`np545.sleepcharge=1`生效，三个实际加载模块的
build-id均与统一包一致。充电服务成功启动；dpkg包仍为原版本，不能据此
判断已加载的候选模块。用户确认桌面画面、键盘/触控板操作正常。

清醒状态8秒相对闹钟通过：本次启动RTC IRQ编号为179，计数0→1，闹钟
触发后清空，系统时间相对boottime偏移变化约46微秒。前后均为15 V / 3 A
合约、2300 mA输入限制、100%满电等待，目标电流及实际电流均为0，温度28.5°C。
此时沿用固件启动后的8400 mV待机电压上限；尚未进入需要提高上限的再充阶段。
没有RTC维护注册失败日志；启动阶段仍有此前已存在的两条SPMI probe警告。

睡眠预检为`s2idle`、`pm_test=none`，RTC无残留闹钟，sleep/suspend目标未屏蔽；
只有NetworkManager和UPower的正常delay请求，没有block请求。尚未发起M3
真实睡眠。下一步先验证满电等待跨越多个维护周期和人工唤醒，再验证有充电
空间时的持续充电；本次启动及清醒RTC检查不能替代这两项验收。

证据：`output/sleep-charging-20261117/device/m3-reboot.json`、
`m3-after-reboot.json`（首次超时）、`m3-after-reboot-retry.json`、
`m3-rtc-awake.json`、`m3-full-wait-preflight.json`。


## M4 首次睡眠失败与恢复（2026-11-17）

用户在满电状态从桌面电源菜单进入睡眠，16:42:06确认屏幕熄灭；观察至
16:45:14，期间没有远程连接设备。随后用户报告无法唤醒，并明确确认短按
电源键、合盖后重新开盖均无效，屏幕完全不亮。16:47:54的SSH采集超时。
这说明本轮恢复验收失败；网络在正常睡眠中本来就会关闭，单凭SSH超时不能
区分机器仍在睡眠、恢复卡住或显示未恢复，也不能证明RTC维护从未执行。

用户随后强制关机，选择普通Latest并进入可操作桌面。恢复后boot ID为
`3a4a817d-6d0c-4675-9110-a6e180206c67`，内核notes为
`bb30a877a0d3df3d29d80fa5575e278cd277da87a54cd90ddd3774250304b77d`，
命令行没有M3标记；原`7.0.0-3`充电包生效，实际充电模块note SHA256为
`dd1eb74cdcc87fa5f83684fb7f69c703887647e1c469c5d57453d9020bce8fac`，
与M3模块不同。16:55:22至16:55:43的五个样本均为15 V满电等待、100%、
目标及实际电流0、28.5°C，无充电错误，服务未重启。没有改变睡眠mask、
默认启动入口或充电参数，也没有重新安装已经移除的回退包。

上次启动的持久journal仍在，已保存完整内核日志及末尾1800条综合日志。
首次采集误用带连字符的boot ID，被journalctl拒绝；改用32位ID后采集成功。
日志显示：

* 睡前SBS为100%、0 mA、8661 mV；NetworkManager按睡眠流程正常断开Wi-Fi。
* systemd冻结用户会话后发起suspend，内核在monotonic 614.288021记录s2idle进入，
  614.732205记录退出，614.732400又记录进入。第一次仅约0.444秒，不能视为
  完成了RTC睡眠唤醒；持久日志没有保存退出原因。
* 第二次进入是最后一条持久日志，没有后续` sleep maintenance `周期或恢复记录。
  `/sys/fs/pstore`和`/var/lib/systemd/pstore`均为空，没有可用于定位的崩溃报告。
  用户进程冻结后journal无法持续收集内核缓冲区，因此记录缺失不证明回调没运行。

当前不能把失败定位到RTC、GENI I2C、充电策略或某个具体恢复回调。
M1成功测试使用直接写入power/state、预设wakeup_count和单个RTC闹钟；本次使用
桌面/systemd入口及多周期维护，变化不止一个，不能直接归因为硬件偶发问题。

下一阶段先补阶段定位：同一候选的freezer/devices/platform单次PM测试，分别
确认冻结、普通设备回调、维护准备与noirq/early恢复；platform在上游s2idle中
受支持，但会跳过真正的CPU idle等待，不能冒充RTC维护周期验收。随后才安排
单个RTC维护周期并立即退出，再扩大为多周期。需先离线验证采集与退出路径，
补齐维护开始、I2C采样及恢复阶段记录；本轮没有运行这些新测试或部署推测修复。

证据位于`output/sleep-charging-20261117/device/`：
`m3-full-wait-start.json`、`m3-full-wait-wake-attempt.json`、
`m3-forced-reboot-recovery.json`、`m3-previous-boot-journal-retry.json`、
`m3-latest-recovery-stability.json`。超时和参数错误记录原样保留。

## M4 单周期诊断入口（2026-11-18）

独立 M3 的充电模块增加了仅供诊断的 `single_cycle_test` 参数，默认关闭。
开启后，s2idle 仍由同一协调器设定 30 秒 RTC 闹钟，充电驱动继续用现有路径
核验 PD 合约、读取电池并维护充电器。第一次维护结束即完整恢复系统。已有
其他 RTC 闹钟时，测试返回忙，保留原闹钟。普通运行沿用多周期行为。

`src/probe-sleep-charge-cycle.py` 接收 `preflight`、`freezer`、`devices`、
`platform` 或 `rtc`。实际测试在候选启动后以 root 在本机运行，每次指定新的
`--output` 目录。它记录睡前基线、挂起返回、八秒后的电池状态和本轮内核日志，
在挂起调用返回时恢复测试开关。阶段测试核对成功/失败计数和充电恢复；真实
RTC 轮还要求闹钟中断增长、驱动只执行一次维护、合约和电流读数一致。外部
提前唤醒不会误判为完成维护。若内核无法返回，磁盘上的睡前记录仍可供重启后检查。

同一 M3 Image 和本次模块通过 ARM64 QEMU 的基础回归、四组既有睡眠场景、
单周期维护及 platform 阶段检查，共七组。虚拟 15 V 输入下首个 RTC 周期
读到目标和实际电流均为 1024 mA。占用 RTC 时未覆盖其他闹钟，platform 测试
得到零次维护。独立入口的模块目录后缀为 `-cycle-4d8de83d68af`。
构建及串口记录位于 `output/charge-cycle-20261118/`。

### 真机单周期结果

普通 Latest 电量从 10% 升到 15% 后切至 M3。新启动的内核及电池、RTC、充电
三个模块与离线清单一致，输入设备中已有 `pm8941_pwrkey`。开始时电量 18%，
PD 合约 15 V，电池侧约 +1.071 A。前三个 PM 阶段和随后一次真实 s2idle 的
成功计数由 0 增至 4，失败计数保持 0。设备阶段返回后短暂进入充电恢复状态，
八秒后重新测得 +1.072 A。

真实单周期从基线到返回为 32.70 秒，BOOTTIME 与 MONOTONIC 的间隔差为
29.94 秒。RTC 中断增加 1，内核在桌面恢复前完成一次维护，记录 15 V、目标
1024 mA、电池实际 +1072 mA、28.5°C、error=0。电池读数从 974 升至
984 mAh，恢复八秒后为 987 mAh。用户确认自动返回后画面与输入均正常。
取回的证据为 `output/charge-cycle-20261118/report-np545-charge-cycle-20261118-031849.json`。

### 四分钟多周期试验中意外重启

同一启动保持开盖、15 V 接电，使用相同的直接 s2idle 入口，将单周期参数保持在
默认关闭状态，预期连续维护四分钟后由用户短按电源键。用户在约定的人工唤醒
之前观察到机器自行重启。boot ID 从 `bb45471d-6bc5-4432-b932-d539ad398f31`
变为 `2cf0c48e-dff1-438f-877d-1f688fff9682`，新启动仍为 M3。多周期验收失败。

本机测试目录仅有已落盘的 `before.json`，电量 20%、1035 mAh、+1071 mA、
28.5°C；缺少挂起调用返回和维护次数记录。上一启动的 journal 最后仍是睡前的
清醒采样，单独打开异常关闭后重命名的系统日志也没有发现更晚的内核记录。
新启动的 journald 报告上次日志未干净关闭或已损坏。pstore 及其归档为空，
已检查的平台接口未提供复位原因。两次启动的实时时钟时间戳有重叠，不能用来
计算复位时刻。现有记录无法区分首次入睡、RTC 回调、再次入睡及其他复位源。

重启后再次采集的三个独立样本均为正常 15 V 充电，电池 +1071 mA，电量 21%，
容量 1115 → 1118 mAh。这些都是新启动的清醒样本。后续应先取得跨重启可读的
阶段记录，覆盖入睡、RTC 维护、闹钟重设及再次入睡，再针对相邻两轮定位故障。

证据位于 `output/charge-cycle-20261118/` 下的
`recovery-np545-charge-multi-20261118-032256.json`、
`device-journal-recovery.json`、`device-reboot-diagnostics.json`。

## M5 跨重启定位与两轮测试（2026-11-18）

独立的 **RTC checkpoints** 入口复用 ramoops。Linux 从可用内存中按 32 MiB
对齐保留 1 MiB（名称 `np545pm`），其中 512 KiB 用作 RAM 控制台。诊断内核在
s2idle 中保留这个控制台，其他控制台沿用原挂起流程。阶段信息覆盖准备充电、
设置 RTC、进入及离开每次睡眠、读取电池、重设闹钟和结束维护。充电驱动在
`test_cycle_limit=2` 时处理两次 RTC 后完整恢复。默认值 0 沿用原行为。

QEMU 的八组充电用例、RTC 协调器七个场景和 GRUB 一次性入口均通过。另一次
QEMU 测试在第二次入睡期间由宿主机复位：新启动的
`/sys/fs/pstore/console-ramoops-0` 读出了旧启动的随机编号、第一轮实际充电样本、
第二次闹钟设置及第二次入睡，没有第二次返回。证据见
`output/sleep-checkpoints-20261118/qa-reset/result.json`。RTC 占用用例的首次
运行被上轮唤醒事件提前打断；等待事件计数稳定后重新验证了驱动拒绝接管闹钟。

真机按如下顺序逐步验证，证据目录在 U 盘 Linux 上。用包中的
`install-sleep-charging-boot.py arm --bundle <包目录>` 指定下一次启动，
引导过程中自动消费标志，以后默认回 Latest。

1. 从 **RTC checkpoints** 启动，核对内核、模块、RTC 和电池状态。以 root
   运行本入口的 `python3 probe.py mark --output <留存目录>`。这会落盘保存
   当前启动编号、保留内存地址和随机标记，再把标记写入 RAM 控制台。
2. 再次进入同一入口，运行 `python3 probe.py recover --output <留存目录>`。
   工具核对镜像、地址及大小，从 pstore 或 systemd 的 pstore 归档寻找旧标记。
   普通重启和意外复位可有不同的内存保留行为。
3. 在同一启动运行 `python3 probe.py rtc-two --retention <留存目录> --output
   <新测试目录>`。依次核对两次维护的合约、电流、RTC 计数、状态恢复和回到桌面。
   如果重启，先保全上次 RAM 控制台，再按标记顺序定位。睡前的最后一个标记
   表示实际到达该点，缺失后续标记不能单独证明故障源。

### 三星两次正常重启的留存验证（2026-11-18）

两次均由 systemd 正常重启至 RTC checkpoints。内核 notes、三个模块、RTC
唤醒及电源键均通过核对。两次启动的 ramoops 区域名称都是 `np545pm`，起始
物理地址都是 `0x272000000`，大小均为 1 MiB。

第一次诊断启动（`6ab25631-90df-468b-b88f-e3f92f987009`）将含随机标记和
本次启动编号的消息写入内核日志，随即在 dmesg 中按原文核对。第二次诊断
启动（`ee04ab94-bd68-4cfe-a506-5b0907c700a6`）仍可从**上次启动的普通
journal**检索到同一条消息。新启动的 RAM 控制台和 systemd pstore 归档均没有
这条记录。内核已注册 ramoops；systemd 在开机时发现 `/sys/fs/pstore` 为空，
跳过了归档服务。地址相同和普通 journal 可检索，尚不能证明标记曾写入 RAM
控制台或被固件清除。

同一诊断镜像另做了一次 ARM64 QEMU 对照，由客体 Linux 发起重启而非宿主机
强制复位。虚拟机新启动从 `console-ramoops-0` 读回旧启动的唯一标记。
三星此次正常重启未达到留存条件，因此没有执行两轮睡眠。结束时真机的
suspend 成功和失败计数均为 0，诊断周期上限为 0，RTC 没有挂起的闹钟。
电量 59%，连续三个样本为 15 V、实际 +1071 mA，电池容量从 3098 升至
3101 mAh。下一轮定位应先查明标记在重启前是否确实到达 RAM 控制台。

证据目录为 `output/sleep-checkpoints-20261118/device-20261118050444/`。
`03-mark.json` 记录写入及回显，`05-boot.json` 和 `06-recover.json`
记录第二次启动及核对失败，`07-retention-diagnostics.json` 和
`08-final-state.json` 记录归档与收尾核验，`qemu-orderly/result.json`
记录虚拟机的独立对照。

### 同次启动的 RAM 控制台写入验证（2026-11-18）

三星保持清醒，沿用上轮第二次启动的内核和 512 KiB RAM 控制台。先在同镜像的
ARM64 QEMU 验证驱动快照的取法，再在真机使用与上轮相同的优先级、标记格式和
`/dev/kmsg` 写入路径。驱动仍绑定时写入随机标记 A，短暂解绑 ramoops 时写入另
一条随机标记 B，重新绑定后读取驱动从原 RAM 区生成的 `console-ramoops-0`。
普通内核日志能检索到 A 和 B，RAM 快照中 A 出现一次、B 出现零次。
这确认本次清醒写入已到达 RAM 控制台，也排除了这份快照来自重新绑定后的日志回放。

快照大小为 91,088 字节，真机保存的副本与取回的副本 SHA-256 均为
`d3dbf7f26d06c350bf23b15bb641f6a33272d30529f8a06478cd8fb710a4cb81`。
验证前后的启动编号相同，挂起成功及失败计数均为 0；结束时 ramoops 已绑定，
15 V 合约有效，电池侧 +1071 mA。此轮没有重启或睡眠，上轮正常重启期间记录
消失的具体时点仍待定位。

原始快照、两条完整标记及本轮执行记录在
`output/sleep-checkpoints-20261118/live-console-20261118051641/`。
