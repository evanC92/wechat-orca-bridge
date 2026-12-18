"""wechat-orca-bridge: Personal WeChat (iLink Bot) <-> Orca bridge."""

__version__ = "0.1.0"

ILINK_APP_ID = "bot"
ILINK_PROTOCOL_VERSION = "3.0.0"
# Encoded as 0x00MMNNPP -> 3<<16 | 0<<8 | 0 = 196608
ILINK_CLIENT_VERSION = (3 << 16) | (0 << 8) | 0
CHANNEL_VERSION = f"{ILINK_PROTOCOL_VERSION}/wechat-orca-bridge-{__version__}"
BOT_AGENT = f"wechat-orca-bridge/{__version__}"
