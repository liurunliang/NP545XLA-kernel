# 日用电源候选：统一测试手顺

本包用于 NP545XLA、现有 7.0.0 Latest Linux 和原 IC10 充电口。候选已经过
离线验证；持续充电、15 V 拔插恢复和新增策略仍需本机验收。使用 Wi-Fi，
保持 U 盘、屏幕和充电口不变；本轮不测试睡眠，不接第二个充电器。

## 1. 包内内容及安装前提

解压 `np545xla-daily-power-20261117.tar.gz` 后得到一个同名目录：

* `trial.py`：预检、安装、限充设置和采集的统一入口。
* `candidate/`：配套当前六包，不分发旧回退包。
* `README.md`：本手顺；`DESIGN.md`：功能、常量和实现边界。
* `PROVENANCE.json`、`SHA256SUMS`：源码提交、版本和逐文件校验。
* `source.tar.gz`、`daily-power.patch`、`validation/`：源码、补丁和离线证据。

只在已有 Latest 系统上安装。电池至少 20%，原口已有 12 V / 3 A 或
15 V / 3 A 合约；电池只读包须为 `np545xla-battery-ro=7.0.0-5`。
现有六包必须已配置完成，但不再要求先降到旧基线。允许已有日用 drop-in、
80/100% 限充配置和已恢复的普通睡眠，安装保留这些设置。其他充电控制进程
仍不能同时持有硬件。

| `np545xla-` 包 | 当前版本 |
| --- | --- |
| charge-keepalive | 7.0.0-3 |
| pd-hotplug | 7.0.0-12 |
| ic10-irq | 7.0.0-12 |
| irq-ack | 7.0.0-11 |
| gpiocharge | 7.0.0-11 |
| power-supply | 7.0.0-7 |

## 2. 安装与首次检查

在三星终端执行，路径按实际下载位置调整：

```sh
tar -xzf np545xla-daily-power-20261117.tar.gz
cd np545xla-daily-power-20261117
sha256sum -c SHA256SUMS
sudo python3 trial.py preflight
sudo python3 trial.py install
sudo python3 trial.py status
```

预检不修改系统。安装确认原目标归零后安装配套六包，使用 `--daily`
service drop-in；已有 80/100% 限充值保留，首次安装默认 100%。不改内核、
DTB、EFI、网络、服务 enablement 或睡眠设置，也不自动重启。安装成功只表示
服务已启动，`physical_charging_verified` 仍为 `false`。

`/var/lib/np545-daily-trial/<时间-标识>/` 只保存本次状态和命令日志，不复制
旧包或回退脚本。安装失败会停止控制与状态服务，保留 `failed` 和错误原因，
不自动降级或重启旧控制器；修复原因后重新安装当前包。若停止也失败，记录
`stop_error`，不能把它当成已成功停充。结果目录应放在解压目录外面，以免
改变包内校验清单。

## 3. 持续充电

先确认电量不高于 95%，并有充电空间。若满电，拔下充电器自然用到约 90–95%，
再插回原口；不要以满电零电流判断候选不能充电。保持桌面清醒，插回后等约
45 秒，让合约和再充资格确认完成。

看电流表，记录实际电压、电流；把下面 `--note` 的文字换成真实读数：

```sh
sudo python3 trial.py status
sudo python3 trial.py record ../daily-results/01-charge --seconds 420 --expect charging --note '电流表：实际电压、电流；充电器型号'
```

采集约 7 分钟，每约 5 秒一份新样本。通过要求：同一启动、同一控制进程、
无慢读或采样缺口，所有电池电流为正、容量增加、标准接口持续在线且 PD
为 12 V 或 15 V / 3 A。至少 300 秒有效跨度。查看输出的 `passed`。

本候选电池侧仍限流 1024 mA，边缘温区为 512 mA；不会追求原厂约 35 W 的
输入功率。15 V 握手成功、BQ 目标 1024 mA 或电流表有输入，都不能单独证明
电池持续充电。输入功率还包含系统耗电。

若本轮接近充满而停止，报告会如实不通过“全程充电”；保留记录，放电留出
更多空间后，用新的结果目录重测，不能把满电等待冒充持续充电通过。

