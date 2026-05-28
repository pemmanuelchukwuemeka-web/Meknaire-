"""
Telegram Trading Bot
====================
Commands:
  /start       - Welcome message
  /price <SYM> - Get current price (e.g. /price BTC)
  /portfolio   - View your tracked portfolio
  /add <SYM> <qty> <buy_price> - Add position
  /remove <SYM> - Remove position
  /alert <SYM> <above|below> <price> - Set price alert
  /alerts      - List your active alerts
  /removealert <id> - Remove an alert
  /signal <SYM> - Get basic buy/sell signal
  /help        - Show all commands
"""

import logging
import json
import os
import asyncio
from datetime import datetime
from typing import Optional
import aiohttp
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    CallbackQueryHandler,
    JobQueue,
)
from config import BOT_TOKEN, COINGECKO_BASE_URL, CHECK_INTERVAL_SECONDS

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

# ── Persistent storage (JSON files) ──────────────────────────────────────────
PORTFOLIO_FILE = "portfolio.json"
ALERTS_FILE    = "alerts.json"

def load_json(path: str) -> dict:
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}

def save_json(path: str, data: dict):
    with open(path, "w") as f:
        json.dump(data, f, indent=2)

# ── CoinGecko helpers ─────────────────────────────────────────────────────────
SYMBOL_MAP = {
    "BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana",
    "BNB": "binancecoin", "XRP": "ripple", "ADA": "cardano",
    "DOGE": "dogecoin", "AVAX": "avalanche-2", "DOT": "polkadot",
    "MATIC": "matic-network", "LINK": "chainlink", "UNI": "uniswap",
    "LTC": "litecoin", "ATOM": "cosmos", "NEAR": "near",
}

async def fetch_price(symbol: str) -> Optional[dict]:
    """Fetch price data from CoinGecko (free, no API key required)."""
    coin_id = SYMBOL_MAP.get(symbol.upper())
    if not coin_id:
        return None
    url = f"{COINGECKO_BASE_URL}/simple/price"
    params = {
        "ids": coin_id,
        "vs_currencies": "usd",
        "include_24hr_change": "true",
        "include_24hr_vol": "true",
        "include_market_cap": "true",
    }
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status == 200:
                    data = await resp.json()
                    d = data.get(coin_id, {})
                    return {
                        "symbol": symbol.upper(),
                        "price": d.get("usd", 0),
                        "change_24h": d.get("usd_24h_change", 0),
                        "volume_24h": d.get("usd_24h_vol", 0),
                        "market_cap": d.get("usd_market_cap", 0),
                    }
    except Exception as e:
        logger.error(f"Price fetch error for {symbol}: {e}")
    return None

async def fetch_ohlc(symbol: str, days: int = 14) -> Optional[list]:
    """Fetch OHLC data for signal calculation."""
    coin_id = SYMBOL_MAP.get(symbol.upper())
    if not coin_id:
        return None
    url = f"{COINGECKO_BASE_URL}/coins/{coin_id}/ohlc"
    params = {"vs_currency": "usd", "days": days}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status == 200:
                    return await resp.json()
    except Exception as e:
        logger.error(f"OHLC fetch error for {symbol}: {e}")
    return None

# ── Technical analysis helpers ────────────────────────────────────────────────
def compute_rsi(closes: list, period: int = 14) -> Optional[float]:
    if len(closes) < period + 1:
        return None
    gains, losses = [], []
    for i in range(1, len(closes)):
        delta = closes[i] - closes[i-1]
        gains.append(max(delta, 0))
        losses.append(max(-delta, 0))
    avg_gain = sum(gains[-period:]) / period
    avg_loss = sum(losses[-period:]) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))

def compute_sma(closes: list, period: int) -> Optional[float]:
    if len(closes) < period:
        return None
    return sum(closes[-period:]) / period

def get_signal(closes: list) -> dict:
    rsi   = compute_rsi(closes)
    sma7  = compute_sma(closes, 7)
    sma25 = compute_sma(closes, 25)
    current = closes[-1] if closes else None

    signals = []
    score   = 0  # positive = bullish, negative = bearish

    if rsi is not None:
        if rsi < 30:
            signals.append(f"📗 RSI {rsi:.1f} — oversold (bullish)")
            score += 2
        elif rsi > 70:
            signals.append(f"📕 RSI {rsi:.1f} — overbought (bearish)")
            score -= 2
        else:
            signals.append(f"📘 RSI {rsi:.1f} — neutral")

    if sma7 and sma25:
        if sma7 > sma25:
            signals.append(f"📗 SMA7 > SMA25 — bullish crossover")
            score += 1
        else:
            signals.append(f"📕 SMA7 < SMA25 — bearish crossover")
            score -= 1

    if score >= 2:
        verdict = "🟢 BUY signal"
    elif score <= -2:
        verdict = "🔴 SELL signal"
    else:
        verdict = "🟡 HOLD / Neutral"

    return {"verdict": verdict, "signals": signals, "rsi": rsi, "sma7": sma7, "sma25": sma25}

