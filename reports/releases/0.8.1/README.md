# CDS v0.8.1

OpenRouter 默认入口改为请求 `deepseek/deepseek-v4.1-flash-1214`，并自动跟随 DeepSeek Flash 后续快照。

2026-12-25 核对时，OpenRouter 上 1017 快照的服务商列表已不含 DeepSeek 官方和 Morph。向官方路由请求 1017，返回的模型是 1214，v0.8.0 因此以 `Upstream returned an incompatible model` 拒绝响应。1214 快照由 DeepSeek、Morph 和 PrimeIntellect 提供。

## 变更

- 出站请求、返回模型校验、图片回执和服务状态查询使用 1214。返回更旧的快照、其他系列或其他服务商仍会被拒绝。
- 网关启动后在后台读取 OpenRouter 官方别名 `~deepseek/deepseek-flash-latest`，之后每 6 小时检查一次。目标须属于 Flash 系列、支持图片和工具、上下文不小于 1M，且已由 DeepSeek 官方提供，才会用于新请求。查询失败时继续使用当前快照，10 分钟后重试。选择保存在 `provider-state/upstream-model.json`。
- DeepSeek 官方路由先行换成更新的 Flash 快照时，响应会被接受。Morph 和 PrimeIntellect 必须返回所请求的快照。
- 本地目录标识保留 `deepseek/deepseek-v4.1-flash-1017`。已发布的 P43 原生程序按这个名称启用子智能体与 Code Mode 工具，已有会话和推理回放证明也绑定该名称。界面显示名为 1214。
- `runtime status` 和 `runtime doctor` 新增 `upstream_model`。
- 新增 `runtime replay retire-unproven`。更换 OpenRouter key 且没有旧 key 时，用它登记本 home 已有会话里无法证明的推理项。续聊时只略过与登记内容完全一致的项，消息、回答和工具记录保留，会话文件不改写。未登记或被改动的项仍会拒绝。仍有旧 key 时优先用 `runtime replay migrate --prompt-previous-key` 保留推理。
- 三平台沿用 v0.8.0 的原生归档，无需重新编译。

## 验证范围

正式标签 `v0.8.1` 的安装源码 identity 为 `b3494aad0c99c9074002`。标签内的本页误写为验收提交 `90a72c5` 的 `79703c476b9a1bc302f5`。两者的程序代码相同，差异来自计入 identity 的 README。

以下托管验收在 `90a72c5` 上完成。正式标签另行重跑：[macOS 与 Linux](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/51805318704)、[Windows](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/51805308442)。

- macOS Apple Silicon：[托管环境](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/51803376140)完成安装、22 项原生检查和 3901 项离线回归，另有 70 项跳过。维护者的 Mac 上另以真实模型验证了新会话、旧会话续聊和并行子智能体，并从 1017 查询到 1214。
- Linux x86_64：[托管环境](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/51803376140)完成安装、22 项原生检查和 3902 项离线回归，另有 69 项跳过。没有进行真实模型对话。
- Windows x86_64：[托管环境](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/51803366210)从候选分支完成安装和 719 项回归，包括模型跟随与旧推理登记。没有进行真实模型对话。

[首轮 macOS 与 Linux 验收](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/51801934145)未通过：macOS 的验收脚本在 bash 3.2 下展开空参数失败，Linux 有一项测试因测试代码未关闭数据库连接而失败。[首轮 Windows 验收](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/51801924915)因从分支启动被流程拒绝。三处均与运行时代码无关，修正后重跑通过。