## 4. 充电中拔插

仅拔下充电器，保留 U 盘、Wi-Fi，等约 5 秒：

```sh
sudo python3 trial.py record ../daily-results/02-unplug --seconds 45 --expect discharging --note '原口已拔电'
```

应全程负电流、容量下降、BQ 目标归零。该项证明停充及放电，PD 读取失败
本身不作为“已拔出”的证据。控制进程应保持原 invocation。

把同一充电器插回同一口，等约 45 秒，再执行：

```sh
sudo python3 trial.py record ../daily-results/03-replug --seconds 420 --expect charging --note '插回后电流表实际读数'
```

已有合格 12/15 V 时沿用；停在 5 V 时先等固件，随后最多发起一次受支持的
固定档位请求。没有成功就停止并记录原因，不反复重启服务掩盖失败。
15 V 的这条主动恢复路径属于本轮新增的真机验收项。

## 5. 80% 保护及恢复 100%

电量处于 80–95% 且仍插电时：

```sh
sudo python3 trial.py limit 80
```

等待约 15 秒，再记录：

```sh
sudo python3 trial.py record ../daily-results/04-limit80 --seconds 90 --expect hold --note '电量高于80%，已设保护模式'
sudo python3 trial.py limit 100
```

80% 模式应零目标等待；切回 100% 后，电量不高于 95% 时需两个相隔至少
30 秒的合格样本。等待约 45 秒，然后：

```sh
sudo python3 trial.py record ../daily-results/05-limit100 --seconds 420 --expect charging --note '恢复100%上限'
```

上限会跨重启保存，切换不重启控制进程。如果想完整验证 80/75 回差，先设
80%，保持插电等其自然降到不高于 75% 后观察自动再充；这可能需要很久。
通过拔电降电量再插回只能证明新接入时的限充行为，不能算作持续接电下的
自动再充。不要修改 SBS 读数、直接写寄存器或人为加热来加快测试。

## 6. 满电等待与自然再充

保持 100% 模式，正常充满后记录：

```sh
sudo python3 trial.py record ../daily-results/06-full --seconds 90 --expect hold --note '满电，附电流表读数'
```

控制日志应为 `full-wait` 或容量达到上限后的 `limit-wait`，电流目标为零，
服务保持运行，标准接口在线。`hold` 只判定等待期间零目标及无正充电流，
不会自动把这项当成“满电位正确”或“自动再充已通过”。需结合保存的日志。

继续接电自然使用，降到不高于 95% 后应自动恢复；在实际恢复时记录另一轮
420 秒 `charging`，目录使用 `../daily-results/07-natural-recharge`。
未等到阈值就标“未测试”，不必为了交付结果耗尽电池。

## 7. 后续启动检查（前面通过后再做）

先保存结果，电量高于 30%。可分别人工重启验证插电启动、未插电启动：

1. 插电重启进入同一 Latest，等约 45 秒，用新目录记录 `charging`；满电时
   改为 `hold`，并注明该轮不能证明持续充电。
2. 未插电重启进入 Latest，先记录 45 秒 `discharging`，再接回原口，等待
   约 45 秒后记录 420 秒 `charging`。

该工具从不主动重启或调用睡眠。睡眠、合盖挂起和关机交接均不在本轮验收。

## 8. 出错记录

测试失败时保留结果目录的 `summary.json`、`battery.jsonl`、
`controller-journal.jsonl`、`before.json` 和 `upower.txt`，记录电流表读数。
部署失败还需保留 `/var/lib/np545-daily-trial/<时间-标识>/` 下的
`state.json` 和 `commands.jsonl`。修复原因后使用当前包继续，不提供
`rollback` 命令或旧版包切换。未测项目保持“未测”。

2026-11-17 按用户要求移除旧回退路径。此版本的 manifest 类型为
`np545-daily-power-v2`，不接受旧 v1 部署包；使用上述新包及其工具。
普通睡眠当前仍在睡前停充、唤醒后恢复；清理回退不代表已实现睡眠中持续充电。
