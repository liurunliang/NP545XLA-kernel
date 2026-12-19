# NP545XLA 内置摄像头（按需供电、FFmpeg MJPEG 修复与 PipeWire / WebRTC 视频通话栈）

2026-12-16 完整日用升级（`np545xla-camera 7.0.0-4`，零内核 `Image` 重编）：在内置 UFS 独立启动入口 **Debian 13 - Latest (Samsung, Internal UFS)** 上，彻底移除开机常高 `GPIO166` `gpio-hog`，改由平台驱动 `np545_camera_power.ko` 实施引用计数按需供电（闲置 **0 mW**，每次 `s2idle` 与插电睡眠充电唤醒周期均实现 **零** `usb 1-2` `reset-resume`）；同步在树外 `uvcvideo.ko` 中实现 Chicony `04f2:b72f` 截断 MJPEG `APP1` 头的内核态原地修复（FFmpeg 7.1 `-err_detect explode` 零报错），并以常驻轻量 PipeWire `Video/Source` 守护进程（`np545xla-camera-pw`）+ WirePlumber 去重 + ARM64 `np545xla-pw-v4l2` 预加载垫片完成 `xdg-desktop-portal`、GStreamer `pipewiresrc`、Chromium 156 与 Firefox ESR 153 全双工 720p 音视频 WebRTC 会议验收。

## 2026-12-16 架构与关键修复（`7.0.0-4`）

1. **DTB 增量去 Hog 与按需供电节点（零内核 `Image` 重编）**
   - `dts/sc8180xp-samsung-np545xla.dts` 与增量补丁脚本 `src/patch-camera-power-dtb.py` 删除 `/soc@0/pinctrl@3100000/camera-enable-hog`，新增根级 `/camera-power`（`compatible = "samsung,np545xla-camera-power"`，`enable-gpios = <&tlmm 166 GPIO_ACTIVE_HIGH>`，`pinctrl-0 = <&cam_en_default>`，`bias-pull-down`）。
   - 保持 `Image-1e11af108e4c40edf1f485200995917da83dfbdc8954ca0bddd6159732f260ab` 字节不变，并将旧 UFS DTB 备份于 `/boot/previous-ufs.dtb`、旧引导备份于 ESP `/EFI/BOOT/BOOTAA64.EFI.pre-cam-power-8e40e589f174402b` 以便一键回退。
2. **内核按需供电驱动 `np545_camera_power.ko`**
   - 源码：`src/debian-camera/np545_camera_power_core.h`、`src/debian-camera/np545_camera_power.c`。
   - 提供 `/dev/np545-camera-power` 每 FD 引用计数租约接口（写入 `acquire` / `release`，进程异常退出或关闭 FD 自动回收租约；udev 规则 `60-np545xla-camera-power.rules` 授予 `uaccess` 座席免 root 访问）与 sysfs 策略控制（`policy` 默认 `on-demand`，可选 `always-on` / `off`；`off_delay_ms` 默认 `3000` ms 滞后防抖；`powered`、`active_leases`、`power_on_count`、`power_off_count`、`on_ms`）。
   - 注册 `PM_SUSPEND_PREPARE` 通知链，在 `s2idle` 冻结前冲刷待执行的空闲断电延时，确保进出睡眠及插电 `np545_charger` RTC 睡眠维护周期时 `GPIO166` 始终为低、`usb 1-2` 零 `reset-resume`。
3. **树外 `uvcvideo.ko` MJPEG `APP1` 内核态修复**
   - 源码：`src/debian-camera/np545_uvc_mjpeg_fix.h`（由 `src/build-camera-drivers.sh` 注入至独立副本 `uvc_queue.c`，不修改上游内核树）。
   - Chicony `04f2:b72f` 固件在每帧 MJPEG 偏移 `613` 处输出截断的 `APP1` 段（`FF E1 00 04 00 00`，长度 4 < Exif 最小 6 字节），导致 Debian 13 FFmpeg 7.1 报 `unable to decode APP fields`。
   - 在 `uvc_queue_buffer_complete()` 中仅针对 `V4L2_BUF_TYPE_VIDEO_CAPTURE`、`V4L2_PIX_FMT_MJPEG` 且 VID/PID 为 `04f2:b72f` 的帧将截断 `APPn` 原地改写为标准 JPEG 注释段 `COM`（`FF FE 00 04 00 00`），运行时可通过 `/sys/module/uvcvideo/parameters/np545_fix_mjpeg_app`（默认 `Y`）动态开关 A/B 对照。
