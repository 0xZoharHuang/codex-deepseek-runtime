# Code Mode 元数据提醒与实际执行

## 如何读启动事件

固定的 Codex 0.164.0-alpha.7 将 `Warning` 序列化为 `item.completed`，其中 `item.type` 为 `error`，进程状态仍为 `Running`。调用方应保留这些事件，并同时检查原生回合终态、退出码和工具结果。收到 `turn.failed` 或流在终态前断开时，应按失败或中断处理。[上游 JSONL 序列化](https://github.com/openai/codex/blob/fe136d4e70ef2b5bbed40a2d22b3aabf267796d3/codex-rs/exec/src/event_processor_with_jsonl_output.rs#L409-L445)

| 提示 | 触发条件和处理 |
| --- | --- |
| `Under-development features enabled` | 原生功能表中处于开发阶段的功能已启用，例如 `code_mode`、`code_mode_only` 或 `standalone_web_search`。CDS 保留这条提示，具体列表取决于生效的配置。[上游功能表与提示生成](https://github.com/openai/codex/blob/fe136d4e70ef2b5bbed40a2d22b3aabf267796d3/codex-rs/features/src/lib.rs#L2141-L2188) |
| `does not advertise Code Mode support` | 原生配置选用了 Code Mode，已知模型目录缺少相应声明。核对当前进程的原生包和目录。0.7.22 的原生包只识别 `tool_mode`，即使目录补上能力声明也会继续提示。[上游提醒条件](https://github.com/openai/codex/blob/fe136d4e70ef2b5bbed40a2d22b3aabf267796d3/codex-rs/core/src/session/code_mode_warning.rs#L5-L22) |

## 让会话决定实际模式

上游 `tool_mode` 同时决定具体工具集合。原生选择顺序是模型目录显式指定的模式优先，随后依次检查本回合的 `code_mode_only`、`code_mode`，最后选择 Direct。用同一份 0.7.22 macOS 原生包、临时目录和本地 Responses 服务对照，实际收到的顶层工具如下。表中仅展示区分模式所需的工具。[上游工具选择](https://github.com/openai/codex/blob/fe136d4e70ef2b5bbed40a2d22b3aabf267796d3/codex-rs/core/src/tools/mod.rs#L65-L87)

| 目录中的 `tool_mode` | 会话要求 | 实际暴露的工具 |
| --- | --- | --- |
| 缺省 | 默认仅 Code Mode | `exec`、`wait` |
| 缺省 | Direct | `exec_command`、`view_image` |
| 缺省 | 混合 | 两组都有 |
| `code_mode_only` | Direct | `exec`、`wait` |
| `direct` | 默认仅 Code Mode | `exec_command`、`view_image` |
| `code_mode` | 默认仅 Code Mode | 两组都有 |

CDS 在模型目录的 `experimental_supported_tools` 显式声明 `code_mode`，同时让 `tool_mode` 保持缺省。[专用原生补丁](../native/direct-platform-0164.patch) 仅在 CDS 策略下为 `deepseek/deepseek-v4.1-flash-1017`、`deepseek-flash` 和 `deepseek-v4-pro` 识别这项声明。缺少声明时仍按上游规则提醒。该字段只表达协议适配器能承载 Code Mode，模型如何生成调用仍要实测。

Code Mode host 不可用是另一条独立错误路径。CodeModeOnly 不会因为 host 不可用就自动退成 Direct。ToolSearch 还需要当前策略允许、存在带搜索信息的 deferred tools；supports_search_tool=true 不是每一轮都必然出现 ToolSearch 的保证。

判断一条具体任务是否真正走通，应保留完整证据链：请求确实暴露 exec/wait 及对应工具定义，提供方返回真实 custom_tool_call，原生 host 执行，嵌套工具返回实际结果，最后 turn 完成。例如让控制者先创建一个未出现在 prompt 中的随机 nonce 文件，再由模型调用嵌套只读 shell 读取；最终结果必须与文件匹配。退出码为零、纯文本中声称调用成功、只看 feature 配置，都不能替代这条链。ToolSearch 需要另看实际发现调用及之后被发现工具的使用。

在仓库测试环境中将 `CODEX_DEEPSEEK_TEST_CLI_BINARY` 指向候选原生包的 `bin/codex`（Windows 为 `bin/codex.exe`），执行 `python -m pytest -q tests/test_native_code_mode_catalog.py`。该测试使用本地受控响应检查真实 CLI 的顶层工具、内嵌 `update_plan` 执行事件及配对回执。反例从临时目录移除能力声明，验证提示重新出现且原生工具仍能执行。各平台模型实连结果以对应版本的验收报告为准。
