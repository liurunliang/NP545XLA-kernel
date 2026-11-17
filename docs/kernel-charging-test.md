# NP545XLA 内核充电测试手顺

本轮验证内核接管、持续充电、拔插、满电等待、自动再充及限充接口。
睡眠持续充电另行实现。本包不改变系统的睡眠开关；进入睡眠仍会停充，唤醒后
重新核验输入。测试过程中先保持开盖和桌面清醒，使用 Wi-Fi。

## 安装

如果本会话已经完成部署，跳过安装，直接读取状态并执行逐项测试。

1. 保留当前 U 盘和原端口。使用已验证的12 V/3 A或15 V/3 A充电器；电流表直通。
2. 解压统一测试包，在目录中执行：

   ```sh
   sha256sum -c SHA256SUMS
   sudo python3 install.py preflight --bundle "$PWD"
   sudo python3 install.py install --bundle "$PWD"
   ```

3. 安装器保存 `/var/lib/np545-kernel-charge/<时间>/state.json` 和命令日志；先停止
   旧写入者并核对归零，再替换包。不会重启，不会自动执行睡眠。旧回退包不会恢复。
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
   本轮电池目标上限仍为1024 mA；15 V输入限流最高2300 mA，12 V最高3000 mA。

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
   限充值和实际电流。本轮不把真实睡眠恢复或睡眠持续充电计为通过。

遇到 `fault-latched` 时先保存 `status` 和内核日志，不用反复重启服务。
输入读数为错误或缺失表示尚未确认，不能据此声称正在充电。
`record` 输出样本和统计，不会自动将其标记为真机验收通过。