# ── Formatters ────────────────────────────────────────────────────────────────
def fmt_usd(n: float) -> str:
    if n >= 1_000_000_000:
        return f"${n/1e9:.2f}B"
    if n >= 1_000_000:
        return f"${n/1e6:.2f}M"
    if n >= 1_000:
        return f"${n:,.2f}"
    return f"${n:.4f}"

def fmt_change(pct: float) -> str:
    arrow = "▲" if pct >= 0 else "▼"
    return f"{arrow} {abs(pct):.2f}%"

# ── Bot command handlers ───────────────────────────────────────────────────────
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = (
        "👋 *Welcome to the Trading Bot!*\n\n"
        "I can help you track crypto prices, manage your portfolio, set price alerts, and generate simple trading signals.\n\n"
        "*Quick start:*\n"
        "`/price BTC` — check Bitcoin price\n"
        "`/signal ETH` — get ETH buy/sell signal\n"
        "`/add BTC 0.5 60000` — add position\n"
        "`/alert BTC above 70000` — set alert\n\n"
        "Type /help for all commands."
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    text = (
        "📖 *All Commands*\n\n"
        "*Prices & Signals*\n"
        "`/price <SYM>` — current price + 24h stats\n"
        "`/signal <SYM>` — RSI + SMA buy/sell signal\n\n"
        "*Portfolio*\n"
        "`/portfolio` — view all positions\n"
        "`/add <SYM> <qty> <buy\\_price>` — add position\n"
        "`/remove <SYM>` — remove position\n\n"
        "*Alerts*\n"
        "`/alert <SYM> <above|below> <price>` — set alert\n"
        "`/alerts` — list active alerts\n"
        "`/removealert <id>` — delete an alert\n\n"
        "*Supported symbols:* " + ", ".join(SYMBOL_MAP.keys())
    )
    await update.message.reply_text(text, parse_mode="Markdown")


async def cmd_price(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text("Usage: `/price BTC`", parse_mode="Markdown")
        return
    symbol = ctx.args[0].upper()
    msg = await update.message.reply_text(f"⏳ Fetching {symbol}...")
    data = await fetch_price(symbol)
    if not data:
        await msg.edit_text(f"❌ Unknown symbol `{symbol}`. Supported: {', '.join(SYMBOL_MAP)}", parse_mode="Markdown")
        return
    change_str = fmt_change(data['change_24h'])
    emoji = "🟢" if data['change_24h'] >= 0 else "🔴"
    text = (
        f"{emoji} *{data['symbol']}* — {fmt_usd(data['price'])}\n"
        f"24h Change: {change_str}\n"
        f"24h Volume: {fmt_usd(data['volume_24h'])}\n"
        f"Market Cap: {fmt_usd(data['market_cap'])}\n"
        f"_Updated: {datetime.utcnow().strftime('%H:%M UTC')}_"
    )
    keyboard = [[InlineKeyboardButton(f"📊 Signal for {symbol}", callback_data=f"signal:{symbol}")]]
    await msg.edit_text(text, parse_mode="Markdown", reply_markup=InlineKeyboardMarkup(keyboard))


async def cmd_signal(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text("Usage: `/signal ETH`", parse_mode="Markdown")
        return
    symbol = ctx.args[0].upper()
    msg = await update.message.reply_text(f"⏳ Analyzing {symbol}...")
    ohlc = await fetch_ohlc(symbol)
    if not ohlc:
        await msg.edit_text(f"❌ Could not fetch data for `{symbol}`.", parse_mode="Markdown")
        return
    closes = [candle[4] for candle in ohlc]
    result = get_signal(closes)
    price_data = await fetch_price(symbol)
    price_str = fmt_usd(price_data['price']) if price_data else "N/A"
    sig_lines = "\n".join(result["signals"])
    text = (
        f"📊 *{symbol} Signal Analysis*\n"
        f"Current Price: {price_str}\n\n"
        f"{sig_lines}\n\n"
        f"*Verdict: {result['verdict']}*\n\n"
        f"⚠️ _This is not financial advice. Always DYOR._"
    )
    await msg.edit_text(text, parse_mode="Markdown")


async def cmd_portfolio(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = str(update.effective_user.id)
    portfolios = load_json(PORTFOLIO_FILE)
    positions = portfolios.get(user_id, {})
    if not positions:
        await update.message.reply_text("📭 Your portfolio is empty.\nUse `/add BTC 0.5 60000` to add a position.", parse_mode="Markdown")
        return
    msg = await update.message.reply_text("⏳ Loading portfolio...")
    lines = ["💼 *Your Portfolio*\n"]
    total_invested = 0
    total_current  = 0
    for sym, pos in positions.items():
        data = await fetch_price(sym)
        qty       = pos["qty"]
        buy_price = pos["buy_price"]
        if data:
            current   = data["price"]
            invested  = qty * buy_price
            now_val   = qty * current
            pnl       = now_val - invested
            pnl_pct   = (pnl / invested * 100) if invested else 0
            emoji     = "🟢" if pnl >= 0 else "🔴"
            lines.append(
                f"{emoji} *{sym}*\n"
                f"  Qty: {qty} | Buy: {fmt_usd(buy_price)} | Now: {fmt_usd(current)}\n"
                f"  P&L: {fmt_usd(pnl)} ({fmt_change(pnl_pct)})\n"
            )
            total_invested += invested
            total_current  += now_val
        else:
            lines.append(f"⚪ *{sym}* — price unavailable\n")
    total_pnl     = total_current - total_invested
    total_pnl_pct = (total_pnl / total_invested * 100) if total_invested else 0
    lines.append(
        f"\n📈 *Total Invested:* {fmt_usd(total_invested)}\n"
        f"💰 *Current Value:* {fmt_usd(total_current)}\n"
        f"{'🟢' if total_pnl>=0 else '🔴'} *Total P&L:* {fmt_usd(total_pnl)} ({fmt_change(total_pnl_pct)})"
    )
    await msg.edit_text("\n".join(lines), parse_mode="Markdown")


async def cmd_add(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if len(ctx.args) < 3:
        await update.message.reply_text("Usage: `/add BTC 0.5 60000`", parse_mode="Markdown")
        return
    symbol    = ctx.args[0].upper()
    try:
        qty       = float(ctx.args[1])
        buy_price = float(ctx.args[2])
    except ValueError:
        await update.message.reply_text("❌ Quantity and price must be numbers.", parse_mode="Markdown")
        return
    if symbol not in SYMBOL_MAP:
        await update.message.reply_text(f"❌ Unknown symbol. Supported: {', '.join(SYMBOL_MAP)}")
        return
    user_id    = str(update.effective_user.id)
    portfolios = load_json(PORTFOLIO_FILE)
    if user_id not in portfolios:
        portfolios[user_id] = {}
    portfolios[user_id][symbol] = {"qty": qty, "buy_price": buy_price, "added": datetime.utcnow().isoformat()}
    save_json(PORTFOLIO_FILE, portfolios)
    await update.message.reply_text(
        f"✅ Added *{qty} {symbol}* @ {fmt_usd(buy_price)}", parse_mode="Markdown"
    )


async def cmd_remove(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text("Usage: `/remove BTC`", parse_mode="Markdown")
        return
    symbol = ctx.args[0].upper()
    user_id    = str(update.effective_user.id)
    portfolios = load_json(PORTFOLIO_FILE)
    if user_id in portfolios and symbol in portfolios[user_id]:
        del portfolios[user_id][symbol]
        save_json(PORTFOLIO_FILE, portfolios)
        await update.message.reply_text(f"🗑️ Removed *{symbol}* from portfolio.", parse_mode="Markdown")
    else:
        await update.message.reply_text(f"❌ {symbol} not found in your portfolio.")


async def cmd_alert(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if len(ctx.args) < 3:
        await update.message.reply_text("Usage: `/alert BTC above 70000`", parse_mode="Markdown")
        return
    symbol    = ctx.args[0].upper()
    direction = ctx.args[1].lower()
    try:
        target = float(ctx.args[2])
    except ValueError:
        await update.message.reply_text("❌ Price must be a number.")
        return
    if direction not in ("above", "below"):
        await update.message.reply_text("❌ Direction must be `above` or `below`.", parse_mode="Markdown")
        return
    if symbol not in SYMBOL_MAP:
        await update.message.reply_text(f"❌ Unknown symbol. Supported: {', '.join(SYMBOL_MAP)}")
        return
    user_id = str(update.effective_user.id)
    alerts  = load_json(ALERTS_FILE)
    if user_id not in alerts:
        alerts[user_id] = {}
    alert_id = str(int(datetime.utcnow().timestamp()))
    alerts[user_id][alert_id] = {
        "symbol": symbol, "direction": direction, "target": target,
        "created": datetime.utcnow().isoformat(), "triggered": False,
    }
    save_json(ALERTS_FILE, alerts)
    await update.message.reply_text(
        f"🔔 Alert set: notify me when *{symbol}* goes *{direction}* {fmt_usd(target)}",
        parse_mode="Markdown"
    )


async def cmd_alerts(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    user_id = str(update.effective_user.id)
    alerts  = load_json(ALERTS_FILE)
    user_alerts = {k: v for k, v in alerts.get(user_id, {}).items() if not v.get("triggered")}
    if not user_alerts:
        await update.message.reply_text("📭 No active alerts. Use `/alert BTC above 70000`.", parse_mode="Markdown")
        return
    lines = ["🔔 *Active Alerts*\n"]
    for aid, a in user_alerts.items():
        lines.append(f"`{aid}` — {a['symbol']} {a['direction']} {fmt_usd(a['target'])}")
    lines.append("\nUse `/removealert <id>` to delete.")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def cmd_remove_alert(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not ctx.args:
        await update.message.reply_text("Usage: `/removealert <id>`", parse_mode="Markdown")
        return
    alert_id = ctx.args[0]
    user_id  = str(update.effective_user.id)
    alerts   = load_json(ALERTS_FILE)
    if user_id in alerts and alert_id in alerts[user_id]:
        del alerts[user_id][alert_id]
        save_json(ALERTS_FILE, alerts)
        await update.message.reply_text(f"✅ Alert `{alert_id}` removed.", parse_mode="Markdown")
    else:
        await update.message.reply_text("❌ Alert not found.")

# ── Inline button callback ─────────────────────────────────────────────────────
async def button_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    if query.data.startswith("signal:"):
        symbol = query.data.split(":")[1]
        await query.edit_message_reply_markup(None)
        # Reuse signal logic
        ctx.args = [symbol]
        update.message = query.message
        await cmd_signal(update, ctx)

# ── Background alert checker ───────────────────────────────────────────────────
async def check_alerts(ctx: ContextTypes.DEFAULT_TYPE):
    alerts = load_json(ALERTS_FILE)
    changed = False
    for user_id, user_alerts in alerts.items():
        for alert_id, a in list(user_alerts.items()):
            if a.get("triggered"):
                continue
            data = await fetch_price(a["symbol"])
            if not data:
                continue
            price = data["price"]
            hit = (a["direction"] == "above" and price >= a["target"]) or \
                  (a["direction"] == "below" and price <= a["target"])
            if hit:
                a["triggered"] = True
                changed = True
                try:
                    await ctx.bot.send_message(
                        chat_id=int(user_id),
                        text=(
                            f"🚨 *Alert triggered!*\n"
                            f"{a['symbol']} is now {fmt_usd(price)}\n"
                            f"Your target was *{a['direction']} {fmt_usd(a['target'])}*"
                        ),
                        parse_mode="Markdown"
                    )
                except Exception as e:
                    logger.error(f"Alert send error: {e}")
    if changed:
        save_json(ALERTS_FILE, alerts)

# ── Main ───────────────────────────────────────────────────────────────────────
def main():
    if not BOT_TOKEN or BOT_TOKEN == "YOUR_BOT_TOKEN_HERE":
        raise ValueError("Set BOT_TOKEN in config.py or as env var TELEGRAM_BOT_TOKEN")

    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start",       cmd_start))
    app.add_handler(CommandHandler("help",        cmd_help))
    app.add_handler(CommandHandler("price",       cmd_price))
    app.add_handler(CommandHandler("signal",      cmd_signal))
    app.add_handler(CommandHandler("portfolio",   cmd_portfolio))
    app.add_handler(CommandHandler("add",         cmd_add))
    app.add_handler(CommandHandler("remove",      cmd_remove))
    app.add_handler(CommandHandler("alert",       cmd_alert))
    app.add_handler(CommandHandler("alerts",      cmd_alerts))
    app.add_handler(CommandHandler("removealert", cmd_remove_alert))
    app.add_handler(CallbackQueryHandler(button_callback))

    # Check alerts every N seconds
    app.job_queue.run_repeating(check_alerts, interval=CHECK_INTERVAL_SECONDS, first=10)

    logger.info("🤖 Trading bot started. Press Ctrl+C to stop.")
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == "__main__":
    main()
