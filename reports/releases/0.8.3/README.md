# CDS v0.8.3

记录每次模型请求的大小和各阶段耗时，用来判断慢在上传、模型还是输出。请求的内容、路由和结果不变。

## 查看

```sh
codex-deepseek runtime requests       # 最近 20 次
codex-deepseek runtime requests 200   # 最近 200 次，上限 1000
```

命令只读，不启动服务。也可以直接读取 `provider-state/adapter.sqlite` 中 `receipts.timing` 的 JSON。

| 字段 | 含义 |
| --- | --- |
| `request_bytes` | 网关收到的请求体字节数 |
| `upstream_bytes` | 启用图片引用时实际外发的字节数。未启用时为空，外发大小与 `request_bytes` 接近 |
| `received_ms` | 收完请求体 |
| `sending_ms` | 准备完成，开始交给原生组件外发 |
| `headers_ms` | 收到上游响应头 |
| `first_event_ms` | 收到第一个模型事件 |
| `finished_ms` | 本次请求结束 |

时间都是从网关开始处理该请求算起的毫秒数。没有走到的阶段为空。

`sending_ms` 到 `headers_ms` 包含上传和上游响应前的等待。上传完成的时刻由原生组件掌握，目前不单独给出，可用不同大小的请求对比估算。

## 范围

- 只记录字节数和时间，不含提示词、图片或密钥。
- 记录写入失败时只留一条日志，不影响请求结果。请求中途进程退出时，该次没有耗时记录。
- 升级前的请求没有这项数据。旧版本仍可打开升级后的库。
- 超过网关 96 MiB 上限的请求在读取时即被拒绝，没有请求记录，因此也没有耗时。

## 验证

macOS Apple Silicon 完成离线回归，3921 项通过、84 项跳过。真实模型对比中，54 KB 的无图请求从开始外发到收到响应头约 3.7 秒；同一会话加入三张噪声图后请求为 17.3 MB，这一段约 158.7 秒，网关收取和准备共约 0.1 秒。后者受当时网络上传速度影响，只用来说明记录能区分慢在哪里。

安装源码 identity 为 `b21631803354ac761ae9`。以下托管验收在提交 `2ade056` 上完成，之后只补充本页。

- macOS Apple Silicon 与 Linux x86_64：[托管环境](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/51978864381)完成安装、各 22 项原生检查和离线回归。macOS 通过 3913 项、跳过 70 项，Linux 通过 3914 项、跳过 69 项。macOS 前两次因托管机器不足未能开始，第三次运行通过。
- Windows x86_64：[托管环境](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/51978855475)完成安装和 731 项回归，包括耗时记录测试。

Windows 与 Linux 没有进行真实模型对话。
