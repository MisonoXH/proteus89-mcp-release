# 公开项目调研与设计取舍

调研日期：2026-12-18。以下内容来自公开仓库的 README、文档、代码和许可证文件；版本与提交号是当时查看的快照。所有引用的项目均为第三方独立项目，不是官方文档。

## 为什么不能直接套用一个“Proteus MCP”

Proteus 8 Professional 没有面向普通用户的、稳定公开的跨版本 COM 自动化 API。公开项目大体形成了三条路线：

1. **纯界面驱动**：按可见窗口截图、原生菜单、键盘鼠标和控件操作。优点是不依赖工程文件内部布局；缺点是依赖交互桌面、速度慢、需要严格的状态校验。
2. **`.pdsprj` 离线二进制读写 + 原生工具校验**：解析 ZIP 中的 `PROJECT.XML`、`ROOT.DSN`、`ROOT.CDB`，生成/修改后交给 Proteus 打开并导出 SDF 验证。擅长批量摆放、连线、BOM；但文件结构随版本变化大，对 8.9 和 8.16 并不能共用同一套布局假设。
3. **进程内原生桥 / SDK / 内存指纹**：调用 Proteus DLL 的内部对象、注入探针或按版本匹配内存。可读按钮、探针和仿真时间，能力最强，但版本绑定和安全边界更严格。

本次目标被限定为 **8.9 SP2**，因此采用了“**原生工具语义化 + 严格校验的纯界面路径**”的组合：能通过 Proteus 自己的菜单/对话框完成的操作（保存、ADI、SDF 编译、仿真控制）不碰私有二进制；其他界面操作则走带一次性截图令牌的低层输入；没有实现通用离线原理图编辑。

## 各项目要点

### 1. Drawrain39/proteus-mcp

- 仓库：<https://github.com/Drawrain39/proteus-mcp>，快照 `bd2d8bc`，MIT。
- README 明确说明 live workflow 在 **Proteus 8.9 SP2** 与 Windows-MCP 0.8.9 上验证过。示例是 9 V 电池 + 1 kΩ + 红色 LED 的串联电路；MCU/固件和Proteus 9不在其已核实范围。
- 架构分层为 CircuitSpec 校验/规划 → mock/Windows run → 通过 Windows-MCP 子进程观察和点击 → 收集证据。`proteus_observe` 返回一个带 30 秒过期时间的 **单次使用 observation token**；`proteus_canvas_batch` 会核对前台窗口、边界和目标像素，失败后要求重新观察。
- 该项目的核心价值是“**观察和动作分离**”以及“**不能仅凭工具返回成功就断言电路正确**”的诚实状态模型。
- 局限：其 live 执行依赖额外的 Windows-MCP；完整从空白自动生成并仿真仅覆盖支持的简单拓扑。它也没有把 ADI/SDF 导出做成一个无需外部 MCP 的内置高层接口。

**本项目借鉴**：所有低层输入必须凭新鲜截图 token；token 一次性、过期作废、窗口移动/尺寸变化/遮挡/禁用都会拒绝；输入返回只说明“已发出”，需要重新截图；错误/状态描述要区分 `PASS/READY/UNVERIFIED` 之类的证据等级。

### 2. kudoumakoto6523-design/Proteus_automatic_package（proteus-automatic-api）

- 仓库：<https://github.com/kudoumakoto6523-design/Proteus_automatic_package>，快照 `7439819`，MIT。
- 作者在 Windows / **Proteus 8.16 SP3 (8.16.36097)** 上验证：通过 Proteus 原生文件格式读写真实工程，调用原生网表编译器、控制仿真、读取按钮开关。运行时主要是标准库 + 安装好的 Proteus。
- 有清晰的 `IMPLEMENTATION.md`：结构写入针对 CDB v7、FILEVER 840/847；仿真控制和交互读取只接受已验证的 8.16 DLL 指纹。它明确说明了版本能力限制，没有把 8.16 的指纹套到别的版本。
- 它证明了 **ASCII Data Import** 可作为可靠的原生属性修改通道，并用重新导出的逻辑 SDF 校验写入；还证明了保存/重开和网表核对能作为实际验收标准。
- 局限：其结构编辑和原生仿真读取并不支持 8.9；其 8.16 的二进制布局不能假定在 8.9 可用。

