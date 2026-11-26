# 充电维护改进移植：候选验证与回退

2026-11-13。本轮基于 `dev/runliang/power-supply` 的 `281cd74` 移植参考补丁中
有价值的改动，保留满电等待、自动再充和标准 `power_supply` 接口。
原交付归档记录离线验证。随后按用户授权安装六个正常候选包，完成满电等待、
持续充电、等待状态和充电状态下的两轮拔插验证，均通过；结果见文末。
睡眠候选未安装，既有睡眠屏蔽保留，本轮没有重启真机。

## 改动范围

* GPIO 控制入口区分正常取消等待和真正的清理失败。即使收到 SIGTERM，
  电流归零、受电开关清理或读回失败仍返回失败。独立睡眠路径中的取消
  不能代替成功的资源释放确认。
* 综合 Latest 的 `np545.media=1` 自动选择 startup；显式
  `np545.chargestartup=1` / `--startup` 仍可用，旧入口继续原策略。
* 保留满电零目标等待、外部供电、95% 回差、两个连续合格样本再充，以及
  已有温度、电压、故障与读回检查。最高 1024 mA、原电压上限和看门狗不变。
* 睡眠恢复复用现有独立握手机制：确认本次进程、请求及零电流，释放资源后
  保留已核实的输入通路；唤醒后启动新进程。没有覆盖成参考包的普通停服方案。
  睡眠包保持可选，不自动启用，不解除已有睡眠屏蔽。
* 状态进程只信任本次审阅的文件集合。正常与独立睡眠控制服务必须恰有一个
  active；进程切换、过期证据或多个控制进程均不报告确定的外接电源状态。
  日志按服务、boot ID、invocation 隔离；sleep helper 另做哈希校验。
* `build-debian-battery.sh --power-only` 可只重打用户态包。
  状态包可通过 `--reuse-module` 复用已验证模块，严格检查模块及 C/H 源码
  哈希；未知模块拒绝打包。内核、DTB、EFI、分区和状态 ABI 不变。

实现第一阶段提交：`281cd74`。最终提交和载荷摘要记录在交付包的
`PROVENANCE.json`、`SHA256SUMS` 中。

## 包版本与目录

| 包（均为 `np545xla-` 前缀） | 候选 | 回退 |
| --- | --- | --- |
| charge-keepalive | 7.0.0-3，内容保持原样 | 7.0.0-3 |
| pd-hotplug | 7.0.0-11 | 7.0.0-9 |
| ic10-irq | 7.0.0-11 | 7.0.0-9 |
| irq-ack | 7.0.0-10 | 7.0.0-8 |
| gpiocharge | 7.0.0-8 | 7.0.0-6 |
| power-supply | 7.0.0-4 | 7.0.0-3 |
| charge-sleep，可选 | 7.0.0-2 | 默认基线不安装 |

继续依赖已安装的 `np545xla-battery-ro=7.0.0-5` 和 Python libgpiod 2。
依赖链使用精确版本，避免新旧控制文件混用。回退包来自此前已验收的完整
充电循环包和状态接口 v3；其文件哈希与 11 月 12 日真机留档一致。

交付归档为 `output/charge-maintenance-20261113/np545xla-charge-maintenance-20261113.tar.gz`：

* `candidate/`：六个正常使用候选包，含配套状态接口。
* `rollback/`：六个已验收回退包，含匹配旧控制代码的状态接口。
* `optional-sleep/`：独立睡眠候选，正常升级不安装此目录。
* `validation/`：测试摘要、包安装/回退记录及 QEMU 记录。
* 源码归档、补丁、来源信息和校验清单。

Previous Latest 共用用户态包，切换菜单不能代替包级回退。

## 离线验证

包内实际 Python 载荷与源码逐一比较后运行：keepalive 15、startup 29、GPIO 6、
IRQ ACK 5、充电循环 17、睡眠握手 26、状态接口 23，**共 121 项全部通过**。
新增联合测试使用真实策略产生的 refresh/full-sample 事件，确认充电、满电
等待及再充过程中，正常和睡眠服务的标准供电状态仍为在线、目标值正确。

