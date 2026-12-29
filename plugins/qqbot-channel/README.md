# QQ 机器人

用手机 QQ 扫码授权，私聊 MovieClaw 助手，例如询问“最近入库了哪些电影？”或“有哪些订阅正在下载？”。下载和入库等文字通知由 MovieClaw 的通知设置控制，主动发送还取决于 QQ 平台的权限和额度。

## 接入

1. 安装并启用插件。打开 **设置 → IM 推送 → 新增通道 → QQ 机器人**。
2. 用手机 QQ 扫描弹窗里的二维码，在腾讯页面选择机器人并确认授权。页面可能显示“第三方机器人”。二维码过期后自动刷新，五分钟后需重新发起。
3. 腾讯返回扫码人身份时自动完成绑定。若新机器人缺少该标识，按页面提示在两分钟内私聊机器人发送八位验证码。请勿分享二维码或验证码。
4. 看到已接入后，私聊机器人发一条文字消息。对话需要 MovieClaw 配置可用模型。发送 `/reset` 重置会话，`/stop` 停止当前任务。
5. 在 **账号 → 通知** 选择需要的通知类型。**IM 推送 → 测试推送** 会给所有已接入通道发送测试消息。

每个机器人只允许一位绑定人访问助手。已有绑定的用户升级后可沿用原账号。更换绑定人前请先在 IM 推送中解绑。停用插件可保留账号，解绑会删除 MovieClaw 保存的凭据。

## 连接与权限

- 使用 [腾讯 QQ 机器人](https://q.qq.com/) 单聊和 WebSocket 网关，支持私聊文本。当前版本不处理群聊、频道、图片或语音。
- 独立进程运行，只声明联网。无需公网回调地址，无额外第三方依赖。扫码凭据由宿主加密保存。
- 服务器需能通过 HTTPS 访问 `q.qq.com`、`bots.qq.com`、`api.sgroup.qq.com`，并能连接 QQ 返回的 WSS 网关。代理跟随 MovieClaw 网络设置，WSS 代理需要 websockets 15 或更高版本。
- 扫码后收不到消息时，请核对机器人状态、单聊事件权限、测试成员和出口 IP 白名单。避免多套服务同时接收同一机器人的事件。

## 开发与测试

扫码流程参考 [腾讯 QQBot Connector 1.2.0](https://www.npmjs.com/package/@tencent-connect/qqbot-connector/v/1.2.0)。使用 MovieClaw 的 `Binding.flow` 和 `AdapterDriver`，在 `im-channels` 注册 `qqbot`。

在已安装 MovieClaw 和项目依赖的 Python 3.12 环境中，从插件仓库根目录运行以下命令。测试使用模拟 QQ 接口、临时 SQLite 数据库和本机回环 WebSocket，不需要真实账号。

```sh
python -m unittest discover -s plugins/qqbot-channel/tests -t plugins/qqbot-channel -v
```
