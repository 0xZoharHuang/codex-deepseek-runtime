# CDS 0.8.5

每次请求都会重发历史里的全部图片。v0.8.4 把照片压小了，但图片多的长会话仍会涨到 10 MB 以上。实测表明慢的是字节：token 数相同的图片请求，5.3 MB 的等待时间是 0.5 MB 的数倍，其中只有一部分是上传，其余是上游处理大请求的时间。

已有的“图片引用”功能让图片只上传一次，之后的请求只带文件编号。本版让它适合日常长会话，仍然默认关闭。

## 改动

- 图片的上传和核验最多 6 张同时进行，此前逐张进行。
- 新增可选配置 `inline_on_failure`。设为 `true` 时，某张图无法使用文件引用就把这张图直接发送，会话不中断。结果不明的上传仍不会重复上传。默认 `false`，与此前一样报错。
- 新增可选配置 `unknown_call_ttl_seconds`，至少 3600 秒。请求被取消或上游中断后，程序无法确认上游是否还在读图，此前会一直保留这些云端文件；设置后，超过期限仍无结果的请求不再阻止清理。默认不设，与此前一样一直保留。
- 同时设置了 `wire_budget_bytes` 时，回退后超过预算仍会报错，不会偷偷发送超限请求。
- 上游在 `response.created` 中把 model 报为 `unknown` 时，请求照旧失败、照旧可重试；此前会立刻断开，现在最多再读 3 秒或 16 个事件，把真正错误的事件类型和错误码记入回执的 `provider_failure`。错误原文可能带有请求内容，不保存。

## 启用图片引用

结束该 home 的会话和服务后，在 `<home>/provider-state/image-transport.json` 写入仅所有者可读写的文件：

```json
{
  "schema_version": 1,
  "enabled": true,
  "native_outbound_policy": "default",
  "activate_above_bytes": 2097152,
  "verify_after_seconds": 600,
  "inline_on_failure": true,
  "unknown_call_ttl_seconds": 86400
}
```

启用前请了解：

- 图片会作为私有文件保存在你自己的 OpenRouter 工作区，闲置 1 小时后由运行中的服务清理；最后一次请求被取消或中断的图片，按上面的配置在 24 小时后清理。服务停止后不会清理，可用 `runtime image-cleanup` 处理。
- OpenRouter 的 Files API 仍是测试版。每次请求最多引用 16 张、合计 20 MiB，优先选最大的图，其余照常直接发送。
- 第一次使用一张图时仍要上传，收益从下一次请求开始。
- 回退到 v0.8.4 或更早版本前，先删去 `inline_on_failure` 和 `unknown_call_ttl_seconds`，旧版本不认识这两个字段。

关闭时写入 `{"schema_version": 1, "enabled": false}`。
