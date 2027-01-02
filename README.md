# Proteus 8.9 SP2 MCP

**[Python 1.2.0](https://github.com/MisonoXH/proteus89-mcp-release/releases/tag/v1.2.0)** 可以从器件清单和连接表离线生成新的原理图副本。先在 Windows 上准备一份保存过的 DEFAULT 空白工程和匹配的 Proteus 8.9 SP2 授权元件库。预览和生成全程不操作桌面。

[安装与回退](RELEASE.md) · [离线工具](docs/tools.md#离线生成原理图) · [支持范围与路线图](docs/roadmap.md) · [发行校验](docs/verification.md)

## 选择服务

| 需求 | 入口 | 如何开始 |
|---|---|---|
| 离线放置、接线、旋转和查看生成任务 | `proteus89_mcp.offline_server`，独立提供 [5 个工具](docs/offline-tools-1.2.json) | [只读配置](examples/mcp-config.offline.json) · [空白工程与库预检](RELEASE.md) |
| 检查已有工程、读取网表、仿真和波形 | `proteus89_mcp`，默认 [35 个工具](docs/tools.md) | [普通服务配置](examples/mcp-config.1.2.json) |
| 查询本机型号、封装和引脚 | 普通服务配置元件库后增加 [2 个只读查询](docs/device-queries-1.1.json)，共 37 项 | [查询示例](docs/install-1.1.0.md#查询接口) |

两个服务各自提供 `proteus_task_status`。请在创建任务的服务中查询。两份配置均强制只读。

## 从 RC 电路开始

1. 按[安装指南](RELEASE.md)运行 `--check-controls --models RES CAP`。仅对已通过检查的型号继续。全部五种型号都通过时，也可尝试 LED、单片机和 NOT 示例。
2. 连接离线服务，调用 `proteus_offline_devices`。将 [RC 参数](examples/offline-rc.json)交给 `proteus_place_devices`，先查看四个器件、四条导线和四组网络。
3. 要创建副本，按安装指南显式启用 `--allow-copies` 并解除离线服务的强制只读。重连后重新预览，核对路径、网络和摘要。使用 `confirm=true` 及对应的 `expected_plan_sha256` 确认一次。
4. 将生成的 `job_id` 填入[旋转并调整走线](examples/offline-rc-edit.json)或[在原线上接入两条分支](examples/offline-rc-taps.json)的 `source_job_id`。两个示例均从第 3 步的结果出发，分别预览和确认。

还可预览 [LED 三通](examples/offline-led-branch.json)、[AT89C51](examples/offline-at89c51.json) 和[三级 NOT](examples/offline-not-chain.json)。后两例有未驱动的输入，仅供结构验证。五类样图均已核对原生保存重开及网表，未验证新图的仿真行为。

**支持范围**　RES 和 CAP 支持四个正交角度，LED-RED 限 270°，AT89C51 和 NOT 限 0°。限第 0 页、2.54 mm 网格、最多 12 件和 12 条线。仅在一套已授权安装上验证了登记过的输入。普通服务的固定布局生成与布针仍需要[单独的本机标定资料](docs/compatibility.md#工程与标定)。BC547 的 GUI 标定与放置仍属内部试验。

## 安装

| 版本 | 首次安装 | 已有 Python 环境 | 使用说明 |
|---|---|---|---|
| [v1.2.0](https://github.com/MisonoXH/proteus89-mcp-release/releases/tag/v1.2.0) | [ZIP](dist/proteus89-mcp-1.2.0.zip) · [摘要](dist/proteus89-mcp-1.2.0.zip.sha256) | [wheel](dist/proteus89_mcp-1.2.0-py3-none-any.whl) · [摘要](dist/proteus89_mcp-1.2.0-py3-none-any.whl.sha256) | [安装指南](RELEASE.md) |
| [v1.1.0](https://github.com/MisonoXH/proteus89-mcp-release/releases/tag/v1.1.0) | [ZIP](dist/proteus89-mcp-1.1.0.zip) · [摘要](dist/proteus89-mcp-1.1.0.zip.sha256) | [wheel](dist/proteus89_mcp-1.1.0-py3-none-any.whl) · [摘要](dist/proteus89_mcp-1.1.0-py3-none-any.whl.sha256) | [安装指南](docs/install-1.1.0.md) |
| [v1.0.0](https://github.com/MisonoXH/proteus89-mcp-release/releases/tag/v1.0.0) | [ZIP](dist/proteus89-mcp-1.0.0.zip) · [摘要](dist/proteus89-mcp-1.0.0.zip.sha256) | [wheel](dist/proteus89_mcp-1.0.0-py3-none-any.whl) · [摘要](dist/proteus89_mcp-1.0.0-py3-none-any.whl.sha256) | [安装指南](docs/install-1.0.0.md) |

下载同一版本的安装包和摘要文件。可从版本页下载附件，或在仓库文件页面选择 **Download raw file**。GitHub 自动生成的 Source code 压缩包用于查看源码。

普通服务首次连接时，可以先让客户端调用 `proteus_doctor` 和 `proteus_status`，核对版本、允许目录和桌面状态。确认目标为专用工作区中的工程副本后再继续。

## 使用前先确认

- 桌面验收环境为 Windows 11、简体中文、125% 单屏和 Proteus `8.9.28501.0`。使用桌面控制时保持解锁，避免同时操作键鼠。
- [受限单步](docs/step.md)只接受已验证内容的 555、Counter 和 12 MHz AT89C51 工程副本，步长为 100 µs 或 1 ms。每次确认最多 3 步。
- 本仓库不附带 Proteus、商业模型、工程样本、固件或插件运行时。请自行准备已获授权的本机资源。

[工具参考](docs/tools.md) · [兼容性与边界](docs/compatibility.md) · [发行校验](docs/verification.md) · [版本记录](CHANGELOG.md) · [开发和测试](CONTRIBUTING.md) · [安全说明](SECURITY.md)

本项目为非官方实现，与 Labcenter Electronics 无隶属关系。项目代码采用 [MIT 许可](LICENSE)。另见[第三方声明](NOTICE.md)、[依赖说明](docs/verification.md)和[设计参考](docs/research.md)。
