# ChangeLog

## [v1.0.0]

### 新功能

- 为内置 `qq_official` 与 `qq_official_webhook` 事件实例包装发送方法；
- 将 `At` / `AtAll` 转换为 QQ 官方 Markdown @ 标签；
- 将 `Reply` 转换为 QQ 官方 `message_reference`；
- 对 Markdown + 引用的客户端正文重复问题采用普通文本发送策略；
- 支持群聊、C2C、频道和频道私信场景；
- 群聊/频道流式输出默认降级为一次性普通发送，并可补回 @ / 引用头部；
- 增加引用发送失败后的主动发送与无引用降级策略；
- 增加 WebUI 配置项与使用文档。
