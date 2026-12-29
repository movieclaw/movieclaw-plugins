"""QQ 开放平台 C2C 文本通道。"""

from movieclaw_sdk import Context, plugin
from movieclaw_sdk.channels import IM_CHANNELS

from .driver import QQDriver


@plugin("qqbot-channel", title="QQ 机器人")
async def apply(ctx: Context) -> None:
    driver = QQDriver(ctx)
    ctx.effect(driver.close)
    ctx.contribute(IM_CHANNELS, "qqbot", driver)
