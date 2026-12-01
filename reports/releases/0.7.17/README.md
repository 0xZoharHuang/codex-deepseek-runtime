# CDS v0.7.17

本版修复私有 Responses trace 的故障隔离。读取 trace 配置、建立诊断目录或写入请求、原生中继资料、网络、上游错误和断链诊断失败时，网关保留原 HTTP/SSE 响应与业务回执，只记录诊断阶段和异常类型。侧档缺失时，peer 验收继续视为证据不完整。默认停用无需创建 trace 配置档，显式切换仍要求成功写入配置。

v0.7.16 的出站中继资料隔离继续有效。三平台沿用既有固定原生归档。安装后可在旧会话退出时用原 home 和 UUID 续跑，无需迁移会话或凭据。[私有 trace 说明](../../../docs/front-http-trace.zh-CN.md) · [发行页与验收](https://github.com/0xZoharHuang/codex-deepseek-runtime/releases/tag/v0.7.17)
