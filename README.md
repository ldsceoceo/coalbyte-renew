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
   - 走 `EMAIL + PASSWORD` 登录（eooce 骨架：整页盾 → 填表 → 提交 → 等离开 `/en/login`；登录页无 Turnstile）。
   - 打开 `/en/dashboard/server?id=<sid>&tab=overview` → 点 `Renew Server (5 Days)`。
   - `RENEWAL CONFIRMATION` 弹窗内：按 Bothosting 参考实现，`_ts_coords()` 定位 Turnstile 控件（含 shadow root），换算成屏幕坐标后用 `xdotool` 做 OS 级真实点击（每 10-13s 一次，轮询 token 至 150s）；点击前用 `_unblock_point()` 移除挡住该坐标的隐形广告层。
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

## Supabase 免登录 + API 直调

`app.py` 现在有三种入口，按优先级自动选择：

1. **`COOKIE_VALUE`（Supabase refresh_token）** → `supabase_refresh()` 换 access_token
   （refresh 会轮换，轮换后的值写进 `renew_state.json` 的 `cookie_value`，记得同步回 secret）
   → `inject_supabase()` 注入 `sb-<ref>-auth-token` 到 localStorage，**跳过账密登录和登录页盾**
2. **`EMAIL` + `PASSWORD`** → 原来的浏览器账密登录
3. 都没有 → 匿名模式（只渲染 widget 取 token）

续期入口也变成两段：

- **API 直调**（`renew_via_api`）：拿到 Turnstile token 后直接 `POST /api/pelican/renew`
  （`{serverId,email,serverType:"generic",turnstileToken}`，可带 `Authorization: Bearer <access_token>`），
  不再点 `Renew Server` → 弹窗 → `Confirm Renewal`
- **网页兜底**：API 直调失败才回退原来的弹窗点击流程

门控新增 `renewal.canRenew`：平台返回 `false` 直接跳过（`api_can_renew()`）。

`supabase_conf()` 需要 anon key，来源优先级：`COAL_SUPABASE_ANON_KEY` 环境变量 → `.coal_meta.json`。
后者是公开参数缓存（supabase url / anon key / turnstile sitekey），已随仓库提交，无需重新生成：

```json
// .coal_meta.json
{"supabase_url": "...", "supabase_anon_key": "...", "turnstile_sitekey": "..."}
```

anon key 轮换时，优先配环境变量 `COAL_SUPABASE_ANON_KEY`，或直接改 `.coal_meta.json`。
