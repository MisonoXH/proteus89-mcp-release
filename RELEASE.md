# Proteus 8.9 SP2 MCP 1.1.0 安装和查询指南

这是面向 Windows 交互桌面的本地 stdio MCP 服务。默认保留 35 个工具，配置本地元件库后提供 37 个工具。Python 包、命令行和 MCP 握手使用版本号 `1.1.0`。保留 1.0.0 正式版的环境和配置。此包不包含 Proteus、商业库、标定样本、工程或固件。

## 独立安装

已验收环境为 Windows 11、Python 3.12 x64 和已授权的中文 Proteus 8.9 SP2（8.9.28501.0）。查询使用本机安装信息和元件库，无需打开 Proteus。

将 ZIP 和同名 `.sha256` 文件放在同一目录。在 PowerShell 中校验并解压到新的目录。下列命令假设当前目录为 `C:\ProteusMCP`。

```powershell
$ErrorActionPreference = 'Stop'
$zip = 'proteus89-mcp-1.1.0.zip'
if ((Get-FileHash $zip -Algorithm SHA256).Hash -ne ((Get-Content "$zip.sha256") -split '\s+')[0]) { throw 'ZIP SHA-256 mismatch' }
Expand-Archive -LiteralPath $zip -DestinationPath .\release-1.1.0
$wheel = '.\release-1.1.0\proteus89_mcp-1.1.0-py3-none-any.whl'
if ((Get-FileHash $wheel -Algorithm SHA256).Hash -ne ((Get-Content "$wheel.sha256") -split '\s+')[0]) { throw 'wheel SHA-256 mismatch' }
py -3.12 -m venv .venv-1.1.0
$python = '.\.venv-1.1.0\Scripts\python.exe'
& $python -I -m pip install $wheel
& $python -I -m pip check
& $python -I -m proteus89_mcp --version
New-Item -ItemType Directory -Path .\projects -Force | Out-Null
```

已有独立环境时，可单独下载并核对 wheel。离线安装需预先备齐 Python 依赖，将安装命令改为 `& $python -I -m pip install --no-index --find-links .\deps $wheel`。预期版本输出为 `proteus89-mcp 1.1.0`。

## 配置和验证

根据本机环境替换以下绝对路径。仅允许专用工程目录和安装目录中的 LIBRARY 子目录。将工程副本及可选逻辑 SDF 放在工作区内。示例的 `PROTEUS_MCP_READ_ONLY=1` 适用于整个服务。两个新工具在任何模式下均为只读。

```json
{
  "mcpServers": {
    "proteus89": {
      "command": "C:\\ProteusMCP\\.venv-1.1.0\\Scripts\\python.exe",
      "args": [
        "-I",
        "-B",
        "-X",
        "utf8",
        "-m",
        "proteus89_mcp"
      ],
      "env": {
        "PROTEUS_MCP_WORKSPACE": "C:\\ProteusMCP\\projects",
        "PROTEUS_MCP_READ_ONLY": "1",
        "PROTEUS_MCP_ALLOWED_ROOTS": "D:\\Proteus 8 Professional\\DATA\\LIBRARY",
        "PROTEUS_MCP_DEVICE_LIBRARY": "D:\\Proteus 8 Professional\\DATA\\LIBRARY"
      }
    }
  }
}
```

重新连接客户端，检查 `proteus_status` 中的版本和只读状态。未设置 `PROTEUS_MCP_DEVICE_LIBRARY` 时保留 35 个工具。设置后共 37 个，只有两个新增查询。变量指定一个允许的现有目录。服务不会自动扩大 `PROTEUS_MCP_ALLOWED_ROOTS`。库目录不可访问、安装版本不匹配或目录中没有器件库时，查询会报错。扫描仅限第一层 LIB、IDX，不递归，不写入索引。

## 查询接口

发行 ZIP 中的 `device-queries-1.1.json` 保存两个工具的名称、说明、输入定义和只读标记。工具参数使用 JSON 对象。多余字段、空白型号、无效标识或不合规的分页值会被拒绝。客户端先检查 MCP 的 `isError`，再解析文本中的 JSON，确认 `ok=true`。业务错误包含 `ok=false`、`error_type` 和 `error`。

### proteus_search_devices

```json
{"model":"BC547","library":"BIPOLAR.LIB","package":"TO92/18","offset":0,"limit":20}
```

- 只需要 `model`，长度 1–64。型号忽略首尾空白和大小写，按全名匹配。可选 `library` 和 `package` 长度各为 1–128。建议用库文件名。
- `offset` 从 0 开始，默认 0。每页 `limit` 为 1–50 的整数，默认 20。用 `next_offset` 取下一页，值为 `null` 时结束。若 `inventory_sha256` 变化，从第一页重新查。
- `total` 和 `state` 描述过滤后的全部结果。`single` 为单项，`ambiguous` 为重名，`not_found` 为未命中。即使一页只有一行，也不能自动选择同名结果。旧型号 7SEG 不自动替换为 7SEG-BCD。
- `matches` 包含库路径、型号、封装、目录行号、索引状态和 `candidate_id`。若 `partial=true`，先按 `library_errors` 检查安装库，清单不完整时禁止确定唯一来源。

### proteus_device_info

提供 `model`，再从下列两种来源中选一种。

| 来源 | 参数 | 主要返回值 |
|---|---|---|
| 当前库候选 | `candidate_id`，直接复制上一步返回的 64 位小写十六进制标识 | `candidate`、`definition_sha256`、`variants`、`symbol_pins`。候选过期或库清单不完整时重新检索 |
| 工程内嵌定义 | `project_path`，可另附 `sdf_path`。相对路径从工作区解析 | `count`、`match`、`project_sha256`、`sdf_sha256`、`evidence_id`，以及可解析的封装和定义摘要 |

工程查询示例适用于包含 BC547 的工程副本。没有匹配网表时省略 `sdf_path`。

```json
{"model":"BC547","project_path":"Circuit.pdsprj","sdf_path":"native.SDF"}
```

详情中的 `capabilities` 与 `limitations` 描述读取证据。符号引脚不能证明隐藏电源和多单元映射完整。仅在返回 `sdf_endpoints` 时，才表示已核对该型号的端点。项目查询即使有结果，也要检查匹配状态和封装冲突。两个工具均返回 `write_enabled=false`，不启动桌面，不提供自动标定、放置、接线或仿真授权。

## 禁用查询与版本回退

只需关闭查询时，移除 `PROTEUS_MCP_DEVICE_LIBRARY` 及不再需要的库目录权限，重新连接并检查 35 个工具。回退到 1.0.0 时，先关闭自有桌面会话并断开 1.1.0 服务，恢复原 1.0.0 的 Python 路径和环境变量，再核对握手与 `proteus_status` 均为 `1.0.0`。无需删除工程、缓存或旧环境。DSH 插件独立维护。

## 桌面操作和诊断

连接后先运行 `proteus_doctor` 和 `proteus_status`，核对版本、允许目录和可选标定状态。只做查询时保留只读配置。需要使用原有桌面工具时，先移除无需使用的库目录权限，保留独立的工程副本，再取消只读设置并重启服务。用 `expected_job_id` 绑定上一步任务，预览后核对摘要再确认，结束时调用 `proteus_close`。切换版本不会回滚工程文件。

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
