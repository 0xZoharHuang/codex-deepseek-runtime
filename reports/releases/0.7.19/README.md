# CDS v0.7.19

Windows 上的 `exec_command` 直接复用原生会话选定的 PowerShell。模型工具声明只保留命令、工作目录、等待时长、输出预算，以及原生已启用的 TTY。多执行环境和受管单次执行继续按 Codex 的原生配置公布各自需要的参数。会话使用 PowerShell 7 时优先选用 `pwsh.exe`，其余正常 Windows 安装可使用 PowerShell 5.1。

旧调用中与会话 PowerShell 匹配的可执行文件名按 Windows 规则忽略大小写比较。指定 Bash、CMD 或另一套 PowerShell 会收到明确的会话 shell 错误。外部沙箱或从不审批的回合不公布命令级审批字段，已失效的旧提示会被忽略，权限变更请求会被拒绝。重复 JSON 键继续按原生规则拒绝。

执行入口、TTY、审批、沙箱和历史由 Codex 继续负责。Linux 和 macOS 沿用各自的 P35 原生归档。

## Windows 验收

- 在 Windows 10 上用生产 P41 基线复现了找不到 Bash 和 `PowerShell` 大小写不匹配两种情况。操作系统进程在两次都报告了 `cmd.exe /c`。
- 独立 Windows Server 2025 从归档安装旧版和候选版。在普通 Windows 账户验证了 31 次合成模型请求，成功的命令均由 `pwsh.exe` 执行。Bash、CMD、不同 PowerShell 和违规权限请求均得到明确拒绝，未调用进程或写入测试哨兵。分别核对了外部沙箱按请求审批、原生沙箱从不审批及原生沙箱按请求审批的声明。
- 候选版重新启动后按原 UUID 恢复了 P41 写入的调用，核对旧工具参数和输出仍在历史中，并用新契约执行下一条命令。候选版自身的冷恢复也通过。 [同一归档的托管验收](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/47053402396)
- Windows 10 19045 管理员控制对照使用同一候选归档和官方 DeepSeek 路由。两阶段对账共执行 9 条原生命令，均由 Windows PowerShell 5.1 执行，11 次官方请求均返回 HTTP 200。独立复算、带引号文件名、PowerShell here-string、原 UUID 冷续接及工具参数零解析错误均通过。
- Windows 10 19045 的真实普通账户验收使用同一候选归档。控制端在已有交互会话中隐藏启动，实际命令由临时普通账户下的原生 Exec Server 执行。两阶段各跑 7 条命令，实际启动的均为 Windows PowerShell 5.1.19041.6456，工具参数解析错误为零。原 UUID 冷续接、文件读回、输入与阶段结果不变、独立复算均通过。11 次官方 DeepSeek 请求均以 HTTP 200 完成。测试执行器、临时账户和控制任务均已回收。 [机器可读验收摘要](windows-session-shell-evidence.json)
- 通用回归 3776 项通过，另有 70 项按环境条件跳过。Windows 专项结果使用前述托管回执核对。

## 版本与升级

Windows 归档为 `codex-deepseek-native-0.7.19-x86_64-pc-windows-msvc.tar.gz`，大小 204200910 字节，SHA-256 为 `3f31b94d59eba95e609b5e08eb31767237d50eccb10eae90eea8d4aeb6577b3d`。包中 `bin/codex.exe` 的 SHA-256 为 `05f9a557109725848707926dee2903432ff3a0343c79afb7c6cbf5a8ebf14961`。上游固定提交为 `fe136d4e70ef2b5bbed40a2d22b3aabf267796d3`。 [原生构建](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/47040563242) · [平台清单](../../../native/runtime-x86_64-pc-windows-msvc.json)

宿主先用独立安装根和 `--no-activate` 验证候选入口。部署窗口内让旧入口上的运行任务自然退出，再切换到新发行的 CDS 入口。以原 `CODEX_DEEPSEEK_HOME` 和 thread UUID 恢复既有工作。需要回滚时，让候选进程结束，再使用保留的 v0.7.18 入口和原 home。 [按平台升级和回滚](../../../docs/STABLE_PLAN.zh-CN.md)
