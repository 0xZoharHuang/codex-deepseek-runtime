# Opaque 历史回放身份与 OpenRouter 密钥轮换

受管部署可在每个员工的独立 CDS home 启动环境中设置 `CODEX_DEEPSEEK_REPLAY_IDENTITY_KEY`。值由宿主的密钥存储生成并保存，使用 32 个独立随机字节的小写十六进制编码，共 64 个字符。每个安全主体用不同值，同一主体同一 home 的各个启动进程用相同值。把它只注入受信的 CDS 启动进程，和 `OPENROUTER_API_KEY` 独立管理。原生子进程及出站传输不继承回放密钥。

- 新 home 在启动网关时核验身份并建立绑定。已启用的 home 会检查相同的身份，即使提供了以前的 OpenRouter 密钥，缺少或提供错回放密钥仍会拒绝。
- 对于已有 opaque 历史的旧 home，先让仅该 home 的工作和 provider 自然退出。给迁移命令注入此 home 的固定回放密钥，在原 OpenRouter 密钥仍被选用时执行 `cds runtime replay migrate`。如果已经替换，可以在可信交互终端用 `cds runtime replay migrate --prompt-previous-key` 隐藏输入原密钥，或只给这一条迁移命令在受保护环境中注入原 `OPENROUTER_API_KEY`。迁移在本地完成，不发送请求，也不持久化原密钥。
- 核对迁移的命中及新增计数再轮换 `OPENROUTER_API_KEY`。已封存的证明继续使用固定的回放身份。先前用不同原密钥签名的旧历史可分别用相应原密钥运行迁移。旧签名记录保留；没有原密钥或 opaque 原始项的历史无法重新证明。`scanned` 表示已扫描可访问的原生 `response_item`，未保留或已清理的历史不在扫描范围。`partial` 只提交已成功验证的项并返回非零退出码。迁移计数不等于上游对旧 ciphertext 的接纳回执。
- 回放身份和 home 路径、账本 ID 共同绑定。保留回放密钥；直接拷贝到另一员工、另一 home，或弃用该密钥，都无法把旧证据变成另一主体可用的历史。旧版本无法读新 v3 证据，含 v3 项的会话使用支持 v3 的版本续跑。

CDS 仍保留模型和精确提供方的固定路由。同一回放身份让本地验证与 OpenRouter 密钥轮换解耦；上游如果将 ciphertext 绑定组织、工作区或其它身份，仍执行其自身授权。先在同一团队路由使用受控任务验证实际服务组合。

## 没有旧密钥时继续旧会话

先退出本 home 的任务并停止 daemon，再执行 `cds runtime replay retire-unproven`。命令在本地扫描已有会话，登记当前密钥无法证明的推理项，不发送请求，也不改写会话文件。续聊时 CDS 只略过与登记内容完全一致的项。略过的推理不再提供给模型。以后再次更换密钥时需要重新执行。
