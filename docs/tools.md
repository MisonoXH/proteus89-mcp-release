# MCP 工具与桌面操作

[返回项目首页](../README.md) · [安装指南](../RELEASE.md) · [兼容性](compatibility.md)

Python 1.2.0 提供两个独立的 stdio 服务。普通服务默认提供 35 个 MCP 工具，配置本地元件库后可用 37 个。桌面操作请使用工程副本。

## 离线生成原理图

使用 `python -m proteus89_mcp.offline_server` 和[离线配置](../examples/mcp-config.offline.json)。先按[安装指南](../RELEASE.md)检查空白工程与授权库。五个工具的参数和权限以[接口文件](offline-tools-1.2.json)为准。

| 工具 | 用法 |
|---|---|
| `proteus_offline_devices` | 查看通过核验的型号、引脚、允许角度和副本写入权限 |
| `proteus_place_devices` | 以 `devices` 创建或扩展离线图，可同时提交 `connections`。见 [RC](../examples/offline-rc.json) 和[双分支](../examples/offline-rc-taps.json) |
| `proteus_connect_pins` | 提交 `source_job_id` 和 `connections` 继续接线。可用点对点、三通、已有导线接入、多端点或电源端子 |
| `proteus_edit_devices` | 按位号改值、移动或旋转。已连线的元件需要明确允许重排关联走线，见[旋转示例](../examples/offline-rc-edit.json) |
| `proteus_task_status` | 以 `job_id` 查看离线回读、回执和工程是否仍有效 |

离线工具不启动 Proteus。三个绘图操作先预览，生成副本时须在专用工作区启用 `--allow-copies`、解除强制只读，并提交与当前预览匹配的确认和摘要。遇到未决结果或来源变化时，先核对任务记录。不要用新目录或不同请求绕过未决状态。

以下章节介绍普通服务。两种服务的工作区和权限分别配置。

## 普通服务的可选查询

[配置本地库](../RELEASE.md)后增加以下两个工具。默认 35 个工具的名称和输入定义保持不变。对应的[接口定义文件](device-queries-1.1.json)随发行 ZIP 提供。

| 工具 | 输入 | 判读结果 |
|---|---|---|
| `proteus_search_devices` | `model` 必填。可按 `library`、`package` 过滤，用 `offset`、`limit` 翻页 | 先看 `partial`，再看 `state` 和 `total`。重名时按库和封装核对 `candidate_id` |
| `proteus_device_info` | 同一 `model` 加 `candidate_id` 或 `project_path`，两者互斥。工程模式可附 `sdf_path` | 核对 `capabilities` 与 `limitations`。工程模式还返回 `match`，候选模式提供 `symbol_pins` |

两个工具成功时都返回 `write_enabled=false`，不写入工程、缓存或任务记录，也不启动 Proteus。`candidate_id` 用于核对候选详情，不能作为放置指令。关闭只读模式也不会增加自动标定或放置工具。

## 固定布局生成与布针

`proteus_generate_circuit` 根据 `plan.kind` 选择预先验证的布局，可调整该布局允许的参数。它不接受任意型号、元件坐标列表或自由连接关系。

| `plan.kind` | 对应布局 |
|---|---|
| `rc`、`divider` | RC 电路、分压器 |
| `NOT`、`NAND_2`、`NAND_3` | 反相器、二输入和三输入与非门 |
| `counter` | 74LS390 计数器 |
| `at89c51`、`at89c52` | 对应单片机固定布局，需匹配的固件 |

`proteus_place_probes` 按别名和已有引脚的映射添加 1 至 8 个电压或数字探针。该工具不放置新的电路元件。

