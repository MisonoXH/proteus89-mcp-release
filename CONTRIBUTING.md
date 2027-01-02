# 从源码验证

使用 Windows PowerShell，进入干净检出的仓库根目录。建议使用 Python 3.12 x64。测试在临时目录构造输入，无需私有工程、元件库、标定资料或运行中的 Proteus。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pytest -q -m "not live"
```

`tests/test_offline_examples.py` 用六个公开示例复核离线布局、旋转、接线和工具定义。`tests/test_distribution.py` 检查正式归档和当前版本源码。验证旧版本源码时，请在对应标签的独立检出中运行同一套命令。修改运行时代码后，如需制作新发行物，请使用新版本号，并同步修改归档清单、摘要和测试。保留已发行包原始字节。

没有本机 MCU 标定和 P2 波形时，流水灯模块会跳过 6 项可选复验。其余测试使用合成数据、仓库夹具和正式包。此测试集不启动 Proteus，也不能证明当前机器满足桌面验收条件。

提交前检查 `git status --short` 和 `git diff --cached`。请检查作者及提交者邮箱设置。避免提交工作区、桌面截图、设备标定缓存、商业模型、工程与本地配置。最小测试输入请使用自行生成的虚构数据。

[安装指南](RELEASE.md) · [发行检查](docs/verification.md) · [安全说明](SECURITY.md)
