# Proteus 8.9 SP2 MCP

在 Windows 上通过本地 stdio MCP 服务检查原理图、核对网表、运行仿真和读取波形。需要已授权的 Proteus 8 Professional 8.9 SP2。

**Python 1.1.0** 默认提供 35 个工具。配置本地元件库后，1.1.0 额外提供 `proteus_search_devices` 和 `proteus_device_info`，共 37 个工具。可先查型号和封装，再核对候选引脚及工程内嵌定义。[查询示例](RELEASE.md#查询接口) · [接口定义](docs/device-queries-1.1.json)

## 元件生成与放置限制

**查到型号不代表可以自动放置。** 1.1.0 的元件库接口只读。公开版没有按型号和坐标放置任意元件、自动补齐标定或自动布线的 MCP 工具。

| 想做的事 | 1.1.0 支持范围 |
|---|---|
| 查元件、封装和引脚 | 配置本机元件库后可查。引脚信息取决于库或工程内嵌定义，遇到同名型号要核对来源和封装。 |
| 生成电路 | `proteus_generate_circuit` 仅支持已标定的 RC、分压器、NOT、二输入或三输入 NAND、74LS390 计数器、AT89C51 和 AT89C52 固定布局。 |
| 修改已有工程 | 可在副本上修改受支持的属性。`proteus_place_probes` 用于给已有引脚加测量探针，不能用来添加元件。 |

**发行包和仓库都不附带标定数据。** 仅安装服务或指定元件库目录无法生成上述电路。生成和布针需要匹配的本机模板及标定记录，部分布局还需要固件。没有这些资料时，仍可检查已有工程、读取网表或查询已配置的元件库。[标定检查方法](docs/compatibility.md#工程与标定)

BC547 的自动标定和指定位置放置已在受限工程副本上分段通过实机验证，尚未作为 MCP 工具开放。[实验结果与后续路线图](docs/roadmap.md)

## 安装

| 版本 | 首次安装 | 已有 Python 环境 | 使用说明 |
|---|---|---|---|
| [v1.1.0](https://github.com/MisonoXH/proteus89-mcp-release/releases/tag/v1.1.0) | [ZIP](dist/proteus89-mcp-1.1.0.zip) · [摘要](dist/proteus89-mcp-1.1.0.zip.sha256) | [wheel](dist/proteus89_mcp-1.1.0-py3-none-any.whl) · [摘要](dist/proteus89_mcp-1.1.0-py3-none-any.whl.sha256) | [安装指南](RELEASE.md) |
| [v1.0.0](https://github.com/MisonoXH/proteus89-mcp-release/releases/tag/v1.0.0) | [ZIP](dist/proteus89-mcp-1.0.0.zip) · [摘要](dist/proteus89-mcp-1.0.0.zip.sha256) | [wheel](dist/proteus89_mcp-1.0.0-py3-none-any.whl) · [摘要](dist/proteus89_mcp-1.0.0-py3-none-any.whl.sha256) | [安装指南](docs/install-1.0.0.md) |

下载同一版本的安装包和摘要文件。可从版本页下载附件，或在仓库文件页面选择 **Download raw file**。GitHub 自动生成的 Source code 压缩包用于查看源码。

1. 按[安装指南](RELEASE.md)校验文件，在独立 Python 3.12 环境安装并运行 `pip check`。
2. 建立专用工作区，复制测试工程和依赖。修改[配置示例](examples/mcp-config.1.1.0.json)中的路径，先保留 `PROTEUS_MCP_READ_ONLY=1`。
3. 首次连接可把下面的指令交给客户端，确认工具可用且工作区指向正确的副本。

> 调用 proteus_doctor 和 proteus_status，检查版本、允许目录和桌面状态。然后用 proteus_project_info 查看工作区中 Circuit.pdsprj 的工程信息。不要启动仿真或保存工程。

## 使用前先确认

- 桌面验收环境为 Windows 11、简体中文、125% 单屏和 Proteus `8.9.28501.0`。使用桌面控制时保持解锁，避免同时操作键鼠。
- [受限单步](docs/step.md)只接受已验证内容的 555、Counter 和 12 MHz AT89C51 工程副本，步长为 100 µs 或 1 ms。每次确认最多 3 步。
- 本仓库不附带 Proteus、商业模型、工程样本、固件或插件运行时。请自行准备已获授权的本机资源。

[工具参考](docs/tools.md) · [兼容性与边界](docs/compatibility.md) · [发行校验](docs/verification.md) · [版本记录](CHANGELOG.md) · [开发和测试](CONTRIBUTING.md) · [安全说明](SECURITY.md)

本项目为非官方实现，与 Labcenter Electronics 无隶属关系。项目代码采用 [MIT 许可](LICENSE)。另见[第三方声明](NOTICE.md)、[依赖说明](docs/verification.md)和[设计参考](docs/research.md)。