4. **常驻按需 PipeWire `Video/Source` 与浏览器 WebRTC 栈**
   - `np545xla-camera-pw`（`src/debian-camera/np545xla_camera_pw.c`，由 `src/build-camera-pw.sh` 密闭编译）：以 systemd 用户服务 `np545xla-camera-pw.service`（`ConditionUser=!lightdm`、`WantedBy=pipewire.service`）常驻运行，闲置内存约 **1.3 MiB**、**0 mW**；对外暴露持久 `Video/Source` 节点 `np545xla_internal_camera`（`Built-in 720p HD Camera`，`media.role=Camera`，使 `org.freedesktop.portal.Camera.IsCameraPresent == true` 始终成立），并按 `libwebrtc` 的 `PipeWireNode::ParseFormat` 要求为 `I420` / `YUY2` 分别发布 `SPA_CHOICE_None` 的 `EnumFormat` Pod（共 12 个）及十进制 VID/PID（`1266`/`46895` → `04f2:b72f`）。
   - 仅在 PipeWire 客户端进入 `STREAMING` 时才向 `/dev/np545-camera-power` 申请租约、等待 `04f2:b72f` 枚举并启动 V4L2 MMAP MJPEG 采集与 `libturbojpeg` SIMD 4:2:2→I420/YUY2 解码；客户端停流后释放租约，经 3 s 滞后自动断开 `GPIO166`。
   - WirePlumber 规则 `51-np545xla-camera.conf` 抑制原始热插拔 V4L2 节点，保证推流期间桌面与浏览器始终只看到单一 `Video/Source`。
   - 系统级默认配置：`/etc/chromium.d/np545xla-camera`（`--enable-features=WebRtcPipeWireCamera,WebRtcPipeWireCapturer`）与 `/etc/firefox-esr/np545xla-camera.js`（`pref("media.webrtc.camera.allow-pipewire", true);`）。
   - **传统 V4L2 与 ARM64 `pw-v4l2` 兼容**：
     - `np545xla-camera-ctl run -- <cmd...>` 为原生 V4L2 工具（如 `v4l2-ctl`、`ffmpeg -f v4l2`）自动申请按需供电租约并在退出后自动断电。
     - `np545xla-pw-v4l2` 预加载 `/usr/lib/np545xla-camera/libnp545_pw_v4l2_fix.so`（`src/debian-camera/np545_pw_v4l2_preload.c`），以线程局部重入深度保护绕过 Debian 13 ARM64 上游 `pipewire-v4l2 1.4.2-1` 的 `open64()/close() -> pthread_once() -> pw_init() -> open64("/proc/cpuinfo")/close()` 递归自死锁，使未上电（`/dev/video0` 不存在）时即可直接通过 PipeWire 虚拟 `/dev/video0` 完成 `VIDIOC_QUERYCAP` 与按需拉流。

## 2026-12-16 构建、部署与日常命令

