# 发行校验与依赖

[返回首页](../README.md) · [离线测试](../CONTRIBUTING.md)

## 归档摘要

| 文件 | SHA-256 | 下载 |
|---|---|---|
| [proteus89_mcp-1.1.0-py3-none-any.whl](../dist/proteus89_mcp-1.1.0-py3-none-any.whl) | `7c8d7d9091ea3b9fe1e8578e606a04a1ac1d820608624c5458ac6ffeb0b263d1` | [校验文件](../dist/proteus89_mcp-1.1.0-py3-none-any.whl.sha256) |
| [proteus89-mcp-1.1.0.zip](../dist/proteus89-mcp-1.1.0.zip) | `183591a767909ea69c037fdf3704e6d6bf3f8fc8f4275fcfcc15690f366bd04c` | [校验文件](../dist/proteus89-mcp-1.1.0.zip.sha256) |
| [proteus89_mcp-1.0.0-py3-none-any.whl](../dist/proteus89_mcp-1.0.0-py3-none-any.whl) | `5fe02972813a0c280fecb50232ce8ed2844d270dd3cdbcdd2221fdfc0823a139` | [校验文件](../dist/proteus89_mcp-1.0.0-py3-none-any.whl.sha256) |
| [proteus89-mcp-1.0.0.zip](../dist/proteus89-mcp-1.0.0.zip) | `4948fb4bf8688b912ac2f0d04213f194dc296060c29bc3e40f3e2404144d5902` | [校验文件](../dist/proteus89-mcp-1.0.0.zip.sha256) |

使用 PowerShell 执行 `Get-FileHash -Algorithm SHA256 -LiteralPath .\文件名`，将结果与表中摘要及配套校验文件核对。请勿安装校验失败的文件。ZIP 内含独立 wheel 和校验文件，解压后再核对一次。

## 可复核的内容

每个版本的标签包含对应的源码和安装指南。测试逐字节对比 ZIP 中的 wheel 与独立文件，校验内部 RECORD、许可证、模块集合、版本和客户端默认只读设置。文本摘要按哈希及文件名比较，兼容 LF 和 CRLF。发行包中的相对文档链接以仓库为基准，独立下载后可在此查看[研究与归属说明](research.md)。

## 依赖范围

项目采用 [MIT](../LICENSE)。直接运行依赖为 `mcp`、`pydantic`、`pywin32`、`Pillow` 和 `psutil`，具体版本范围见 [pyproject.toml](../pyproject.toml)。此外使用 `setuptools` 构建、`pytest` 测试。各第三方项目保留各自的许可证，参见 [NOTICE](../NOTICE.md)。

发行 wheel 只包含本项目模块和包元数据。安装时解析第三方依赖，实际版本可能随时间变化。请使用受维护的 Python 构建，核对依赖更新，运行 `python -m pip check` 并根据需要保存环境清单。
