# ST133 / InGaAs 迁移到 Windows 11 x64

适用于把**已验证的同一台 ST133 控制器和 InGaAs 探测器**搬到另一台 Intel/AMD Windows 11 电脑。不是通用 ST133 驱动：原生助手仍会核对控制器及探测器 EEPROM，身份不符会停止。PIXIS/A026 不属于本流程。

交付分为两部分：

- GitHub：SpectralSweep 源码、原生助手改动、安装工具和 SHA-256 清单。
- 私下复制：`ST133-InGaAs-Win11-x64-v6.zip`，包含 44 个经过校验的助手、厂商 x86 DLL、数据文件及私有运行库。不要上传这个 ZIP 到公开仓库。

内核驱动使用 Windows 自带的 `winusb.inf` / `WinUSB.sys`。无需复制本机 System32、DriverStore 或整套 WinSpec 安装目录，也不需要安装 XP 或运行 WinSpec GUI。64 位 Python 通过独立的 32 位助手使用这些 DLL。

## 1. 准备软件

安装 Git 和 **Python 3.13 x64**，使用短的英文路径。以下 PowerShell 命令均在仓库根目录运行；不要把 ZIP 放到运行库内部。

```powershell
git clone https://github.com/ylylyl98/SpectralSweep-pyside6.git C:\SpectralSweep
Set-Location C:\SpectralSweep
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m tools.winspec.migrate_winusb install --zip C:\Transfer\ST133-InGaAs-Win11-x64-v6.zip
```

安装工具逐项核对仓库清单，拒绝损坏、重复、多余或越界条目。验证后才发布到 `.runtime/winusb-ingaas/runtime-v6-portable`。已有运行库不会被覆盖；此步骤不打开相机。安装失败时，独立的 `runtime-staging-*` 目录可能保留供检查，不能作为运行库使用。

## 2. 在新电脑选择 WinUSB

接通 ST133 电源和 USB；如果运行 VMware，先让宿主 Windows 持有 ST133。关闭会占用该 ST133 的采集会话。

```powershell
.\.venv\Scripts\python.exe -m tools.winspec.migrate_winusb devices
```

记下输出的完整 `InstanceId`，例如 `USB\VID_0BD7&PID_A010\...`。不同电脑或 USB 插口可能不同，**不要复制旧电脑的地址**。如有多台 A010，按设备管理器的设备实例路径确认实际搬来的这一台。

在设备管理器中，核对这一项的硬件 ID 包含 `VID_0BD7&PID_A010`。如果已经使用 WinUSB，可跳过驱动选择。否则对**这一项**选择：更新驱动程序 → 浏览我的电脑 → 让我从可用驱动列表中选取 → 通用串行总线设备 → WinUsb Device。名称可能随系统语言变化；找不到该项时停止并记录设备状态，不要改动 PIXIS，也不要禁用驱动签名。

