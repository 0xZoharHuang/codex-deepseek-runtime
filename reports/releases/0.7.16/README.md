# CDS v0.7.16

修复 CDS 将原生请求中继资料追加到模型输入的问题。原生 Codex 会在请求中记录 `agent_name` 和 `history_initialization`。其中 `new` 表示运行时最初装载历史的方式，可以在同一运行时的多轮请求中重复出现。旧版 CDS 把它写进临时 developer 消息，也把 `client_metadata` 送到上游。临时消息仅出现在请求中，因此原生 rollout 看不到它。

新版在 OpenRouter 出站边界移除 `client_metadata`，停止生成该临时消息。原生回执保留本地关联，实际用户内容、已有历史、原生 peer 消息发送方和接收方、工具回执、缓存键及固定提供方路由继续沿用。原生二进制复用已发布的 Windows P41 和 Linux、macOS P35。升级使用常规安装器和原有 profile，无需会话迁移。

私有 trace 仍包含敏感诊断数据。`*-request.json` 记录图像转换前的上游准备请求，原生 `client_metadata` 另存同回执的 `*-native-client-metadata.json`。验收工具兼容新旧 trace 格式。[运行时协议](../../../docs/runtime-contract.zh-CN.md) · [发行和验收](https://github.com/0xZoharHuang/codex-deepseek-runtime/releases/tag/v0.7.16)
