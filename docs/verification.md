# 发行校验与依赖

[返回首页](../README.md) · [离线测试](../CONTRIBUTING.md)

## 归档摘要

| 文件 | SHA-256 | 下载 |
|---|---|---|
| [proteus89-mcp-1.2.0.zip](../dist/proteus89-mcp-1.2.0.zip) | `1c95b0fcbad2914f0b88693e0cb108b105cf0e268a1528f643f70bfe354d8987` | [校验文件](../dist/proteus89-mcp-1.2.0.zip.sha256) |
| [proteus89_mcp-1.2.0-py3-none-any.whl](../dist/proteus89_mcp-1.2.0-py3-none-any.whl) | `c495c2f20f86665ee8301084bd4c692f9daed6d41b8efe4ad7d26f2afa4a5be4` | [校验文件](../dist/proteus89_mcp-1.2.0-py3-none-any.whl.sha256) |
| [proteus89_mcp-1.1.0-py3-none-any.whl](../dist/proteus89_mcp-1.1.0-py3-none-any.whl) | `7c8d7d9091ea3b9fe1e8578e606a04a1ac1d820608624c5458ac6ffeb0b263d1` | [校验文件](../dist/proteus89_mcp-1.1.0-py3-none-any.whl.sha256) |
| [proteus89-mcp-1.1.0.zip](../dist/proteus89-mcp-1.1.0.zip) | `183591a767909ea69c037fdf3704e6d6bf3f8fc8f4275fcfcc15690f366bd04c` | [校验文件](../dist/proteus89-mcp-1.1.0.zip.sha256) |
| [proteus89_mcp-1.0.0-py3-none-any.whl](../dist/proteus89_mcp-1.0.0-py3-none-any.whl) | `5fe02972813a0c280fecb50232ce8ed2844d270dd3cdbcdd2221fdfc0823a139` | [校验文件](../dist/proteus89_mcp-1.0.0-py3-none-any.whl.sha256) |
| [proteus89-mcp-1.0.0.zip](../dist/proteus89-mcp-1.0.0.zip) | `4948fb4bf8688b912ac2f0d04213f194dc296060c29bc3e40f3e2404144d5902` | [校验文件](../dist/proteus89-mcp-1.0.0.zip.sha256) |

使用 PowerShell 执行 `Get-FileHash -Algorithm SHA256 -LiteralPath .\文件名`，将结果与表中摘要及配套校验文件核对。请勿安装校验失败的文件。ZIP 内含独立 wheel 和校验文件，解压后再核对一次。

## 可复核的内容

每个版本的标签包含对应的源码和安装指南。测试逐字节对比 ZIP 中的 wheel 与独立文件，校验内部 RECORD、许可证、模块集合、版本和客户端默认只读设置。文本摘要按哈希及文件名比较，兼容 LF 和 CRLF。发行包中的相对文档链接以仓库为基准，独立下载后可在此查看[研究与归属说明](research.md)。

## 离线生成验收

1.2.0 在 Windows 11、Python 3.12.14 及一套中文 Proteus 8.9 SP2 上核对。跨安装兼容性未经验证。新建空白工程时，建议在隔离副本常规保存一次，再按[安装指南](../RELEASE.md)预检。向导刚生成的空白件可能因 DSN 与 XML 记录时间不一致而被拒绝。

| 样图 | 原生保存重开与完整 SDF | 原生 ERC |
|---|---|---|
| [旋转 RC](../examples/offline-rc-edit.json) | 8 脚、4 网 | 无错误 |
| [LED 三通](../examples/offline-led-branch.json) | 6 脚、3 网 | 无错误 |
| [原线双分支](../examples/offline-rc-taps.json) | 12 脚、6 网 | 无错误 |
| [AT89C51](../examples/offline-at89c51.json) | 48 脚、40 网，含隐式电源脚 | `U1.XTAL1` 未驱动，无固件 |
| [三级 NOT](../examples/offline-not-chain.json) | 6 脚、4 网 | `U1.D` 未驱动 |

表格记录开发期间的原生验证。正式包的五种布局离线复核了上述样图保存前与重开后的全部 80 个引脚分组。结构验证不代表仿真通过。安装测试覆盖 1.1.0 升级、1.2.0 只读拒绝与三个 RC 副本的创建和复用、回退至 1.1.0。普通服务的 35 和 37 项工具定义在切换前后保持一致。

仓库内的[示例测试](../tests/test_offline_examples.py)可在无工程或元件库时复核六个请求的逻辑布局、网络和接口。原生验证所用的工程、库和本机证据均不随包分发。

## 依赖范围

项目采用 [MIT](../LICENSE)。直接运行依赖为 `mcp`、`pydantic`、`pywin32`、`Pillow` 和 `psutil`，具体版本范围见 [pyproject.toml](../pyproject.toml)。此外使用 `setuptools` 构建、`pytest` 测试。各第三方项目保留各自的许可证，参见 [NOTICE](../NOTICE.md)。

发行 wheel 只包含本项目模块和包元数据。安装时解析第三方依赖，实际版本可能随时间变化。请使用受维护的 Python 构建，核对依赖更新，运行 `python -m pip check` 并根据需要保存环境清单。
