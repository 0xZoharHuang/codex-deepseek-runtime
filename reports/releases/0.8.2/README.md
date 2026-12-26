# CDS v0.8.2

修复请求记录增多后越用越慢的问题。Windows 上最明显，v0.8.1 及更早版本受影响。

## 原因

监督进程为判断是否还有会话在用，每轮循环都查一次状态为 `running` 的请求记录。`receipts` 没有可用索引，每次都要读完整张表。Windows 由监督进程接收连接，每轮只接一个，因此每个新连接都要先等一次全表读取。记录多、数据库又不在系统缓存里时，一次读取可达数秒，并行请求会一起等待。Linux 和 macOS 由工作进程接收连接，只多耗 CPU 和读盘。

## 变更

- `receipts` 增加两个索引：`receipts_running` 只包含进行中的请求，`receipts_context` 按会话和时间排列。首次启动时自动建立，旧版本仍可打开同一个库。
- 是否空闲改为按时间检查，最多每 2 秒一次，不再随每个连接执行。退出前仍会在持锁状态下复查。
- Windows 每轮接完所有等待中的连接，单批上限 128，与监听队列一致。
- 判断新会话、收尾未完成的请求和 `doctor` 回读记录也改用索引。

请求记录继续全部保留。已有会话的推理回放要核对原请求记录，按期限删除会让旧会话无法续聊。`runtime thread list` 和 `runtime thread show last` 仍会读完整张表，只在手动执行时发生。

## 验证范围

- 用 171,884 行、339 MB 的合成库在 macOS Apple Silicon 上测量，数据在系统缓存中：单次检查从 65.9 毫秒降到 0.5 毫秒，首次建立索引约 0.2 秒，库增大约 3 MB。
- `tests/test_receipt_growth.py` 用 10 万行的库检查查询计划和读取量，并覆盖旧库升级、按时间检查和成批接收连接。
- 安装源码 identity 为 `5b51ae122d0a9de6728c`。以下托管验收在提交 `b7651dc` 上完成，之后只补充本页。
- macOS Apple Silicon 与 Linux x86_64：[托管环境](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/51969519474)完成安装、各 22 项原生检查和离线回归。macOS 通过 3908 项、跳过 70 项，Linux 通过 3909 项、跳过 69 项。
- Windows x86_64：[托管环境](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/51969510451)完成安装和 726 项回归，包括上述大表测试。
- 维护者的 Mac 以真实模型验证了新会话、旧会话续聊和并行子智能体，空闲约 2 分钟后服务正常退出。

Windows 与 Linux 没有进行真实模型对话。数据库不在系统缓存时的耗时没有单独测量。