`test-charge-maintenance-packages.py` 在一次性 chroot 中实际执行 dpkg：安装
六个旧包 → 升级六个候选 → 安装可选包 → 移除可选包 → 降级六个旧包。
依赖版本、候选/回退状态进程的哈希检查均通过，回退后的库、模块与服务文件
逐字节恢复。维护脚本在 chroot 内调用 depmod/systemctl 测试桩，不操作宿主服务。
包没有新增 enable/wants/requires 链接，也没有自动启动或解除睡眠屏蔽。

候选包解出的状态模块 SHA-256 为
`5f5a9986da4052f680ec5058ecc87b7d110cd4f3f814bda5d9bdef4e9f24b3b3`，
与旧模块一致。该实际载荷在无网络 ARM64 QEMU 中通过 **70 项 ABI 检查**，
以及非三星板型默认拒绝加载检查。损坏模块复用测试也被正确拒绝。

以上离线结果本身不代表真机充电或睡眠验收。后续正常候选的真机记录见文末。
原睡眠候选曾有无法唤醒记录，仍保留在独立测试范围内；本轮不会据此重新
开放默认睡眠。

## 重建

在 Debian 构建环境中使用新的输出目录：

```sh
bash src/build-debian-battery.sh --power-only output/maintenance-power
bash src/build-debian-power-supply.sh --reuse-module \
  /path/to/verified/np545_power_supply.ko output/maintenance-status
```

第二条只接受上述既有模块及匹配源码。改变状态模块源码或 ABI 后应使用原
`KERNEL_BUILD OUTPUT_DIR` 构建方式，并重新验证模块。

## 安装与回退手顺

以下为正常候选的安装与回退操作。先保存现场包版本、服务
启用状态与配置，确认仍为表中的正常基线，独立 sleep 服务/守卫未启用，
原充电器接 IC10、内核为 7.0.0。若现场已变更，先重新整理匹配的回退包。

从解压目录校验后，只安装正常候选目录：

```sh
sha256sum -c SHA256SUMS
sudo systemctl stop np545-power-supply.service np545-gpiocharge.service
sudo dpkg -i candidate/*.deb
sudo systemctl daemon-reload
sudo systemctl start np545-gpiocharge.service np545-power-supply.service
```

保留原睡眠屏蔽和服务启用状态。依次核对实际正电流与容量增长超过看门狗
周期、满电等待/再充、拔插后的 PD/电流与 UPower 状态；每个物理步骤分别确认。
正常候选验收后，才能另行安排 optional-sleep 的独立测试。

正常候选的包级回退：

```sh
sudo systemctl stop np545-power-supply.service np545-gpiocharge.service
sudo dpkg -i rollback/*.deb
sudo systemctl daemon-reload
sudo systemctl start np545-gpiocharge.service np545-power-supply.service
```

如果额外安装过 optional-sleep，回退前必须恢复其原有启用关系并移除该包，
否则它对 gpiocharge 新版本的精确依赖会阻止完整回退。离线已覆盖“安装但
未启用可选包”的移除与回退；实际睡眠验证时需单独记录启用关系和现场步骤。
回退后核验原控制代码、标准接口以及实际充电，不能仅凭服务 active 判定。

## 2026-11-13 正常候选真机验证

用户授权部署正常候选、验证持续充电及拔插恢复，并保持睡眠禁用。
真机为 Galaxy Book Go 5G、内核 7.0.0、既有 Latest 启动，USB 根 UUID 为
`aeb13805-ba45-4385-8a98-067b839ca579`。部署前的六包版本和受信任脚本哈希
与回退包相符。先保存已安装文件、包清单和服务状态，再停止状态进程与控制
服务，确认电流目标为 0 后安装六个正常包并恢复原服务。