这是微软提供的手动安装路径，参见 [WinUSB installation](https://learn.microsoft.com/en-us/windows-hardware/drivers/usbcon/winusb-installation)。工具不自动替换 PnP 驱动。

## 3. 登记接口并绑定本机地址

仅下面的 `register-interface` 需要**管理员 PowerShell**。进入同一个仓库，替换示例地址：

```powershell
Set-Location C:\SpectralSweep
$st133Instance = 'USB\VID_0BD7&PID_A010\把这里替换为 devices 的实际后缀'
.\.venv\Scripts\python.exe -m tools.winspec.migrate_winusb register-interface --instance $st133Instance
```

该命令确认指定设备已使用 WinUSB，并只在其 `Device Parameters` 中添加专用接口 GUID `{42D96BC8-048E-4A31-BD2E-16903596F637}`。原有 GUID 会保留，修改前的值写入 `.runtime/winusb-ingaas/interface-backup-*.json`。检测到正在运行的助手或未解决的采集所有权时拒绝修改。

按工具提示将 **ST133 的 USB 拔插一次，插回同一个口**。随后回到普通 PowerShell，再设置 `$st133Instance`，执行：

```powershell
$st133Instance = 'USB\VID_0BD7&PID_A010\把这里替换为 devices 的实际后缀'
.\.venv\Scripts\python.exe -m tools.winspec.migrate_winusb bind --instance $st133Instance
.\.venv\Scripts\python.exe -m tools.winspec.migrate_winusb check
```

`bind` 保存本机 `.runtime/winusb-ingaas/device-binding.json`，其中包含精确设备地址和便携版清单哈希。它不上传到 Git。助手启动时会回报选定地址，桥接层核对后才发送采集请求。错误绑定不会自动回退到另一台相机。

`check` 仅检查文件、绑定和 Windows PnP/接口登记状态，**不代表实机采集已通过**。实际接口是否可打开、设备 EEPROM 是否符合，仍由下面的采集测试确认。

换 USB 插口后先重新运行 `devices`。如果地址改变，停止采集并正常断开，将旧 `device-binding.json` 移为一个新的备份文件名，确认原位置已没有该文件，再按新地址登记、绑定。工具不会覆盖不同的已有绑定。不要在测量中改绑定或删除 `active.json`。

## 4. 先做三帧探测器测试

无需遮光，也不需要连接 LightField。测试只控制 ST133，不控制光路、波长、制冷或温度设定。输出目录必须是新目录：

```powershell
.\.venv\Scripts\python.exe -m tools.winspec.migrate_winusb capture --frames 3 --exposure-ms 100 --output C:\SpectralSweep-tests\first-three
```

逐帧保存 CSV、原始计数和元数据，确认保存后登记缓存回收资格，最后正常关闭助手。成功会生成 `result.json`，包含三帧记录及 `normal_close_verified: true`。任何帧或关闭阶段失败都会返回错误，不自动重试或杀进程。保留错误输出、测试目录和 `.runtime/winusb-ingaas` 的诊断记录。

像素为零并不能单独证明驱动或 CCD 有问题。这个测试验证迁移后的通信、回执、保存与正常关闭；不验证温度、光学响应、波长标定或绝对无错帧。

## 5. 接入 SpectralSweep

```powershell
.\.venv\Scripts\python.exe main.py
```

目前应用中的 InGaAs 配置仍需要 **LightField 管理光谱仪和输出光路**。新电脑若要使用完整界面，需要另行安装该设备匹配的 LightField/光谱仪软件，并创建正确的实验配置；这些不在相机迁移 ZIP 中。

**MFF101 翻转镜是可选设备**，新配置默认关闭其自动光路切换。没有 MFF101 的电脑无需连接翻转镜或安装其驱动；若沿用了已启用自动切换的旧配置，在 **Settings > Instruments > MFF101 light paths** 取消勾选 **Use MFF101 automatic routing on this PC**，再点击 **Save config to disk**。这不会关闭 LightField 对光谱仪输出光路的管理。

选择 InGaAs + LightField 配置，将 **InGaAs acquisition** 改成 **Local WinUSB — 1D acquisition (experimental)**，再连接设备。本机 WinUSB 采集 InGaAs 探测器数据，LightField 控制光谱仪的中心波长、光栅和输出光路。在 Spectrum 中设定曝光与累积并使用 Acquire 1D / Save current。单探测器扫参可逐点采谱。设备和路径按本机配置。

本机选择的运行版本决定单帧曝光范围。v6 和 v7 支持整数 10–1000 ms，v8 支持整数 **10–5000 ms**。三个版本均可设置 1–100 次软件累积，保留每张 512 × 1 原始帧。曝光设为 `5000 ms`、累积设为 `1` 时，v8 请求一次 5 秒曝光，控制器计时器量化为 4992 ms，返回一张原始谱。曝光时间改变时程序会关闭旧会话，重新初始化并回读新设定。

已有绑定的电脑可用 `install --version v8 --zip <本机包路径>` 安装经哈希校验的运行文件，再用 `use-runtime v8` 为同一台 ST133 选择新版本。首次登记时可直接用 `bind --version v8 --instance <本机设备地址>`。`check` 会显示当前版本和曝光范围。温度读取与采集共用这一个绑定。

连接本地探测器后可在 WinSpec InGaAs 波长标定页面保存校准。校准与当前探测器及光学配置匹配时，在覆盖范围内使用 nm。固定标定适用于通过验证的中心波长和拟合像素范围，宽范围标定适用于经独立验证的中心波长区间及像素范围。当前设置无匹配校准时，数据横轴使用探测器像素 1–512。XP 标定记录保留原探测器标识。

## 维护与复原

这台电脑使用的 v9 同时支持单帧长曝光、两档增益和温度读取。私有迁移包为
`ST133-InGaAs-Win11-x64-v9-microseconds.zip`。已有本机绑定时执行
`install --version v9 --zip <本机包路径>`，再执行 `use-runtime v9` 和 `check`。
首次登记可使用 `bind --version v9 --instance <本机设备地址>`。

v9 接受 0.020 至 4,294,967.295 ms 的单帧曝光请求，输入步长为 0.001 ms。
控制器会量化积分时间，谱图详情和原始数据元数据会保留实际写入的计时值。
在 **Settings → Instruments → InGaAs gain** 选择 **Low (X1)** 或
**High (GAMMA)**，可供后续手动采集和逐点扫描使用。原机默认使用 High。

v10 在 v9 的基础上增加两项行为，曝光范围、增益和温度读取不变：

- 每次原生会话初始化后写入一次固定的 −100 °C 制冷目标（寄存器 0x46 ← 150），与原厂 WinSpec 的做法一致。v7–v9 从不写入，控制器通电后停在接近 −25 °C 的默认目标。控制器不能回读目标，界面显示的是本次会话写入的值。
- 每次曝光前先读一次控制器温度（同一会话内通过的读数 20 秒内复用）。探测器不在目标温度时拒绝曝光，并提示 `Detector is not cold: ...`；单次采谱、连续采谱和扫描的每个点都适用。只有写入目标的运行库（v10）受此限制，v7–v9 仍不检查、不验证。

私有迁移包为 `ST133-InGaAs-Win11-x64-v10-setpoint.zip`。已有本机绑定时执行
`install --version v10 --zip <本机包路径>`，再执行 `use-runtime v10` 和 `check`；
首次登记可使用 `bind --version v10 --instance <本机设备地址>`。重新打包用
`bundle --version v10`，文件哈希必须与 `app/devices/winusb_setpoint_runtime.json`
一致。放行规则、`monitor_only` 策略、每帧温度记录、断帧自动恢复和变暖通知见
[local-winusb-ingaas.md](local-winusb-ingaas.md)。温度绝对精度没有独立参考；2026-12-03
的实机检查只覆盖目标写入和降温开始阶段。

本机旧 v5 安装没有绑定文件时仍使用原先的 v5；安装 ZIP 不会切换现有会话。要复原现有电脑，先正常断开，保留便携绑定的副本，再移出该绑定文件，旧运行库仍在。只有原先验证过 v5 的原电脑适用这个回退方法，新电脑不能靠删除绑定使用旧地址。

私下转移 v9 时，可用 `python -m tools.winspec.migrate_winusb bundle --version v9 --source <已验证的运行库> --zip <新的本地ZIP>` 重新打包。文件哈希必须与仓库中的 `app/devices/winusb_microsecond_runtime.json` 一致。

重建 v9 可用 `python tools/winspec/build_persistent_winusb.py --portable --temperature --microsecond-exposure --baseline-root <usb_compat目录> --output <新目录> --cc <编译器路径>`。重建 v10 在同一命令后加 `--temperature-setpoint`（必须与 `--microsecond-exposure` 同用），输出为 `runtime-v10-setpoint`。构建需要冻结的私有 `usb_compat` 基线、厂商运行库和匹配的编译器，以及运行构建的 Python 环境中的 `pefile` 包。普通安装可直接使用已验证的迁移包。变更原生代码后，重新构建和测试，再审查并更新清单。

在作者的这台电脑上，固定版本的 `tcc` 编译器副本位于 `.runtime\build-tools\tcc\tcc.exe`（`--cc` 可指向它）。`.runtime` 不进入 Git，新电脑需要自行准备匹配的编译器。离线集成测试（环境变量 `SPECTRALSWEEP_WINUSB_OFFLINE_RUNTIME`）不能在应用已连接 InGaAs 时运行：助手持有单实例互斥量，第二个助手启动即退出。先断开探测器再测。

v10 在探测器已锁定时也读取 ADC，让标签显示锁定时的读数。该改动已通过离线测试并于 2026-12-03 安装到本机；安装时探测器仍在降温（−74.0 °C，未锁定），锁定状态下的实机读数尚未观察到，首次锁定后请对照 −100 °C 目标确认。

## 本次便携包验证（2026-10-14）

- 原生构建完成：新电脑地址选择器通过 1,408 项检查；模拟传输完成 1,000 帧，并覆盖错误退出、EOF、日志轮转和曝光读回。模拟测试没有打开物理 USB。
- 发布源码副本：相机、迁移、缓存、保存及 Spectrum 相关测试 240 项通过，22 项因需要另行提供原生模拟运行库等条件跳过；原生曝光/会话另测 33 项通过，日志轮转另测 8 项通过。
- 使用最终 ZIP 安装到独立目录，在原电脑的同一 ST133 上采集三帧 100 ms，验证导出、保存确认和正常关闭。原 v5 安装、驱动、PIXIS 及已有测量进程保持不变。
- 尚未在第二台电脑验证；通信成功不等于温度或光学帧新鲜度已经验证。实测数据和完整诊断日志保留本机，公开测试使用合成数据。
- 补充检查覆盖 Git 的 LF/CRLF 差异：清单按规范化 JSON 内容计算身份，运行库文件仍逐字节校验 SHA-256。相关绑定与迁移测试 24 项通过。
- 另一个 WinSpec/LightField 回归组 118 项通过，1 项旧的 20 ms 超时提示测试出现计时敏感失败；在未修改的原版提交 `6861771` 上也复现同一失败。本次没有改动该 LightField 超时实现，不能将此回归组报告为全通过。
