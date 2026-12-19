# NP545XLA 内核充电测试手顺

## 默认 Latest 综合入口（2026-12-10）

2026-12-10 起，默认 **Debian 13 - Latest (Samsung)**（`--id latest-charging`，启动标记
`np545.latestcharge=1`）已整合双 USB-C 充电（IC10 + IC19）、`s2idle` RTC 与离线/主动
GPIO 唤醒维护、USB 根盘保留、UPower 1.90.9 可写起止阈值与 `pmc8180c_lpg` RGB 充电灯。
完整架构与实机晋升记录见 [内核充电与 Latest 晋升](kernel-charging.md#双口睡眠维护充电灯与-upower-整合晋升-latest2026-12-10)。

### 构建、安装与晋升

在远端打包机 `liurunliang@10.86.106.202`（Debian 13 打包环境；涉及 `arm64` 模块构建与 QEMU 验收时在其 `arm64` 容器/chroot 或具备 `qemu-system-aarch64` / `grub-efi-arm64-bin` 的环境中）执行（需具备 12 项通过的离线 QEMU 验收目录 `--validation`）：

```sh
python3 src/build-latest-charging-boot.py \
  --efi BASE_EFI \
  --kernel KERNEL_DIR \
  --maintenance-modules MODULES_DIR \
  --validation VALIDATION_DIR \
  --board-dtb DAILY_MEDIA_DTB \
  --led-modules LED_MODULES_DIR \
  --output BOOT_BUNDLE
```

在三星 Debian 上按候选 → 验收 → 晋升顺序执行（均不自动重启或挂起）：

```sh
sudo python3 BOOT_BUNDLE/install-latest-charging-boot.py check --bundle BOOT_BUNDLE
sudo python3 BOOT_BUNDLE/install-latest-charging-boot.py install --bundle BOOT_BUNDLE
sudo python3 BOOT_BUNDLE/install-latest-charging-boot.py arm --bundle BOOT_BUNDLE
# 重启进入 np545.latestcharge=1 候选并完成实机验收后，在同一运行中的候选内晋升默认 Latest：
sudo python3 BOOT_BUNDLE/install-latest-charging-boot.py promote --bundle BOOT_BUNDLE
```

若内核 `Image` 不变、仅刷新充电模块，可使用 `src/build-latest-charging-modules.py` 与
`src/install-latest-charging-modules.py`（`check`/`install`/`rollback`，基于
`RENAME_EXCHANGE` 原子替换且不修改 EFI 或 `Image`）。

### 常用检查命令

```sh
# 1. 核对默认 Latest 入口、双口模式与模块加载状态
grep -ow 'np545.latestcharge=1' /proc/cmdline
cat /sys/module/np545_charger/parameters/dual_port
cat /sys/devices/platform/np545-charger/active_port /sys/devices/platform/np545-charger/control_state
systemctl is-active np545-kernel-charge upower

# 2. 核对可写起止阈值（50-100% / 1-95% 或 0 自动）与 UPower D-Bus
stat -c '%a %n' /sys/class/power_supply/np545-battery/charge_control_{start,end}_threshold
busctl get-property org.freedesktop.UPower \
  /org/freedesktop/UPower/devices/battery_np545_battery \
  org.freedesktop.UPower.Device \
  ChargeThresholdSupported ChargeThresholdEnabled ChargeStartThreshold ChargeEndThreshold

# 3. 核对 LPG 充电灯与背光共存（pwm -> np545-sleep-backlight, led-controller -> qcom-spmi-lpg）
for d in /sys/bus/platform/devices/c440000.spmi:pmic@5:{pwm,led-controller}; do
  echo "$d -> $(basename "$(readlink "$d/driver")")"
done
for l in red:charging green:charging blue:status; do
  echo "$l: b=$(cat /sys/class/leds/$l/brightness) trig=$(grep -o '\[[^]]*\]' /sys/class/leds/$l/trigger)"
done

# 4. 排查拔插/链路异常日志（-ENOLINK 不再误闪红灯，仅记录诊断警告）
sudo journalctl -b -k --no-pager | grep -iE 'link failure|fault-latched'
```

* 使用 `probe.py`（`preflight`/`platform`/`rtc`）做单周期 `s2idle` 验证时，注意 `np545.camera=1`
  启用的内置 Chicony UVC 摄像头（`usb 1-2`）在唤醒时会执行正常的 `reset high-speed USB device`，
  可能触发 `probe.py` 的旧版全总线正则；应结合 `usb-resume.json` 核对根盘 `usb 2-1` 的
  `busnum`/`devnum` 一致且无存储或 xHC 报错，并用 `probe.check_stage()` 核对维护周期。
* 如需回退到整合前版本，在 GRUB 选择 **Debian 13 - Previous Latest - before dual USB-C + sleep charging (Samsung)**。

## 双 USB-C 独立测试项（2026-11-26）

GRUB 的 `dual-port-charging` 使用 `np545.dualport=1` 和专用设备树。
同一内核充电控制器读取 IC10、IC19 的 PD 角色并管理共享的 BQ25710。
测试时一次连接一只充电器。可从
`/sys/devices/platform/np545-charger/active_port` 读取 `ic10`、`ic19` 或 `none`。
配套的状态工具同时记录 PD 合约、电池实际电流及剩余电量：

```sh
python3 /usr/lib/np545xla-sleep-maintenance/*/dualport/np545xla-kernel-charge status
```

原板级 DTS 自 `dde512d` 起为 SAR1 的 I²C 控制器 `894000.i2c` 选择
GPIO119/120。三星固件的 I2C6 D0 配置为 0x79/0x7a（GPIO121/122），
SAR1 的设备地址为 0x20，自身中断为 GPIO93。测试项只在原日用 DT 的副本中替换
两根 I²C 引脚。重启后的 pinctrl 显示 121/122 归 `894000.i2c` 所有，
119/120 已释放，119 为上拉输入。Linux 仍枚举 `samm0209`，尚无传感器驱动绑定。

在原引脚配置下先独立验证了第二口开盖充电。用户用外表确认 12 V 后，
IC19 连续 622 秒保持 12 V，120 个样本的电池实际电流均为正，电量从
1961 增至 2472 mAh（37% 至 47%）。使用原厂引脚重启，带线开机同样选中 IC19，
实测电池 +2827 mA。开盖拔线后进入 `waiting-input`、目标 0 mA；
插回第二口后 GPIO119 记录到 3 个下降沿，GPIO101 中断计数维持 0，
再次进入正常充电，外表读数 12 V、2.9 A。GPIO81 在拔线时也出现下降沿。
开盖时的边沿与合盖时的唤醒分别验证。

在这个入口先把共享 BQ25710 的充电目标读回为 0 mA，然后只向 IC19
应答一次。GPIO119 从低变高，再拔第二口时重新出现下降沿。将同一条线换到
IC10 后，外表为 12 V、2.8 A。连续 607 秒的 122 个样本均为 IC10、12 V，
电池实际电流 +2735 至 +2859 mA，剩余电量从 2956 增至 3444 mAh。

第二口已接电合盖约 2 分 45 秒。第一次挂起返回 `-EBUSY`，系统立即重试。
成功进入 s2idle 后，在用户空间恢复前完成 5 个充电维护周期，全部为 12 V，
电池实际电流依次为 +3165、+3147、+3144、+3141、+3139 mA。开盖后外表
为 12 V、2.9 A。

板级来源见 [Linux DTS](../dts/sc8180xp-samsung-np545xla.dts#L654)、
[三星固件 I2C6 引脚](dump/NP545XLA-hw-dump/redisasm/dsdt.dsl#L72766) 和
[SAR1 资源](dump/NP545XLA-hw-dump/redisasm/dsdt.dsl#L92976)。

### 合盖后插入第二口

GRUB 中选择 `Debian 13 - Dual USB-C wake and charging (Samsung)` 复测。
这个独立入口同时启用 GPIO101（IC10）和 GPIO119（IC19），只接受能够唯一归因到
充电器的唤醒。电池供电时等待 GPIO，协商成功后由 RTC 每 30 秒执行充电维护。
可用下列命令核对当前入口及其配套工具：

```sh
grep -ow 'np545.dualwake=1' /proc/cmdline
image=$(sed -n 's/.*BOOT_IMAGE=[^ ]*\/Image-\([0-9a-f]*\) .*/\1/p' /proc/cmdline)
python3 "/usr/lib/np545xla-sleep-maintenance/$image/dualwake/np545xla-kernel-charge" status
grep -E 'np545-charge|np545-ic19' /proc/interrupts
```

本机在开盖拔掉 IC10 后报告 `waiting-input`、`target_mA=0`，两根 IRQ 线均为高。
合盖进入 s2idle 后，内核记录 `GPIO101/GPIO119 armed`。插入第二口触发
`GPIO119 charging-normal input=12000 mV`。协商刚完成时电池仍为 −391 mA，
随后六个维护周期依次为 +3072、+3058、+3051、+3046、+3042、+3039 mA。
用户在开盖前读到 12 V、2.9 A，六个周期后才出现 `Restarting tasks`。
开盖回到同一次启动，Wi-Fi 恢复，第二口继续充电。此次开盖时已累计 3 次
未完成的挂起，最后一个错误为 `-EBUSY`，内核没有指明设备。上述六个样本均来自
随后成功的同一次挂起。测试项为一次性选择，普通 Latest 仍为默认启动项。

在下一次合盖中，先由 IC19 充电（电池 +3019 mA），拔线后内核读回目标
0 mA、电池 −376 mA，并重新等待两个 GPIO。原口插入后，GPIO101 唤起
12 V 协商，随后的电池实际电流为 +3026 和 +3009 mA。两次采样后才恢复
用户进程。外表在开盖前已到 12 V，开盖后仍为 IC10 正常充电。这轮挂起前
也有一次重试；两轮测试结束时累计成功 2 次、未完成 4 次。

## 原单口测试项

本轮验证 `7.0.0-6` 在电池供电合盖后识别充电器，并在桌面冻结期间完成 PD 协商。
一次性入口为 `sleep-input-attach`，启动标记为 `np545.sleepattach=1`。原 USB retention
入口继续使用已验证的 `7.0.0-5` 模块。现场测试使用同一条 12 V 充电线、同一端口和 USB 根盘。

## 安装

如果本会话已经完成部署，跳过安装，直接读取状态并执行逐项测试。

1. 保留当前 U 盘和原端口。使用已验证的12 V/3 A或15 V/3 A充电器；电流表直通。
2. 解压统一测试包，在目录中执行：

   ```sh
   sha256sum -c SHA256SUMS
   sudo python3 install.py preflight --bundle "$PWD"
   sudo python3 install.py install --bundle "$PWD"
   ```

3. 安装器先在同一文件系统暂存睡眠运行目录，停止充电写入者并读回目标电流为零，再安装 deb，原子交换整个运行目录。两个 USB 入口分别核验运行内核、启动标记和对应的加载配置。原入口使用 `97-sleep-usb-retention.conf`，候选使用 `99-sleep-input-attach.conf`。启动服务后核对实际加载模块的 build ID。中途失败可用同一交付包重跑安装命令，日志位于 `/var/lib/np545-kernel-charge/<时间>/`。
4. 读取标准状态：

   ```sh
   np545xla-kernel-charge status
   systemctl status np545-kernel-charge.service --no-pager
   journalctl -b -k --no-pager | grep np545
   upower -d
   ```

`np545-kernel-charge.service` 应显示 `active (exited)`：它只加载模块，退出后
充电继续由内核维护。`np545-gpiocharge`、`np545-power-supply` 若仍被启动项拉起，
现在只是依赖新服务的兼容单元，不运行 Python 控制循环。

`np545-battery` 提供实际电池电流和容量；`np545-usb-c` 提供合约、输入限流、
目标电流和限充阈值。值采用标准微伏、微安单位，温度为十分之一摄氏度。
`constant_charge_current` 是电池侧目标，不能拿它与 USB 电流表的输入电流直接比较。

## 逐项测试

1. **持续充电**：电量低于95%、温度处于正常范围时，保持接法不变，记录十分钟：

   ```sh
   np545xla-kernel-charge record --seconds 600 --output ~/kernel-charge-continuous
   ```

   检查实际 `current_now` 持续为正、`charge_now` 增加，没有 `fault-latched`；
   输入应保持所接充电器的12 V或15 V。若期间已充满，转为等待且电流归零是正常结果。
   同时记录 `np545-usb-c/constant_charge_voltage` 和 `constant_charge_current`。
   从 `/sys/class/power_supply/np545-battery/` 读取 `charge_full_design`、`charge_full`（µAh）及
   电池请求 `constant_charge_voltage_max`、`constant_charge_current_max`。健康的 5320 mAh
   电池在 8760 mV 档常温最高 3776 mA，8696 mV 固件档最高 2880 mA。老化电池会同时降低目标电压与电流。
   低于 6200 mV 时两档预充上限分别为 512 和 256 mA。低温、凉温、温热档电流最高分别为
   512、1216、1856 mA，温热档还应读到 8304000 µV。低温或温热时若出现 `cell-voltage-wait`，
   电流目标应为零。整包电压已达到新的降额目标时应为 `charge-voltage-wait`、0 mA。按自然出现的电池状态记录实际覆盖到的温区和健康度。
   15 V输入限流最高2300 mA，12 V最高3000 mA；BQ25710 按输入 DPM 与恒压阶段自动调节实际电池电流，
   因此高系统负载或接近满电恒压阶段时实际 `current_now` 低于 `3776 mA` 属正常硬件行为。

2. **拔出**：只拔充电器，等待5–10秒，运行 `status`。应为 `online=0`、
   目标电流0、实际电流为负；UPower显示电池供电。保持拔出至少90秒并重复读取，
   确认没有间歇缺失或`fault-latched`。若异常，同时保存
   `cat /sys/devices/platform/np545-charger/pd_observation`输出。
3. **插回**：插回同一端口，等待约15秒，再读 `status`；应恢复12 V/15 V合约
   和正的电池电流。若已经达到限充阈值，应保持等待。再记录五分钟。
4. **满电与再充**：100%或电池报告充满后，目标归零并等待，不应不断重启充电。
   拔电放到95%或更低再插回，观察重新充电。连续接电、已进入满电等待时，
   容量降到95%后还须满足约30秒资格期才再次充电。
5. **80%限充**：

   ```sh
   sudo np545xla-kernel-charge limit 80
   np545xla-kernel-charge status
   sudo np545xla-kernel-charge limit 100
   ```

   上限80%对应再充75%；上限100%对应再充95%。运行中切换上限会按原策略
   重新确认约30秒，这段时间目标电流可以为0。命令会保存设置到原来的
   `/etc/np545-daily-power/charge-limit`，下次启动生效。直接写sysfs只改变当前运行值。
6. **另一电压档**：需要另一只已验证的充电器，分别重复持续充电和拔插。
   15 V实测成功不能代替12 V实测；固件已有有效合约时不重新选择PDO。
7. **开机恢复**：完成上述测试并保存日志后，再安排一次正常重启，检查服务自启、
   限充值和实际电流。普通 Latest 的睡眠行为与下述 USB 维护入口分别验收。

遇到 `fault-latched` 时先保存 `status` 和内核日志，不用反复重启服务。
若错误为 `ENOLINK`，同时保存 `/sys/devices/platform/np545-charger/link_failure`。
其中记录首次检查失败的位置和当时的输入读数，便于与电表及插线时刻对照。
输入读数为错误或缺失表示尚未确认，不能据此声称正在充电。
`record` 输出样本和统计，不会自动将其标记为真机验收通过。

## 12 V 合盖复测

首次安装候选启动入口时，在原 USB retention 内核运行配套的
`usb-boot/install-sleep-charging-boot.py check` 和 `install`，两条命令均带
`--bundle "$PWD/usb-boot"`。已经安装该入口的测试机先按上节完成模块升级，再执行：

```sh
sudo python3 usb-boot/install-sleep-charging-boot.py arm --bundle "$PWD/usb-boot"
```

正常重启。核对启动标记、内核 notes、三个已加载模块的 build ID 及 USB 根盘身份。
在常温且允许再充时，开盖拔线并确认 `waiting-input`、外部电源离线和电池放电。
合盖至少 45 秒再插回充电线。保持盖子关闭，记录外部电表何时从 5 V 升到 12 V；
至少留出三个 30 秒维护周期。每次物理操作分别计时。开盖后在同一 boot ID 下核对
GPIO101、RTC、PD 合约、充电目标、电池实际电流以及系统睡眠和 Wi-Fi 日志。

继续分别验证合盖拔线再插、插线同时开盖或按电源键、已接电合盖直到满电停充。
合盖拔线后，确认 `waiting-input`、目标 0 mA、电池放电，再次出现 GPIO101
等待日志。两次插线之间出现 `Restarting tasks` 或 Wi-Fi 恢复就表示用户空间
曾经解冻，即使第二次插线的电表为 12 V，该项仍需复测。
满电时单独核对 PD 电压、满电等待状态以及电池实际 0 mA。正常回到桌面时，
核对 USB 设备身份及 Wi-Fi 绑定。需要回退时可从 GRUB 选择普通 Latest 或原 USB retention。
