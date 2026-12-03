
| Secret 名称 | 是否必填 | 说明 |
| --- | --- | --- |
| `COAL_EMAIL` | ✅ 必填 | coalbyte 登录邮箱 |
| `COAL_PASSWORD` | ✅ 必填 | coalbyte 登录密码 |
| `COAL_SERVER_ID` | ❌ 可选 | 服务器 id|
| `COAL_SERVER_URL` | ❌ 可选 | 直接指定详情页 URL（Variables，优先于 SERVER_ID） |
| `RENEW_THRESHOLD_HOURS` | ❌ 可选 | 续期阈值（小时，Variables，默认 24）。剩余时间大于它时只巡检：不开浏览器、不续期、不发通知 |
| `NODE_LINK` | ❌ 可选 | 代理链接，如 vless:// vmess:// trojan:// tuic:// hysteria2:// anytls:// socks5:// |
| `TG_BOT_TOKEN` | ❌ 可选 | Telegram Bot Token |
| `TG_CHAT_ID` | ❌ 可选 | Telegram Chat ID |