```sh
# 1. 主机单元测试（DTB 补丁、供电状态机、MJPEG APP1 修复）
python3 src/test-camera-power-dtb.py
python3 src/test-camera-power-mock.py
python3 src/test-uvc-mjpeg-fix.py

# 2. 增量生成去 hog + /camera-power UFS DTB 与 ESP 引导
python3 src/patch-camera-power-dtb.py <prev-ufs.dtb> output/camera-power-20261216/ufs-cam-power.dtb
python3 src/build-ufs-esp.py ...

# 3. 在打包机 liurunliang@10.86.106.202 的 Debian 13 arm64 容器/chroot 环境打包 np545xla-camera 7.0.0-4（不修改基准内核树与 Image）
bash src/build-camera-drivers.sh \
  /var/tmp/np545-audio-build/linux-7.0 \
  /var/tmp/np545-1e11-kernel/obj \
  /var/tmp/np545-1e11-kernel \
  output/camera-power-20261216

# 4. 目标机安装与常用命令
sudo dpkg -i ./np545xla-camera_7.0.0-4_arm64.deb
np545xla-camera-ctl status --json
np545xla-camera-stack-probe
np545xla-camera-ctl run -- v4l2-ctl --list-devices
np545xla-camera-ctl run -- ffmpeg -err_detect explode -f v4l2 -input_format mjpeg -video_size 1280x720 -framerate 30 -i /dev/video0 -frames:v 300 -f null -
np545xla-pw-v4l2 ffmpeg -f v4l2 -video_size 1280x720 -i /dev/video0 -frames:v 30 -f null -
```

## 2026-12-16 工件指纹与三星真机验收（`Boot ID: 978fd9cb-f1e7-447d-a44b-1cec616022ea`）

| 工件 | SHA-256 |
| --- | --- |
| `ufs-cam-power.dtb`（`/boot/ufs-91c07398….dtb`） | `91c073987be8e38c97f6826d7fbc10b15ffb67a5fe7d2e0728a652f861342cd6` |
| UFS ESP `BOOTAA64.EFI` | `383e4116108fdb231c1633cd50a974f3c3324597caf6d7018103ef0a4f93f227` |
| `np545xla-camera_7.0.0-4_arm64.deb` | `5b2445e26a9203d73d44b0bcdd7c2492702d01eaab312bbc7a5f7f6fd37e3e4e` |

真机验收记录保存于本地 `output/camera-power-20261216/check-{a..f}-*.log`：

| 检查项 | 真机实测结果 |
| --- | --- |
| **A. 冷启闲置与权限** | `camera-enable-hog` 已移除，`/camera-power` 绑定 `GPIO166`；开机闲置 `policy=on-demand`、`powered=0`、`lsusb` 无 `04f2:b72f`（0 mW）；`np545xla-camera-pw` 常驻 RSS ~1.3 MiB，LightDM 零启动；KDE 登录后普通用户 `uaccess` 可读写 `/dev/np545-camera-power`，`org.freedesktop.portal.Camera.IsCameraPresent == (<true>,)`。 |
| **B. `s2idle` 与插电睡眠充电** | 电池 10 s `rtcwake -m mem`（`success 0->1, fail 0`）及 15 V PD 插电 `np545_charger` RTC 睡眠充电周期（`success 1->2, fail 0`，`full-wait input=15000 mV error=0`）：全程 `powered=0`，`dmesg` **0 次** `usb 1-2` `reset-resume`。 |
| **C. FFmpeg 7.1 MJPEG 与按需启停** | `np545_fix_mjpeg_app=Y` 下 `ffmpeg 7.1.6 -err_detect explode` 1280×720@30fps 300 帧 MJPEG 退出码 0、**0 条** `unable to decode APP fields` 报错；实时切 `N` 立即复现 5/5 帧报错，切回 `Y` 恢复。`np545xla-camera-test --seconds 30` 稳态 900 帧、**30.42 fps**、最大帧间隔 51.32 ms、0 序号跳变；冷上电到 `uvcvideo` 就绪 **380 ms**，断电退枚举 **44 ms**，停流 3 s 后自动归零 `powered=0`。 |
| **D. PipeWire & `pw-v4l2`** | `pipewiresrc` 150 帧 1280×720@30fps I420 实测 **30.03 fps**（124 帧实景，亮度标准差 `65.91`，`error=null`），推流中 `powered=1` 且 `wpctl status` 仅见单一 `Video/Source`，停流 4.5 s 后 `powered=0`。`np545xla-pw-v4l2` 在 `powered=0` 下无死锁完成 `VIDIOC_QUERYCAP`（`driver='PipeWire'`，`card='Built-in 720p HD Camera'`）与 `ffmpeg -f v4l2` 30 帧 720p 采集并自动断电；`np545xla-camera-ctl run -- v4l2-ctl --list-devices` 正常枚举并自动断电。 |
| **E. 浏览器 WebRTC 音视频双工会议回环** | **Chromium 156**（自动加载 `/etc/chromium.d/np545xla-camera`）：识别 `Built-in 720p HD Camera (04f2:b72f)`，本地 `1280×720@30fps`，远端 WebRTC 解码 192 帧（`30 fps`，`libvpx`，`<canvas>` 亮度均值 73.27 / 标准差 72.58）+ 内置双麦音频 321 包（297,600 samples）；**Firefox ESR 153**（自动加载 `/etc/firefox-esr/np545xla-camera.js`）：识别 `Built-in 720p HD Camera` + `Built-in Audio Internal Dual Digital Microphone`，本地 `1280×720@30fps`，远端解码 167 帧（亮度均值 66.91 / 标准差 73.41）+ 音频 313 包（300,480 samples）。两者通话中均自动上电 `powered=1`，挂断退出 5 s 后自动归零 `powered=0`。 |
| **F. 全子系统共存** | `UFS_LUN_COUNT=6 RO_VIOLATIONS=0`（0 UFS/PHY/DL/UIC 错误）、内建音频 4 路 PCM（0 `q6afe` 错误）、蓝牙 `hci0`（`8C:B0:E9:3A:A8:C0`）、Wi-Fi `wlp1s0`、MicroSD `mmcblk0`、背光 `np545_backlight`、电池/充放电全部正常共存。 |

