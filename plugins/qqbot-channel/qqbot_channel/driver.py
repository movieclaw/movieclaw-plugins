"""用 MovieClaw 原生扫码对话框接入 QQ 官方机器人。"""

from movieclaw_sdk import Context
from movieclaw_sdk.channels import (
    Account, AdapterDriver, Binding, Capabilities, FlowState,
)

from .binding import Scan
from .client import QQClient
from .gateway import QQAdapter


class QQDriver(AdapterDriver):
    title = "QQ 机器人"
    description = "用手机 QQ 扫码授权，私聊助手并接收文本通知"
    capabilities = Capabilities(receive=True, max_text_len=1500)
    binding = Binding.flow(
        hint="打开手机 QQ 扫一扫，在腾讯页面选择机器人并授权。请勿分享二维码。"
    )

    def __init__(self, ctx: Context):
        super().__init__()
        self.ctx = ctx
        self.scans: dict[str, Scan] = {}

    async def begin_flow(self, accounts: list[Account]) -> FlowState:
        scan = Scan(self.ctx, {a.id: a.bound_user for a in accounts})
        await scan.start(self.scans)
        return scan.state

    async def flow_state(self, flow_id: str) -> FlowState:
        scan = self.scans.get(flow_id)
        if not scan:
            return FlowState(flow_id, "expired", "二维码已失效，请重新发起。")
        return scan.state

    async def cancel_flow(self, flow_id: str) -> None:
        scan = self.scans.pop(flow_id, None)
        if scan:
            await scan.close()

    async def close(self) -> None:
        for flow_id in list(self.scans):
            await self.cancel_flow(flow_id)

    def open(self, account: Account) -> tuple[QQClient, QQAdapter]:
        client = QQClient(account.credentials["app_id"], account.credentials["app_secret"])
        return client, QQAdapter(client, account.channel_id, account.bound_user, self.ctx.logger)
