# Codex CLI + DeepSeek

CDS 让原生 Codex CLI 使用 DeepSeek。默认走 OpenRouter，也可选择 DeepSeek Platform 官方直连。你可以直接在终端工作，也可以让另一个 agent 通过原生 `exec` 或 `app-server` 使用它。文件修改、工具执行、审批、沙箱、会话恢复和子智能体都由 Codex runtime 负责。每份 CDS 安装有独立的入口、凭据和会话目录。

## 选择模型

| 用途 | 入口 | 图片 | 凭据 |
| --- | --- | --- | --- |
| 沿原路由恢复已有任务 | `codex-deepseek` | 支持 | OpenRouter |
| 官方直连，处理截图、图表、工具返回的图片 | `codex-deepseek --platform deepseek-flash` | 支持 | DeepSeek Platform |
| 官方直连，纯文本任务 | `codex-deepseek --platform deepseek-v4-pro` | 仅文本 | DeepSeek Platform |

把 `--platform` 放在所有原生参数之前。直连时请求发送至 `https://api.deepseek.com/responses`，联网搜索使用官方 Alpha Search。直连每个模型有独立的会话、网关和模型目录。官方模型名称会随服务端升级，OpenRouter 入口从 `deepseek/deepseek-v4.1-flash-1214` 起自动跟随 DeepSeek Flash 的更新快照，用 `runtime status` 的 `upstream_model` 查看当前选择。为兼容原生程序和已有会话，本地目录标识沿用 `deepseek/deepseek-v4.1-flash-1017`。

macOS 和 Linux 从进程环境读取 `DEEPSEEK_API_KEY`。Windows 读取当前用户的 Generic 凭据 `ai.codex.deepseek.platform`。在准备好相应凭据后执行以下命令（Windows 使用 `codex-deepseek.exe`）。

```sh
codex-deepseek --platform deepseek-flash runtime status
codex-deepseek --platform deepseek-flash runtime doctor
codex-deepseek --platform deepseek-flash exec --image screen.png -- "检查截图中的错误"
codex-deepseek --platform deepseek-flash resume --last
codex-deepseek --platform deepseek-v4-pro app-server
```

