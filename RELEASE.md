# Proteus 8.9 SP2 MCP · 1.0.0

这是面向 Windows 交互桌面的本地 stdio MCP 服务。Python 包和服务握手版本为 `1.0.0`，提供 35 个工具。需要自行安装和授权 Proteus。请从发行 ZIP 或本地 wheel 安装。

## 安装和诊断

使用 Python 3.12 和独立虚拟环境。在包含 wheel 的目录打开 PowerShell，先核对随附校验文件，再运行以下命令。

```powershell
$wheel = 'proteus89_mcp-1.0.0-py3-none-any.whl'
if ((Get-FileHash -LiteralPath $wheel -Algorithm SHA256).Hash -ne ((Get-Content -LiteralPath "$wheel.sha256" -Raw) -split '\s+')[0]) { throw 'SHA-256 mismatch' }
py -3.12 -m venv .venv-1.0.0
.\.venv-1.0.0\Scripts\python.exe -m pip install ".\$wheel"
.\.venv-1.0.0\Scripts\python.exe -m pip check
.\.venv-1.0.0\Scripts\proteus89-mcp.exe --version
New-Item -ItemType Directory -Force -Path .\projects | Out-Null
$env:PROTEUS_MCP_WORKSPACE = (Resolve-Path .\projects).Path
.\.venv-1.0.0\Scripts\proteus89-mcp.exe doctor
```

安装依赖需要可用的 Python 包源或本地 wheel 目录。检查输出中的 8.9 SP2 版本、工作区、桌面可访问性和可选标定项。没有正在运行的 PDS 时，进程检查可能告警。仅诊断无需打开 Proteus。

## 客户端配置

将下面路径换为实际绝对路径。工作区只放允许操作的工程副本。客户端启动时需传入环境变量，独立启动的桌面应用未必继承 PowerShell 会话设置。

```json
{
  "mcpServers": {
    "proteus89": {
      "command": "C:\\ProteusMCP\\.venv-1.0.0\\Scripts\\python.exe",
      "args": ["-I", "-B", "-X", "utf8", "-m", "proteus89_mcp"],
      "env": {
        "PROTEUS_MCP_WORKSPACE": "C:\\ProteusMCP\\projects",
        "PROTEUS_MCP_READ_ONLY": "1"
      }
    }
  }
}
```

首次连接先运行 `proteus_doctor` 和 `proteus_status`。需要写副本、控制界面或确认建图时移除只读设置并重启服务。使用 `expected_job_id` 绑定上一步任务，预览后核对摘要再确认，结束时调用 `proteus_close`。升级时保留原环境和配置。回退时先关闭自有会话并停止客户端服务，将启动命令切回原环境，重启后用 `proteus_status` 核对版本。切换服务不会回滚工程文件。

## 受限单步验证

`proteus_step` 只验证暂停状态栏显示的推进量。可用步长为 100 µs 和 1 ms。每次确认均新建工程副本，从首次暂停读数开始计算 1 至 3 步。不同调用之间不连续。工具保留最大 SPICE 步长，不提供 10 µs 或 1 µs 档位。

首次在只读模式下预览。以下示例以已标定的计数器为例，文件需在工作区内。

```json
{"project_path":"Counter.pdsprj","duration_us":100,"steps":3}
```

核对预览并关闭现有 Proteus 会话。允许写入并重启服务后，使用相同参数，增加 `"confirm":true` 和 `"expected_plan_sha256":"<预览返回的 plan_sha256>"`。工具会启动 Proteus，逐步核对暂停复读，停止仿真、恢复动画设置并关闭副本。出现偏差后不自动重试。失败时先查看 `details`、`report.json` 和窗口状态。

成功时核对 `verified`、`restored`、`closed` 和 `deltas_ns`，并用 `job_id` 查询 `proteus_task_status`。纳秒是时间换算单位，不能据此推断求解器精度。请将工程和证据目录都放在工作区内。

仅支持以下 SHA-256 对应的内容。AT89C51 要求同目录的配套固件。安装包不附带这些样本。其他工程仍可使用原有仿真控制。

| 文件 | SHA-256 |
|---|---|
| 555 | `331a5a2f696b917af0aeb3fb5e6a1772acd71f340a85636924bc80bb5240f79b` |
| Counter | `982d1dedf2ef6e57d72c0351bd852fba99e9f62b00a7a6b1cceafa469f77a995` |
| AT89C51 · 12 MHz | `dbeccaf435fd55304bba122d814f4f55fe03f64dc2bd600e53708389d63c47bd` |
| P2.hex | `51f5e02d9dd42a5ef55e3c2806aabf4241b8d4701831e8f499b64f73427311f0` |

## 支持范围

- 实机基线为 Windows 11、Python 3.12、Proteus 8.9 SP2 `8.9.28501.0`、中文单屏 125%。100%、150% 和英文界面仍属待验环境。图表菜单 83、86 有中英文一致性检查，英文仅通过离线识别测试。
- 可检查工程、读取 SDF 和 Intel HEX，控制已有工程，操作受支持的原生图表，管理任务、证据和回滚。原生界面操作要求同一用户会话、已解锁桌面和受支持的工程。未知弹窗需人工确认。
- 建图、布针及部分历史复验依赖本机标定数据。wheel 不含商业工程、样本、模型、固件或历史实测档案。有匹配资料时，将 `PROTEUS89_CALIBRATION_ROOT` 设为包含 `roadmap-0.3.0-gate` 等目录的本机数据根。它必须位于工作区内或列入 `PROTEUS_MCP_ALLOWED_ROOTS`（多个绝对路径用分号分隔）。不要将无关目录加入允许根。重启服务后用 `doctor` 核对基础模板，具体计划还会检查各自的输入文件。
- 51 流水灯、RC 和计数器适用已标定布局。原生波形验证依赖对应图表、探针和固件。历史数据回放与新采集分开记录。
- 本次范围不含 VSM 实时探针、通用精确步进、任意布局编辑、完整英文桌面支持或 DSH 插件包。仿真时间以可识别的状态栏或图表时间列为准。
