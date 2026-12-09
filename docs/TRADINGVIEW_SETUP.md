# TradingView live-data setup

The bot gets real-time MNQ/MES 5-minute bars by having TradingView send each
finished bar to a small receiver (`tv_feed.py`) on the VPS. It's the backup to the
tastytrade DXLink feed. tastytrade is the default; set `LIVE_FEED = "tradingview"`
in `config.py` to use this instead.

```
TradingView alert (5-min bar close) ──POST /tv──▶ tv_feed.py (VPS, port 80)
                                                     │ checks IP + secret, saves to tv_bars/*.jsonl
                                                     ▼
                                    marketdata.get_bars() → strategy → safety gate → PickMyTrade
```

**Cost:** TradingView Essential (~$13–15/mo) + CME real-time data ($7/mo, non-professional).
**Time:** about 30 minutes.

---

## 1. TradingView account

1. Subscribe to **Essential** or higher. The free plan can't send webhooks.
2. Add **CME Group real-time data** (Profile → Account & Billing → Market data).
   Sign the non-professional agreement. Without it, bars come in 10 minutes
   late, and the bot's freshness check will block every live entry.
3. Turn on **two-factor authentication**. TradingView won't send webhooks without it.

## 2. VPS: receiver

```bash
ssh root@<vps>
cd /root/trading-bot && git pull          # or copy the new files over
source /root/botenv/bin/activate

# Make a secret and put it in .env
python3 -c "import secrets; print(secrets.token_urlsafe(24))"
nano .env          # add: TV_WEBHOOK_SECRET=<the value above>

# Install and start the receiver as a service
cp deploy/tv-receiver.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now tv-receiver
systemctl status tv-receiver --no-pager     # should say "active (running)"
curl -s http://127.0.0.1/health             # {"last_bars": {"MNQ": null, "MES": null}}
```

### Firewall: open port 80 to TradingView only

> ⚠️ **Allow SSH first.** Enabling `ufw` without it locks you out of the VPS.

```bash
ufw allow OpenSSH
for ip in 52.89.214.238 34.212.75.30 54.218.53.128 52.32.178.7; do
  ufw allow from $ip to any port 80 proto tcp
done
ufw enable
ufw status
```

The receiver also checks these IPs itself, so a firewall mistake still can't
let fake bars in. The firewall just keeps everyone else from reaching the port.

## 3. TradingView: script and alerts

1. Open a chart: **MNQ1!**, timeframe **5 minutes**.
2. Pine Editor → paste `tradingview/bot_bar_sender.pine` → **Save** → **Add to chart**.
3. Indicator settings (gear icon) → **Webhook secret** = the same value as `TV_WEBHOOK_SECRET`.
4. Create alert (⏰):
   - Condition: **Bot bar sender** → **Any alert() function call**
   - Expiration: the longest allowed (2 months on Essential)
   - Notifications → **Webhook URL**: `http://<VPS IP>/tv`
   - Name: `bot bars MNQ`
5. Repeat on an **MES1!** 5-minute chart (`bot bars MES`).

> The secret is saved inside the alert. If you change it later, recreate both alerts.

## 4. Check it works (next 5-minute bar)

- **TradingView** → Alerts → Log: the **Webhook status** should show success.
- **VPS:** `journalctl -u tv-receiver -f` prints one line per bar:
  `[tv-feed] MNQ 15:05Z close 21234.5`
- `curl -s http://127.0.0.1/health` shows today's latest bar times.
- **Bot log** at startup: `Market data source: TradingView webhook bars (last: …)`.
- During RTH, the `SAFETY (observe)` feed warnings should disappear. If they say
  "delayed or stalled", check the CME real-time data subscription (step 1.2).

If the receiver logs `REJECTED`, the reason is on the same line:

| Log says | Fix |
|---|---|
| `403 … not an allowed TradingView address` | The request didn't come from TradingView. Expected for your own `curl` tests. |
| `401 bad or missing secret` | The indicator's secret doesn't match `.env`. Fix it, then recreate the alert. |
| `only 5-minute bars` | The chart isn't on the 5-minute timeframe. |
| `bar has not closed yet` | The VPS clock is off. Run `timedatectl` and enable NTP. |

## 5. First week: observe mode

Leave `SIMULATION_MODE = True` and compare a few bars in `tv_bars/` against the
TradingView chart. History builds on its own because the receiver runs around
the clock. After a fresh install, the 15-minute indicators need roughly 5 hours
of bars before signals appear.

## Ongoing

- **Alerts expire every 2 months on Essential.** Set a calendar reminder at 7
  weeks to recreate both. If they lapse, bars stop and the safety gate blocks
  live entries until they're back. Nothing trades on stale data.
- **TradingView doesn't retry.** A dropped webhook leaves a missing 5-minute
  bar. The bot doesn't invent a replacement, and the freshness check blocks
  entries until the next bar arrives.
- **Contract roll:** `MNQ1!` / `MES1!` roll automatically on TradingView's
  schedule. Expect a small price jump on roll day (mid-Mar/Jun/Sep/Dec).
- **Switching back to tastytrade:** set `LIVE_FEED = "tastytrade"` (the default) in `config.py`.