**本项目借鉴**：高层语义工具优先——设置属性后重新编译 SDF 回读，而不是相信界面上的文字；使用原生 SDF 编译器的 Logical / Whole Design / Expand / SDF 选项。没有复制其源码或版本指纹。

### 3. mahmoud-elghamry/proteus-mcp

- 仓库：<https://github.com/mahmoud-elghamry/proteus-mcp>，快照 `26b8f14`，MIT。
- 54 个工具，覆盖离线 `.pdsprj` 读取/修改、KiCad 导入、ERC、仿真控制、可选 `MCPBRIDGE.DLL` 探针/波形等。它本地完整测试的环境是 **Proteus 8.13.31525.0**；README 说其适配器也包含 8.16 支持。
- 其离线 `Project` 类在 `src/proteus_mcp/engine/proteus_project.py` 中有明确的格式前置条件：`ROOT.CDB` 必须是 **v7**、一页布局；组件编解码器(`component_codec.py`)要求 FILEVER 为 `830/840/847` 等被验证过的模板布局。它对未支持的对象会拒绝而不是猜着改写。
- 它还演示了通过原生命令 ID 发送菜单命令、通过 Windows 文件对话框的控件 ID 操作、对 `{ok,error,hint}` 和 doctor 的设计。
- **本次实测**：8.9 SP2 保存后的样本是 `PROJECT.XML: FILEVER=821 RELEASE=809`，`ROOT.CDB` 头部版本为 **5**，与 8.13/8.16 的 v7 布局不同。因此不能直接拿该引擎来编辑 8.9 工程。

**本项目借鉴**：工具命名与分层思路、`ok/error/hint`、一个服务只维护一个目标、先 doctor 再操作、原生菜单命令 ID 的稳定性、严格区分“支持”与“猜测”的格式。

### 4. jackmaikr4-sketch/keil-proteus-automation-skill-mcp

- 仓库：<https://github.com/jackmaikr4-sketch/keil-proteus-automation-skill-mcp>，快照 `c081442`，MIT。它在 Keil 5.29 + Proteus 8.13 上验证。
- 覆盖 Keil 编译、Proteus 工程/固件、选件、布局、批量点击、网表验收等。界面桥接使用 Windows UI Automation、原生控件消息和限定窗口的输入；有根目录白名单、截图 token（同会话、60 秒、单次使用、窗口几何校验）、不会自动确认未知弹窗等约束。
- 其经验说明：文件对话框最好按控件 ID/类而不是界面语言标签；Netlist 导出是检查连接是否正确的有效原生依据；把“已发送输入”和“已验证状态”分开报告。

**本项目借鉴**：根目录白名单、通过控件 ID 和 `BM_CLICK` 驱动原生对话框、截图令牌边界；在本项目中不需要 Node 或常驻 PowerShell helper，而是直接由 Python/pywin32 实现这些操作。

### 5. chen0416ccc-cpu/Proteus-MCP

- 仓库：<https://github.com/chen0416ccc-cpu/Proteus-MCP>，快照 `abc1818`，MIT。
- 功能最接近“从零生成电路”的完整 EDA MCP：本机 `.LIB` 搜索、离线语义模型、自动布局/布线、ERC/DRC、BOM、固件编译、数字采样、数码管解码、PCB 等。README 的本机初始化部分提到需要 Proteus 9 的样例资源来准备原生种子。
- 它代表另一条路线：深度利用较新版本的本机资源和私有结构；代价是初始化、兼容范围与模块复杂度都高。