---

## 历史记录：2026-11-06 独立摄像头试验阶段

2026-11-09 后续整合：蓝牙与摄像头已同时启用于默认 Latest，合盖恢复和普通默认启动均已验收，旧 Latest 保留作回退（见[综合日用入口](debian-latest-media.md)）；2026-12-10 默认 **Latest (Samsung)** 进一步整合双 USB-C 内核充电、睡眠维护与充电灯（见[内核充电与 Latest 晋升](kernel-charging.md)）。以下保留此前独立试验阶段的说明。

要单独复测摄像头，在三星的 GRUB 菜单中选择 **Debian 13 - Camera 720p test (Samsung)**。下方 11 月 6 日记录中的默认 Adreno 是当时的菜单状态。

摄像头入口共用原 Lid edge 内核、Adreno 驱动和 USB 根分区。它的专用设备树让 GPIO166 在该次启动期间保持高电平，符合三星固件给内置 USB 摄像头上电的行为。启动服务只加载 UVC 驱动，开始采集需要显式运行测试工具。[三星供电引脚](dump/NP545XLA-hw-dump/redisasm/dsdt.dsl#L87800) · [USB 供电方法](dump/NP545XLA-hw-dump/redisasm/dsdt.dsl#L95692)

## 采集

从测试项启动后执行：

```sh
systemctl status np545xla-camera.service
np545xla-camera-test --seconds 60
```

工具只选 USB ID 为 `04f2:b72f`、报告原生 1280×720 的视频采集节点。优先选 MJPEG，其次选 YUYV，按设备公布的帧率打开。GStreamer 用 jpegdec 解码 MJPEG，检查实际输出分辨率、帧长、时间戳和驱动提供的序号，随即丢弃画面，仅输出统计数字。开流后的首帧与第二帧之间的间隔和缺失序号单独报告，要求两秒内开始连续输出。其后通过条件为解码帧数达到目标、没有解码警告、错误或序号跳变、平均帧率达到标称值的 95%，且最大相邻帧间隔不超过 2.5 个标称帧周期。可重复运行以验证流关闭后的重新打开。

从 SSH 验证时可用 sudo 运行采集测试；本地图形登录用户使用当前座席的摄像头权限。

## 构建与安装

在项目现有 ARM64 Debian 构建机上，用与 U 盘 Linux 7.0.0 匹配的源码和输出构建：

```sh
work=/var/tmp/np545xla-diag
src/build-camera-drivers.sh "$work/linux-7.0" "$work/obj" "$work/artifacts" output/camera
src/build-camera-boot.sh output/debian-final/manifest.txt output/daily/lid-edge/boot-esp output/camera/boot
```

将构建出的软件包、整个 `boot` 目录、原 U 盘的 `manifest.txt` 和本版本的 `install-daily-boot.sh` 放入三星 USB Debian 上的同一目录。在三星执行：

```sh
sudo apt-get install --no-install-recommends ./np545xla-camera_7.0.0-3_arm64.deb
sudo systemctl daemon-reload
sudo bash install-daily-boot.sh --camera boot manifest.txt
```

安装器校验根分区 UUID、USB 总线和当前启动器指纹，保留旧启动器为同一 EFI 分区上的 `EFI/BOOT/BOOTAA64.EFI.pre-camera`，最后才发布带新菜单的启动器。再次启动时可以直接选原日用入口。摄像头模块保存在独立目录；测试项通过内核参数请求加载它们。EFI 内的可选单次选择使用 `boot/np545-camera.env` 中的 `np545_camera_once=1`，GRUB 在交给测试项前清零，下次自动选原默认项。

## 2026-11-06 三星真机结果

三星从现有 SanDisk 上的新增入口启动 Linux 7.0.0，启动 ID 为 `c21ee3e1-caad-4d70-8fa2-790191a6cf0b`，根分区 UUID 为 `aeb13805-ba45-4385-8a98-067b839ca579`。内核参数含 `np545.camera=1`。GPIO166 被摄像头试验节点占用。USB 以 480 Mb/s 枚举出 Chicony `04f2:b72f`，上游 UVC 1.00 驱动建立了图像节点 `/dev/video0`。此前的正常启动中未枚举该设备。摄像头公布的 1280×720 模式为 MJPEG 30/15 fps、YUYV 10 fps。

以下三轮均为 MJPEG，每一轮重新打开设备，逐帧解码为 1280×720 I420。窗口从第二个成功解码的帧起算。整个测试过程只记录统计。

| 轮次 | 稳定阶段解码帧数 | 首末帧跨度 | 实测帧率 | 最大帧间隔 | 连续阶段序号跳变 |
|---|---:|---:|---:|---:|---:|
| 1 | 1,800 | 59.526 秒 | 30.22 fps | 36.98 毫秒 | 0 |
| 2 | 1,800 | 59.527 秒 | 30.22 fps | 37.07 毫秒 | 0 |
| 3 | 5,400 | 178.653 秒 | 30.22 fps | 38.22 毫秒 | 0 |

三轮每次开流最初均少一个序号，首帧到第二帧分别相隔 395.09、396.00 和 395.18 毫秒。两次额外的 900 帧诊断均记录到启动序号从 0 直接到 2，随后连续；其中一次暂时关闭了动态帧率，测完恢复原设置。正式采集时间窗 05:34:25–05:39:40 UTC 的内核日志没有新增消息。

Debian 的 FFmpeg 7.1 在读取这台相机的 MJPEG 时反复报告 JPEG APP 字段解析错误，因此 MJPEG 验收使用 GStreamer 的 jpegdec。另用 FFmpeg 检查原始 YUYV 模式，600 帧均解码为 1280×720，帧长正确，600 个像素哈希各不相同；该轮最大帧间隔约 700 毫秒。构建机上的试验记录位于 `output/camera/physical-boot.txt`、`physical-capture-v3.txt`、`timing-diagnostic.txt`、`exposure-diagnostic.txt`、`yuyv-60s.txt` 和 `capture-kernel-window.txt`（均在同一目录）。

采集后，U 盘 EFI 分区只读检查得到 `np545_camera_once=0`。正常重启后，三星自动进入原 Adreno 日用入口，启动 ID 为 `b8ab138f-2730-4a44-bd19-9785d37f3094`。实测根分区 UUID 一致，`np545.daily=1`、`separate_gpu_kms=N`，内屏已连接并启用，LightDM 活动，摄像头试验服务和 UVC 模块均未加载。[日用启动记录](usb-daily.md)
