## 🚀 coalbyte 自动续期（GitHub Actions）

基于 [eooce/katabump-renew](https://github.com/eooce/katabump-renew) 基座适配：SeleniumBase `uc` 模式 + `uc_gui_click_captcha` 过 Cloudflare Turnstile。

流程：登录 `https://coalbyte.com/en/login` → 关掉 "Platform Under Active Development" 公告弹窗 → 打开服务器详情页 → 点 `Renew Server (5 Days)` → 关闭点击带出的广告 popunder → 确认框内点 `Confirm Renewal` → 读 `GET /api/pelican/server` 的 `renewal.expiresAt` 硬校验 → 推 TG。

⚠️ 有 CF 盾（登录页 + 续期弹窗各一次），机房节点太脏容易过不了，建议用干净节点，如 [B2proxy 住宅代理](https://www.b2proxy.com/signup?code=0F5133)。

━━━━━━━━━━━━━━━━━━━━━━

🔐 Secrets 配置说明

| Secret 名称 | 是否必填 | 说明 |
| --- | --- | --- |
| `COAL_EMAIL` | ✅ 必填 | coalbyte 登录邮箱 |
| `COAL_PASSWORD` | ✅ 必填 | coalbyte 登录密码 |
| `COAL_SERVER_ID` | ❌ 可选 | 服务器 id，如 `d87e701c`；不给则只进 dashboard |
| `COAL_SERVER_URL` | ❌ 可选 | 直接指定详情页 URL（Variables，优先于 SERVER_ID） |
| `NODE_LINK` | ❌ 可选 | 代理链接，如 vless:// vmess:// trojan:// tuic:// hysteria2:// anytls:// socks5:// |
| `TG_BOT_TOKEN` | ❌ 可选 | Telegram Bot Token |
| `TG_CHAT_ID` | ❌ 可选 | Telegram Chat ID |

━━━━━━━━━━━━━━━━━━━━━━

### 代理格式（在 v2rayN 里能用的节点）

`NODE_LINK` 支持 VLESS / VMess / Trojan / tuic / anytls / hysteria2 / SOCKS5 完整分享链接，不配置则直连。工作流用 `https://main.ssss.nyc.mn/setup_proxy.sh` 起 sing-box，脚本读 `IS_PROXY` / `PROXY_SERVER`。

### 广告遮挡处理（coalbyte 特有）

点 `Renew Server` 会疯狂弹 popunder 广告页，而且站点会插全屏透明遮罩挡住按钮，普通 click 全部点空。脚本做了三层：

1. 进入详情页前覆盖 `window.open`，并在捕获阶段拦截指向非 coalbyte 域的 `a[target=_blank]`
2. `_PURGE_ADS_JS`：删除广告域 iframe、覆盖面 ≥45% 视口且不含 `confirm/renew server` 文案的 `fixed/absolute` 容器，并给全屏容器置 `pointer-events:none`
3. `_ensure_clickable()`：用 `document.elementFromPoint(中心点)` 校验按钮真的在最上层，被挡就 `blocked-by:<元素>` 定点递归清除，逐轮打日志，20 轮仍失败才截图放弃（`blocked_Renew_Server.png`）

只有校验通过才会按坐标点击，日志里会出现 `✅ 已确认「Renew Server」中心点无遮挡、可点击 (x=.., y=..)`。

### 注意事项

- 一个节点尽量只跑一两个账号，盾过不去时先换节点
- cron 时间按服务到期时间前一天调整（当前 `0 0 */2 * *`，每两天 UTC 00:00）
- 失败会留截图（`login_turnstile_fail.png`、`renew_modal_fail.png`、`confirm_renewal_fail.png`、`renew_result_unknown.png`），在 Actions 的 `renew-screenshots` artifact 里下载
- 本脚本仅供学习交流，使用需遵守 CoalByte 服务条款，风险自负
