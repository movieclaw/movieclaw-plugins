# MovieClaw 的 Bark 通知插件 1.0.0

使用 MovieClaw 的 IM 通道接收文字推送，支持 Bark 官方服务器和自建服务器。无需开放 MovieClaw 公网回调，也无需配置大模型。

## 安装与验证

1. 以管理员身份打开 MovieClaw 网页，在「设置 → 插件 → 插件市场」搜索 Bark 并点击安装，核对名称「Bark 通知」和 ID `bark-channel` 后批准。插件在独立进程中运行，只声明联网权限，无额外依赖、宿主操作或目录授权。
2. 打开「设置 → IM 推送 → 新增通道 → Bark」。使用官方服务时将服务器地址留空。自建请填写 MovieClaw 能访问的地址，如 `https://nas.example.com/bark`，也支持端口和局域网 HTTP。请优先使用可信的 HTTPS 服务。
3. 在 Bark 中找到对应服务器的 Device Key，单独填入密钥栏。若示例地址为 `https://api.day.app/ABC123/测试`，则只填 `ABC123`。密钥由 MovieClaw 作为通道凭据加密保存。绑定时会发一条确认通知。
4. 在「账号 → 通知」选择事件，例如「媒体库有新片」。现有 IM 与 App 通知共享偏好。需要停止时，在 IM 推送中解绑。IM 推送页的测试按钮会向所有已接入的 IM 账号发消息。

## 范围与排查

- 只推送文字，分组为 MovieClaw。多行消息第一行用作标题，其余为正文；单行消息使用 MovieClaw 作标题。
- 插件按 [Bark 规范](https://github.com/Finb/Bark/blob/master/docs/tutorial.md) 向服务器的 `/push` 发送 JSON，包含密钥、标题、正文和分组。服务器能读取这些内容。插件不跟随重定向，不会将密钥拼进请求地址。
- 绑定失败时检查服务器与密钥是否对应、反向代理是否放行 POST、证书是否有效。服务器确认接收后若手机无提示，请检查 Bark 的系统通知权限和专注模式。
- 适用 MovieClaw SDK `^1.0` 和 `im-channels` 契约 `^1.3`。
