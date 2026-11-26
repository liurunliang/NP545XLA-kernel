# 日用控制服务下恢复普通挂起

2026-11-17，用户要求恢复睡眠。使用现有日用充电控制，只恢复
`sleep.target` 和 `suspend.target`。休眠、混合休眠、睡后休眠继续屏蔽。
实际模式仍是当前内核已有的 s2idle，不修改内核、DTB、EFI、网络或合盖策略。

## 现场先发现的低电量误判

本次启动 `ee6a6888-7987-4d8b-bbb3-4e2a0c3dc652`，电量 5%。旧候选进入
`fault-latched`，原因为 `battery alarm/status 0x0280`；短暂的固件充电随后
停止，目标回到 0。不能把控制进程 active 当作实际充电正常。

[SBS 1.1 BatteryStatus](https://www.sbs-forum.org/specs/sbdat110.pdf) 定义
`0x0200`/`0x0100` 为剩余容量/时间通知。日用策略修复为允许这两种主机通知
存在时按原有电流上限充电；温度、电压、过充、终止充电、通信错误等原有
限制仍在，低电量与满电同时出现的矛盾状态继续拒绝。

修复提交 `9969fbf`。`gpiocharge=7.0.0-11`，`power-supply=7.0.0-7`；其他
正常包不变。实际包载荷通过 55 项日用充电与 23 项状态回归，真实 ARM64
chroot 升级和降级通过。真机修复后目标 1024 mA，实际约 1074–1075 mA，
容量从 280 增至 314 mAh，电量从 5% 升到 6%。这是本轮短时恢复证据。

## 普通挂起的控制顺序

1. 原有 `np545-gpiocharge.service` 与 `sleep.target` 冲突，所以进入睡眠
   事务时先正常退出、归零并释放硬件资源。
2. 为 `systemd-suspend.service` 增加 `ExecStartPre`：独立核对受信任源码、
   日用模式、服务已成功退出、BQ 标识、零目标及已知电压配置。失败会阻止
   真正的挂起命令。这个检查自身不写充电寄存器。
3. 核验成功后记录当前启动与挂起 invocation 的一次性凭据。
4. 挂起返回或主挂起命令失败后，`ExecStopPost` 消费同一 invocation 的
   凭据，排队启动 `np545-daily-resume.service`。它在挂起服务和调用方
   `suspend.target` 事务均结束后
   再启动正常充电与状态服务，由日用控制器重新核验实时输入与电池。

把充电重启直接放在退出回调中会与 `sleep.target` 冲突，导致原挂起任务
被取消；真实 systemd 模拟事务测试发现并覆盖了这个顺序问题。
依据：[systemd 单元依赖](https://www.freedesktop.org/software/systemd/man/latest/systemd.unit.html)
及 [挂起服务](https://www.freedesktop.org/software/systemd/man/latest/systemd-suspend.service.html)。

本轮选择睡前停充、唤醒后恢复，不实现睡眠中持续充电。新的桥接脚本与
原 `charge_sleep.py --sleep` 试验相互独立，不安装旧可选睡眠包。

## 验证与使用边界

* 桥接脚本通过 12 项 ARM64 离线检查，覆盖异常退出、非零目标、无效来源、
  错误设备、过期/重复凭据及恢复请求失败。
* 在 ARM64 虚拟机用真实 systemd 运行三个独立事务：正常返回、准备拒绝、
   挂起主命令失败。通过完整 `suspend.target` 发起，使用模拟充电器和模拟
   挂起命令，没有执行真实睡眠。
* 真机部署使用独立 drop-in 和本地脚本，部署记录在
  `/var/lib/np545-sleep-restore/20261117/`。
* 恢复入口与实际唤醒成功是两项验收。此前有过无法唤醒，本轮不会替用户
  直接触发真实挂起；内屏、开盖、电源键、USB 和充电恢复仍需实际复测。

睡眠相关的新文件：

* `/usr/local/lib/np545xla/daily_suspend.py`
* `/etc/systemd/system/systemd-suspend.service.d/90-np545-daily-power.conf`
* `/etc/systemd/system/np545-daily-resume.service`

2026-11-17 用户取消此前保留回退的要求：移除重新屏蔽睡眠的
`disable-suspend.sh` 和旧包回退入口。当前三个运行文件继续工作；安装记录
用于诊断，不再提供自动或一键返回旧配置的功能。

## 本次真机配置结果

已完成不进入睡眠的真机检查：正常控制服务退出后 BQ 目标为零，桥接生成
本次 invocation 的凭据，恢复服务启动新的日用控制进程。随后 30 秒 7 个
独立样本全部为正电流，容量增长 9 mAh，电量到达 10%；标准输入保持在线。
它证明清醒状态下的停充和重新接管，不是实际唤醒验收。

`logind CanSuspend` 已为 `yes`，普通 sleep/suspend 两项 mask 已解除，
其余三项休眠相关 mask 保留；临时安装阻止器已退出。未重启、未改内核，
本次解除屏蔽的原始证据在
`output/sleep-restore-20261117/` 及设备备份目录中。

首次真实测试可在电量回升后，从桌面选择挂起，再手动开盖或短按电源键
唤醒。仍需核对画面、输入、Wi-Fi 和唤醒后的实际充电；以前偶发的无法唤醒
不因此次解除屏蔽而被视为已解决。

## 2026-11-18 普通 Latest 的原生电源键

在同一次普通 Latest 启动（`3a4a817d-6d0c-4675-9110-a6e180206c67`）中，
修复前已有两次正常返回的 s2idle，实际冻结约 67 分 16 秒和 15 小时 37 分。
第二次睡前满电，恢复时仅 3%，剩余容量从 5284 降到 163 mAh。采样只给出两端，
期间的供电状态与各设备耗电没有连续记录。

设备树提供 `qcom,pm8916-pon` 及其 `qcom,pm8941-pwrkey` 子节点。
USB 根文件系统遗漏了上游父驱动 `qcom-pon.ko`，使内核内置的按键驱动没有
可绑定的设备。本次在普通 Latest 安装 `np545xla-power-key`，并将同一包加入
Debian USB 根文件系统构建。父驱动按设备别名加载后，内核注册了
`pm8941_pwrkey`，设备的 `power/wakeup` 为 `enabled`。
按键驱动会在挂起时启用其唤醒 IRQ，还会参与关机和重启时的 PMIC 复位类型设置。
参见[上游按键驱动](https://github.com/torvalds/linux/blob/v7.0/drivers/input/misc/pm8941-pwrkey.c)。

ARM64 构建检查通过。QEMU 中以相同的 Latest Image 加载、注册并卸载包内模块。
独立重建 Debian ext4 根文件系统，通过 e2fsck，并从镜像读回软件包清单及 PON
别名。真机在原启动内完成加载，清醒短按捕获到 KEY_POWER 按下和松开，相隔
157 ms。

保持接电、开盖，从桌面电源菜单挂起。睡前及恢复后的采样按
`ΔCLOCK_BOOTTIME − ΔCLOCK_MONOTONIC` 计得实际冻结 97.608 秒。用户仅短按
一次电源键，确认亮屏及桌面可操作。按键 IRQ 222 的累计计数 2 → 4，睡眠成功
2 → 3，失败 0。背光恢复 PWM 256，USB xHCI 报告恢复时重新初始化，USB 根盘和
Wi-Fi 在恢复后可用。内核在退出约 5.2 秒后恢复 1024 mA 目标，随后的电池读数
为 +1071 mA，PD 为 15 V。此启动没有提供最后唤醒 IRQ 的 sysfs 属性，IRQ 增量
对应物理按键事件。M3 的历史黑屏原因仍待定位。

同一次开机继续验证合盖。睡前盖子关闭，开盖后自动亮屏，用户确认桌面可操作。
冻结 57.664 秒，成功计数 3 → 4，失败仍为 0。电源键 IRQ 总数保持 4，盖子
状态由关闭变为打开，开盖后再次读到 15 V、实际充电 +1072 mA。两次短测覆盖
常用唤醒方式，长期睡眠耗电及此前偶发黑屏仍需独立验证。

本轮构建、清醒按键事件及真机前后快照在 `output/sleep-base-20261118/`。
