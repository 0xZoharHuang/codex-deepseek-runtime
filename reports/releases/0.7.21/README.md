# CDS v0.7.21

在一次 Codex 回合内，工具结果返回后，官方 DeepSeek 能读到前一次模型请求产生的推理。模型继续使用 OpenRouter 的 Responses、固定模型 `deepseek/deepseek-v4.1-flash-1017` 和已有提供方规则。配置 DeepSeek Platform 凭据的 CDS home 使用 Codex 自带的 `web.run`，独立请求 DeepSeek Alpha Search。搜索、打开和页内查找仍由原生工具处理并写入原生会话。

## 部署

- 模型鉴权继续走现有 OpenRouter 凭据。把获授权的官方 DeepSeek Platform key 作为 `DEEPSEEK_API_KEY` 注入 CDS 启动进程，用于独立网页工具。两份凭据各发往各自固定服务。
- 让该 home 里的旧原生进程自然退出，再按发行清单独立安装本版并切换入口。使用 `codex-deepseek runtime status` 核对 `web_search_backend` 为 `deepseek-standalone`。已有任务继续沿用原 CDS home 与 UUID。CDS 只在自己 profile 的配置里合并 `features.standalone_web_search` 这一个字段，保留其他功能设置。
- 只配置 OpenRouter 凭据的旧安装继续显示 `openrouter-hosted`，保留原有搜索行为。该模式仍受 OpenRouter 托管搜索清空回传推理的限制。官方 Alpha Search 的失败会通过原生工具回执报告。
- 源码归档的 `install.py source_identity` 为 `c4bec396084c9651e3e7`。Windows 沿用 v0.7.19 已发布的 P42 原生包，SHA-256 为 `3f31b94d59eba95e609b5e08eb31767237d50eccb10eae90eea8d4aeb6577b3d`。Linux 和 macOS 沿用已有 P35 归档。 [Windows 原生包](https://github.com/0xZoharHuang/codex-deepseek-runtime/releases/download/v0.7.19/codex-deepseek-native-0.7.19-x86_64-pc-windows-msvc.tar.gz)

## 原始原因与验收

在相同模型、工具回执和历史上，只声明 `openrouter:web_search` 就会让 OpenRouter 发给官方 DeepSeek 的 `reasoning_content` 为空。移除该托管声明后，同一段推理逐字传到模型并通过暗号复述。Chat Completions 和 Anthropic Messages 的独立对照同样隔离了这一触发条件。透传 DeepSeek 自有服务端搜索时，OpenRouter 的回包缺少原生网页操作项；独立 Alpha Search 路径保留了原生搜索操作和结果回执。 [OpenRouter 出站回显](https://openrouter.ai/docs/api_reference/debugging) · [DeepSeek Codex 集成](https://api-docs.deepseek.com/quick_start/agent_integrations/codex/)

只为有明确完成回执的空推理占位项记录按 ID 绑定的证明。调度续接时，该占位项不再触发未证明推理的路由选择。过往历史里的原始项仍由 Codex 保管，无法验证的非空或不透明推理沿用原有校验。


## 原生运行回执

在隔离安装的 CDS 入口上先执行实际网页搜索、打开网页和页内查找，再由 Codex 派发一次没有外部副作用的客户端工具。推理中的暗号没有出现在可见消息、工具参数或工具结果里，模型仍准确复述。独立的提供方回显核对了工具前的 427 字节推理和送入 DeepSeek 的 `assistant.reasoning_content` 完全一致。7 次模型请求走官方路由，4 次独立 Alpha Search 请求均为 HTTP 200。冷启动后继续使用原 UUID，完成一次新的页内查找。已有 profile 功能设置也通过回读验证。 [脱敏证据](reasoning-replay-evidence.json)

旧托管搜索历史另做了独立对照。使用真实完成的旧搜索结果及原有推理项做输入，新的请求仍将后续推理回传给同一官方模型，并通过暗号复述。

本次验证的独立网页操作是搜索、打开网址和页内查找。官方 Alpha Search 对所测直接 `click` 请求返回空结果。需要跟随链接时，继续使用 CDS 自带浏览器的 `open`／`click` 工具。

独立 Windows 安装与定向回归 157 项通过。本地完整回归 3828 项通过，70 项按平台和运行环境跳过。Windows、Linux 和 macOS 使用既有原生构建配方。 [Windows 定向验收](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/47770098255) · [Linux 和 macOS 安装验收](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/47770103769)
