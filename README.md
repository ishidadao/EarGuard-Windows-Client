# EarGuard Windows Client

开源的 Windows 耳机实时声压级（`dB(A)`）估算、**WHO / NIOSH** 安全听力剂量统计与自托管云端同步桌面客户端。

> 配套自托管 Web 工作台仓库：**[EarGuard-Server](https://github.com/ishidadao/EarGuard-Server)**（Solid 2.0 + Node.js 原生 SQLite）

---

## 核心特性

- **零侵入只读电平采集（无卡顿、不抢声卡）**：基于 Windows 原生共享内存峰值接口 `IAudioMeterInformation`，不创建环回音频流、不加载 `PortAudio / WDM-KS`，对 `96 kHz / 192 kHz` 高解析音频实现 **100% 零卡顿与零睡眠唤醒冲突**。
- **USB 小尾巴硬件音量与增益只读同步（EPZ TP35 Pro / WalkPlay 方案）**：
  - 严格只读（`Report ID = 0x4B`, 方向字节 `0x80`）轮询 USB HID 控制接口，绝不写入任何设备寄存器；
  - 实时读取硬件独立音量衰减（`0x03 GLOBAL_GAIN`）与高低增益档位（`0x19 GAIN_MODE`），即使 Windows 系统音量固定 `100%` 也能精准跟踪机身实体音量键变化。
- **支持 Spotify 等播放器的 WASAPI 独占模式检测**：
  - 结合原生 WinRT 系统媒体传输控制（SMTC）与播放器独占状态识别，在 WASAPI 独占直通绕过系统混音器时自动切换为「曲库能量基准 + 实时硬件衰减」稳态估算。
- **对齐世卫组织 WHO / ITU-T H.870 与 NIOSH 听力标准**：
  - 内置入耳式耳塞 IEC 60318-4（711 耦合腔 DRP）转 **WHO 自由/扩散场等效 `dB(A)`** 修正（ISO 11904-2 默认 `-6.0 dB`，头戴式可设 `0 dB`）；
  - 实时统计 **NIOSH 日剂量（85 dB(A) / 8h）** 与 **WHO 周安全剂量（80 dB(A) / 40h，3 dB 交换率）**，纯视觉静音横幅预警，绝不向耳机发出提示音。
- **原生系统托盘驻留 & 开机静默自启 & 离线重试同步**：
  - 点击右上角关闭自动隐藏到系统托盘（`NIIF_NOSOUND` 无声通知），支持开机静默启动（`--minimized`）；
  - 可选开启自托管 **EarGuard-Server** 定时上报（默认每 30 秒，断网自动本地缓存队列补传）。

---

## 估算公式

$$\text{SPL}_{\text{DF},A} \approx S_{\text{dB/Vrms}} + 20\log_{10}(V_{\max}) + \text{dBFS}_A + \text{Vol}_{\text{Win}} + \text{Vol}_{\text{HW}} + \Delta_{\text{DRP}\to\text{DF}} + \Delta_{\text{calib}}$$

默认内置 **EPZ TP35 Pro + Tanchjim Kasier（16 Ω, 121 dB/Vrms）** 参数预设，可在「设置」窗口中自由切换任意耳放电压或耳机灵敏度（支持 `dB/Vrms` 与 `dB/mW` 自动换算）。

| TP35 Pro 输出档位 | 0 dBFS 满幅电压 $V_{\max}$ | 适用场景建议 |
| :--- | :---: | :--- |
| **3.5mm 单端 低增益** | `1.0 Vrms` | 高敏入耳式耳塞日常推荐 |
| **3.5mm 单端 高增益** | `2.0 Vrms` | 低电平录音曲目 |
| **4.4mm 平衡 低增益** | `2.0 Vrms` | 4.4mm 平衡线日常推荐 |
| **4.4mm 平衡 高增益** | `4.0 Vrms` | 仅限高阻头戴耳机，高敏耳塞切勿大音量使用 |

> **免责声明**：受耳塞套材质、佩戴气密性及频响曲线差异影响，软件估算值存在约 `±3 ~ 6 dB` 个体误差，仅作日常安全用耳参考，不能替代专业人工耳声学测量。

---

## 快速开始

### 1. 源码运行

环境要求：**Windows 10 / 11 + Python 3.11+**

```powershell
pip install -r requirements.txt
Copy-Item config.example.json config.json
python main.py
```

无界面命令行实时打印模式：
```powershell
python main.py --nogui
```

### 2. 打包为独立单文件 `EarGuard.exe`

```powershell
pip install pyinstaller
.\build_exe.bat
```
构建完成后将在项目根目录及 `dist/` 下生成无控制台黑框的独立可执行文件 `EarGuard.exe`。

### 3. 连接自托管 EarGuard-Server（可选）

1. 部署并启动 [EarGuard-Server](https://github.com/ishidadao/EarGuard-Server)；
2. 在 Web 工作台点击 **「桌面端接入配置」** 复制 **API URL**（如 `https://earguard.example.com/api/earguard/ingest`）与 **Bearer Token**；
3. 在 Windows 客户端点击 **「设置」** → 勾选「启用控制台云端上报」，填入 URL 与 Token 保存即可。

---

## 本地日志说明

运行期间自动在 `logs/` 目录生成 UTF-8 BOM 格式记录（Excel 可直接打开）：
- `logs/YYYY-MM-DD.csv`：有效聆听时段每秒明细（设备、系统音量、硬件音量、$\text{dBFS}_A$、1 秒 $L_{\text{eq}}$、峰值 $L_{\max}$、1 分钟 $L_{\text{eq}}$、累计剂量、档位）；
- `logs/summary.csv`：每日汇总统计表；
- `logs/state_today.json`：当日累计状态持久化快照（重启软件不丢失今日进度）。

---

## 单元测试

```powershell
pytest -q
```

## License

[MIT](./LICENSE)