两项操作在预览时就会检查[本机标定资料](compatibility.md#工程与标定)。先保持 `confirm=false` 预览，核对结果后，在允许写入的服务中将 `project_sha256` 填入 `expected_sha256`，并设置 `confirm=true` 生成新副本。预览通过后仍需用原生网表或仿真结果复核。

[BC547 实验与路线图](roadmap.md)记录了特定副本上的单元件放置验证。公开工具清单暂不包含该实验。

## 功能概览

| 能力 | MCP 工具 | 说明 |
|---|---|---|
| 环境诊断 | `proteus_doctor`, `proteus_status` | 注册表发现安装、核对文件版本/产品版本、允许根目录、桌面会话、运行中的进程 |
| 任务与失效检查 | `proteus_task_status` | 按 `job_id` 查询执行结果、文件变化和桌面会话修订号。省略编号查询本服务最近任务 |
| 工程与历史复验 | `proteus_validate_circuit`, `proteus_verify_rc`, `proteus_verify_chaser` | 对照参考 SDF，复核指定 RC 或 6/12 MHz AT89C51 建图任务与历史原生数据 |
| 重新采集 | `proteus_verify_reopened_chaser` | 对已保存重开的 12 MHz 自有工程执行原生 ERC、SDF 和 P2 图表验证 |
| 回滚与弹窗恢复 | `proteus_rollback`, `proteus_recover_dialog` | 对已确认的工程保存做离线回滚，或取消已识别的网表编译器弹窗。两者均先预览、核对摘要后确认 |
| 生命周期 | `proteus_open`, `proteus_attach`, `proteus_close` | 打开允许根目录内的 `.pdsprj` 副本并托管进程；或附加到已有实例；附加模式只解除关联、不关闭用户的 Proteus |
| 观察 | `proteus_inspect`, `proteus_screenshot` | 原生窗口/对话框、Proteus Qt 顶层窗口和菜单；默认精简的 inspect（`compact` 可选）；用物理像素的 `PrintWindow` 截图并返回 PNG、DPI 元数据与单次使用的 `snapshot_id` |
| 原生网表 | `proteus_export_netlist`, `proteus_read_netlist` | 用 Proteus 自己的 Logical / Whole Design / Expand / SDF 编译器导出、解析、校验 `PARTLIST` 与 `NETLIST` |
| 修改参数 | `proteus_set_properties` | 基线身份守卫的 **ASCII Data Import**；全量 SDF 前后差异验证，`verified=true` 才代表仅请求的顶层字段变化；意外差异自动 Undo 并报错 |
| 保存 | `proteus_save` | 发送原生保存命令、只自动确认 8.9 的“version 8.xx format”提示、校验保存后的 ZIP 容器 |
| 仿真 | `proteus_simulation` | 启停、暂停、继续，按状态栏及调试菜单判定状态，回读界面仿真时间 |
| 受限单步 | [`proteus_step`](step.md) | 固定工程副本，100 µs 或 1 ms，1 至 3 步，逐步复读，完成后自动恢复设置和关闭 |
| 固件校验与替换 | `proteus_validate_hex`, `proteus_replace_firmware` | 校验 AT89C51/52 的 Intel HEX，在受支持的单页工程副本中替换固件 |
| [固定布局生成与布针](#固定布局生成与布针) | `proteus_generate_circuit`、`proteus_place_probes` | 依赖本机标定资料，先预览，再按摘要确认新副本 |
| 追加图表表达式 | `proteus_append_graph_expressions` | 仅对标定 Rescap 第 3 张 TIME 图追加反向压差或功率曲线，预览确认后写新副本 |
| 图表和参数 | `proteus_list_graphs`, `proteus_read_graph_cache` | 查看时域、频域图及层次实例值，按通道分页读取文件缓存 |
| 原生采集 | `proteus_capture_waveform`, `proteus_read_waveform` | 预览后用摘要确认，独立副本复算两次，校验原始文件与网表后分页读回 |
| 低层交互 | `proteus_click`, `proteus_hover`, `proteus_keys`, `proteus_type`, `proteus_menu` | 需要新鲜截图令牌的坐标点击/真实悬停/快捷键/Unicode 文本输入，以及专家级原生菜单命令逃生口 |
| 文件检查 | `proteus_project_info` | 只读检查 `.pdsprj`（ZIP）元数据、ZIP CRC、SHA-256、文件格式版本 |

### 环境变量

| 变量 | 默认 | 作用 |
|---|---|---|
| `PROTEUS_MCP_WORKSPACE` | 服务器工作目录 | 工具的基准目录；相对路径相对它解析 |
| `PROTEUS_MCP_DEVICE_LIBRARY` | 未设置 | 指向允许访问的本机元件库目录，启用两个只读查询工具 |
| `PROTEUS89_CALIBRATION_ROOT` | 源码树默认使用仓库的 `workspace` | 使用 wheel 时显式指定已有标定资料的根目录，重启服务后生效。仅添加必要的目录权限 |
| `PROTEUS_MCP_ALLOWED_ROOTS` | 等于 workspace | 以 `;` 分隔的允许读写根目录；工作区会自动包含在内 |
| `PROTEUS_MCP_ARTIFACTS` | `<workspace>\.proteus-mcp` | 截图、ADI、导出和错误日志目录 |
| `PROTEUS_MCP_EXE` | 注册表/常见路径发现 | 显式指定 `...\BIN\PDS.EXE`（多版本共存时使用） |
| `PROTEUS_MCP_READ_ONLY` | `0` | `1` 时阻止保存、属性修改、菜单、仿真、低层输入等写入/控制路径 |
| `PROTEUS_MCP_SNAPSHOT_TTL` | `120` | 截图令牌有效秒数（5–3600） |
| `PROTEUS_MCP_TIMEOUT` | `20` | 单个 UI 流程的等待秒数（1–300） |

所有通过工具的路径（工程、网表、截图输出）都必须解析到允许根目录内。工具生成的截图/ADI/导出文件默认写入 `<workspace>\.proteus-mcp\...`。

## 推荐工作流

1. **先诊断**：调用 `proteus_doctor`、`proteus_status`。确认 `ProductVersion=8.9 SP2`、允许根目录和工作区正确。
2. **打开一个副本**：`proteus_open({"project":"workspace\\demo.pdsprj"})`。不要直接打开需要保留的原稿；`proteus_save` 会实际写回打开的工程。
3. **观察**：`proteus_inspect` 看窗口/对话框/启用的菜单；`proteus_screenshot(scope="main")` 看画布并取得 `snapshot_id`。
4. **结构化读**：`proteus_export_netlist` 或带 `include_details=false` 的快速版本。返回 `parts`、`nets`、各网络的 `pins`/`terminals`、计数与 SHA-256。
5. **结构化改**：例如 `proteus_set_properties({"updates":{"R1":{"VALUE":"7k5"}},"verify":true})`。工具先导出基线 SDF，生成带 `REF + DEVICE + 旧 VALUE + PACKAGE` 的 ADI 守卫，走原生导入，再导出并逐项比较整份 SDF。检查返回的 `verification.verified`、`changed_parts`、`unexpected_changes` 和 `guard`：只有 `verified=true` 才表示请求字段匹配、其它 part/net/document 全部未变（此改动仍在内存中）。若出现意外差异，工具会自动 Undo 并返回 `ok=false`；若 `details.rollback.status="failed"`，**不要保存**，按 hint 丢弃未保存改动。
6. **保存**：`proteus_save()`；工具只自动确认 8.9 的文件格式警告（`File will be saved in version 8.xx format`），校验保存后的 ZIP。**再次导出网表确认持久化结果。**
7. **仿真**：`proteus_simulation({"action":"start"})` → 截图/等待 → `pause` → `resume` → `stop`。动作返回 `confirmed` 和实际观察的 `state`。用 `status` 读取 `simulation_time_s` 与 `time_source`。读不到时分别为 null 和 `unknown`。超时后先查状态，再决定是否继续。
8. **结束**：`proteus_close()`。对于 `proteus_attach` 附加的用户进程只解除关联；对于 `proteus_open` 启动的进程则正常退出。未保存改动时工具不会静默丢弃：需 `proteus_save()`、`discard_unsaved=true` 或 `save_first=true`。

### 低层输入（可选）

`proteus_click` / `proteus_hover` 的 `x`/`y` 是**该次 `proteus_screenshot` 返回图片的物理像素坐标**（左上角原点）；0.1.2 起进程是 per-monitor-v2 DPI-aware，窗口矩形、`PrintWindow` 图和光标坐标同一口径。`snapshot_id` 单次使用，有 TTL，并且要求窗口仍然可见、尺寸未变、未被模态对话框禁用、目标像素当前确实命中该窗口。点击/悬停/按键/输入前会把目标窗口置前并置顶；这些工具需要占用桌面焦点，其他桌面自动化不要同时操作 Proteus。

### GUI 自动化 0.1.2 的用法要点

- **先看 Qt 窗口**：`proteus_inspect()` 默认不再倾倒主窗口工具栏子控件，只列顶层窗口（对话框排前）和可见对话框控件。`proteus_inspect(compact=true)` 只留窗口/目标概要；需要主窗口工具栏时显式 `include_widgets=true`，需要菜单时 `include_menus=true`。`proteus_screenshot(scope="active")` 返回真正前台的 Qt 向导/`Pick Devices`；`scope="dialog"` 也会包含它们。
- **坐标**：`screenshot` 元数据有 `window_rect`、`dwm_frame_bounds`、`dpi` 和 `coordinate_mapping`。截图坐标对应的屏幕坐标是 `window_rect.left + x, window_rect.top + y`；`window_rect` 比 DWM 可见框各多出不可见缩放边框（本机 125% 时截图 1550×996，DWM 1534×988）。不要把这套物理像素和旧版 1240×797 虚拟化截图混用。
- **通过低层鼠标工具操作界面**。以下步骤需要逐步核对画面，不能保证任意型号都能放置。在 DEVICES 列表选器件后，第一次点画布通常只挂起洋红色预览；移动真实指针（`proteus_hover` 或下一次 `proteus_click` 内置 dwell）到目标网格再点一次才会提交。`Pick Devices` 关闭后也可能先吃掉一次画布点击。每一步都重新 `proteus_screenshot`，看到预览再提交，并用 `proteus_export_netlist` 的 `parts`/`nets` 变化确认真正落子。右键取消预览，`Escape` 退出模式。`dispatched=true` 永远不等于已提交。
- **Qt 文本**：快速 `KEYEVENTF_UNICODE` 输入在向导的路径 QLineEdit 上可能被自动补全改写；发现这种情况请重新截图后 `proteus_type(via_clipboard=true)`（会替换剪贴板文本）。本次实机用剪贴板粘贴得到精确路径并完成向导。
- **自动重新绑定**：`New Project` 向导完成或 `File → Open` 后，`proteus_status`/`inspect` 会按窗口标题从 Proteus MRU、前一目录、允许根目录唯一匹配中找回当前工程，`target.project_path_source` 标明来源；不需要先关闭再 `proteus_open`。无法唯一确定时仍会明确给出 `project_verified=false`。
- **关闭语义**：`proteus_menu(315)` 等导致目标窗口销毁时返回 `dispatched=true, target_closed=true, simulation=null` 并清除 target，不再误报失败。

`proteus_keys` 支持 `Escape`、`Enter`、`Tab`、`F1`–`F24`、字母/数字和 `ctrl+s`、`shift+F10` 这类组合；`proteus_type` 默认使用 `KEYEVENTF_UNICODE` 发送 Unicode 文本，换行/制表符变成 Enter/Tab；`via_clipboard=true` 改为原子粘贴。`proteus_click` 的 `dwell_ms` 默认 120（0–2000）。若操作可能已经发出，服务不会自动重放。操作后请重新截图确认。

原生菜单命令逃生口 `proteus_menu` 的 8.9 SP2 常用 ID：**516** 保存工程、**59** 编译网络表、**56** ASCII 数据输入工具、**560** 运行仿真（也用于继续）、**565** 暂停仿真、**566** 停止仿真、**567** 单步。`proteus_inspect(include_menus=true)` 会返回当前窗口的全部可用命令和排序后的路径。

## 对协议安全的处理

- **不自动确认未知对话框**：服务只认自己启动的特定流程（网表编译选项、文件对话框、SDF 另存、保存格式警告）。其他弹窗会作为错误/窗口状态留给调用者检查。
- **文件访问边界**：工程、网表、截图输出都在 `PROTEUS_MCP_ALLOWED_ROOTS` 内；导出/截图输出默认不覆盖已有文件。
- **附加模式保底**：`proteus_attach` 不会关闭、保存或强制终止用户自己的 Proteus；新建/打开导致标题变化时会自动从 MRU、前目录或允许根目录唯一文件重新绑定当前 `.pdsprj`。若仍无法确认当前工程路径，`save`/`set_properties` 等已校验的改文件工具会拒绝；低层输入只操作已附加的窗口，且受只读模式控制。
- **状态透明**：保存的 `file_format=821/release=809/cdb_header_version=5`、模拟状态 `basis`、原生菜单指纹等信息都放进返回值，避免把猜测当事实。

## 已知边界

- 仅面向 **8.9 SP2** 的英文资源 ID 和已观察到的中文界面。Proteus 没有在此使用的公共 COM 自动化接口；本项目通过原生 Win32 窗口/菜单/控件和有文档化的界面流程工作。它不是官方 API，不保证其他构建或语言包同样适用。
- 支持已标定布局的结构化建图和指定板型的 HEX 替换。通用 `place/rotate/wire/bus` 编辑及任意工程自动布线仍不支持。
- `proteus_set_properties` 只处理可打印 ASCII 的属性、值；拒绝 `REF`/`DEVICE` 身份修改。目标必须是基线逻辑 SDF `PARTLIST` 中存在的叶级引用，层次父引用会被拒绝。`verified=true` 的含义是**原生逻辑 SDF 前后全量差异仅为请求的字段**：其余 part（含内部子件）的 device/value/properties、nets、document properties/modeldefs、counts 全都相等；它不是对 SDF 未导出的隐藏状态的数学证明。默认 `verify=true`；`verify=false` 会跳过修改后全量差异比较，返回 `verified:null` 且**不提供隔离保证**。详见[属性修改与验证](compatibility.md)。
- 支持已验证的原生图表和探针数据。`proteus_simulation` 读取运行状态和界面时钟，实时引脚回调尚未开放。
- 低层输入需要已解锁的交互桌面；锁屏、服务会话、隐藏桌面或并行桌面自动化会造成失败。原生菜单弹窗不包含在主窗口的 `PrintWindow` 截图里，应结合 `proteus_inspect` 或键盘/截图复查。
- `proteus_open` 只支持单目标；检测到别的 PDS.EXE 主窗口运行时要求先 `proteus_attach` 或关闭它，不会杀掉别人的进程。
- 8.9 的 Save Text 对话框可能给文件名自动追加 `.TXT`；`proteus_export_netlist` 会规范化成 `.TXT` 并返回真实路径。保存工程可能按 Proteus 自己的规则生成 `.pdsbak` 备份。
- Qt 窗口里只有带原生 HWND 的子控件能出现在 `inspect.controls`（`Pick Devices` 有 19 个，如 `keywordsEdit`/`resList`）；新建工程向导的页面是 alien widgets，没有子 HWND，需靠 `screenshot(scope="active")` 的标题（`新建工程向导: <页名>`）和图像确认。

### CLI（非 MCP 用途）

```powershell
.\.venv\Scripts\python.exe -m proteus89_mcp                       # 启动 stdio MCP server（默认）
.\.venv\Scripts\python.exe -m proteus89_mcp doctor                # 环境检查
.\.venv\Scripts\python.exe -m proteus89_mcp status                # 当前服务器/目标状态
.\.venv\Scripts\python.exe -m proteus89_mcp parse-netlist .\x.sdf.txt
.\.venv\Scripts\python.exe -m proteus89_mcp project-info .\x.pdsprj
```

若安装了可编辑包，也可直接运行 `.\.venv\Scripts\proteus89-mcp.exe`。
