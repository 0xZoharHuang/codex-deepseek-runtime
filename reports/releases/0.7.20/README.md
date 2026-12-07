# CDS v0.7.20

本版修复失败的流式响应把没有完成证明的模型项写进 Codex 历史的问题。CDS 从一条响应的第一个 `response.output_item.done` 开始保留后续事件，由网关校验 `response.completed` 并写入完成证明后，按原顺序交给原生 Codex。长流在提交点之前继续转发预览。有持续上游活动的长尾会发送原生可忽略的进度帧。工具在响应提交后由原生运行时派发。

失败、上游中断和取消都会舍弃待提交项。仍连通时，失败终止事件的 `output` 为空。`response.incomplete` 保留原始状态、原因和用量，`output` 同样为空，沿用 Codex 对 `interrupted` 的控制流。下游已经断开时记录取消。旧历史和真实 peer、continuation 的路由规则保持原样。HTTP 错误仍按原 HTTP 路径返回。

## Windows 交付

- 原生包继续使用 v0.7.19 的 P42，包含原有 PowerShell 会话修复。这次只发布 Python 适配器变化，三平台原生构建配方与归档摘要一致。 [Windows 原生包](https://github.com/0xZoharHuang/codex-deepseek-runtime/releases/download/v0.7.19/codex-deepseek-native-0.7.19-x86_64-pc-windows-msvc.tar.gz)
- Windows 原生包的 SHA-256 为 `3f31b94d59eba95e609b5e08eb31767237d50eccb10eae90eea8d4aeb6577b3d`，大小 204200910 字节。
- 本版源码归档的 `install.py source_identity` 为 `2b92658aea7188c16afa`。部署窗口中确认旧进程退出后切换到新入口，再从现有 CDS home 按原 UUID 恢复。

## 验收

固定 Windows 包重新安装后，247 项定向测试通过，涵盖流内服务错误、适配器错误、断开、取消、正常流字节顺序、完成证明、原生工具派发及 opaque 恢复。macOS 的完整本地回归 3792 项通过，另有 70 项按环境条件跳过。 [Windows 验收](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/47763872399) · [Linux 与 macOS 安装验收](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/47763798569)

## 真实模型对照

固定 Codex P35 与独立安装的本版适配器，在 `deepseek/deepseek-v4.1-flash-1017`、`max` 并声明托管网页搜索的情况下，注入 HTTP 200 流内 `response.failed`。故障流含已发出的 reasoning done 和已声明的客户端工具 done。原生自行重试，原生入站 `input` 和发往提供方的 `input` 均相同，重试仍选 `deepseek / official_default`。客户端故障工具没有执行，真实模型完成回答。另有六种相邻协议故障也通过同路由、同输入和零副作用的原生恢复验收。 [脱敏回执](stream-commit-evidence.json)

另一项独立对照使用合成暗号和旧版 CDS。CDS 出站私有 trace 证实暗号进入 Responses 的 `reasoning.content`。同一回合内只追加工具回执的复测中，OpenRouter 的提供方请求回显显示 `assistant.reasoning_content` 为空。额外写入 `summary` 后结果一致。把暗号放入可见工具回执的正对照可以准确复述。该发现适用于本次测试的官方 DeepSeek 路由与请求形状。 [OpenRouter 出站回显文档](https://openrouter.ai/docs/api_reference/debugging)

单独报告的正常完成后路由变化缺少该次请求的原生历史和相关完成证明，暂不能归因。一个合成对照已复现同类选择：即使上一响应完成，空 reasoning 项也生成不了用于续接的指纹，带托管搜索的续接会选 Morph。使用同样项目的非空已证明推理则选官方路由。这一对照没有指认实际线程的原因。
