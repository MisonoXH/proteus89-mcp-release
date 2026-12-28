# 原生单步验证 · proteus_step

[工具参考](tools.md) · [运行环境](compatibility.md)

适合验证一个问题：从暂停状态开始，连续短按 1 到 3 次 STEP，状态栏显示的仿真时间是否每次都前进指定的量。每次确认均新建工程副本，执行完停止仿真、恢复动画设置并关闭副本。不同调用无法连续步进。

## 运行条件

- Proteus 8.9 SP2 `8.9.28501.0`，已标定的中文界面，125% 缩放，桌面已解锁。确认前关闭其他 Proteus 实例并解除现有 MCP 绑定。
- 工程与证据目录均在工作区内。仅接受下表中已验证的文件内容，改名不影响识别。样本和商业模型由用户自行提供。
- `duration_us` 只取 `100` 或 `1000`，默认 `1000`。整数 `steps` 为 1 到 3，默认 1。10 µs 与 1 µs 未开放。收紧最大 SPICE 步长会影响部分模拟读数，工具保留工程原值。

| 样本 | SHA-256 |
|---|---|
| 555 | `331a5a2f696b917af0aeb3fb5e6a1772acd71f340a85636924bc80bb5240f79b` |
| Counter | `982d1dedf2ef6e57d72c0351bd852fba99e9f62b00a7a6b1cceafa469f77a995` |
| AT89C51 · 12 MHz | `dbeccaf435fd55304bba122d814f4f55fe03f64dc2bd600e53708389d63c47bd` |
| AT89C51 同目录的 P2.hex | `51f5e02d9dd42a5ef55e3c2806aabf4241b8d4701831e8f499b64f73427311f0` |

## 调用示例

先用 `proteus_step` 预览。此阶段只检查输入文件和参数，可在只读模式下执行，不启动 Proteus。

```json
{"project_path":"Counter.pdsprj","duration_us":100,"steps":3}
```

确认预览中的工程、步长和次数。在允许写入的服务上再次调用同一工具，将返回的 `plan_sha256` 原样填入下方占位处。变更路径、固件、工程内容或步进参数后需重新预览。

```json
{
  "project_path": "Counter.pdsprj",
  "duration_us": 100,
  "steps": 3,
  "confirm": true,
  "expected_plan_sha256": "<上一步的 plan_sha256>"
}
```

## 解读结果

- 同时检查 `ok`、`verified`、`restored` 和 `closed`。使用返回的 `job_id` 调用 `proteus_task_status`，确认任务为 `succeeded` 且证据为 `current`。
- `start_ns` 和 `end_ns` 记录起始和最终显示时间，`deltas_ns` 记录各步增量。以首次暂停读数为起点，允许非零。纳秒是换算单位，实际显示分辨率见报告，不能据此推断求解器精度。
- `directory` 指向本机证据目录。`original.json` 保存初始配置，`report.json` 记录配置回读、时间观察和关闭结果。对照 `stepN.png` 与 `heldN.png` 可检查暂停后时间是否稳定。
- 遇到超步、复读变化或界面不匹配，立即停止后续步进。查看错误的 `details`、失败证据包与桌面状态。若配置恢复或关闭未确认，先人工核对原始设置及窗口归属，禁止自动重发。
