<div align="center">

# ⚡ BenchFlow ATE

**简体中文** · [English](README_EN.md)

**不画一块 PCB、不装几百 MB VISA 运行库 —— 用现货工业模块 10 分钟搭出一套现代化自动化测试台**

*Lightweight, Configuration-Driven Open-Source Automated Test Equipment (ATE) & Benchtop Measurement Framework*

[![CI](https://github.com/nuabc/BenchFlow-ATE/actions/workflows/ci.yml/badge.svg)](https://github.com/nuabc/BenchFlow-ATE/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-2563EB.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB.svg)](https://www.python.org/)
[![Web HMI](https://img.shields.io/badge/Web%20HMI-Zero%20Build%20%7C%20Dark%20%26%20Light-059669.svg)](#界面功能全景p1--p13)
[![NI-VISA](https://img.shields.io/badge/NI--VISA-Not%20Required-F59E0B.svg)](#核心架构与技术亮点)
[![PRs Welcome](https://img.shields.io/badge/PRs-Welcome-brightgreen.svg)](#参与贡献与扩展)

<br/>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/ui-dashboard-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/images/ui-dashboard-light.png">
  <img alt="BenchFlow ATE 4 工位并行监控实机界面" src="docs/images/ui-dashboard-dark.png" width="100%">
</picture>

*<sub>BenchFlow ATE 离线单文件 Web HMI（自适应深/浅双主题 · Doto 点阵工业遥测读数 · 4 工位独立并行状态机）</sub>*

</div>

---

## 🎯 为什么要做 BenchFlow ATE？

如果你是硬件工程师、嵌入式开发者、测试主管，或者正在给中小电子厂 / 实验室搭产测台，一定经历过这三种痛苦：

1. **传统商业 ATE 太重太贵**：LabVIEW / NI TestStand 授权费动辄数万到几十万，装一套运行库动辄几个 GB，中小产线和研发桌面根本用不起；
2. **纯手写 Python 测试脚本难维护**：每次换一台程控电源、改一个寄存器或加 5 个测试项，都要翻代码重改串口、重画界面、重拼 Excel 报告，过三个月连自己都不敢动；
3. **明明淘宝 2,000 ~ 5,000 元就能买齐现货工业模块**：8/16 路隔离 Modbus 继电器、程控直流电源、电子负载、差分模拟量采集卡、OWON/普源/优利德 SCPI 台表全是现成货——**缺的从来不是硬件，而是一套“插上线就能组网、点测、编排、自动判 PASS/FAIL 并出合规报告”的现代开源软件底座！**

**BenchFlow ATE** 正是为此而生：
> **一套通用 Python 内核 + 单文件离线 Web HMI + 声明式硬件积木库**，让你像搭乐高一样，在 **10~30 分钟内**把散装仪表和工业模块整合成一套专业级自动化测试设备。

---

## ✨ 六大核心亮点

| 能力模块 | 解决什么痛点 | BenchFlow 的做法 |
|---|---|---|
| **🧩 硬件积木库（Device Catalog）** | 每次接新仪表都要翻手册手填几十行十六进制寄存器 | 内置 **8 款高频现货模块 JSON 模板**；点一下快捷积木芯片，自动配总线、分站号、展通道、生轮询，**零代码扩展新硬件** |
| **🔌 Multi-Bus 混合总线（零 VISA）** | 现场常见“485 继电器 + 网口采集 + RS-232/TCP SCPI 台表”混搭 | 原生支持 **Modbus RTU + Modbus TCP（纯 Socket）+ SCPI（串口/TCP）+ OPC-UA** 同台架混挂；**支持单设备局部仿真**与**单总线断链隔离** |
| **⚡ 免重启在线点测（Live Probe）** | 改完配置必须重启服务才能知道接线和站号对不对 | P6 内置串口扫描、485 扫站（1~247）与短连接点测台；支持试读、`*IDN?` 识别与**带自动复位的 DO 脉冲试写** |
| **📋 零代码流程编排 + Excel/CSV** | 产线工程师不想学 JSON/YAML，也不想碰 `ParameterLinks` | 2 行卡片式可视化编排（告别横向滚动）；原生 **UTF-8 BOM CSV 导出/导入**，Windows Excel 双击即编辑；支持**单步试跑（Dry Run）** |
| **🛡️ 工业级安全与合规底盘** | 现场最怕“急停被登录挡住”“试跑忘断电”“报告被篡改” | **急停免鉴权常驻直达**；真机单步试跑**强制自动恢复安全态（`safe_state`）**；RBAC 角色权限 + **append-only 哈希链防篡改审计日志** |
| **🎨 深/浅双主题 + 白标定制** | 暗车间要护眼、办公室要清爽、交付客户要换客户 Logo | 顶栏一键切**深色工业风 / 浅色工程风**；P13 系统设置直接配置**系统标题、顶栏品牌与检验报告抬头** |

---

## 🖥️ 实机界面画廊（UI Showcase）

> 全部截图均来自本仓库内置示范档案实机运行画面（单文件 `web/index.html`，零前端构建、零外部 CDN，断网工控机即开即用；点击图片可看高清原图）。

| 深色工业主题 · 4 工位并行主看板 (`P1`) | 浅色工程主题 · 4 工位并行主看板 (`P1`) |
| :---: | :---: |
| [![深色工业主题主看板](docs/images/ui-dashboard-dark.png)](docs/images/ui-dashboard-dark.png) | [![浅色工程主题主看板](docs/images/ui-dashboard-light.png)](docs/images/ui-dashboard-light.png) |
| 暗车间护眼高对比配色、独立启停/条码绑定、急停常驻免鉴权 | 办公室/实验室一键切浅色工程风，自动记忆主题偏好 |

| 设备接入 2.0 · 多总线实时拓扑与硬件积木 (`P6 Tab ①`) | 零代码流程编排 · 2 行卡片与单步安全试跑 (`P6 Tab ②`) |
| :---: | :---: |
| [![设备接入 2.0 硬件拓扑](docs/images/ui-onboarding-topo.png)](docs/images/ui-onboarding-topo.png) | [![零代码流程编排与试跑](docs/images/ui-procedure-builder.png)](docs/images/ui-procedure-builder.png) |
| 实时多总线拓扑图 + 8 款现货快捷积木 + 免重启扫站与在线点测 | 告别横向滚动条 + Excel/CSV 互导 + 容差硬判与自动安全复位 |

---

## 🏭 真实工程实战案例（Zero-PCB Case Studies）

BenchFlow ATE 源自真实工业与高可靠电源测试设备一线交付经验。下面 **3 套已脱敏的可运行实例档案**已全部内置在 `profiles/` 中，展示如何用 **现货工业模块 + 零自研 PCB**，将传统 3~4 个月的非标测试台周期压缩到 **4~6 周**：

### 实例 1：28V 应急电源模块 · 零自研 PCB 综合测试台（`profiles/demo-emergency-psu`）

> **痛点与成果**：某 28V 直流应急电源单元（含正常母线充电、备用电池切换、多支路带载压降、星式热敏网络与远程状态回读）原本需要定制多块转接板和商业机箱；改用 BenchFlow + 现货 DIN 导轨模块后，**零自研 PCB、2 条总线混挂 6 台标准模块，4 周完成机箱组装与全自动测试上线**。

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/case-emergency-psu-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/images/case-emergency-psu-light.png">
  <img alt="实战案例：28V 应急电源零自研 PCB 综合测试台拓扑" src="docs/images/case-emergency-psu-dark.png" width="100%">
</picture>

> 💡 本地可交互拓扑图：[`docs/case-emergency-psu.html`](docs/case-emergency-psu.html)（支持切换「供电与负载切换链路 / 高侧浮地精密测量链路」2 个引导视图）。

| 现货模块 | 总线与寻址 | 对应积木模板 | 工程职责与关键安全设计 |
|---|---|---|---|
| **16 路隔离继电器矩阵** | RS-485 `COM3` · `Slave #1` | `generic_modbus_relay_16ch` | 主母线接入、多支路负载切入、热敏仿真网络切换；**软件互锁防止模拟电源误带满载** |
| **8 路光耦隔离 DI** | RS-485 `COM3` · `Slave #2` | `generic_modbus_di_8ch` | 回读面板故障/就绪指示、继电器辅助触点反馈与安全互锁状态 |
| **8 路 16 位差分 ADC** | RS-485 `COM3` · `Slave #3` | `art_dam3158_adc_8ch` | 真差分采集应急输出支路电压与压降，消除共地噪声串扰 |
| **2 台程控直流电源** | RS-485 `COM3` · `Slave #4 / #5` | `generic_modbus_psu` | `#4` 提供 28V 主母线激励，`#5` 提供 6V 备用电池电压模拟 |
| **浮地 SCPI 台式万用表** | 隔离串口 `COM4` · `SCPI` | `owon_xdm1041_scpi` | 配合高侧四端精密分流器实现**电气浮地 mA 级待机/充电电流精密校核** |

```bash
# 一键运行「28V 应急电源综合测试台」仿真实例（含 6 步完整自动测试规程）
python src/main.py --port 8080 --profile demo-emergency-psu --driver simulated
```

---

### 实例 2：4 工位工业直流充电器 · 并行老化与出厂终检台（`profiles/demo-multi-ch`）

- **典型场景**：中小批量工业充电器 / DC 模块产线终检，要求 **4 工位独立扫码、独立启停/暂停、独立判 PASS/FAIL**，互不拖慢节拍，并自动留存逐拍趋势与防篡改检验报告。
- **零 PCB 组合**：1 根 USB-RS485 菊花链串接 4 路程控电源/电子负载与隔离采集模块，通过 `CH{n}` 通道模板一套工序同时驱动 4 个独立状态机（实机界面见上方 P1 深/浅主题主看板）。
- **一键体验**：
  ```bash
  python src/main.py --port 8080 --profile demo-multi-ch --machine M4 --driver simulated
  ```

---

### 实例 3：研发桌面 Multi-Bus 混合仿真联调台（`profiles/demo-dc-bench`）

- **典型场景**：新产品试制阶段，继电器与程控电源已经到位，但高精度 SCPI 台表还在采购周期内；传统做法只能停工等仪表，或临时改写测试脚本。
- **BenchFlow 解法**：在 `devices.json` 中把已到货的 485 设备设为 `"mode": "live"`，把未到货的 SCPI 台表单独设为 `"mode": "simulated"`，**同一台架混合运行真机 + 仿真**；台表到货插上线后仅改一个字段切 `"live"` 即可直接投产。
- **一键体验**：
  ```bash
  python src/main.py --port 8080 --profile demo-dc-bench --driver simulated
  ```

---

## 🆚 与主流方案对比

| 对比维度 | BenchFlow ATE | NI TestStand / LabVIEW | 手写 pytest / PyVISA 脚本 | 传统工业 SCADA（如 FUXA） |
|---|---|---|---|---|
| **授权与部署成本** | **Apache-2.0 免费可商用**，轻量 Python | 昂贵商业授权 + GB 级运行库 | 免费，但人力维护成本高 | 免费，偏监控组态 |
| **NI-VISA 依赖** | **不需要**（纯 pyserial + Socket） | 强依赖 | 通常依赖 | 不支持 SCPI 台表 |
| **多协议混挂（Modbus + SCPI）** | **原生 Multi-Bus 混合路由** | 需多套驱动包 | 需自行封装线程锁与容错 | 偏 PLC/Modbus，缺台表 |
| **产测核心（容差硬判/序列/报告）** | **原生开箱即用** | 强大 | 需从零开发 UI 与报告 | 缺失（仅监控无测序判定） |
| **非程序员上手难度** | **极低**（积木点选 + Excel/CSV） | 中高 | 高（需写 Python） | 低 |
| **离线单机 Web HMI** | **单文件零构建 HTML，无 CDN** | 桌面重客户端 | 无内置 UI | 需 Node.js/前端构建 |

---

## 🏗️ 系统架构全景

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/architecture-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/images/architecture-light.png">
  <img alt="BenchFlow ATE 模块化自动化测试架构全景" src="docs/images/architecture-dark.png" width="100%">
</picture>

> 💡 **可交互高清架构图**：本地克隆后直接用浏览器打开 [`docs/architecture.html`](docs/architecture.html)（由 Archify 生成），支持**深/浅主题切换、缩放漫游、3 个语义引导视图聚焦高亮，以及一键导出 PNG/SVG**；架构源文件位于 [`docs/diagrams/benchflow-architecture.json`](docs/diagrams/benchflow-architecture.json)。

---

## 🚀 30 秒零硬件快速体验

无需连接任何真实仪表，3 条命令即可在本地启动完整仿真演示环境：

```bash
# 1. 克隆仓库
git clone https://github.com/nuabc/BenchFlow-ATE.git
cd BenchFlow-ATE

# 2. 安装轻量依赖（仅 Jinja2 / pyserial / requests，无需 NI-VISA）
pip install -r requirements.txt

# 3. 环境自检（自动排查缺包与编码问题）
python tools/preflight.py

# 4. 启动仿真服务（默认载入 demo-dc-bench 直流电源产测台）
python src/main.py --port 8080 --driver simulated
```

打开浏览器访问 **http://127.0.0.1:8080**：
1. 首次启动会自动创建管理员 `admin`，并在终端打印临时口令（同步写入 `config/INITIAL_PASSWORD.txt`）；
2. 点击右上角 **「登录」**，进入 **P6 设备接入**，即可体验完整商业级工作流：
   - **Tab ① 硬件积木与点测**：点上方快捷积木芯片（如 `+ 8路隔离继电器`、`+ OWON XDM1041`），看实时多总线拓扑动态展开，点击 **「▶ 执行点测」** 体验毫秒级通信验线；
   - **Tab ② 测试流程编排**：直接点击步骤卡片右侧的 **「▶ 试跑」** 查看实时 PASS/FAIL 与安全态自动复位；点击 **「📄 下载空白模板」** 用 Excel 打开即可批量编写测试项；
   - 点击顶栏右上角 **「☀ 浅色」** 体验浅色工程主题，到 **P13 系统设置** 试试白标品牌定制！

### 切换 4 工位并行老化台演示

```bash
python src/main.py --port 8080 --profile demo-multi-ch --machine M4 --driver simulated
```

### 真实硬件 Multi-Bus 生产运行

```bash
# 使用带崩溃自愈与日志落盘的服务启动器（Windows）
powershell -ExecutionPolicy Bypass -File run_service.ps1 -Port 8080 -Profile <your-profile> -Driver multibus
```

---

## 🛠️ 10 分钟接入一台真实测试台（实战工作流）

```mermaid
flowchart LR
    A["1. 新建档案<br/>P6 填档案名与机型"] --> B["2. 扫口 & 选积木<br/>自动扫 COM / 485 站号<br/>一键点选硬件模块"]
    B --> C["3. 免重启在线点测<br/>试读电压 / *IDN? 识别<br/>DO 安全脉冲点动"]
    C --> D["4. 一键编译点表<br/>预览 Diff 保留手工通道<br/>自动生成批量轮询"]
    D --> E["5. 卡片/Excel 编排<br/>导入测试步骤 CSV<br/>单步试跑自动安全复位"]
    E --> F["6. 拖工位上线<br/>P1 一键开工<br/>自动判定 + 出 PDF/HTML 报告"]
```

### 1. 物理总线与设备清单示例（`profiles/<档案>/devices.json`）

一个台架同时混挂 **COM3 工业 RS-485 总线（继电器 + 程控电源）** 与 **COM4 SCPI 万用表**，且万用表可单独切为 `"simulated"` 做局部混合调试：

```json
{
  "schema_version": 2,
  "buses": [
    { "id": "bus_485",  "protocol": "modbus_rtu",  "port": "COM3", "baudrate": 9600 },
    { "id": "bus_scpi", "protocol": "scpi_serial", "port": "COM4", "baudrate": 115200, "eol": "\n" }
  ],
  "devices": [
    { "id": "rly1", "catalog_id": "generic_modbus_relay_8ch", "bus_id": "bus_485",  "address": { "slave": 1 }, "mode": "live",      "prefix": "RLY1", "role": "MAIN_RELAY" },
    { "id": "psu1", "catalog_id": "generic_modbus_psu",       "bus_id": "bus_485",  "address": { "slave": 2 }, "mode": "live",      "prefix": "PSU1", "role": "MAIN_PSU" },
    { "id": "dmm1", "catalog_id": "owon_xdm1041_scpi",        "bus_id": "bus_scpi", "address": {},             "mode": "simulated", "prefix": "DMM1", "role": "MAIN_DMM" }
  ]
}
```

### 2. Excel / CSV 零代码测试步骤模板样例

用 Excel 写好测试规程，另存为 CSV 直接在 **P6 → Tab ②「📥 导入 Excel/CSV」** 一键导入：

| 步骤 & 分组 | 指令说明 | 时长 / 稳态 / 人工 | 输出动作 (`DO/AO`) | 判定项 (`AI/DI`) & 失败跳转 |
|---|---|---|---|---|
| **`1-1`** · 上电空载 | `[ATS]` 合主继电器并核对空载电压 | 3 s / 1 s / 否 | `DO_CH0_RLY1_K1=ON`<br>`AO_CH0_PSU1_VSET=24` | `AI_CH0_PSU1_VOLT: 23.5~24.5 @24`<br>FAIL → `3-1` |
| **`2-1`** · 阶梯带载 | `[ATS]` 切入负载检查稳态电流 | 5 s / 2 s / 否 | `DO_CH0_RLY1_K2=1` | `AI_CH0_PSU1_CURR: 0.9~1.1 @1.0`<br>`AI_CH0_DMM1_MEAS: 23.2~24.2`<br>FAIL → `3-1` |
| **`3-1`** · 安全下电 | `[ATS]` 断开全部输出与继电器 | 1 s / 0 s / 否 | `DO_CH0_RLY1_K2=0`<br>`DO_CH0_RLY1_K1=0` | — |

<details>
<summary><b>📄 展开复制标准 11 列原始 CSV（点击右上角一键复制，直接保存为 .csv 用 Excel 打开）</b></summary>

```csv
步骤号,分组,指令说明,时长s,稳态s,人工确认,结束条件,输出动作(通道=值;...),判定项(通道:下限~上限@标称;...),PASS跳转,FAIL跳转
1-1,上电空载,[ ATS ] 合主继电器并核对空载电压,3,1,否,ALWAYS,DO_CH0_RLY1_K1=ON;AO_CH0_PSU1_VSET=24,AI_CH0_PSU1_VOLT:23.5~24.5@24,,3-1
2-1,阶梯带载,[ ATS ] 切入负载检查稳态电流,5,2,否,ALWAYS,DO_CH0_RLY1_K2=1,AI_CH0_PSU1_CURR:0.9~1.1@1.0;AI_CH0_DMM1_MEAS:23.2~24.2,,3-1
3-1,安全下电,[ ATS ] 断开全部输出与继电器,1,0,否,ALWAYS,DO_CH0_RLY1_K2=0;DO_CH0_RLY1_K1=0,,,
```

</details>

> 💡 动作值兼容 `1/0`、`ON/OFF`、`TRUE/FALSE`、`是/否`；支持失败跳转（`FAIL跳转` 直跳安全下电步），导入后自动生成框架原生 `ParameterLinks` 与 `paragraphs`，零手工配置！

---

## 📦 内置硬件模块积木库（`catalog/devices/`）

新增一款商业仪表**无需改动任何 Python 代码**，只需在 `catalog/devices/` 新增一个 JSON 文件即可在界面出现：

| 分类 | 模板 ID | 说明 | 支持协议 |
|---|---|---|---|
| 继电器 | `generic_modbus_relay_8ch` | 通用工业 8 路隔离继电器（FC05/FC01，默认安全断开） | Modbus RTU / TCP |
| 继电器 | `generic_modbus_relay_16ch` | 通用工业 16 路隔离继电器（FC05/FC01，默认安全断开） | Modbus RTU / TCP |
| 数字量 | `generic_modbus_di_8ch` | 通用工业 8 路光耦隔离 DI 输入（FC02） | Modbus RTU / TCP |
| 模拟量 | `art_dam3158_adc_8ch` | 8 路真差分 16 位模拟量采集模块（±10V，FC04） | Modbus RTU |
| 电源 | `generic_modbus_psu` | 通用 Modbus 程控直流电源（电压/电流设定与回读） | Modbus RTU / TCP |
| 负载 | `generic_modbus_eload` | 通用 Modbus 程控电子负载（大端 float32 回读 + 通断） | Modbus RTU / TCP |
| 台表 | `owon_xdm1041_scpi` | OWON XDM1041 / 通用 SCPI 台式万用表（`*IDN?`, `MEAS?`） | SCPI 串口 / TCP |
| 电源 | `generic_scpi_psu` | 通用 SCPI-1999 程控直流电源（普源/固纬/艾德克斯/优利德） | SCPI 串口 / TCP |

---

## 🗺️ 界面功能全景（P1 ~ P13）

| 分组 | 页面 | 核心用途 |
|---|---|---|
| **日常测试** | `P1` 工位总览 · `P2` 工位详情 · `P3` 测试点和实测值 · `P4` 趋势曲线 · `P5` 记录报表 | 多工位实时状态看板、大屏模式、步进历史回放、实测值抓取与 HTML 检验报告生成 |
| **设备与流程** | `P6` 设备接入 · `P7` 工序编辑 · `P8` 通道配置 · `P9` 计量标定 | 4 步设备接入 2.0 工作台、零代码流程编排、高级点表编辑、工位拖拽与标定台账管理 |
| **系统与合规** | `P10` 自检诊断 · `P11` 审计日志 · `P12` 用户与角色 · `P13` 系统设置 | 链路与模块诊断、防篡改哈希链审计查询、RBAC 账号管理、白标品牌与深/浅主题配置 |

---

## 🔒 工程安全设计原则

1. **急停永不被阻挡**：顶栏红色「急停」及底层全部停机 API 默认免认证放行，确保任何异常状态下都能第一时间安全断电。
2. **作业中禁止抢占硬件总线**：任一工位处于 `RUNNING / PAUSED` 时，串口扫描、真机在线点测与真机单步试跑一律返回 `HTTP 409` 拒绝。
3. **试跑与点测绝不虚报安全态**：
   - 真机试写必须显式 `confirm_write=true` 并记入审计日志（含写入值）；
   - 真机单步试跑服务端**强制开启 `auto_safe=true`**，结束后逐路复位安全态；若复位失败则置 `restore_failed=true` 并红色置顶告警，绝不静默吞错。
4. **Fail-Closed 校验纪律**：档案校验存在错误（同名通道冲突、重复 RTU 从站号、未知跳转目标、下限 > 上限、协议不兼容）时，拒绝落盘与激活，把问题拦截在通电之前。

---

## 🧪 运行自动化测试

```bash
python tests/test_benchflow_oss.py
```

测试套件全部运行在临时沙箱目录，覆盖：内置示范档案严格校验、SCPI TCP 与 Modbus TCP 本地真实 Socket 回环帧级读写、RTU DI 反相批量读一致、Multi-Bus 断链隔离、积木编译冲突拦截、真机单步试跑自动复位、白标 API、CSV 往返与防篡改哈希审计链校验。

---

## 🗺️ 路线图（Roadmap）

- [x] **v0.1**：Profile 驱动内核、Web HMI（P1~P13）、RBAC 与防篡改审计、Jinja2 检验报告
- [x] **v0.2（设备接入 2.0）**：Multi-Bus（RTU/TCP/SCPI）、8 款现货硬件积木库、免重启扫口与安全脉冲点测、实时多总线拓扑
- [x] **v0.3（零代码编排 & 商业体验）**：2 行卡片式流程编排、Excel UTF-8 BOM CSV 导入导出、自动复位单步试跑、深/浅双主题与白标品牌定制
- [ ] **v0.4（规划中）**：一键 Windows `.exe` 绿色打包与 GitHub Actions CI 自动发布
- [ ] **v0.5（规划中）**：CAN / DroneCAN / RS-422 总线驱动插件与更多常见程控电源/负载积木模板
- [ ] **v0.6（规划中）**：产线良率统计看板（Yield Dashboard）与扫码枪 SN 自动绑定增强

---

## 🤝 参与贡献与扩展

非常欢迎提交 PR 贡献你手头用过的常见工业模块 / 仪表 JSON 积木模板到 `catalog/devices/`！
如果你正在搭建基于现货模块的自动化测试台、产线终检台或教学实验箱，欢迎提 Issue 交流设备接入需求与协议适配。

---

## 📄 开源许可（License）

- 本项目源代码采用 **[Apache License 2.0](LICENSE)** 开源协议，允许个人及商业自由使用、修改与二次分发。
- 界面内嵌点阵数字字体 **Doto** 采用 **SIL OFL-1.1** 商用友好开源许可，详见 [`docs/字体许可-Doto-OFL.txt`](docs/字体许可-Doto-OFL.txt)。
