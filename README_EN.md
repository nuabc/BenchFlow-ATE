<div align="center">

# ⚡ BenchFlow ATE

[简体中文](README.md) · **English**

**Zero Custom PCBs. Zero NI-VISA Bloat. Turn Off-the-Shelf Industrial Modules into a Modern Automated Test Bench in 10 Minutes.**

*Lightweight, Configuration-Driven Open-Source Automated Test Equipment (ATE) & Benchtop Measurement Framework*

[![CI](https://github.com/nuabc/BenchFlow-ATE/actions/workflows/ci.yml/badge.svg)](https://github.com/nuabc/BenchFlow-ATE/actions/workflows/ci.yml)
[![License](https://img.shields.io/badge/License-Apache_2.0-2563EB.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.9%2B-3776AB.svg)](https://www.python.org/)
[![Web HMI](https://img.shields.io/badge/Web%20HMI-Zero%20Build%20%7C%20Dark%20%26%20Light-059669.svg)](#web-hmi-overview-p1--p13)
[![NI-VISA](https://img.shields.io/badge/NI--VISA-Not%20Required-F59E0B.svg)](#system-architecture)
[![PRs Welcome](https://img.shields.io/badge/PRs-Welcome-brightgreen.svg)](#contributing)

<br/>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/ui-dashboard-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/images/ui-dashboard-light.png">
  <img alt="BenchFlow ATE 4-Station Parallel Dashboard" src="docs/images/ui-dashboard-dark.png" width="100%">
</picture>

*<sub>Single-file offline Web HMI (Auto Dark/Light theme · Doto dot-matrix telemetry readouts · 4-station independent parallel state machines)</sub>*

</div>

---

## 🎯 Why BenchFlow ATE?

If you are a hardware engineer, embedded developer, test lead, or building production end-of-line (EOL) testers for an electronics lab or factory, you have probably hit these three walls:

1. **Legacy Commercial ATE Suites Are Heavy & Expensive**: LabVIEW / NI TestStand licenses cost tens of thousands of dollars and ship multi-gigabyte runtimes — overkill for agile R&D benches and small-to-mid production lines.
2. **Ad-Hoc Python / PyVISA Scripts Rot Fast**: Every time you swap a programmable power supply, change a Modbus register, or add 5 test steps, you are back digging through spaghetti scripts, hand-rolling GUIs, and patching Excel exporters.
3. **Standard Off-the-Shelf Hardware Already Exists Everywhere**: 8/16-ch isolated Modbus relays, programmable DC power supplies, electronic loads, 16-bit differential ADC modules, and SCPI benchtop DMMs (OWON / Rigol / GW Instek / ITECH / UNI-T) are cheap and readily available. **What has been missing is a modern, open-source software backbone that wires, probes, sequences, hard-judges PASS/FAIL, and generates compliant reports out of the box.**

**BenchFlow ATE** fills that gap:
> **A universal Python ATE engine + single-file zero-build offline Web HMI + declarative hardware catalog** that lets you assemble off-the-shelf instruments into a production-ready test station in **10–30 minutes**.

---

## ✨ Six Core Capabilities

| Capability | Pain Point Solved | How BenchFlow Does It |
|---|---|---|
| **🧩 Hardware Catalog (`catalog/devices/`)** | Flipping through PDF manuals to type dozens of hex registers for every new instrument | Ships **8 ready-to-use JSON hardware templates**; click a catalog chip to auto-assign bus, slave ID, channels, and batch polls — **zero-code hardware onboarding** |
| **🔌 Multi-Bus Routing (No NI-VISA)** | Mixing RS-485 relays, Ethernet DAQ, and RS-232/TCP SCPI DMMs on one bench | Native **Modbus RTU + Modbus TCP (pure Socket) + SCPI (Serial/TCP) + OPC-UA** on the same rack; supports **per-device hybrid simulation** and **per-bus fault isolation** |
| **⚡ Restart-Free Live Probe** | Having to restart services just to check wiring or Modbus slave addresses | Built-in COM port scan, RS-485 slave scan (1–247), `*IDN?` identification, live read, and **auto-reset DO safe pulse testing** directly inside P6 |
| **📋 No-Code Procedure Builder + Excel/CSV** | Test engineers don't want to hand-edit JSON or internal `ParameterLinks` | Zero-horizontal-scroll 2-row card editor; native **UTF-8 BOM CSV export/import** (opens cleanly in Excel); **single-step Dry Run** with live tolerance judge |
| **🛡️ Industrial Safety & Compliance** | E-Stop blocked by login, forgotten energized outputs after test, or tampered logs | **Always-accessible unauthenticated E-Stop**; live dry-run **enforces automatic `safe_state` restoration**; RBAC + **append-only SHA-256 hash-chained audit log** |
| **🎨 Dark/Light Theme + White-Labeling** | Glare in dark workshops vs. bright labs; delivering under a customer's brand | One-click **Dark / Light engineering theme** in the top bar; customize **app title, header brand, and inspection report headers** right in P13 |

---

## 🖥️ UI Showcase

> All screenshots below are live captures from the built-in open-source demo profiles (`web/index.html` — zero build step, zero external CDNs, works on air-gapped industrial PCs; click any image to view full resolution).

| Dark Industrial Theme · 4-Station Dashboard (`P1`) | Light Engineering Theme · 4-Station Dashboard (`P1`) |
| :---: | :---: |
| [![Dark Theme Dashboard](docs/images/ui-dashboard-dark.png)](docs/images/ui-dashboard-dark.png) | [![Light Theme Dashboard](docs/images/ui-dashboard-light.png)](docs/images/ui-dashboard-light.png) |
| High-contrast workshop theme, independent per-station start/stop & barcode binding, always-on E-Stop | Clean daylight theme for offices/labs with persistent theme preference |

| Device Onboarding 2.0 · Live Multi-Bus Topology (`P6 Tab ①`) | No-Code Procedure Builder · Dry Run & Auto-Safe (`P6 Tab ②`) |
| :---: | :---: |
| [![Device Onboarding 2.0 Topology](docs/images/ui-onboarding-topo.png)](docs/images/ui-onboarding-topo.png) | [![No-Code Procedure Builder](docs/images/ui-procedure-builder.png)](docs/images/ui-procedure-builder.png) |
| Live Multi-Bus topology graph + 8 one-click hardware chips + restart-free scan & online probe | 2-row zero-scroll step cards + Excel/CSV round-trip + real tolerance check & auto-safe reset |

---

## 🏭 Zero-PCB Real-World Case Studies

BenchFlow ATE grew out of real industrial and high-reliability power-unit test deliveries. All **3 sanitized, runnable bench blueprints** are bundled in `profiles/`, demonstrating how off-the-shelf industrial modules compress custom ATE delivery from 3–4 months down to **4–6 weeks**:

### Case 1: 28V Emergency Power Unit · Zero-PCB Integrated Test Bench (`profiles/demo-emergency-psu`)

> **Challenge & Result**: Testing a 28V DC emergency power module (normal bus charging, backup battery switchover, multi-branch load voltage drop, star-topology thermistor simulation, and discrete status readback) traditionally required custom breakout PCBs and costly PXI/VISA chassis. Using BenchFlow + DIN-rail commercial modules, **zero custom PCBs were designed — 2 buses drive 6 off-the-shelf modules, delivered in 4 weeks**.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/case-emergency-psu-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/images/case-emergency-psu-light.png">
  <img alt="Case Study: 28V Emergency Power Unit Zero-PCB Test Bench Topology" src="docs/images/case-emergency-psu-dark.png" width="100%">
</picture>

> 💡 Interactive HTML diagram (clone locally and open): [`docs/case-emergency-psu.html`](docs/case-emergency-psu.html) — includes guided views for Power/Load Switching and High-Side Floating Precision Sensing.

| Off-the-Shelf Module | Bus & Address | Catalog Template | Engineering Role & Safety Design |
|---|---|---|---|
| **16-Ch Isolated Relay Matrix** | RS-485 `COM3` · `Slave #1` | `generic_modbus_relay_16ch` | Bus switching, stepped load routing, thermistor simulation; **software interlock prevents full-load on battery-sim supply** |
| **8-Ch Opto-Isolated DI** | RS-485 `COM3` · `Slave #2` | `generic_modbus_di_8ch` | Reads panel fault/ready indicators, auxiliary relay contacts, and interlock feedback |
| **8-Ch 16-Bit Differential ADC** | RS-485 `COM3` · `Slave #3` | `art_dam3158_adc_8ch` | True differential sampling of output branch voltages without ground-loop crosstalk |
| **2× Programmable DC PSUs** | RS-485 `COM3` · `Slave #4 / #5` | `generic_modbus_psu` | `#4` supplies 28V main bus; `#5` simulates 6V backup battery voltage |
| **Floating SCPI Benchtop DMM** | Isolated `COM4` · `SCPI` | `owon_xdm1041_scpi` | Paired with a high-side 4-wire shunt for **electrically floating mA-level charge/standby verification** |

```bash
# Run the 28V Emergency Power Unit blueprint in zero-hardware simulation mode (6-step procedure included)
python src/main.py --port 8080 --profile demo-emergency-psu --driver simulated
```

---

### Case 2: 4-Station Industrial DC Charger · Parallel Burn-In & EOL Bench (`profiles/demo-multi-ch`)

- **Scenario**: Production end-of-line testing where **4 stations scan barcodes, start/pause, judge PASS/FAIL, and export reports independently** without blocking each other.
- **Zero-PCB Setup**: A single USB-to-RS485 daisy chain connects 4 programmable PSUs / loads; one parameterized `CH{n}` procedure drives 4 independent station state machines (featured in the P1 Dark/Light screenshots above).
- **Try it now**:
  ```bash
  python src/main.py --port 8080 --profile demo-multi-ch --machine M4 --driver simulated
  ```

---

### Case 3: R&D Benchtop Hybrid Hardware + Simulation (`profiles/demo-dc-bench`)

- **Scenario**: Your relays and DC power supply have arrived, while the precision SCPI DMM is still in procurement.
- **BenchFlow Solution**: Mark arrived RS-485 hardware as `"mode": "live"` and the pending SCPI DMM as `"mode": "simulated"` in `devices.json`. Bring up the entire test sequence on real hardware today; flip one field to `"live"` the day the DMM arrives.
- **Try it now**:
  ```bash
  python src/main.py --port 8080 --profile demo-dc-bench --driver simulated
  ```

---

## 🆚 Comparison with Alternatives

| Dimension | BenchFlow ATE | NI TestStand / LabVIEW | Custom pytest / PyVISA | Industrial SCADA (e.g. FUXA) |
|---|---|---|---|---|
| **License & Footprint** | **Apache-2.0 (free & commercial)**, lightweight Python | Expensive commercial licenses + GB runtimes | Free, high ongoing engineering cost | Free, focused on monitoring |
| **NI-VISA Dependency** | **None** (pure `pyserial` + stdlib `socket`) | Required | Usually required | No SCPI instrument support |
| **Multi-Protocol Mixing** | **Native Multi-Bus router** (RTU + TCP + SCPI) | Separate driver packages | Hand-rolled locking & retries | PLC/Modbus only |
| **ATE Core (Limits / Sequencing / Reports)** | **Built-in out of the box** | Comprehensive | Build UI & reporting from scratch | Missing (no step judge/reports) |
| **Learning Curve for Non-Coders** | **Very Low** (Catalog chips + Excel/CSV) | Medium–High | High (Python required) | Low |
| **Offline Single-File Web HMI** | **Zero-build HTML, zero CDN** | Heavy desktop client | None built-in | Requires Node.js / frontend build |

---

## 🏗️ System Architecture

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/images/architecture-dark.png">
  <source media="(prefers-color-scheme: light)" srcset="docs/images/architecture-light.png">
  <img alt="BenchFlow ATE Modular Architecture Overview" src="docs/images/architecture-dark.png" width="100%">
</picture>

> 💡 **Interactive Architecture Diagram**: Clone the repo and open [`docs/architecture.html`](docs/architecture.html) in any browser (generated with Archify) for Dark/Light toggling, pan/zoom, 3 guided focus views, and PNG/SVG export. Source spec: [`docs/diagrams/benchflow-architecture.json`](docs/diagrams/benchflow-architecture.json).

---

## 🚀 30-Second Zero-Hardware Quickstart

No physical instruments needed — run the full simulated bench locally in 4 commands:

```bash
# 1. Clone the repository
git clone https://github.com/nuabc/BenchFlow-ATE.git
cd BenchFlow-ATE

# 2. Install lightweight dependencies (Jinja2 / pyserial / requests — NO NI-VISA)
pip install -r requirements.txt

# 3. Environment preflight check
python tools/preflight.py

# 4. Launch simulated server (loads demo-dc-bench by default)
python src/main.py --port 8080 --driver simulated
```

Open **http://127.0.0.1:8080** in your browser:
1. First startup creates `admin` with a random one-time password printed in the terminal (and saved to `config/INITIAL_PASSWORD.txt`).
2. Click **Login** (top right) and open **P6 Device Onboarding** to explore:
   - **Tab ① Hardware Catalog & Live Probe**: Click any catalog chip, watch the Multi-Bus topology update live, and click **Probe** for sub-second verification.
   - **Tab ② Procedure Builder**: Click **Dry Run** on any step card to see live limit judging & automatic safe-state restoration, or download the Excel/CSV template.
   - Toggle **Dark / Light Theme** in the top bar and customize white-label branding under **P13 Settings**.

### Production Multi-Bus Execution (Windows Service Runner)

```powershell
powershell -ExecutionPolicy Bypass -File run_service.ps1 -Port 8080 -Profile <your-profile> -Driver multibus
```

---

## 🛠️ 10-Minute Real-Bench Onboarding Workflow

```mermaid
flowchart LR
    A["1. Create Profile<br/>Set bench ID & stations"] --> B["2. Scan & Pick Blocks<br/>Scan COM / RS-485 slaves<br/>Click hardware catalog chips"]
    B --> C["3. Restart-Free Probe<br/>Read voltage / *IDN?<br/>Safe auto-reset DO pulse"]
    C --> D["4. Compile Channel Map<br/>Preview Diff & keep custom rows<br/>Auto-generate batch polls"]
    D --> E["5. Visual / Excel Steps<br/>Import CSV test procedure<br/>Dry-run with auto safe-state"]
    E --> F["6. Go Live on P1<br/>Parallel execution<br/>Auto PASS/FAIL + HTML Report"]
```

### 1. Physical Bus & Device Manifest (`profiles/<profile>/devices.json`)

Mix **RS-485 Modbus RTU** and **SCPI Serial** on one bench, while keeping an unarrived DMM in `"simulated"` mode:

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

### 2. Excel / CSV No-Code Procedure Template

Author procedures in Excel, save as CSV, and import in one click under **P6 → Tab ②「Import Excel/CSV」**:

| Step & Group | Instruction | Dur / Settle / Manual | Output Actions (`DO/AO`) | Limit Checks (`AI/DI`) & Fail Jump |
|---|---|---|---|---|
| **`1-1`** · Power-On No-Load | `[ATS]` Close main relay & verify no-load voltage | 3 s / 1 s / No | `DO_CH0_RLY1_K1=ON`<br>`AO_CH0_PSU1_VSET=24` | `AI_CH0_PSU1_VOLT: 23.5~24.5 @24`<br>FAIL → `3-1` |
| **`2-1`** · Stepped Load | `[ATS]` Engage load & verify steady-state current | 5 s / 2 s / No | `DO_CH0_RLY1_K2=1` | `AI_CH0_PSU1_CURR: 0.9~1.1 @1.0`<br>`AI_CH0_DMM1_MEAS: 23.2~24.2`<br>FAIL → `3-1` |
| **`3-1`** · Safe Shutdown | `[ATS]` Turn off all outputs & open relays | 1 s / 0 s / No | `DO_CH0_RLY1_K2=0`<br>`DO_CH0_RLY1_K1=0` | — |

<details>
<summary><b>📄 Expand to copy raw 11-column CSV (click copy icon, save as .csv, open directly in Excel)</b></summary>

```csv
步骤号,分组,指令说明,时长s,稳态s,人工确认,结束条件,输出动作(通道=值;...),判定项(通道:下限~上限@标称;...),PASS跳转,FAIL跳转
1-1,上电空载,[ ATS ] 合主继电器并核对空载电压,3,1,否,ALWAYS,DO_CH0_RLY1_K1=ON;AO_CH0_PSU1_VSET=24,AI_CH0_PSU1_VOLT:23.5~24.5@24,,3-1
2-1,阶梯带载,[ ATS ] 切入负载检查稳态电流,5,2,否,ALWAYS,DO_CH0_RLY1_K2=1,AI_CH0_PSU1_CURR:0.9~1.1@1.0;AI_CH0_DMM1_MEAS:23.2~24.2,,3-1
3-1,安全下电,[ ATS ] 断开全部输出与继电器,1,0,否,ALWAYS,DO_CH0_RLY1_K2=0;DO_CH0_RLY1_K1=0,,,
```

</details>

---

## 📦 Built-In Hardware Catalog (`catalog/devices/`)

Adding a new commercial instrument requires **zero Python changes** — simply drop a JSON template into `catalog/devices/`:

| Category | Template ID | Description | Protocols |
|---|---|---|---|
| Relay | `generic_modbus_relay_8ch` | Industrial 8-ch isolated relay module (FC05/FC01, safe-state OFF) | Modbus RTU / TCP |
| Relay | `generic_modbus_relay_16ch` | Industrial 16-ch isolated relay module (FC05/FC01, safe-state OFF) | Modbus RTU / TCP |
| Digital In | `generic_modbus_di_8ch` | Industrial 8-ch opto-isolated DI module (FC02) | Modbus RTU / TCP |
| Analog In | `art_dam3158_adc_8ch` | 8-ch true differential 16-bit ADC module (±10V, FC04) | Modbus RTU |
| Power Supply | `generic_modbus_psu` | Generic Modbus programmable DC PSU (V/I set & readback) | Modbus RTU / TCP |
| E-Load | `generic_modbus_eload` | Generic Modbus programmable DC electronic load (BE `float32` + ON/OFF) | Modbus RTU / TCP |
| Benchtop DMM | `owon_xdm1041_scpi` | OWON XDM1041 / generic SCPI benchtop multimeter (`*IDN?`, `MEAS?`) | SCPI Serial / TCP |
| Power Supply | `generic_scpi_psu` | Generic SCPI-1999 DC PSU (Rigol / GW Instek / ITECH / UNI-T) | SCPI Serial / TCP |

---

## 🗺️ Web HMI Overview (`P1` ~ `P13`)

| Section | Pages | Purpose |
|---|---|---|
| **Daily Testing** | `P1` Overview · `P2` Station Detail · `P3` Test Points · `P4` Trend Curves · `P5` Reports | Parallel station dashboard, kiosk view, step history, live readouts & Jinja2 HTML inspection reports |
| **Devices & Flows** | `P6` Device Onboarding · `P7` Procedures · `P8` Channels · `P9` Calibration | 4-tab Device Onboarding 2.0 workbench, no-code procedure builder, advanced channel table & calibration ledger |
| **System & Compliance** | `P10` Diagnostics · `P11` Audit Log · `P12` Users & Roles · `P13` Settings | Bus/module diagnostics, tamper-evident hash-chain audit viewer, RBAC user management, white-label & theme settings |

---

## 🔒 Engineering Safety Principles

1. **E-Stop Is Never Gated**: The red header E-Stop and underlying stop endpoints bypass authentication so operators can always de-energize immediately.
2. **Bus Contention Guard (`HTTP 409`)**: While any station is `RUNNING` or `PAUSED`, COM scanning, live probing, and live dry-runs are rejected with `409 Conflict`.
3. **Truthful Safe-State Restoration**:
   - Live probe writes require explicit `confirm_write=true` and write full value records into the audit log.
   - Live single-step dry runs **server-side enforce `auto_safe=true`** and restore every touched output; if any reset fails, `restore_failed=true` is flagged loudly in red — never silently swallowed.
4. **Fail-Closed Validation**: Duplicate channel names, colliding RTU slave addresses, unknown jump targets, inverted limits, or protocol mismatches block saving and activation before energizing hardware.

---

## 🧪 Automated Test Suite

```bash
python tests/test_benchflow_oss.py
```

Runs completely inside isolated temporary directories (verified in CI on **Linux & Windows**, Python **3.10 & 3.12**), covering all 3 built-in profiles, real local loopback socket tests for SCPI TCP and Modbus TCP (`float32` guard), RTU DI `inverse` batch reads, Multi-Bus fault isolation, catalog compiler conflict guards, live dry-run auto-safe restoration, white-label API, CSV round-trip, and SHA-256 hash-chained audit verification.

---

## 🗺️ Roadmap

- [x] **v0.1**: Profile-driven ATE core, offline Web HMI (`P1`–`P13`), RBAC + hash-chained audit, Jinja2 reports
- [x] **v0.2 (Device Onboarding 2.0)**: Multi-Bus (RTU/TCP/SCPI), 8 hardware catalog templates, restart-free scan & safe pulse probe, live topology
- [x] **v0.3 (No-Code Builder & Commercial UX)**: 2-row card step editor, Excel UTF-8 BOM CSV round-trip, auto-safe dry run, Dark/Light themes, white-labeling
- [x] **v0.3.x**: Cross-platform GitHub Actions CI + 3 runnable Zero-PCB case study blueprints + English docs
- [ ] **v0.4**: One-click Windows `.exe` portable bundle via GitHub Releases
- [ ] **v0.5**: CAN / DroneCAN / RS-422 bus driver plugins & expanded PSU / E-Load catalog templates
- [ ] **v0.6**: Production Yield Dashboard & barcode scanner SN auto-binding enhancements

---

## 🤝 Contributing

PRs contributing tested JSON templates for common industrial modules or benchtop instruments under `catalog/devices/` are very welcome!
If you are building an automated test bench, EOL tester, or teaching rig with off-the-shelf modules, feel free to open an Issue to discuss hardware onboarding or protocol support.

---

## 📄 License

- Source code is licensed under **[Apache License 2.0](LICENSE)** — free for personal and commercial use, modification, and distribution.
- The embedded **Doto** dot-matrix display font is licensed under **SIL OFL-1.1** (commercial-friendly); see [`docs/字体许可-Doto-OFL.txt`](docs/字体许可-Doto-OFL.txt).
