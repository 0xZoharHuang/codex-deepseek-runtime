# CDS v0.7.22

Windows 上的独立网页搜索从当前员工的 Windows Credential Manager 读取 DeepSeek Platform 凭据。模型仍使用独立的 OpenRouter 凭据。

| 用途 | Windows Generic target |
| --- | --- |
| DeepSeek Platform 官方 Alpha Search | `ai.codex.deepseek.platform` |
| OpenRouter 模型服务 | `ai.codex.deepseek.openrouter` |

环境维护工具在员工的 Windows 登录下录入 Generic 条目。建议使用 `CRED_PERSIST_LOCAL_MACHINE`，以便同一员工在同一机器重新登录后继续使用。CDS 接受 UTF-8 和 Windows 原生密码录入工具使用的 UTF-16LE。Windows 的独立搜索以该员工的凭据库为准。启动进程无需向 CDS 注入 `DEEPSEEK_API_KEY`。Linux 和 macOS 继续使用现有 `DEEPSEEK_API_KEY` 接口。 [Windows CredReadW](https://learn.microsoft.com/windows/win32/api/wincred/nf-wincred-credreadw)

在该员工账户启动 CDS，执行 `codex-deepseek.exe runtime status` 以回读 `web_search_backend=deepseek-standalone`。未配置 Platform 条目时，状态显示 `openrouter-hosted`。已配置但格式错误的条目会明确报错。轮换凭据后使用该员工的同一账户启动新网关。部署窗口先收尾旧入口中的工作，按现有 home 和 UUID 恢复。

本版只更新 Python 适配器。Windows 沿用已发布的 P42 原生包，SHA-256 为 `3f31b94d59eba95e609b5e08eb31767237d50eccb10eae90eea8d4aeb6577b3d`。Linux 与 macOS 沿用原有归档。 [Windows 原生包](https://github.com/0xZoharHuang/codex-deepseek-runtime/releases/download/v0.7.19/codex-deepseek-native-0.7.19-x86_64-pc-windows-msvc.tar.gz)

## 验收与源码身份

在隔离的普通 Windows 登录和不可变安装上，分别用真实 Credential Manager 录入 UTF-8 和 UTF-16LE 合成凭据，验证两个目标独立读取、轮换和环境变量不干预。安装后的 `runtime status` 进入 `deepseek-standalone`，本地 Alpha Search 入口通过鉴权检查，临时凭据和账户已回收。源码 identity 为 `5e9e858b8ea4e39f4f5d`。本地完整回归 3838 项通过，70 项按环境条件跳过。 [Windows 普通账户验收](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/47775665599) · [CI 机器回执](windows-platform-credential-evidence.json) · [Linux 与 macOS 验收](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/47775231530)
