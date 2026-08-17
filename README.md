**本项目使用 GLM 5.2 开发，DeepSeek V4 Pro 审核，为 Vibe Coding 产物。**

# QQ 官方适配器增强

AstrBot 插件，用于补全内置 `qq_official` / `qq_official_webhook` 适配器发送消息时的两个缺陷：

- `At` 组件发送后不会变成真正的 QQ @；
- `Reply` 组件会被适配器忽略，无法发送 `message_reference` 引用。

插件不修改 AstrBot 框架文件，也不修改官方适配器类，而是在每个官方平台事件实例上临时包装 `send` 和 `send_streaming`。

## 发送策略

| 消息链内容 | 发送方式 |
| --- | --- |
| 只有 `At` / `AtAll` | 转换成 QQ 官方 @ 标签，默认使用 Markdown 发送 |
| 只有 `Reply` | 普通文本 + `message_reference`，避免 Markdown + 引用导致 QQ 客户端正文重复 |
| `Reply` + `At` | 默认保留引用、忽略 @；可改为保留 @、忽略引用 |
| 群聊/频道流式 | 默认等流式生成结束后一次发送，并补回配置中的 @ / 引用头部 |
| C2C 流式 | 保留官方适配器的原生流式行为 |

### @ 标签

- 群聊、C2C 使用 `<qqbot-at-user id="..." />` 和 `<qqbot-at-everyone />`；
- 频道使用 `<@id>` 和 `@everyone`。

### 引用 ID

引用 ID 的解析优先级为：

1. `Reply.id` 已经是 `REFIDX...`；
2. 全量群消息 raw payload 中 `message_scene.ext` 的 `msg_idx`；
3. `Reply.id`，通常就是当前事件的消息 ID。

如果 QQ 接口拒绝带引用的请求，插件会依次尝试：

1. 删除 `msg_id`，改为主动发送；
2. 删除 `message_reference`，降级为普通回复。

## 安装

将插件目录放入 AstrBot 的 `data/plugins/`，目录名保持为：

```text
astrbot_plugin_qq_enhancement
```

重启 AstrBot，然后在 WebUI 中配置插件。插件只对以下平台生效：

- `qq_official`
- `qq_official_webhook`

## 配置说明

插件配置由 `_conf_schema.json` 提供，主要配置项如下：

- `enable_at`：是否启用 @ 增强；
- `enable_quote`：是否启用引用增强；
- `quote_and_at`：引用和 @ 同时存在时选择 `prefer_quote` 或 `prefer_at`；
- `force_markdown_when_at`：含 @ 时是否解除强制纯文本模式；
- `streaming_fallback`：是否将群聊/频道流式输出降级为普通发送；
- `streaming_restore_headers`：流式降级时是否补回 @ / 引用头部；
- `debug_log`：是否输出调试日志。

AstrBot 的全局配置还需要按需开启：

- 回复时 @：`platform_settings.reply_with_mention`；
- 回复时引用：`platform_settings.reply_with_quote`。

## 已知限制

1. QQ 客户端目前对 Markdown + `message_reference` 的渲染可能重复显示正文，所以引用发送强制使用普通文本。
2. 普通文本中的 QQ @ 标签在部分群聊场景不会解析，因此引用和 @ 同时存在时默认优先引用。
3. 流式结果不会稳定经过 AstrBot 的结果装饰阶段，因此插件默认对群聊/频道流式结果做一次性降级发送。
4. 视频、文件与引用同时出现时，为避免重复实现复杂媒体上传流程，插件保留媒体并忽略引用，交给官方适配器原有逻辑发送。
5. QQ 官方接口行为可能随客户端或服务端变化，最终效果应以 QQ 客户端实际显示为准。

## 参考

实现参考了以下目录和文档：

- AstrBot 官方适配器：`astrbot/core/platform/sources/qqofficial/qqofficial_message_event.py`；
- AstrBot 结果装饰与响应阶段；
- `astrbot_plugin_qq_restapi` 的 `runtime/qq_restapi_event.py`、`runtime/sender.py`；
- `docs/qq_markdown_quote_at_compatibility.md`。

## 许可证

本项目沿用仓库中的 AGPL-3.0 许可证。