**本项目取舍**：不把路线 2/3 作为 v1 的必需依赖。把 8.9 的稳定原生能力（保存、ADI、SDF 编译、启停仿真）和可严格校验的 UI 输入做好；把自动布局/布线、BOM/ERC、探针波形、DLL 桥列为后续工作。

## 我们实际确认的 8.9 SP2 事实

这些事实来自本机 8.9 SP2 的可重复实验，而不是对其他版本项目的推测：

| 项目 | 实测结果 |
|---|---|
| 安装/版本 | 注册表 `HKLM\SOFTWARE\WOW6432Node\Labcenter Electronics\Proteus 8 Professional` 的 `Path` 可发现；`PDS.EXE` FileVersion `8.9.28501.0`；ProductVersion `8.9 SP2` |
| 打开/保存格式 | 8.9 的样本经保存后 `PROJECT.XML` 的 `FILEVER=821`, `RELEASE=809`；保存提示写的是 “version 8.21 format”；`ROOT.CDB` 头 4 字节为 5，即 CDB v5 |
| 逻辑 SDF | `*NETLIST`/`*PARTLIST` 可以用文本解析；555 样本有 32 parts / 29 nets / 96 pin endpoints / 6 terminal rows；允许 2 字段的终端/电源行和 3 字段的元件引脚行；本次导出的 555 文本是 UTF-8（无 BOM），解析器同时兼容 BOM 与 GB18030 回退 |
| 网表另存 | 从 NETLIST 查看器点击 Save As 弹经典文本保存对话框；输入 `foo.sdf` 实际生成 `foo.sdf.TXT` |
| 属性修改 | ASCII Data Import 的 `IF` 条件按设计每个 sheet 的对象求值：`IF REF="R1"` 会同时命中 555 模型子页里的本地 R1（SDF 中为 `U1_R1`/`U2_R1`）。加上 `DEVICE`/旧 `VALUE`/`PACKAGE` 守卫可只命中顶层 R1；可靠验证必须比较修改前后整份 SDF，不能只核对目标值。详见 [属性验证说明](compatibility.md) |
| 保存 | 每次保存 8.9 都会弹出 8.21 格式警告；自动确认该已知警告后能保存；ZIP 可重新验证 |
| 仿真菜单 | 用 `WM_COMMAND` 560 开始/继续、565 暂停、566 停止；调用前 565/560 等 enabled 标志依赖 8.9 的延迟刷新，不可单独当作真实运行状态 |
| 停止后的编辑状态 | 仅用 `PostMessage(566)` 停止后，菜单中 ASCII Data Import 仍显示禁用；在把主窗口置前后发送 `Escape` 可让编辑 UI 重新可用。工具已封装此步骤并重新读标志 |

详见 [compatibility.md](compatibility.md) 和 [发行复核](verification.md)。

## 本次架构结论

1. **从主路径移除对额外桌面 MCP 的依赖**：服务自身用 `pywin32`/`ctypes` 实现窗口、菜单、截图与输入；高层工具完全不需要截图坐标。
2. **用原生输出作事实来源**：属性修改的验证来自修改前后两份 Proteus 编译的完整逻辑 SDF（仅请求字段不同才 verified；意外差异触发 Undo）；保存验证来自重新读取 ZIP 并检查 CRC/元数据；不是从屏幕文字猜。
3. **可验证目标边界**：只操作 `PROTEUS_MCP_ALLOWED_ROOTS` 内的路径；`proteus_open` 可核对从命令行传入的工程；附加模式只读可做，写入需路径与标题匹配且可验证。
4. **所有 UI 输入必须可追溯**：截图 token 对应具体窗口、矩形和图像哈希；先核对再发送；单次使用。
5. **诚实的状态模型**：8.9 的仿真状态是启发式；无法纯靠菜单区分暂停/继续时，用最近命令提示，并在没有提示时返回 `running_or_paused`，而不是编造确定状态。
