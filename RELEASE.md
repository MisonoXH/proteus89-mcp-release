# Proteus 8.9 SP2 MCP · Python 1.2.0 安装与离线生成

用一份常规保存的 DEFAULT 空白工程和匹配的本机授权元件库，就可以从器件清单和连接表生成新的原理图副本。生成、接线、旋转和回读都在本地完成，无需启动 Proteus。仅支持下表列出的器件和已登记的文件指纹。发行包不含 Proteus、元件库、工程、固件、标定缓存或本机证据。

| 用途 | 只读配置示例 | 服务及接口文件 |
|---|---|---|
| 从清单生成原理图 | `mcp-config.offline.json` | `proteus89_mcp.offline_server` 独立提供 5 个工具，参数与权限见 `offline-tools-1.2.json` |
| 沿用已有工程操作与查询 | `mcp-config.example.json` | `proteus89_mcp` 默认提供 35 个工具。按需配置本机库后增加 2 个只读查询，见 `device-queries-1.1.json` |

按用途选择入口。两个服务都有 `proteus_task_status`，查询离线任务时请使用离线服务。普通服务的库查询设置不会启用离线写入。两份配置示例都没有写入权限。

## 1. 在独立环境安装

从 [v1.2.0 发布页](https://github.com/MisonoXH/proteus89-mcp-release/releases/tag/v1.2.0) 下载 ZIP 和同名的 `.sha256` 校验文件。在 Windows PowerShell 中进入下载目录，示例为 `C:\ProteusMCP`。准备新的解压目录和独立的 Python 3.12 环境。保留既有的 1.1.0 环境。

```powershell
$ErrorActionPreference = 'Stop'
$zip = 'proteus89-mcp-1.2.0.zip'
if ((Get-FileHash -LiteralPath $zip -Algorithm SHA256).Hash -ne ((Get-Content "$zip.sha256") -split '\s+')[0]) { throw 'ZIP SHA-256 mismatch' }
Expand-Archive -LiteralPath $zip -DestinationPath .\release-1.2.0
$wheel = '.\release-1.2.0\proteus89_mcp-1.2.0-py3-none-any.whl'
if ((Get-FileHash -LiteralPath $wheel -Algorithm SHA256).Hash -ne ((Get-Content "$wheel.sha256") -split '\s+')[0]) { throw 'wheel SHA-256 mismatch' }
py -3.12 -m venv .venv-offline
$python = '.\.venv-offline\Scripts\python.exe'
& $python -I -m pip install $wheel
& $python -I -m pip check
& $python -I -m proteus89_mcp --version
```

预期版本为 `1.2.0`。离线安装时，请先另行备齐依赖 wheel，将安装命令换成 `& $python -I -m pip install --no-index --find-links .\deps $wheel`。运行时的原理图生成无需联网。实测环境为 Windows 11、Python 3.12.14、中文 Proteus 8.9 SP2（`8.9.28501.0`）。跨安装兼容性未经实测。

## 2. 用自己的空白工程和已授权元件库做只读检查

已有符合下表的空白件时直接使用。需要新建时，在 Proteus 8.9 SP2 选择原理图模板 `DEFAULT`，不创建 PCB 和固件项目。保留向导原件，在独立空白副本上常规保存一次并关闭。实测两份向导原件的 DSN 与 XML 相差 1 秒，这类输入会被拒绝。不要手改时间字段。

将以下两个示例路径改为实际路径。两项都由宿主明确指定。先验证电阻和电容，再核对全部五种器件。

```powershell
$blank = "C:\ProteusMCP\inputs\empty.pdsprj"
$library = "C:\Program Files (x86)\Labcenter Electronics\Proteus 8 Professional\DATA\LIBRARY"
$inputs = @("--blank-project", $blank, "--library-dir", $library)
& $python -I -B -X utf8 -m proteus89_mcp.offline_server @inputs --check-controls --models RES CAP
& $python -I -B -X utf8 -m proteus89_mcp.offline_server @inputs --check-controls
```

| 请求型号 | 必需文件，每组均需 `.LIB` 和 `.IDX` | 在内存中核对 |
|---|---|---|
| RES、CAP | `DEVICE` | RES40、CAP10 各自的单件与双件 |
| LED-RED | `ACTIVE`、`DEVICE` | D1 与 R1 的完整引脚表 |
| AT89C51 | `MCS8051` | 无固件的 DIL40，含隐藏电源脚 |
| NOT | `ACTIVE` | 三个未连线的 NOT |

`ready=true` 和退出码 0 只覆盖 `requested_models` 列出的型号。缺项时返回 1，查看 `devices` 和 `missing_calibrations`。空白件校验失败会停用全部型号。只接受登记过的完整库文件和索引，库名相同仍可能因版本不同被拒绝。工具不搜索其他目录，不写入输入文件或缓存，不启动 Proteus。`--models` 只用于此模式的预检，不改变服务能力。

`template_source=local_library` 时，`controls.blank_sha256` 对应实际空白件。每个器件的 `library_records` 列出库名、目录行号、整个 LIB 和 IDX 以及所用定义的 SHA-256。单件、双件或未接线对照的摘要来自内存重建，无须准备这七个文件。工具核对完整工程、日期、XML 身份和引脚表后才使用。只支持这些登记过的记录。

### 已有对照工程时的兼容入口

如已有整套或部分对照，可用 `--controls-dir` 核对登记原文件的 SHA-256，或用 `--local-controls-dir` 核对本机同源另存件的完整内容。两者都替换上面一整组 `--blank-project` 和 `--library-dir`。每次只选一种来源。保留输入目录与输出工作区的隔离。

下表列出已登记的电路内容，单位为 mm，坐标取器件锚点。所有对照来自同一个空白工程的独立副本，第 0 页，无导线，无额外器件。保留原生标签、属性、符号及完整 CDB 引脚表。相同名称和坐标不足以证明兼容。

| 文件 | 要求 |
|---|---|
| `empty.pdsprj` | 8.9 SP2 的空白原理图，默认 254 × 177.8 mm 页，含默认电源脚本 |
| `res-single.pdsprj`、`res-pair.pdsprj` | 单件为 RES40 的 R1，10k，(5.08, 10.16)，0°。双件保留 R1，新增同规格 R7，(50.80, 25.40) |
| `cap-single.pdsprj`、`cap-pair.pdsprj` | 单件为 CAP10 的 C1，1nF，(5.08, 10.16)，0°。双件保留 C1，新增同规格 C7，(50.80, 25.40) |
| `led-res.pdsprj` | D1 为 LED-RED，(0, 0)，270°。R1 为 RES40，10k，(30.48, 0)，0° |
| `at89c51.pdsprj` | U1 为 AT89C51，DIL40，(-104.14, 45.72)，0°，不载入固件 |
| `not.pdsprj` | U1、U2、U3 均为 NOT，0°。X 分别为 -45.72、5.08、55.88，Y 均为 45.72 |

```powershell
& $python -I -B -X utf8 -m proteus89_mcp.offline_server --local-controls-dir .\controls --check-controls
```

检查只读。全部五种型号可复现时返回 0，有缺项时返回 1。查看 `devices` 和 `missing_calibrations`，可用型号仍可单独预览。空白底图不匹配时所有型号都停用。若自备文件不通过，保留原件和错误，停止使用该型号。不要自行改写二进制记录或改摘要。

本机模式只接受已登记的完整内容指纹。核对 ZIP 成员、DSN 与 XML 关联时间及 UTC+08 创建和保存日期。各对照的创建记录和 XML 身份必须与所用底图一致。原生另存时间与 ZIP 压缩结果可以不同。确认计划绑定所有实际使用文件的原始 SHA-256。该检查不判定授权归属。

## 3. 预览与确认

解压目录内的 `offline-*.json` 是工具的请求参数示例。将 `mcp-config.offline.json` 中的解释器、工作区、空白件和库目录换成本机绝对路径。工作区需要预先存在。启用副本写入时，输出工作区不能是库目录或其子目录。配置示例强制只读。其他来源使用上一节的兼容入口。

1. 调用 `proteus_offline_devices` 查看已核对的型号、角度、引脚和 `copy_enabled`。
2. 将 `offline-rc.json` 发给 `proteus_place_devices`。也可先仅提交 `devices`，确认放置后以生成的 `job_id` 作为 `source_job_id`，将 `connections` 交给 `proteus_connect_pins`。
3. 核对 `plan.controls`、`plan.layout`、`plan.project_sha256`、路径和未接输入。`blocked_by=read_only` 时允许查看计划。计划为空、网络不符或出现未知变动时停止。
4. 准备生成时，宿主在离线服务的 `args` 中增加 `--allow-copies` 并解除该服务的强制只读，重启后检查 `copy_enabled=true`。`PROTEUS_MCP_READ_ONLY=1` 始终优先。在新会话中重新预览并核对计划，再用相同请求附加 `confirm=true`，将 `expected_plan_sha256` 设为本次预览的 `plan_sha256`。每次操作均独立确认。更换来源或输入内容后须重新预览。继续旧任务时使用原来的来源和文件。
5. 用 `proteus_task_status` 检查 `evidence.state=current` 和 `record_check.state=verified_offline`。重复计划复用原任务。遇到 `.pending`、中止或证据不一致，保留目录并核查回执和日志，不覆盖、不换目录重试。

### 在已接线的 RC 任务上继续

以下示例各自从 `offline-rc.json` 的四器件已接线结果出发。把 `<RC_JOB_ID>` 换成该结果的 `job_id`。示例只作预览。客户端先检查 MCP 的 `isError`，再解析返回文本中的 JSON，确认 `ok=true`。

| 请求文件 | 工具 | 预览应核对的内容 |
|---|---|---|
| `offline-rc-edit.json` | `proteus_edit_devices` | R1 旋转至 90°，C1 旋转至 270°。`reroute_attached=true` 允许重排关联导线。检查 `component_changes`、`route_changes` 和 4 个网络的端点 |
| `offline-rc-taps.json` | `proteus_place_devices` | 在已有导线上接两条分支，检查 `wire_splits`、三通和电源网络 |

RES 和 CAP 可旋转四个正交角度。LED-RED 限 270°，AT89C51 与 NOT 限 0°。第 0 页使用 2.54 mm 网格，最多 12 件、12 线。支持正交路径、三通、已有导线接入、多端点和 VCC/GND。新工程回读成功只说明结构符合预览。

`offline-led-branch.json` 展示 LED 三通。`offline-at89c51.json` 与 `offline-not-chain.json` 仅供结构检查，前者无时钟、无固件，后者无输入源。原生 ERC 分别报 `U1.XTAL1`、`U1.D` 无驱动。`unconnected_inputs` 只列无引线的可见输入脚。五类样图的验收仅覆盖工程结构、保存重开及网络核对，未验证仿真行为。

## 4. 普通服务与回退

普通服务的默认只读配置如下。仅使用离线绘图服务时可跳过此配置。

```json
{
  "mcpServers": {
    "proteus89": {
      "command": "C:\\ProteusMCP\\.venv-offline\\Scripts\\python.exe",
      "args": ["-I", "-B", "-X", "utf8", "-m", "proteus89_mcp"],
      "env": {
        "PROTEUS_MCP_WORKSPACE": "C:\\ProteusMCP\\projects",
        "PROTEUS_MCP_READ_ONLY": "1"
      }
    }
  }
}
```

沿用普通服务时，将 `mcp-config.example.json` 的解释器和工作区换成本机绝对路径。需要查询时，在该入口的 `env` 中把 `PROTEUS_MCP_DEVICE_LIBRARY` 和 `PROTEUS_MCP_ALLOWED_ROOTS` 同时设为获授权的本地库目录。重连后用 `proteus_status` 核对版本和只读状态，并检查 `proteus_search_devices` 与 `proteus_device_info` 已出现。这两项只读查询不授权标定或 GUI 放置。普通服务原有的 `proteus_generate_circuit` 仍需单独准备匹配的固定布局模板。

先保留任务目录、工程和回执，检查未决任务并停止独立服务。重新选择原有 1.1.0 环境的 `proteus89_mcp` 入口。若在临时环境原地验证回退，使用已核对的 1.1.0 wheel 重新安装后执行 `pip check` 并核对版本。1.1.0 的默认服务提供 35 个工具，显式指定本机元件库后有 37 个。它不包含离线服务入口，回退无需删除任何工程。