`runtime doctor` 会发起付费探测。宿主可改用 `CODEX_DEEPSEEK_PLATFORM_MODEL` 设置相同的模型 ID。默认直连目录为安装根下的 `platform/<model>`。如设置了 `CODEX_DEEPSEEK_HOME`，请为每个直连模型指定全新专用目录。恢复时沿用原模型和目录。更换凭据前请检查[回放身份迁移](#key配置与-codex-app-隔离)，并保留原安装到冷恢复验证完成。原有 OpenRouter 用户继续使用原入口。

直连模型请求使用内联图片，遵循[官方图片限制](https://api-docs.deepseek.com/zh-cn/guides/vision/)。OpenRouter Files、手工切换 OpenRouter 提供方和失败转移只适用于 OpenRouter。官方直连遇到不支持的强制串行工具约束会明确报错。部署、诊断和验收见 [0.8.0 版本说明](reports/releases/0.8.0/README.md)。

| 平台 | 源码 tag（对应平台 Release 开放后使用） | 原生构建 |
| --- | --- | --- |
| Windows x86_64 | `v0.8.5` | P44 |
| Linux x86_64 GNU | `v0.8.5` | P44，Ubuntu 24.04 / WSL |
| macOS Apple Silicon | `v0.8.5` | P44 |

## 历史版本

v0.8.5 改进可选的图片引用：图片并行处理，出问题的图可退回直接发送；上游报错时记录错误码。三平台继续使用 v0.8.4 的原生归档。[v0.8.5 说明](reports/releases/0.8.5/README.md)

v0.8.4 让新加入会话的照片以更小的 JPEG 保存，减少每次请求重发的图片体积，三平台使用重新构建的原生归档。[v0.8.4 说明](reports/releases/0.8.4/README.md)

v0.8.3 记录每次模型请求的大小和各阶段耗时，用 `runtime requests` 查看。[v0.8.3 说明](reports/releases/0.8.3/README.md)

v0.8.2 修复请求记录增多后越用越慢的问题，三平台继续使用 v0.8.0 已发布的原生归档。[v0.8.2 说明](reports/releases/0.8.2/README.md)

v0.8.1 把 OpenRouter 上游快照从 1017 更新到 1214 并自动跟随后续更新，三平台继续使用 v0.8.0 已发布的原生归档。[v0.8.1 说明](reports/releases/0.8.1/README.md)

Windows 的官方 Alpha Search 凭据从当前员工的 Windows Generic 凭据 `ai.codex.deepseek.platform` 读取。OpenRouter 仍使用独立目标 `ai.codex.deepseek.openrouter`。Linux 和 macOS 继续使用 `DEEPSEEK_API_KEY`。[v0.7.22 部署与回读](reports/releases/0.7.22/README.md)

v0.7.21 保留 OpenRouter 的官方 DeepSeek 推理路由。在进程中提供 DeepSeek Platform 凭据 `DEEPSEEK_API_KEY` 后，Codex 使用原生 `web.run` 单独访问官方 Alpha Search，模型工具循环可回传先前的推理。三平台继续使用已有原生归档。[v0.7.21 部署与验收](reports/releases/0.7.21/README.md)

v0.7.20 在收到上游 `response.completed` 后才提交模型项，避免失败流的残项改变重试路由。三平台继续使用 v0.7.19 已发布的原生归档。[v0.7.20 验收与升级](reports/releases/0.7.20/README.md)

v0.7.19 修复 Windows 上 `exec_command` 遇到无效 shell 时启动 CMD 的问题。命令使用会话选定的 PowerShell。有 PowerShell 7 时优先使用它，否则使用 Windows PowerShell 5.1。安装器按平台校验固定原生包。[v0.7.19 验收与升级](reports/releases/0.7.19/README.md) · [v0.7.18 回放身份和密钥轮换](reports/releases/0.7.18/README.md)

**0.7.9 Windows 安装维护候选**：升级时保留安装根目录及原生程序容器内已验证的非继承元数据授权；对无法安全识别的现有安装 ACL 明确拒绝，避免悄悄重置。其他用户和现有运行中的任务不应被覆盖。[维护范围](reports/releases/0.7.9/README.md)

**0.7.8 配置维护**：更新项目自带网页 MCP 时保留已有 LF、CRLF 或混合换行的无关行；纯 CRLF 配置中新增行仍使用 CRLF。配置没有变化时不重写文件。此前受影响的本项目测试配置已按原始摘要恢复；本修复不改变模型、工具或原生运行时。[维护范围](reports/releases/0.7.8/README.md)

**0.7.7 的传输维护**：原生 HTTP 辅助进程的持久化元数据写入移出事件循环，同时保持写入完成、取消和关闭顺序；同一路径的并发写入串行，不同路径不互相阻塞。该变更不替代对 Part Two 超时根因的调查。详见[维护范围](reports/releases/0.7.7/README.md)。

**0.7.6 的协议维护**：错误型 `response.incomplete` 的 `model: unknown` 作为未知元数据保留，原始终止原因、ID 和使用量继续传给原生 runtime；`interrupted`、正常完成以及明确的其他模型或提供方冲突仍按原身份规则检查。身份检查拒绝时的本地 receipt 附带有限事件阶段，不记录请求或模型身份正文。该修复不证明先前实际 `unknown` 属于 incomplete，也不代表任意 `unknown` 可安全接受。详见[维护范围](reports/releases/0.7.6/README.md)。

**0.7.5 的失败通道安全维护**：HTTP 错误的安全 machine code/type 可进入原 receipt.detail，敏感及无法安全检查的失败内容使用明确安全形式；原 HTTP status、正常无敏字节、重试和消费结论保持。仅覆盖有界、已测试的常见等价编码，不声称任意未知编码全覆盖。未开放的平台仍用各自已发布版本，实际资格见 Release 附件。[本次边界与证据](reports/releases/0.7.5/README.md)

**0.7.4 的原输出边界修复**：最终 message、reasoning 和搜索项须符合固定原生组件可解码的已知字段类型；未完成工具项和不可表达的加密协作参数不会变成可执行完成项。合法 preview、缺省/null 字段和 opaque 扩展内容继续保留；response.incomplete 原始诊断不会被改成工具完成或通用适配错误。修复经本地纯协议及实际 loopback HTTP 验证；最终提交的各平台安装、CI 与真实回归按 Release 附件分别记录，不借用旧身份或 Codex App 的结果。

**以下为 0.7.3 历史维护与原身份快照**，修复三条实际使用路径：原生子智能体当前身份的协议表达、网页 MCP 的启动握手，以及带代理环境中的本地认证连接。文件执行、审批、沙箱、压缩和线程调度继续由固定原生组件负责。[0.7.3 修复、平台状态与未关闭事项](reports/releases/0.7.3/README.md)

| 0.7.3 平台 | 发布前证据快照（2026-11-11） | 本版交付条件 |
| --- | --- | --- |
| macOS Apple Silicon / P35 | 修复提交的托管正常安装及离线回归；独立实际任务已完成真实容量 413、同 turn 原生压缩、完整新输入保留和同 UUID 冷恢复。 | 最终 0.7.3 身份的正常安装与提交 CI；结果见对应 Release 说明。 |
| Linux x86_64 GNU / P35 | 修复提交的托管正常安装、原生机制及完整离线回归。 | 最终 0.7.3 身份的正常安装与提交 CI；macOS 长图任务不计作 Linux 同任务实测。 |
| Windows x86_64 / P41 | 最新候选已完成本地零模型检查；既有 P41 归档继续保留。 | 最终 0.7.3 安装资格和 Windows 本机真实长图补验；资源保护中断的 32 图任务仍未通过。 |

各平台依据各自结果交付，未通过的平台不因其他平台成功而变成通过。0.7.3 维护版按上述范围列示证据，不宣称新身份完成严格全冻结聚合资格，也不替 CADSG 或 Codex App 验收。

Windows 管理员可以为现有普通用户的 CDS home 运行原生 `sandbox setup --elevated --user … --codex-home …`。对于 home 外的私有工作区，由创建目录的应用在原有初始化流程中向已核验的 namespace group 授予非继承的目录元数据权限 `READ_ATTRIBUTES | SYNCHRONIZE`（`0x100080`）。[受管 Windows 安装维护指南](docs/windows-managed-maintenance.md)

真实长图片任务的已验证组合是**普通请求 Morph + peer/continuation Morph**。这须在自己的 home 自然退役后，通过正常 `runtime provider set morph/fp8` 和 `set-peer-hosted default` 配置；[稳定方案](docs/STABLE_PLAN.zh-CN.md)给出 revision CAS 操作。缺省官方 `deepseek` 不被修改，失败不自动换 provider；如需在上游确认故障时让新线程使用备用 provider，可逐 home 显式配置 `runtime provider set-fallback`；已有线程不会被自动切换，可用 `runtime thread move` 手动迁移。边界见[稳定方案](docs/STABLE_PLAN.zh-CN.md#可选的故障切换与线程迁移)。Prime 已有受限文本 peer 互操作证据，但 22 图续接出现过真实 400，不能视为任意图片/搜索/peer 组合均兼容。

*An isolated native Codex CLI distribution for DeepSeek through OpenRouter. The native runtime owns tool execution, permissions, sessions and agent scheduling.*

模型质量、固有模态与 OpenAI 云端账户权益单列；独立 CADSG / Codex App 项目不由本 CLI 版本代验。另一个 agent 调用或诊断 CDS 可使用 [`$cds` 操作技能](docs/cds-skill.zh-CN.md)，直接使用 CLI 不依赖技能。

## 它怎样工作

```text
你的终端 / 脚本 / 编辑器客户端
             |
             v
      codex-deepseek 独立入口
      独立安装、配置、会话与凭据
             |
             v
      原生 Codex CLI runtime
             |
             +--> 文件与命令、终端 I/O、审批、系统沙箱
             +--> 会话、恢复、压缩、队列、目标、后台进程
             +--> Code Mode、Skills、Hooks、MCP、子智能体
             |
             +--> 模型请求 --> 协议适配 --> 原生 HTTP --> OpenRouter / DeepSeek Platform
             |                  ^                           |
             |                  |                           v
             +<-- 模型事件/工具调用 <--------------------- DeepSeek
             |
             +--> 原生 MCP --> codex_web --> 实际网页 / PDF
```

适配层处理请求和事件格式、提供方选择、系统凭据与进程通信。它不另建 agent loop，不替原生 runtime 调度工具、审批命令或管理子智能体；协议失败、重试及已执行工具结果的保留仍走原生机制。官方直连使用 Alpha Search，默认 OpenRouter 配置可使用托管搜索。打开网页、页内查找和跟随链接通过随包提供的 MCP 文档读取器完成。

这里的“等价”指**固定版本 Codex CLI 的本地 runtime 机制**。DeepSeek 的代码质量、推理水平和模态能力由模型决定；OpenAI 的云服务及账户权益需要相应服务，换模型不会获得这些权益。

原生包从固定上游加公开补丁构建，涉及 provider 集成、请求容量恢复及 Windows 隔离和辅助进程生命周期。它是带补丁的 native build。补丁范围与原生责任边界、当前候选尚未关闭的验收项见[原生 runtime 契约](docs/runtime-contract.zh-CN.md)。

## 支持范围与验收状态

固定基线是 Codex CLI **`0.164.0-alpha.7`** / `fe136d4e70ef2b5bbed40a2d22b3aabf267796d3`。这是上游预发布 runtime。各入口和模型见上表。

Linux 的既有实际宿主包括 Ubuntu 24.04 GNU / WSL、普通 Linux UID。包保留 glibc、OpenSSL 3、libcap 的运行条件及捆绑 bwrap。平台、CPU、安装源码身份和未来 Codex 版本分别验证，不相互替代。

资格按原始安装身份和实际场景分层记录。0.7.4 的修复、测试局限与交付门槛见[维护说明](reports/releases/0.7.4/README.md)；0.7.3 的原始记录见[上一维护说明](reports/releases/0.7.3/README.md)；既有容量、协议、恢复和组件证据见[0.6.10 资格索引](reports/releases/0.6.10/README.md)及后续逐版说明。旧证据保留原版本与适用条件，源码或版本变化不会自动把它变成一次新安装的全量通过。

0.6.9 及更早的工具/平台证据仍绑定原版本，见[0.6.9 索引](reports/releases/0.6.9/README.md)。0.6.10 承接的组件必须有对应文件、recipe 和来源证据，不靠改旧 CI/retained pins 获得新资格。

0.6.13 的 Windows 修复与三平台安装资格分别记录，见 [0.6.13 索引](reports/releases/0.6.13/README.md)。

## 安装并运行

先在发行页确认 v0.8.0 的本平台原生归档可用，再按上表获取固定 tag 的源码。安装器会校验平台、构建配方、工具链、归档摘要和完整文件清单。正常安装无需编译 Rust。

已有任务继续使用自己的不可变入口。并行验证或升级先用新目录及下文 --no-activate，当前任务完成后再切换，不覆盖正在使用的启动器、profile 或 sandbox 目录。

准备 Git、独立 Python 3.11+ 和相应平台的 API 凭据。不要使用 Codex App 或 ChatGPT App 内置的 Python。安装器下载当前平台的固定原生归档，检查 SHA-256 和完整文件清单，然后建立独立 Python 环境；正常使用不需要编译 Rust。

下面按默认 OpenRouter 入口演示。使用官方直连时，安装完成后直接执行上方直连命令，跳过 OpenRouter 的凭据设置。

### macOS

在终端执行：

```sh
git clone --branch v0.8.3 --depth 1 https://github.com/0xZoharHuang/codex-deepseek-runtime.git codex-deepseek
cd codex-deepseek
python3 --version
python3 install.py
export PATH="$HOME/.local/bin:$PATH"
codex-deepseek runtime setup-key
codex-deepseek runtime doctor
cd /path/to/your/project
codex-deepseek
```

`setup-key` 使用系统隐藏输入提示，把 key 保存到 macOS Keychain。`doctor` 会实际发起一次模型请求并核对 OpenRouter 的模型和提供方记录，因此会产生 API 用量。

### Linux

使用同样的源码和安装器。先确保 Python 能创建 venv，并已安装 OpenSSL 3 与 libcap 的运行库。桌面登录会话如需系统存储 key，还需要提供 `secret-tool` 的 `libsecret-tools` 和已解锁的 Secret Service。

```sh
git clone --branch v0.8.3 --depth 1 https://github.com/0xZoharHuang/codex-deepseek-runtime.git codex-deepseek
cd codex-deepseek
python3 --version
python3 install.py
export PATH="$HOME/.local/bin:$PATH"
codex-deepseek runtime setup-key
codex-deepseek runtime doctor
cd /path/to/your/project
codex-deepseek
```

无桌面的 SSH/CI 会话使用下文的进程环境方式提供 key。Linux 包已包含原生 Codex 构建的 `bwrap` 沙箱资源，无需另装或替换项目自己的沙箱。

### Windows PowerShell

以下 `python` 应指向自行安装的**原生 Windows Python**；它和 WSL 中的 Linux 安装是两套环境。优先在正常交互式 Windows 登录中设置凭据。

```powershell
git clone --branch v0.8.3 --depth 1 https://github.com/0xZoharHuang/codex-deepseek-runtime.git codex-deepseek
Set-Location codex-deepseek
python --version
python install.py
$env:Path = "$HOME\.local\bin;$env:Path"
codex-deepseek.exe runtime setup-key
codex-deepseek.exe runtime doctor
Set-Location C:\path\to\your\project
codex-deepseek.exe
```

Windows 安装升级会同步更新已有且校验为本项目管理的 `cds.exe` 副本；未知或被占用的入口会保留并明确失败，不创建新的全局短命令。想在 PowerShell 中使用短命令 `cds`，可执行 `Set-Alias -Name cds -Value codex-deepseek.exe`；需要每次启动 PowerShell 都生效时，将这一行加入自己的 `$PROFILE`。`cds` 与 `codex-deepseek.exe` 使用同一个 runtime，参数不变。

运行目录默认在 `$env:LOCALAPPDATA\codex-deepseek`，命令入口在 `$HOME\.local\bin\codex-deepseek.exe`。`setup-key` 保存到 Windows Credential Manager。某些 SSH 网络登录没有可用凭据库，应使用安全的进程环境，或回到交互式登录设置凭据。Windows 的沙箱设置由原生 Codex 负责，遵循其提示和系统权限要求。 自建私有工程树的集成方还应核对[PowerShell 的祖先目录属性访问条件](docs/windows-private-workspace.md)。

以上 PATH 设置只影响当前终端。需要长期使用时，将用户的 `.local/bin` 加入自己的终端 PATH。无需覆盖现有 `codex` 命令。

### 下载受限或并行验证版本

检出 v0.8.3 后，下载该 tag 的平台清单所指定的原生归档。手工传入清单时，目标平台和原生构建配方仍须匹配当前源码，归档须匹配清单中的 SHA-256。

| 平台 | v0.8.3 内的清单 | 本地应提供的归档 |
| --- | --- | --- |
| Windows x86_64 | [Windows 清单](native/runtime-x86_64-pc-windows-msvc.json) | [P43 原生归档](https://github.com/0xZoharHuang/codex-deepseek-runtime/releases/download/v0.8.0/codex-deepseek-native-0.8.0-x86_64-pc-windows-msvc.tar.gz) |
| Linux x86_64 GNU | [Linux 清单](native/runtime-x86_64-unknown-linux-gnu.json) | [P43 原生归档](https://github.com/0xZoharHuang/codex-deepseek-runtime/releases/download/v0.8.0/codex-deepseek-native-0.8.0-x86_64-unknown-linux-gnu.tar.gz) |
| macOS Apple Silicon | [macOS 清单](native/runtime.json) | [P43 原生归档](https://github.com/0xZoharHuang/codex-deepseek-runtime/releases/download/v0.8.0/codex-deepseek-native-0.8.0-aarch64-apple-darwin.tar.gz) |

```powershell
python install.py --native-archive "C:\verified\codex-deepseek-native-0.8.0-x86_64-pc-windows-msvc.tar.gz"
```

Linux 和 macOS 同样从 v0.8.3 源码运行 `python3 install.py --native-archive <本平台归档>`。使用 `--wheelhouse <目录>` 时，安装器仍会检查 Python 依赖的固定散列。

`--root <新安装目录> --no-activate` 保留当前命令入口，但仍会初始化新目录中的 `codex-home`。并行验证应使用此前不存在的新 root 和独立 home。直接运行不可变入口时，要显式设置相应 `CODEX_DEEPSEEK_HOME`；Windows 也可使用交付时已绑定 home 的绝对入口。不要假定通用入口会覆盖继承的 home 设置。

离线或并行安装可以显式提供匹配当前平台和 recipe 的 `--native-manifest <本地清单>` 与 `--native-archive <本地归档>`；这些参数仍执行完整校验。先准备此前不存在的新 root，再按[独立安装说明](docs/release-0.6.0-candidate.zh-CN.md)操作。

## Key、配置与 Codex App 隔离

OpenRouter 入口优先使用 `runtime setup-key`。系统存储名称为 `ai.codex.deepseek.openrouter`，账户为 `default`。启动进程中的 `OPENROUTER_API_KEY` 如已设置，会优先于系统存储；SSH/CI 应由自己的秘密管理系统注入，不要把 key 写进命令参数、仓库或配置文件。

macOS/Linux 需要临时输入一次 key 而不落盘时，可用独立 Python 隐藏读取，再启动 CLI；示例中的命令行本身不含 key：

```sh
python3 -c 'import getpass,os,subprocess; os.environ["OPENROUTER_API_KEY"]=getpass.getpass("OpenRouter key: "); raise SystemExit(subprocess.call(["codex-deepseek","runtime","doctor"]))'
```

Windows SSH/CI 同样读取启动进程中的 `OPENROUTER_API_KEY`；由 CI 的 secret 注入或受控父进程设置，不要用包含明文 key 的 PowerShell 命令或 `setx` 持久化。

原生 `login` / `logout` 管的是 Codex 自己的账户存储，不负责配置这里的 OpenRouter key。提供方 key 在启动原生工具前从环境移除；模型操作使用独立的本地通信凭据。

| 内容 | 默认位置或行为 |
| --- | --- |
| macOS/Linux 安装根目录 | `~/.local/share/codex-deepseek` |
| Windows 安装根目录 | `%LOCALAPPDATA%\codex-deepseek` |
| 不可变版本 / 原生资产 | `<安装根>/releases/` / `<安装根>/native/` |
| 默认配置与会话 | `<安装根>/codex-home/`，其中 `config.toml` 使用原生配置格式 |
| 提供方回执 | `<home>/provider-state/adapter.sqlite` |
| 网页缓存 | `<home>/web-cache/pages.sqlite` |
| 0.6.0 可选图片配置 / 私有账本 | `<home>/provider-state/image-transport.json` / `<home>/provider-state/image-transport/` |

入口会清除继承的 App IPC/会话身份，使用独立 `CODEX_HOME`，拒绝与 `~/.codex` 重叠的状态或跟踪目录。由这个 runtime 启动的命令若再次调用 `codex`，profile 内的命令入口会让它继续使用本安装。不要自行把命令硬编码到另一份 Codex/App 的可执行文件。

多个项目需要完全分开的运行状态时，可另外设置 `CODEX_DEEPSEEK_HOME`：

```sh
CODEX_DEEPSEEK_HOME="$HOME/.local/share/codex-deepseek/project-a-home" codex-deepseek
```

PowerShell 对应 `$env:CODEX_DEEPSEEK_HOME = "$env:LOCALAPPDATA\codex-deepseek\project-a-home"`，再执行 `codex-deepseek.exe`。这些 home 分开保存会话、MCP 凭据和服务状态；OpenRouter 提供方 key 仍按上述系统存储或进程环境读取。

项目规则、项目工具和共享 `~/.agents/skills` 保留原生行为；独立 home 不是虚拟机。为保持 App 隔离，`codex-deepseek app` 会被明确拒绝。连接外部远程 app-server 时，服务器的配置、身份与权限由该服务器管理，不能用本机隔离来担保远端。

## 日常使用与能力证据

```sh
codex-deepseek -C /path/to/project -s workspace-write -a on-request
codex-deepseek exec "修复这个项目的问题，运行相关测试并解释结果"
codex-deepseek resume --last
codex-deepseek fork --last
codex-deepseek review --uncommitted
codex-deepseek agents
codex-deepseek --search "查阅官方文档，打开原文、查找相关段落，再跟随链接核实"
codex-deepseek mcp list
codex-deepseek app-server
```

外层 agent 或脚本启动独立 worker 时，固定实际入口、cwd 和 `CODEX_DEEPSEEK_HOME`，通过 stdin 传入任务。例如在已信任的 Git 项目中：

```sh
codex-deepseek -a never -s workspace-write exec --json -C /path/to/project --output-last-message /path/to/last-message.txt -
```

`--json` 属于 `exec` 层；控制器应保存 `thread.started` 的线程 ID 和原 home，将 stdout 按 JSONL 解析、stderr 单独保存；同时确认最终 `turn.completed`、进程退出 0，并独立检查实际文件和测试结果。遇到 `turn.failed`、错误事件、非零退出或缺少终态时保留诊断，不把日志混入 JSON 流。最后文本或退出 0 本身不等于任务正确完成。`-a never` 禁止申请新审批，不授予额外文件或网络权限；需要审批回调、运行中 steer 或 interrupt 时，使用持有同一连接的 `app-server`。独立 CLI worker 不会自动成为父 Codex 的原生子智能体；CDS 内的子智能体仍由原生协作工具管理。恢复参数位置和回执语义见[委派指南](docs/delegation-and-local-tools.zh-CN.md)。

需要从某个 turn 前分出恢复线程时，见[固定原生历史恢复流程](docs/native-history-recovery.md)：分页历史需要原 home 的索引，只继续新 fork 子线程；可读 rollout 路径不等于全新 home 的分页迁移。

安装时的默认权限是 `workspace-write` 和 `on-request`。沙箱、人工审批、Guardian 自动审查、Hooks 信任等仍使用原生实现与配置；不要为让某个命令通过而把全局权限改成无限制。子智能体由任务中的原生协作机制创建和管理，`agents` 用来浏览共享本地 daemon 的会话。

下表记录 v0.5.0 三平台的代表性能力与取证入口；Windows 的宿主、客体和组合证据见[Windows 平台报告](reports/platforms/x86_64-pc-windows-msvc/runtime-qualification.json)。报告涵盖指定场景，不能视为穷尽所有输入和故障。

| 能力 | 实现与验证要点 | 证据入口 |
| --- | --- | --- |
| 文件、命令与终端 | 原生文件修改、命令退出码、PTY 输入/尺寸、后台会话、Ctrl-C 后继续、原生停止和实际进程清理 | [Mac runtime](reports/platforms/aarch64-apple-darwin/runtime-qualification.json)、[Linux runtime](reports/platforms/x86_64-unknown-linux-gnu/runtime-qualification.json) |
| 沙箱与审批 | 原生命令沙箱、允许/拒绝的真实文件效果、人工/Guardian 审批、网络权限撤销；Linux 捆绑 bwrap 校验 | 同上，`native_source_audit`、`acceptance_gates`、`linux_bundled_sandbox_resources` |
| 会话与协作 | 保存、恢复、fork、压缩、原生子智能体生命周期；真实代码编辑后的中断与冷恢复 | 同上，`real_work` 与 `native_terminal_lifecycles` |
| Code Mode 与工具协议 | 原生直接/混合工具、v1/v2 协作、动态发现、命名空间、自定义工具、流式参数、结构化结果校验 | 同上，`acceptance_gates` |
| 图像与结构化结果 | 原生图像附件/工具输入链路、JSON Schema 输出验证；图像理解和任务正确率由模型决定 | 同上，features 验收与协议恢复证据 |
| MCP、Skills、Hooks | 原生加载、权限、调用和生命周期；OAuth/PKCE、冷启动、File/Keyring/Auto/Secrets 凭据隔离 | 同上，标准验收及独立凭据证据 |
| daemon、队列、目标与记忆 | 原生本地调度和持久化；服务崩溃恢复保持端口，在途未知结果保留为未知 | 同上，相关标准验收和本地方法 |
| 联网搜索与文档导航 | Exa 实时搜索；实际 open → find → click 链路、页面引用冷恢复、真实 HTTP 与取消 | 同上，browser/search 验收及 `real_work.web_research` |
| 客户端接口 | stdio、WebSocket、适用平台的 Unix socket；全部原生 Schema 对照与逐方法正向效果 | [Mac 方法矩阵](reports/platforms/aarch64-apple-darwin/runtime-method-matrix.json)、[Linux 方法矩阵](reports/platforms/x86_64-unknown-linux-gnu/runtime-method-matrix.json)；[Schema 对照](reports/platforms/aarch64-apple-darwin/native-schema-comparison.json) |

网页工具 `codex_web.open` 读取实际 HTML、文本或 PDF，返回行号、原始 URL、内容摘要与链接编号；`find` 查找同一已读取文档，`click` 跟随其中真实存在的链接。引用在同一 home 内持久保存。它不执行网页 JavaScript、不继承浏览器登录态；搜索摘要不会被当作已成功打开原文。

默认文档读取面向公共 HTTP(S) 地址，检查地址和重定向，缓存有容量限制，分页/截断会显式说明。它使用原生 MCP 的权限路径；MCP、托管搜索和 shell 的联网权限是不同路径。需要停用它可在独立 `config.toml` 中设置：

```toml
[mcp_servers.codex_web]
enabled = false
```

## 可选图片传输

这项功能默认关闭。启用后，适配器可将体积较大的请求中的部分图片原字节上传为私有 Files 对象，再把对应 HTTP 请求位置改为 file reference。原生历史里的图片不受这项功能影响，顺序、detail 与其余图片保持原样。

```text
原生请求（原图历史保留）
    -> 按字节预算选择图片 -> 私有上传 / 原图内联混合请求
    -> 原生 HTTP -> OpenRouter
    -> 确认消费结束 -> 按所有权清理并读回不存在
```

最多使用 16 个文件引用位置。本地策略将原始引用字节限制为合计 20 MiB，重复引用按每个位置累计。该字节阈值来自固定 DeepSeek 模型在 Morph 路由上的受控实测。转换只在已验证的限制内寻找满足序列化字节预算的无损方案。现有引用先核验 metadata，本缓存拥有的引用继续受消费 pin 保护。请求仍超预算时会显式失败，由原生机制处理压缩与重试。图片传输沿用下表的固定模型路由。[图片预算和实际边界](docs/image-budget.zh-CN.md)

格式 3 将远端图片操作按原图独立加锁，账本状态按逻辑转换原子提交。已有 home 在全部 native/provider 退役后，用新入口执行 `runtime image-cache-format --to 3`，再启动 provider；回滚前用同一新入口显式 `--to 2`。命令只做本地元数据维护，不读 key、不发网络请求，历史图片资产和未知 pin 保留。[并发、格式迁移与完整回滚](docs/image-cache-formats.zh-CN.md)。

它能减少重复发送的图片体积；上游每次请求只接受 16 个引用，超过 16 张图时只能减少一部分。配置见 [v0.8.5 说明](reports/releases/0.8.5/README.md#启用图片引用)。使用前请阅读[配置与维护命令](docs/release-0.6.0-candidate.zh-CN.md)：缓存绑定所属 home 和 credential scope，不能靠复制账本接管另一 profile 的云端文件。取消、未知响应或删除未确认时会保留待处理状态。删除本地缓存、禁用功能都不等于完成远端清理。

## 为什么有时不是官方 DeepSeek 路由

所有请求仍固定同一个 DeepSeek 模型。提供方在发送前按能力选择，优先级从上到下；home 配置只替换最后的普通默认分支：

| 请求条件 | 提供方 | 回执原因 |
| --- | --- | --- |
| 有工具，且明确要求 `parallel_tool_calls=false` | `primeintellect` | `explicit_serial_tools` |
| strict=true + auto + 有效工具的最终Schema | 保留serial/peer/default既有路由；官方object/array用JSON语法模式，其余完整schema指令+原校验 | `auto_tools_final_schema_validation/...`，回执明示策略 |
| 其余 JSON Schema 结构化输出 | `morph/fp8` | `strict_json_schema` |
| 同时包含思考、托管网页搜索，以及原生 peer/未完成续接/缺少完成证明的模型历史 | 缺省 `morph/fp8`；0.6.10 可逐 home 显式选择 `primeintellect` | `native_peer_or_continuation_with_hosted_tools` 或 `unattested_native_history_with_hosted_tools` |
| 其余普通请求 | 缺省为**官方 `deepseek`**；该 home 可显式选择 `morph/fp8` | `official_default` 或 `operator_default/morph/fp8` |

每个请求设置 `provider.only`、`allow_fallbacks=false`、`require_parameters=true`。提供方报错不会触发适配层换路由重试；原生重试和取消仍由原生 runtime 负责。上面几种组合来自实际提供方差异复现，见 [互操作说明](upstream/README.md)。

适配层保留调用 ID、工具输出和能表达的思考内容；不靠丢历史来强行通过官方路由。无法表达的语义、无效工具或不符合 Schema 的结果会显式报错。原生压缩移除相关历史后，普通请求可以重新使用官方路由。OpenAI 与 DeepSeek 的思考档位并非同一模型能力，档位按适配器的明确映射发送。

OpenAI 的加密远程状态、专属缓存搜索、Realtime/图片生成模型、ChatGPT Apps/Marketplace 与云任务账户等不包含在本地 runtime 等价范围内。Exa 不支持的缓存、位置偏好或图片搜索后端语义会返回明确兼容性错误。普通本地后台命令、队列和子智能体并不因此被替换或禁用。

## 诊断、升级与清理

先使用以下命令区分版本、配置和实际模型连接：

```sh
codex-deepseek --version
codex-deepseek runtime status
codex-deepseek runtime doctor
codex-deepseek doctor
```

`--help` / `--version` 不需要 key；`runtime status` 查看本发行包的绑定和目录，但会打开 Store 并进入 provider 生命周期，不是无副作用的高频状态探针。`runtime doctor` 做真实提供方验证，最后一条 `doctor` 是原生 Codex 的诊断命令。不要公开贴出含私人路径、项目正文或 token 的原始日志。显式开启 `CODEX_DEEPSEEK_TRACE_DIR` 会记录敏感请求上下文，只用于受控排查。 前端 HTTP 脱敏记录及覆盖判定见 [Front HTTP trace](docs/front-http-trace.zh-CN.md)。

| 现象 | 处理 |
| --- | --- |
| 找不到命令 | 检查 `.local/bin` 是否在当前终端 PATH，或直接使用不可变版本入口。 |
| 缺少 key / Windows 凭据库不可用 | 运行 `runtime setup-key`；SSH/CI 用安全进程环境。检查是否有旧的 `OPENROUTER_API_KEY` 覆盖系统存储。 |
| 原生数据库提示 migration checksum mismatch / migration modified | 保留原 home 和错误记录，核对程序版本与账本来源；使用本版匹配发行包。不要手工改 `_sqlx_migrations`、删除数据库或覆盖未知校验和。见[迁移兼容与回滚说明](docs/release-0.6.9.zh-CN.md)。 |
| 原生产物或缓存摘要不符 | 保留异常文件，重新取得匹配版本的源码和归档，交给安装器验证；不要关闭摘要检查。 |
| Linux 缺少动态库或 venv | 安装与系统匹配的 glibc/OpenSSL 3/libcap 运行库及 Python venv 支持；当前验证目标是 Ubuntu 24.04 GNU。 |
| Linux/WSL 仅在活跃负载下状态检查超时 | 保留导入、函数、父进程等待和 guest RAM/PSI 证据；Windows 空闲 RAM 不等于 guest 有余量，不先延长 timeout 或修改数据库。见[资源压力诊断](docs/linux-resource-pressure.zh-CN.md)。 |
| Code Mode 启动提醒 | `does not advertise Code Mode support` 出现时核对原生包和模型目录是否配套。`Under-development features enabled` 是独立的实验功能提示。保留 profile 的 Direct、混合和仅 Code Mode 选择。[提示来源与原生验证方法](docs/code-mode-metadata-warning.zh-CN.md)。 |
| `Reconnecting... undeclared tool` | 核对本次实际声明的工具集合与调用路径；目录、历史或 Code Mode 内的工具名不代表顶层已开放。保持工具白名单，参见[受控原生重试记录](reports/protocol/undeclared-tool-retry-20261025.json)。该记录覆盖一次未知调用前后已执行工具的保留，不承诺模型再次发出新操作时的业务幂等。 |
| 修改网络/凭据环境后提示已有运行者 | 结束该 home 的工作与 daemon，或换一个独立 home；避免新旧环境混在同一进程中。 |
| 子任务 DNS 失败 / `curl` 退出 6 / HTTP 000 | 先核对实际子任务网络策略；宿主能解析不等于沙箱能联网，也不能据此断言远端宕机。见[诊断指引](skills/cds/references/diagnostics-and-verification.md#shell-network-errors-do-not-prove-a-remote-outage)。 |

0.6.10 同 home 升级使用新不可变入口的正常 `runtime status` 迁移已终态 descriptor，再核对 environment/native_binary/code_id；它会进入本地 provider 生命周期，不是零副作用查询。不要手删 descriptor、删除 lease 或忽略身份守卫。配置切换仍需任务和服务自然退役，显式 peer CAS 与 default 回滚见[本版方案](docs/release-0.6.10.zh-CN.md)。

已发布版本的升级先在新 root 和独立 home 中验证，再切换入口；确认该 home 的任务、子进程和 daemon 都已结束后才做同 home 变更。单独停止 daemon 不等于所有工作已退出。

验证新版本时使用[隔离候选流程](docs/release-0.6.0-candidate.zh-CN.md)，验收前不切换稳定入口。新的 Windows sandbox 资源按 home 身份独立管理，旧 `.sandbox`、`.sandbox-secrets`、`.sandbox-bin` 不能直接复制到新 home；也没有自动完成旧 home 迁移的命令。

原生命令用于管理选定 home 的 daemon：

```sh
codex-deepseek app-server daemon stop
codex-deepseek app-server daemon update --from-cli --yes
```

使用本项目的安装器升级；通用上游更新路径会被拒绝，以免移除提供方隔离。隔离候选的回退是结束候选自己的工作后，继续使用保留的稳定入口与原 home。同 home 升级前备份并保留 home 根目录身份；LF/CRLF 账本与旧程序回滚条件见[本版说明](docs/release-0.6.9.zh-CN.md)。状态格式不支持任意降级。图片账本与未知消费回执应保留到远端清理得到确认。

卸载时先结束所选 home 的任务、子进程与 daemon。Windows 的已安装 release 提供 `sandbox uninstall`：使用该 release 的实际入口和该 home 原有的 `CODEX_DEEPSEEK_HOME`，先查看 `sandbox uninstall --help`，再按其中权限与所有权要求执行；它清理本 home 的沙箱账户和网络规则；目录和用户数据保留，本 home 管理的 ACL 授权由原生撤销流程回收，其他权限不应被重置。不要借旧版的 shared-sandbox 命令清理其他 namespace。

程序移除与会话删除分开处理：确认用户命令入口确由这个安装管理后，再移除该入口及不再需要的安装 root / 不可变版本；会话、配置、图片账本和必要回退材料先保留或备份。macOS/Linux 没有该 Windows 沙箱卸载命令，同样只移除自己的入口和选定安装；PowerShell 的 `cds` alias 另从自己的 profile 中删除。项目没有一条通用 `runtime uninstall` 命令代做这些选择。

取消一个采样轮次不等于清空所有后台工作。后台终端和已发出的 MCP 调用遵循原生生命周期；要清理应结束其实际拥有者，不能仅看到界面停止就认定子进程全部退出。上游直接遭到强杀也存在自身清理边界，报告保留这些事实。

确认没有活跃会话、daemon 或构建进程后，可清理本项目的构建缓存、重复下载和临时测试环境。保留正在使用的版本、必要回退包、用户会话和关键验收回执；不要批量删除 `~/.codex`、其他 WSL 发行版或其他项目。更完整的运行与验收步骤见 [稳定方案](docs/STABLE_PLAN.zh-CN.md)。

## 源码与许可证

项目源码采用 Apache-2.0。各平台实际使用的原生补丁顺序与身份由 [runtime-overlays.json](native/runtime-overlays.json) 记录；本版保留既有 Windows 隔离、读取边界和容量 metadata 修复，并在三平台共用迁移校验和的 LF/CRLF 兼容补丁；Windows 复用的 helper 来源单独写入构建回执；构建和打包入口是 `build_native.py` / `package_native.py`。源码审计对照固定上游清单与补丁重放；外部 Cargo 依赖版本保持锁定。不同编译环境可能产生不同二进制摘要，不宣称跨机器构建天然逐字节一致。

包内保留 Codex、ripgrep、Rust/Python 依赖的许可证与归属；Linux bubblewrap 同时提供原始许可证、对应源代码和构建出处，Windows 启动器保留 distlib 许可证。详见 [第三方说明](THIRD_PARTY_NOTICES.md) 和 [LICENSE](LICENSE)。[上游补充材料](upstream/README.md) 是可审查的补丁与复现说明，不代表已被 OpenAI 或 OpenRouter 接受。
