# coalbyte-renew

CoalByte 免费服务器自动续期。骨架、过盾逻辑以 `eooce/Auto-Renew-HidenCloud` 为基座（patchright 真 Chrome + xvfb + sing-box 代理），站点差异只做最小替换。

## 配置 Secrets

`Settings → Secrets and variables → Actions`：

| 名称 | 必填 | 说明 | 示例 |
| --- | --- | --- | --- |
| `EMAIL` | ✅ | 登录邮箱 | `lds924494@gmail.com` |
| `PASSWORD` | ⭕ | 登录密码（Supabase 邮箱账号）；未配 `COOKIE_VALUE` 时必填 | — |
| `SERVER_IDS` | ✅ | 服务器 identifier，页面 URL `?id=` 的值；多个用英文逗号分隔 | `d87e701c` |
| `COOKIE_VALUE` | ⭕ | Supabase refresh_token（12 字符），配置后免登录，优先于账密 | `yeofyppgymdi` |
| `GH_TOKEN` | ⭕ | classic PAT（`repo`+`workflow`），用于把轮换后的 refresh_token 写回 `COOKIE_VALUE` | |
| `TG_BOT_TOKEN` | ⭕ | Telegram Bot Token | |
| `TG_CHAT_ID` | ⭕ | Telegram Chat ID | |
| `NODE_LINK` | ⭕ | 代理分享链接，走 sing-box；不配或节点不通则直连 | `vless://...` |

`RENEW_INTERVAL_HOURS` 可在 `Settings → Variables` 配置，默认 `84`。

## 运行流程

1. **API 预检**：`GET /api/pelican/server?id=&email=`，读取 `expiresAt` / `remainingSeconds`（无续期副作用）。
2. **门控**：距上次续期不足 `RENEW_INTERVAL_HOURS` 且距到期 > 24h → 静默退出（不启浏览器、不发 TG）；`remaining <= 24h` 强制续期。
3. **浏览器阶段**（ubuntu-24.04 + xvfb + patchright headful Chrome，代理不通自动直连）：
   - 有 `COOKIE_VALUE`：先调 Supabase `/auth/v1/token?grant_type=refresh_token` 换会话，再注入 `localStorage['sb-<ref>-auth-token']` 免登录（轮换后的新 refresh_token 会尝试写回 Secret）；否则走 `EMAIL + PASSWORD` 登录（eooce 骨架：整页盾 → 填表 → 表单 Turnstile → 提交 → 等离开 `/en/login`）。
   - 打开 `/en/dashboard/server?id=<sid>&tab=overview` → 点 `Renew Server (5 Days)`。
   - `RENEWAL CONFIRMATION` 弹窗内：`solve_modal_turnstile()` 用真实鼠标点 `challenges.cloudflare.com` iframe 里的复选框（含坐标兜底），直到取到 token / 复选框消失。
   - 点 `Confirm Renewal`（先判 `disabled`）。
   - **验收只看到期时间差**：`api_precheck` 的 `expiresAt` 变化才算成功。
4. 未配置账密 / session 时退回匿名模式：注入 Turnstile widget 取 token 后 in-page `POST /api/pelican/renew`。
5. 续期结果与到期时间差写入 `renew_state.json` 并提交；只有真正续期才发 TG。

## 过盾要点（来自 `cf-managed-challenge`）

- 必须 headful + 真浏览器；`--headless` 必失败。
- 渲染指纹是决定因素：ubuntu runner 无 GPU 走 SwiftShader 可能被 CF 判为自动化（`600010`），此时只能换 `macos-latest`（真 GPU），调脚本无用。
- 判据：`turnstile_widget` 有、`iframe[src*="challenges.cloudflare.com"]` 始终为 null → 环境问题，不是点击问题。
- 点击用真实鼠标事件（`mouse.move → down → up`），节流 6s，超时 120s，别用短超时。

## 免责声明

本脚本仅供学习交流，使用需遵守 CoalByte 服务条款，风险自负。
