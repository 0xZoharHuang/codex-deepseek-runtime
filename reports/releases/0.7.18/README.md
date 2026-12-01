# CDS v0.7.18

可按员工或执行身份启用独立的 opaque 历史回放密钥。启用后，新的回放证据绑定到该身份、CDS home、账本、固定模型、OpenRouter 提供方及原始完成回执。OpenRouter 密钥继续只负责请求鉴权。更换它本身不改变已经封存的本地回放证据。不配置独立身份的旧 home 继续按原签名验证。

旧版 v1／v2 的证明需要原签名用过的 OpenRouter 密钥和原生历史中的完整 opaque 项。迁移只接纳能用原密钥及原回执验证的项目，保留旧回执。拿不到原密钥或原始历史时无法验证该旧项。无法验证的项不会转成可信证明。详情见[回放身份与密钥轮换](../../../docs/opaque-replay-identity.zh-CN.md)。

保留 v0.7.16 的出站原生中继资料边界及 v0.7.17 的 trace 故障隔离。三平台沿用已发布的原生归档。Windows 宿主可在对应普通账号下启动固定原生 exec-server，再为 app-server 注册对应的执行环境。[Windows 执行身份](../../../docs/windows-exec-server-identity.zh-CN.md) · [发行与验收](https://github.com/0xZoharHuang/codex-deepseek-runtime/releases/tag/v0.7.18)
