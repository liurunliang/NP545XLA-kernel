# NP545XLA 内核充电测试手顺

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