没有安装 `optional-sleep/`，也没有改动内核、设备树、EFI、启动默认项或网络。
状态模块与旧版逐字节相同。`sleep`、`suspend`、`hibernate`、`hybrid-sleep`、
`suspend-then-hibernate` 五个 target 的持久 `/dev/null` 屏蔽一直保留。
正常控制保持 `enabled-runtime`，状态服务保持 `enabled`。

| 实测阶段 | 独立证据与结果 |
| --- | --- |
| 满电等待 | 121 个原生样本覆盖 603.4 秒，实际电流全部为 0，BQ 目标为 0；12 V / 3 A，UPower 外接电源在线 |
| 拔电、自然放电 | 152 个样本覆盖 759.2 秒，全部为负电流；降至 95%，目标保持 0，UPower 转为电池供电 |
| 从等待状态插回 | 首个 GPIO 接入事件后约 2.95 秒恢复标准供电在线，约 5.41 秒采到首个原生正电流，无人工重启服务 |
| 首次持续充电 | 84 个样本覆盖 417.2 秒，全部为正，范围 716–1075 mA；容量 4949→5037 mAh，增加 88 mAh |
| 充电中拔电 | 拔电前最后一个原生样本为 +644 mA；控制器读回目标 0，随后样本全部放电，UPower 转为电池供电 |
| 充电中插回并持续充电 | 恢复 12 V / 3 A、1024 mA 目标；62 个样本覆盖 306.8 秒，全部为正，范围 549–820 mA；容量 5037→5084 mAh，增加 47 mAh |

拔电时 IC10 返回 ENXIO，状态桥撤下未知的外接电源对象；这不是经有效读取
证明 `online=0`，也没有保留过期的 `online=1`。SBS 电池和 UPower 电池供电状态
持续可用。接回后标准电源对象重新注册，UPower 显示外接供电与充电中。

验收使用带 boot ID 和 BOOTTIME 的原生五秒采样，不以充电目标或桌面图标
代替实际电流。12 V / 3 A 是 PD 合约，非输入电流表实测。BQ 电压上限始终
保持部署前的 8760 mV、目标不超过 1024 mA，看门狗配置约 175 秒不变。
控制进程 PID 221081、invocation `a3932222528449828dad763115f38fc5`，状态进程
PID 221083、invocation `ca965878f8994bae8c8ca97aa4410179` 在各物理步骤中保持不变。
boot ID 为 `b57f7b85-cd8a-4827-8113-1470c8357cac`。
两段持续观察各自独立，中间包含主动拔电；不能将样本合并成一次不间断充电。
最终仍为 Charging、96%，UPower 外接供电在线。正常候选保留运行，未触发回退。

本轮没有重启，不代表新版开机流程验收；也没有验证睡眠、其他端口或其他
PD 档位或重新跑完充电至充满。95% 自动再充策略及两个连续合格样本门槛
保留并通过离线测试；
本轮通过拔电降电量再插回，不能替代“不拔电自然降到门槛后自动再充”的测试。

原离线归档保持原样。后续现场证据在
`output/charge-maintenance-20261113/device-proof/`，包括部署日志、升级前文件、
原生采样、控制/状态日志和逐阶段摘要；最终归档为同目录上层的
`device-validation-20261113.tar.gz`，附独立 SHA-256 清单。
结束前再次核对真机候选、回退与部署脚本清单全部匹配，状态模块哈希与上述
已验证旧模块相同。真机六个回退包和升级前备份位于
`/var/tmp/np545-charge-maintenance-20261113/`，可用已检查的脚本执行整套包级回退：

```sh
sudo python3 /var/tmp/np545-charge-maintenance-20261113/deploy.py rollback
```

该脚本在恢复匹配旧包后核对脚本/模块哈希、原服务启用关系和供电状态；
回退后的实际充电仍需观察。本轮未在真机上执行降级，包安装与回退闭环已在
离线 chroot 验证；切换 Previous Latest 菜单不能代替共享用户态包的降级。
