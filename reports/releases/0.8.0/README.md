# CDS 0.8.0 · DeepSeek Platform

## 选择入口

- 图片和文字任务用 `codex-deepseek --platform deepseek-flash`。首次输入和工具返回的图片都交给同一个原生多模态模型。
- 纯文字任务可用 `codex-deepseek --platform deepseek-v4-pro`。Pro 的目录只声明文本。命令行显式传图会在模型调用前报错。app-server 宿主应按模型目录校验输入，原生上下文构造器会把不支持的媒体替换成省略说明。
- 原有 OpenRouter 任务沿用 `codex-deepseek`、原凭据和原目录。官方直连没有 Eco 路由，也不复用 OpenRouter 的 Files、provider pin 或自动转移。模型和独立联网搜索使用同一个 Platform 凭据。官方当前的两个模型名称是服务别名。[模型与定价](https://api-docs.deepseek.com/zh-cn/quick_start/pricing/) · [Codex 集成](https://api-docs.deepseek.com/zh-cn/quick_start/agent_integrations/codex/)

Windows 使用本次启动所属用户的 Generic 凭据 `ai.codex.deepseek.platform`。macOS、Linux 使用进程里的 `DEEPSEEK_API_KEY`。宿主通过 `CODEX_DEEPSEEK_PLATFORM_MODEL` 指定模型时也可直接调用 `exec` 或 `app-server`。模型与显式命令行选项需一致。

默认直连 home 位于安装根目录的 `platform/<model>`。显式传 `CODEX_DEEPSEEK_HOME` 时，为每个模型使用独立的新目录。检查 `runtime status` 中的模型、endpoint、搜索后端、运行目录和安装环境。再执行 `runtime doctor` 验证真实回合。恢复时在同一入口使用 `resume <UUID>`。配置回放身份或轮换凭据时，在该模型入口调用已有的 `runtime replay migrate`，先停止本 profile 的活动任务，保留旧凭据直到验证通过。

## 升级与回退

用独立目录和 `python3 install.py --root <安装根> --no-activate` 验证候选。Windows 使用 `python` 和发行包的 `venv/Scripts/codex-deepseek.exe`。macOS 和 Linux 用 `venv/bin/codex-deepseek`。既有任务维持原不可变入口。迁移旧 home 时先让工作自然结束，再用原入口执行 `app-server daemon stop`，用新入口执行 `app-server daemon update --from-cli --yes` 后重启并核对 `app-server daemon version`。使用了自定义 home 或直连时，每条命令都须指定相应的目录和模型。

回退到 0.7.22 时切回原发行包、原 OpenRouter home 和原版配套的 daemon。直连历史保留在独立目录，需由支持直连的版本打开。完整安装方式见[主文档](../../../README.md)。

## 适配边界与实测中发现的问题

- 官方 `/responses` 对原生 `custom exec` 返回 HTTP 400。直连使用既有 CDS 注册表编码函数参数、工具发现和调用历史，工具仍由原生 CLI 执行。两个模型的 `/alpha/search` 使用各自的模型 ID。[官方协议](https://api-docs.deepseek.com/zh-cn/guides/responses_api/)
- Codex 在下次请求前会去掉无前缀的项 ID。官方接口会同时给出 UUID、思考内容和不透明字段。直连在原生侧加可逆的 `ds_` 前缀，上游恢复原值，保持 `call_id` 原样。沿用完成回执和 HMAC，校验提供方、模型、身份和内容。中断后的思考项保留原始类型。
- 初次测试 Pro 把嵌套方法当作外层函数，出现未声明的 `exec_command`。多文件压力任务还观察到一次 `apply_patch` 误调。适配层把原生工具参考中的嵌套方法标示为 `tools.<method>`，并明确 JSON 的 `input` 属性承载 JavaScript。未声明的工具仍然拒绝执行。
- 早期短请求有一轮未观察到两个在途响应 ID。另一次模型直接调用工具，未产生可验证的非空推理。验收改用先选择文件再调用工具的任务，并发任务使用两份独立的随机多行输入。两条门槛都保留，早期未通过的样本单列。
- [P43 改动](../../../native/direct-platform-0164.patch)覆盖模型路由的实际授权目的地、V2 子智能体使用的模型范围和 Code Mode 能力声明。开发阶段警告由原生 CLI 继续展示。详见[原生对照](../../../docs/code-mode-metadata-warning.zh-CN.md)。

## 复验

安装后在可用 Platform 凭据环境中运行下列付费测试。测试在新建临时目录中使用合成材料，自动清理原始跟踪。Windows 的应用凭据由 Credential Manager 提供，当前实连脚本面向使用环境变量的 macOS、Linux。测试结果仅代表具体模型、平台及发行包组合。

```sh
/path/to/venv/bin/python -I -B verify_official_runtime.py --entry /path/to/venv/bin/codex-deepseek --model deepseek-flash --output flash.json
/path/to/venv/bin/python -I -B verify_official_runtime.py --entry /path/to/venv/bin/codex-deepseek --model deepseek-v4-pro --output pro.json
```

验收要求只放在推理内容里的随机码能够复述、工具前后推理和调用回执能逐项校验、旧进程退出后按原 UUID 恢复并保留工具内容，以及两个独立线程的上游响应 ID 同时在途。每次有效验收包含五条 CDS 推理请求及一次独立的上游暗号对照。Flash 还要逐字节匹配两张 PNG。上游未生成推理的样本不能证明推理回传。

## macOS Apple Silicon

[候选实测及早期失败记录](macos-acceptance.json)使用合成数据。主验收对应 `98566ba` 的 macOS 组合和安装身份 `b67817f7ea54c023df07`。同一 `app-server` 进程中每个模型各创建两个并发线程，独立核实模型目录、请求归属和最终答案。另用两个独立工作目录在 `max` 档修复 Python 跨日对账。任务包括 UTC+8、金额精确到分、负数退款、重复 ID、无时区时间和非法金额。两个模型均自行观察到原测试失败，执行原生补丁工具，保留原测试文件，并通过额外的只读检查。Flash 的 10 次和 Pro 的 7 次上游请求全部完成。

使用原生 P43 包通过 22 项传输与恢复测试。另有 3,861 项通过，70 项按已声明的平台或环境条件跳过。初次只运行 pytest 时缺少原生 helper 的路径，按发行脚本传入确切产物后完成回归。首次编译的 macOS HTTP helper 在去符号阶段找不到 LLVM 动态库。修正临时工具链的同源库路径并重建 helper 后重新生成整个发行包，使用该包执行上述验收。历史对照结果不可替代其他平台的验收。

## Windows x64

[Windows 原生构建](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/48955211848/job/150571536464) 的 SHA-256 为 `baa899a8ca6f117a99e5f47d44cd92bd6159f91bef92d406cc7800d67100e04a`。在 GitHub 托管的独立 Windows 登录上用本地候选归档安装。[首次验收](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/48960858863)中的两条 Python 测试按 CP1252 读取 UTF-8 目录失败。显式按 UTF-8 读取后，[同包复测](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/48961589612)通过 742 项定向测试，7 组 JUnit 均无失败或跳过。

普通用户使用合成凭据验证了 Credential Manager 的 UTF-8 及 UTF-16LE 轮换、OpenRouter 独立目标、两个直连模型的策略以及四组原生 Code Mode 正反例。验收结束后已删除测试身份、凭据与临时目录。该 Windows 作业未对外发送付费推理请求。

## 最终安装身份与验收范围

安装源码 identity 为 `852d697eea9318917f35`，上游 Codex 为 `0.164.0-alpha.7`、`fe136d4e70ef2b5bbed40a2d22b3aabf267796d3`。下表使用同一套安装输入。交付前的最后两次修改只涉及验收控制器、测试夹具和发行报告。[回执和 JUnit 摘要](qualification.json)

| 平台 | 原生归档 SHA-256 | 实测范围 |
| --- | --- | --- |
| macOS arm64 | `49c3b1f5f1da96cd67f171dea82e38b8fa1704dd4b9e512bff656f56509711d5` | 本机隔离安装，22 项原生测试及 3,861 项适配器测试通过，70 项按平台条件跳过。两个官方模型在相同构建上各连续通过两轮付费实连。 |
| Linux x64 GNU | `b528321badfceb4ea5b0fef22b2cdd0e23bd53667f332b0fb4696f410e13b33e` | [构建及原生机制](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/48955211848/job/150571536681)验证迁移、Guardian、取消及容量恢复。[重新安装](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/48963605627)验证 IPC、89 项候选检查、22 项原生测试及 3,862 项适配器测试，69 项按平台条件跳过。 |
| Windows x64 | `baa899a8ca6f117a99e5f47d44cd92bd6159f91bef92d406cc7800d67100e04a` | [最终普通账户验收](https://github.com/0xZoharHuang/codex-deepseek-runtime/actions/runs/48963605610)覆盖候选安装、原生 IPC、凭据、四组 Code Mode 和 742 项定向测试。 |

Linux 和 Windows 使用托管构建机上的受控服务、合成凭据及已验证的候选归档。真实模型回合由 Mac 上安装的程序发起。三平台 CI 验收的安装与运行时代码对应 `0691485`，后续 `9634c80` 更新验收脚本和本地测试连接清理，安装源码 identity 一致。

最终验收中曾有两轮 Flash 并发探测未同时观测到两条在途 ID。验收控制器改为先让两个独立的原生 app-server 和 thread 就绪，再分别提交随机多行任务，要求每个回答逐字正确并且同时观测到两个在途上游 ID，两轮均通过。另一次独立排查，Flash 把图片里的 BYGR 读成 BGYR，原始图片与工具返回的字节一致，因此计作模型输出错误。一次 macOS 离线回归在测试清理时报告未关闭的回环 socket。测试隧道改为在等待回收前先关闭两端，启用 tracemalloc 和严格告警的定向测试连续通过五轮，随后全套重新通过。
