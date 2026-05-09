import argparse
import base64
import json
import os
import re
import threading
import uuid
import webbrowser
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen


DEFAULT_LOG_ROOT = Path(os.path.expanduser("~")) / ".tradingagents" / "logs"
DEFAULT_PORTFOLIO_PATH = Path(os.path.expanduser("~")) / ".tradingagents" / "portfolio.json"
DEFAULT_PAPER_PATH = Path(os.path.expanduser("~")) / ".tradingagents" / "paper_trading.json"
TASKS = {}
TASK_LOCK = threading.Lock()
TASK_CONDITION = threading.Condition(TASK_LOCK)
TASK_QUEUE = deque()
TASK_WORKER = None
PRICE_CACHE = {}
PRICE_LOCK = threading.Lock()
PRICE_TTL_SECONDS = 300
RATING_ZH = {
    "Strong Buy": "强烈买入",
    "Buy": "买入",
    "Overweight": "超配 / 偏多",
    "Hold": "持有 / 观望",
    "Neutral": "中性",
    "Underweight": "低配 / 偏谨慎",
    "Sell": "卖出",
    "Unknown": "未知",
    "Unreadable": "读取失败",
}


def load_env_file(path: str = ".env") -> str:
    env_path = Path(path)
    try:
        from dotenv import load_dotenv
        load_dotenv(env_path)
        return "已读取 .env 配置。"
    except ModuleNotFoundError:
        pass
    if not env_path.exists():
        return "未找到 .env 文件，继续使用系统环境变量。"
    loaded = 0
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and (key not in os.environ or not os.environ.get(key)):
            os.environ[key] = value
            loaded += 1
    return f"未安装 python-dotenv，已用内置读取器加载 .env（{loaded} 项）。"


def encode_id(path: Path) -> str:
    return base64.urlsafe_b64encode(str(path).encode("utf-8")).decode("ascii")


def decode_id(value: str) -> Path:
    return Path(base64.urlsafe_b64decode(value.encode("ascii")).decode("utf-8"))


def plain_text(value):
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, indent=2)


def has_chinese(text: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", text or ""))


def clean_text(text: str, limit=None) -> str:
    text = re.sub(r"\s+", " ", plain_text(text)).strip()
    if limit and len(text) > limit:
        return text[:limit] + "..."
    return text


def extract_label(text: str, labels):
    for label in labels:
        patterns = [
            rf"\*\*{re.escape(label)}\*\*\s*:\s*([^\n]+)",
            rf"{re.escape(label)}\s*:\s*([^\n]+)",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, flags=re.IGNORECASE)
            if match:
                return match.group(1).strip().strip("*")
    return ""


def extract_section(text: str, labels, limit=260):
    for label in labels:
        pattern = rf"\*\*{re.escape(label)}\*\*\s*:\s*(.*?)(?=\n\s*\*\*[^\n]+\*\*\s*:|\Z)"
        match = re.search(pattern, text, flags=re.IGNORECASE | re.DOTALL)
        if match:
            section = re.sub(r"\s+", " ", match.group(1)).strip()
            return section[:limit] + ("..." if len(section) > limit else "")
    compact = re.sub(r"\s+", " ", text).strip()
    return compact[:limit] + ("..." if len(compact) > limit else "")


def normalize_rating(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        return "Unknown"
    lowered = raw.lower()
    candidates = [
        ("strong buy", "Strong Buy"),
        ("overweight", "Overweight"),
        ("underweight", "Underweight"),
        ("buy", "Buy"),
        ("hold", "Hold"),
        ("sell", "Sell"),
        ("neutral", "Neutral"),
    ]
    for key, label in candidates:
        if key in lowered:
            return label
    return raw.split(".")[0][:32]


def zh_rating(rating: str) -> str:
    return RATING_ZH.get(rating, rating or "未知")


def plain_verdict(rating: str, trader_action: str) -> str:
    if rating in {"Buy", "Strong Buy", "Overweight"}:
        return "整体偏积极，但不是无脑满仓；更适合按支撑位或突破确认分批参与。"
    if rating in {"Hold", "Neutral"}:
        return "整体是持有/观望，不建议追高；更适合等回调企稳或突破确认。"
    if rating in {"Sell", "Underweight"}:
        return "整体偏谨慎，优先控制风险；如果已有仓位，需要关注减仓或止损条件。"
    if trader_action in {"Buy", "Overweight"}:
        return "交易员给出偏买入方案，但仍需要结合止损和仓位控制。"
    return "暂时无法一句话判断，需要查看最终决策和交易员方案。"


def to_float(value):
    if value in (None, ""):
        return None
    match = re.search(r"-?\d+(?:\.\d+)?", str(value).replace(",", ""))
    if not match:
        return None
    return float(match.group(0))


def opportunity_score(rating: str, entry, stop, target) -> int:
    base = {
        "Strong Buy": 92,
        "Buy": 84,
        "Overweight": 78,
        "Hold": 52,
        "Neutral": 48,
        "Underweight": 28,
        "Sell": 18,
    }.get(rating, 40)
    entry_value = to_float(entry)
    stop_value = to_float(stop)
    target_value = to_float(target)
    if entry_value and stop_value and target_value and entry_value != stop_value:
        upside = max(target_value - entry_value, 0)
        downside = max(entry_value - stop_value, 0.01)
        rr = upside / downside
        if rr >= 2.5:
            base += 10
        elif rr >= 1.5:
            base += 5
        elif rr < 1:
            base -= 10
    return max(0, min(100, int(base)))


def risk_level(rating: str, entry, stop) -> str:
    entry_value = to_float(entry)
    stop_value = to_float(stop)
    if rating in {"Sell", "Underweight"}:
        return "高"
    if entry_value and stop_value and entry_value > 0:
        risk_pct = abs(entry_value - stop_value) / entry_value
        if risk_pct <= 0.035:
            return "低"
        if risk_pct <= 0.075:
            return "中"
        return "高"
    if rating in {"Buy", "Strong Buy", "Overweight"}:
        return "中"
    return "中"


def risk_reward(entry, stop, target) -> str:
    entry_value = to_float(entry)
    stop_value = to_float(stop)
    target_value = to_float(target)
    if entry_value is None or stop_value is None or target_value is None:
        return ""
    risk = abs(entry_value - stop_value)
    reward = abs(target_value - entry_value)
    if risk <= 0 or reward <= 0:
        return ""
    return f"1:{reward / risk:.2f}"


def decision_action(rating: str, trader_action: str) -> str:
    decision = trader_action if trader_action and trader_action != "Unknown" else rating
    if decision in {"Strong Buy", "Buy", "Overweight"}:
        return "可做多观察"
    if decision in {"Hold", "Neutral"}:
        return "等待确认"
    if decision in {"Sell", "Underweight"}:
        return "回避或减仓"
    return "等待更多证据"


def trade_plan_sentence(rating: str, trader_action: str, entry, stop, target) -> str:
    action = decision_action(rating, trader_action)
    rr = risk_reward(entry, stop, target)
    if action == "可做多观察" and entry and stop:
        target_text = f"，第一目标看 {target}" if target else ""
        rr_text = f"，风险收益约 {rr}" if rr else ""
        return f"{action}：只在接近 {entry} 或突破确认后参与，跌破 {stop} 退出{target_text}{rr_text}。"
    if action == "等待确认":
        return "等待确认：当前不是无脑买入信号，先观察价格是否靠近关键入场位或出现放量突破。"
    if action == "回避或减仓":
        return "回避或减仓：当前结论偏谨慎，已有仓位应优先检查止损和仓位暴露。"
    return "等待更多证据：这份报告没有给出足够清晰的交易计划。"


def load_state(path: Path):
    with path.open("r", encoding="utf-8") as file:
        return json.load(file)


def build_summary(path: Path):
    state = load_state(path)
    final_text = plain_text(state.get("final_trade_decision"))
    trader_text = plain_text(state.get("trader_investment_decision"))
    investment_text = plain_text(state.get("investment_plan"))
    rating = normalize_rating(extract_label(final_text, ["Rating", "Recommendation", "Action"]))
    trader_action = normalize_rating(extract_label(trader_text, ["Action", "Recommendation"]))
    entry = extract_label(trader_text, ["Entry Price"])
    stop = extract_label(trader_text, ["Stop Loss"])
    target = extract_label(final_text, ["Price Target", "Target Price"])
    summary = extract_section(final_text, ["Executive Summary", "Rationale", "Investment Thesis"], 300)
    score = opportunity_score(rating, entry, stop, target)
    return {
        "id": encode_id(path),
        "ticker": state.get("company_of_interest") or path.parents[1].name,
        "date": state.get("trade_date") or path.stem.replace("full_states_log_", ""),
        "rating": rating,
        "ratingZh": zh_rating(rating),
        "traderAction": trader_action,
        "traderActionZh": zh_rating(trader_action),
        "entry": entry,
        "stop": stop,
        "target": target,
        "summary": summary,
        "plain": plain_verdict(rating, trader_action),
        "score": score,
        "risk": risk_level(rating, entry, stop),
        "riskReward": risk_reward(entry, stop, target),
        "decisionAction": decision_action(rating, trader_action),
        "tradePlan": trade_plan_sentence(rating, trader_action, entry, stop, target),
        "investment": extract_section(investment_text, ["Rationale", "Strategic Actions"], 220),
        "path": str(path),
    }


def scan_reports(log_root: Path):
    if not log_root.exists():
        return []
    reports = []
    for path in log_root.glob("*/TradingAgentsStrategy_logs/full_states_log_*.json"):
        try:
            reports.append(build_summary(path))
        except Exception as exc:
            reports.append({
                "id": encode_id(path),
                "ticker": path.parents[1].name,
                "date": path.stem.replace("full_states_log_", ""),
                "rating": "Unreadable",
                "ratingZh": "读取失败",
                "traderAction": "",
                "traderActionZh": "",
                "entry": "",
                "stop": "",
                "target": "",
                "summary": str(exc),
                "plain": "这份报告文件无法解析。",
                "score": 0,
                "risk": "未知",
                "riskReward": "",
                "decisionAction": "无法判断",
                "tradePlan": "这份报告无法解析，不能用于交易决策。",
                "investment": "",
                "path": str(path),
            })
    return sorted(reports, key=lambda item: (item.get("date", ""), item.get("ticker", "")), reverse=True)


def latest_by_ticker(reports):
    latest = {}
    for report in reports:
        ticker = report.get("ticker", "").upper()
        if ticker and ticker not in latest:
            latest[ticker] = report
    return list(latest.values())


def build_radar(log_root: Path):
    reports = latest_by_ticker(scan_reports(log_root))
    ranked = sorted(reports, key=lambda item: item.get("score", 0), reverse=True)
    return {
        "items": ranked,
        "counts": {
            "total": len(ranked),
            "positive": sum(1 for item in ranked if item.get("score", 0) >= 70),
            "watch": sum(1 for item in ranked if 45 <= item.get("score", 0) < 70),
            "avoid": sum(1 for item in ranked if item.get("score", 0) < 45),
        },
    }


def load_portfolio(path: Path = DEFAULT_PORTFOLIO_PATH):
    if not path.exists():
        return {"positions": []}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"positions": []}


def save_portfolio(data, path: Path = DEFAULT_PORTFOLIO_PATH):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def build_position_from_report(report):
    entry = to_float(report.get("entry"))
    stop = to_float(report.get("stop"))
    target = to_float(report.get("target"))
    return {
        "id": uuid.uuid4().hex[:12],
        "ticker": report.get("ticker"),
        "date": report.get("date"),
        "status": "观察",
        "ratingZh": report.get("ratingZh"),
        "score": report.get("score"),
        "risk": report.get("risk"),
        "entry": entry,
        "stop": stop,
        "target": target,
        "note": report.get("plain"),
        "reportId": report.get("id"),
        "createdAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def add_to_portfolio(report_id: str, log_root: Path):
    report_path = decode_id(report_id).resolve()
    root = log_root.resolve()
    if root not in report_path.parents:
        raise ValueError("报告路径不在日志目录内。")
    report = build_summary(report_path)
    data = load_portfolio()
    positions = data.setdefault("positions", [])
    existing = next((item for item in positions if item.get("reportId") == report_id), None)
    if existing:
        return existing
    position = build_position_from_report(report)
    positions.insert(0, position)
    save_portfolio(data)
    return position


def load_paper(path: Path = DEFAULT_PAPER_PATH):
    if not path.exists():
        return {"initialCapital": 100000.0, "cash": 100000.0, "positions": [], "trades": [], "autoEvents": [], "auto": {"enabled": False, "autoSell": True, "autoBuy": True, "maxLossPct": 8.0}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    data.setdefault("initialCapital", data.get("cash", 100000.0))
    data.setdefault("cash", 100000.0)
    data.setdefault("positions", [])
    data.setdefault("trades", [])
    data.setdefault("autoEvents", [])
    auto = data.setdefault("auto", {})
    auto.setdefault("enabled", False)
    auto.setdefault("autoSell", True)
    auto.setdefault("autoBuy", True)
    auto.setdefault("maxLossPct", 8.0)
    return data


def save_paper(data, path: Path = DEFAULT_PAPER_PATH):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def fetch_price_yahoo_quote(ticker: str):
    try:
        url = f"https://query1.finance.yahoo.com/v7/finance/quote?symbols={ticker}"
        req = Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        result = ((data.get("quoteResponse") or {}).get("result") or [])
        if not result:
            return None
        quote = result[0]
        price = quote.get("regularMarketPrice") or quote.get("postMarketPrice") or quote.get("preMarketPrice")
        if price and float(price) > 0:
            return {
                "price": float(price),
                "source": "yahoo_quote",
                "marketState": quote.get("marketState") or "",
                "marketTime": quote.get("regularMarketTime") or quote.get("postMarketTime") or quote.get("preMarketTime"),
            }
    except Exception:
        return None
    return None


def fetch_price_yf(ticker: str):
    try:
        import yfinance as yf
    except Exception:
        return None
    try:
        t = yf.Ticker(ticker)
        info = getattr(t, "fast_info", None)
        price = None
        if info is not None:
            try:
                price = info.get("last_price") if hasattr(info, "get") else getattr(info, "last_price", None)
            except Exception:
                price = None
        if not price:
            hist = t.history(period="1d")
            if hist is not None and not hist.empty:
                price = float(hist["Close"].iloc[-1])
        if price and float(price) > 0:
            return {"price": float(price), "source": "yfinance", "marketState": "", "marketTime": None}
    except Exception:
        return None
    return None


def get_cached_price(ticker: str):
    with PRICE_LOCK:
        return PRICE_CACHE.get((ticker or "").upper())


def set_manual_price(ticker: str, price):
    value = to_float(price)
    if not value or value <= 0:
        raise ValueError("价格必须大于 0。")
    entry = {"price": float(value), "source": "manual", "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")}
    with PRICE_LOCK:
        PRICE_CACHE[(ticker or "").upper()] = entry
    return entry


def refresh_price(ticker: str, force: bool = False):
    key = (ticker or "").upper()
    cached = get_cached_price(key)
    if cached and cached.get("source") == "manual" and not force:
        return cached
    if cached and not force:
        try:
            age = (datetime.now() - datetime.strptime(cached.get("at"), "%Y-%m-%d %H:%M:%S")).total_seconds()
        except Exception:
            age = PRICE_TTL_SECONDS + 1
        if age < PRICE_TTL_SECONDS:
            return cached
    quote = fetch_price_yahoo_quote(key) or fetch_price_yf(key)
    if not quote:
        return cached
    entry = {
        "price": float(quote["price"]),
        "source": quote.get("source") or "quote",
        "marketState": quote.get("marketState") or "",
        "marketTime": quote.get("marketTime"),
        "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    with PRICE_LOCK:
        PRICE_CACHE[key] = entry
    return entry


def refresh_paper_prices(force: bool = True):
    data = load_paper()
    results = {}
    for item in data.get("positions", []):
        ticker = (item.get("ticker") or "").upper()
        if not ticker or ticker in results:
            continue
        results[ticker] = refresh_price(ticker, force=force)
    return results


def enrich_paper(data):
    positions = data.get("positions", [])
    enriched_positions = []
    invested = 0.0
    market_value = 0.0
    unrealized = 0.0
    for item in positions:
        qty = to_float(item.get("qty")) or 0
        entry_price = to_float(item.get("entryPrice")) or 0
        cost = qty * entry_price
        invested += cost
        cached = get_cached_price(item.get("ticker"))
        current = cached.get("price") if cached else None
        mv = (current if current is not None else entry_price) * qty
        market_value += mv
        u_pnl = (current - entry_price) * qty if current is not None else 0.0
        unrealized += u_pnl
        stop = to_float(item.get("stop"))
        target = to_float(item.get("target"))
        alert = ""
        if current is not None and stop and current <= stop:
            alert = "已触发止损"
        elif current is not None and target and current >= target:
            alert = "已触发止盈"
        enriched_positions.append({
            **item,
            "currentPrice": current,
            "priceSource": cached.get("source") if cached else None,
            "priceAt": cached.get("at") if cached else None,
            "marketState": cached.get("marketState") if cached else "",
            "marketTime": cached.get("marketTime") if cached else None,
            "marketValue": round(mv, 2),
            "unrealizedPnl": round(u_pnl, 2),
            "unrealizedPct": round((current - entry_price) / entry_price * 100, 2) if current is not None and entry_price else 0.0,
            "alert": alert,
        })
    realized = sum(to_float(item.get("realizedPnl")) or 0 for item in data.get("trades", []) if item.get("side") == "SELL")
    cash = to_float(data.get("cash")) or 0
    initial_capital = to_float(data.get("initialCapital")) or round(cash + invested, 2)
    return {
        "initialCapital": round(initial_capital, 2),
        "cash": round(cash, 2),
        "invested": round(invested, 2),
        "marketValue": round(market_value, 2),
        "equity": round(cash + market_value, 2),
        "realizedPnl": round(realized, 2),
        "unrealizedPnl": round(unrealized, 2),
        "priceStatus": {
            "updated": len([item for item in enriched_positions if item.get("currentPrice") is not None]),
            "total": len(enriched_positions),
            "at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        },
        "auto": data.get("auto") or {},
        "autoEvents": data.get("autoEvents", [])[:20],
        "positions": enriched_positions,
        "trades": data.get("trades", []),
    }


def build_allocation(payload, log_root: Path):
    capital = to_float(payload.get("capital"))
    if not capital or capital <= 0:
        raise ValueError("总资金必须大于 0。")
    max_loss = to_float(payload.get("maxLoss"))
    auto_mode = payload.get("auto") or max_loss is not None
    risk_pct = to_float(payload.get("riskPct"))
    max_per_stock = to_float(payload.get("maxPerStock"))
    cash_reserve_pct = to_float(payload.get("cashReservePct"))
    min_score = to_float(payload.get("minScore"))
    max_picks_in = to_float(payload.get("maxPicks"))
    ticker_filter = [t.upper() for t in (payload.get("tickers") or []) if t]
    auto_notes = []

    if auto_mode:
        if not max_loss or max_loss <= 0:
            raise ValueError("最大可接受亏损必须大于 0。")
        if max_loss >= capital:
            raise ValueError("最大可接受亏损不能大于等于总资金。")
        loss_ratio = max_loss / capital
        if loss_ratio < 0.03:
            picks_auto = 3
        elif loss_ratio < 0.06:
            picks_auto = 4
        elif loss_ratio < 0.10:
            picks_auto = 5
        elif loss_ratio < 0.15:
            picks_auto = 6
        else:
            picks_auto = 7
        max_picks = int(max_picks_in or picks_auto)
        risk_pct = (max_loss / capital / max_picks) * 100
        max_per_stock = max_per_stock if max_per_stock else min(60.0, (100.0 / max_picks) * 1.6)
        cash_reserve_pct = 10.0 if cash_reserve_pct is None else cash_reserve_pct
        min_score = 60.0 if min_score is None else min_score
        auto_notes.append(f"按可承受亏损 {max_loss:g}（占 {loss_ratio*100:.1f}%）自动选取 {max_picks} 只股票")
        auto_notes.append(f"单笔最大亏损上限 {risk_pct:.2f}% 资金 ≈ {capital * risk_pct/100:.0f}")
        auto_notes.append(f"单股仓位上限 {max_per_stock:.1f}%，现金保留 {cash_reserve_pct:g}%")
    else:
        if risk_pct is None or risk_pct <= 0:
            risk_pct = 1.0
        if not max_per_stock:
            max_per_stock = 25.0
        if cash_reserve_pct is None:
            cash_reserve_pct = 10.0
        if min_score is None:
            min_score = 60.0
        max_picks = int(max_picks_in or 5)

    radar = build_radar(log_root)
    items = radar.get("items", []) if isinstance(radar, dict) else (radar or [])
    candidates = []
    skipped = []
    for r in items:
        if ticker_filter and r.get("ticker", "").upper() not in ticker_filter:
            continue
        if (r.get("score") or 0) < min_score:
            skipped.append(f"{r.get('ticker')} 机会分 {r.get('score')} 低于 {min_score:g}")
            continue
        entry = to_float(r.get("entry"))
        stop = to_float(r.get("stop"))
        if not entry or not stop or entry <= 0 or stop <= 0:
            skipped.append(f"{r.get('ticker')} 缺少入场或止损价")
            continue
        if entry <= stop:
            skipped.append(f"{r.get('ticker')} 入场价低于止损价，暂按多头不可配")
            continue
        candidates.append(r)

    candidates = candidates[:max_picks]
    investable = capital * (1 - cash_reserve_pct / 100)
    max_loss_per_stock = capital * risk_pct / 100
    max_per_stock_amt = capital * max_per_stock / 100

    total_score = sum((c.get("score") or 0) for c in candidates) or 1
    picks = []
    used = 0.0
    warnings = list(skipped)
    for c in candidates:
        entry = to_float(c.get("entry"))
        stop = to_float(c.get("stop"))
        unit_risk = entry - stop
        score = c.get("score") or 0
        weight = score / total_score
        score_amt = investable * weight
        risk_cap_amt = (max_loss_per_stock / unit_risk) * entry if unit_risk > 0 else 0
        amount = min(score_amt, risk_cap_amt, max_per_stock_amt)
        if amount <= 0:
            warnings.append(f"{c.get('ticker')} 分配金额为 0，已跳过")
            continue
        shares = int(amount // entry)
        if shares <= 0:
            warnings.append(f"{c.get('ticker')} 资金不足以买入 1 股，已跳过")
            continue
        cost = shares * entry
        loss = shares * unit_risk
        capped = ""
        if amount == risk_cap_amt and risk_cap_amt < score_amt:
            capped = "风险平价封顶"
        elif amount == max_per_stock_amt and max_per_stock_amt < score_amt:
            capped = "单股上限封顶"
        picks.append({
            "ticker": c.get("ticker"),
            "reportId": c.get("id"),
            "score": score,
            "risk": c.get("risk"),
            "decisionAction": c.get("decisionAction"),
            "riskReward": c.get("riskReward"),
            "entry": entry,
            "stop": stop,
            "target": to_float(c.get("target")),
            "shares": shares,
            "cost": round(cost, 2),
            "weight": round(cost / capital * 100, 2),
            "maxLoss": round(loss, 2),
            "lossPct": round(loss / capital * 100, 2),
            "capped": capped,
            "rationale": c.get("tradePlan") or "",
        })
        used += cost

    return {
        "capital": capital,
        "maxLoss": max_loss,
        "auto": bool(auto_mode),
        "params": {
            "riskPct": round(risk_pct, 4),
            "maxPerStock": round(max_per_stock, 2),
            "cashReservePct": cash_reserve_pct,
            "minScore": min_score,
            "maxPicks": max_picks,
            "tickers": ticker_filter,
        },
        "autoNotes": auto_notes,
        "picks": picks,
        "totalCost": round(used, 2),
        "cashAfter": round(capital - used, 2),
        "candidatesCount": len(candidates),
        "warnings": warnings,
    }


def paper_execute_plan(payload):
    plan = payload.get("plan") or {}
    picks = plan.get("picks") or []
    if not picks:
        raise ValueError("方案没有可执行的标的。")
    data = load_paper()
    if payload.get("resetCash"):
        capital = to_float(plan.get("capital"))
        if capital and capital > 0:
            data["initialCapital"] = float(capital)
            data["cash"] = float(capital)
            data["positions"] = []
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    executed = []
    for p in picks:
        ticker = (p.get("ticker") or "").upper()
        shares = to_float(p.get("shares")) or 0
        price = to_float(p.get("entry")) or 0
        if not ticker or shares <= 0 or price <= 0:
            continue
        cost = shares * price
        if cost > (to_float(data.get("cash")) or 0):
            continue
        position = {
            "id": uuid.uuid4().hex[:12],
            "ticker": ticker,
            "qty": shares,
            "entryPrice": price,
            "entryDate": now[:10],
            "stop": to_float(p.get("stop")),
            "target": to_float(p.get("target")),
            "reportId": p.get("reportId", ""),
            "note": p.get("rationale") or "AI 自动配置",
            "source": "auto",
            "createdAt": now,
        }
        trade = {
            "id": uuid.uuid4().hex[:12],
            "side": "BUY",
            "ticker": ticker,
            "qty": shares,
            "price": price,
            "amount": round(cost, 2),
            "reportId": p.get("reportId", ""),
            "source": "auto",
            "createdAt": now,
        }
        data["cash"] = round((to_float(data.get("cash")) or 0) - cost, 2)
        data.setdefault("positions", []).insert(0, position)
        data.setdefault("trades", []).insert(0, trade)
        executed.append(ticker)
    save_paper(data)
    refresh_paper_prices(force=False)
    return enrich_paper(load_paper())


def append_auto_event(data, text):
    events = data.setdefault("autoEvents", [])
    events.insert(0, {"at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "text": text})
    data["autoEvents"] = events[:30]


def paper_record_sell(data, position, qty, price, source, reason):
    qty = min(qty, to_float(position.get("qty")) or 0)
    if qty <= 0 or price <= 0:
        return None
    entry_price = to_float(position.get("entryPrice")) or 0
    amount = qty * price
    realized = (price - entry_price) * qty
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    trade = {
        "id": uuid.uuid4().hex[:12],
        "side": "SELL",
        "ticker": position.get("ticker"),
        "qty": qty,
        "price": price,
        "amount": round(amount, 2),
        "realizedPnl": round(realized, 2),
        "positionId": position.get("id", ""),
        "reportId": position.get("reportId", ""),
        "source": source,
        "reason": reason,
        "createdAt": now,
    }
    remaining = (to_float(position.get("qty")) or 0) - qty
    if remaining <= 0:
        data.setdefault("positions", []).remove(position)
    else:
        position["qty"] = remaining
        if "止盈" in reason:
            position["targetHandled"] = True
    data["cash"] = round((to_float(data.get("cash")) or 0) + amount, 2)
    data.setdefault("trades", []).insert(0, trade)
    append_auto_event(data, f"{reason}：{position.get('ticker')} 卖出 {qty:g} 股，成交价 {price:g}")
    return trade


def paper_record_buy(data, pick, price, source, reason):
    ticker = (pick.get("ticker") or "").upper()
    cash = to_float(data.get("cash")) or 0
    budget = min(to_float(pick.get("cost")) or 0, cash)
    shares = int(budget // price) if price > 0 else 0
    if not ticker or shares <= 0:
        return None
    cost = shares * price
    if cost > cash:
        return None
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    position = {
        "id": uuid.uuid4().hex[:12],
        "ticker": ticker,
        "qty": shares,
        "entryPrice": price,
        "entryDate": now[:10],
        "stop": to_float(pick.get("stop")),
        "target": to_float(pick.get("target")),
        "reportId": pick.get("reportId", ""),
        "note": reason,
        "source": source,
        "createdAt": now,
    }
    trade = {
        "id": uuid.uuid4().hex[:12],
        "side": "BUY",
        "ticker": ticker,
        "qty": shares,
        "price": price,
        "amount": round(cost, 2),
        "reportId": pick.get("reportId", ""),
        "source": source,
        "reason": reason,
        "createdAt": now,
    }
    data["cash"] = round(cash - cost, 2)
    data.setdefault("positions", []).insert(0, position)
    data.setdefault("trades", []).insert(0, trade)
    append_auto_event(data, f"{reason}：{ticker} 买入 {shares:g} 股，成交价 {price:g}")
    return trade


def paper_auto_run(payload, log_root: Path):
    data = load_paper()
    auto = data.setdefault("auto", {})
    if "enabled" in payload:
        auto["enabled"] = bool(payload.get("enabled"))
    if "autoSell" in payload:
        auto["autoSell"] = bool(payload.get("autoSell"))
    if "autoBuy" in payload:
        auto["autoBuy"] = bool(payload.get("autoBuy"))
    if "maxLossPct" in payload:
        auto["maxLossPct"] = max(1.0, min(50.0, to_float(payload.get("maxLossPct")) or auto.get("maxLossPct", 8.0)))
    data["auto"] = auto
    if payload.get("action") == "settings":
        save_paper(data)
        return enrich_paper(data)
    if not data.get("positions") and not data.get("cash"):
        save_paper(data)
        return enrich_paper(data)
    if not auto.get("enabled") and not payload.get("manualRun"):
        save_paper(data)
        return enrich_paper(data)
    save_paper(data)
    refresh_paper_prices(force=True)
    data = load_paper()
    auto = data.setdefault("auto", auto)
    enriched = enrich_paper(data)
    current_by_id = {p.get("id"): p for p in enriched.get("positions", [])}
    blocked_tickers = set()
    action_count = 0
    if auto.get("autoSell", True):
        for position in list(data.get("positions", [])):
            snapshot = current_by_id.get(position.get("id")) or {}
            current = to_float(snapshot.get("currentPrice"))
            if not current:
                continue
            stop = to_float(position.get("stop"))
            target = to_float(position.get("target"))
            qty = to_float(position.get("qty")) or 0
            if stop and current <= stop:
                if paper_record_sell(data, position, qty, current, "ai_auto", "AI 自动止损"):
                    action_count += 1
                    blocked_tickers.add((position.get("ticker") or "").upper())
            elif target and current >= target and not position.get("targetHandled"):
                sell_qty = qty if qty <= 1 else max(1, int(qty // 2))
                if paper_record_sell(data, position, sell_qty, current, "ai_auto", "AI 到达目标价止盈"):
                    action_count += 1
                    blocked_tickers.add((position.get("ticker") or "").upper())
    if auto.get("autoBuy", True):
        capital = to_float(data.get("initialCapital")) or to_float(enriched.get("equity")) or 0
        cash = to_float(data.get("cash")) or 0
        if capital > 0 and cash > 0:
            max_loss = capital * (to_float(auto.get("maxLossPct")) or 8.0) / 100
            try:
                plan = build_allocation({"capital": capital, "maxLoss": max_loss, "auto": True}, log_root)
            except Exception:
                plan = {}
            held = {(p.get("ticker") or "").upper() for p in data.get("positions", [])}
            for pick in plan.get("picks", []):
                ticker = (pick.get("ticker") or "").upper()
                if not ticker or ticker in held or ticker in blocked_tickers:
                    continue
                quote = refresh_price(ticker, force=False)
                price = to_float((quote or {}).get("price")) or to_float(pick.get("entry")) or 0
                trade = paper_record_buy(data, pick, price, "ai_auto", "AI 发现新机会自动补仓")
                if trade:
                    action_count += 1
                    held.add(ticker)
    if action_count == 0:
        append_auto_event(data, "AI 巡检完成：没有触发止损、止盈或新机会补仓")
    save_paper(data)
    return enrich_paper(data)


def paper_buy(payload):
    ticker = (payload.get("ticker") or "").strip().upper()
    if not re.match(r"^[A-Z0-9.\-]{1,20}$", ticker):
        raise ValueError("股票代码格式不正确。")
    qty = to_float(payload.get("qty"))
    price = to_float(payload.get("price"))
    if not qty or qty <= 0:
        raise ValueError("买入数量必须大于 0。")
    if not price or price <= 0:
        raise ValueError("买入价格必须大于 0。")
    data = load_paper()
    cost = qty * price
    if cost > (to_float(data.get("cash")) or 0):
        raise ValueError("虚拟现金不足。")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    position = {
        "id": uuid.uuid4().hex[:12],
        "ticker": ticker,
        "qty": qty,
        "entryPrice": price,
        "entryDate": payload.get("date") or now[:10],
        "stop": to_float(payload.get("stop")),
        "target": to_float(payload.get("target")),
        "reportId": payload.get("reportId") or "",
        "note": payload.get("note") or "",
        "createdAt": now,
    }
    trade = {
        "id": uuid.uuid4().hex[:12],
        "side": "BUY",
        "ticker": ticker,
        "qty": qty,
        "price": price,
        "amount": round(cost, 2),
        "reportId": position["reportId"],
        "createdAt": now,
    }
    data["cash"] = round((to_float(data.get("cash")) or 0) - cost, 2)
    data.setdefault("positions", []).insert(0, position)
    data.setdefault("trades", []).insert(0, trade)
    save_paper(data)
    return enrich_paper(data)


def paper_sell(payload):
    position_id = (payload.get("positionId") or "").strip()
    qty = to_float(payload.get("qty"))
    price = to_float(payload.get("price"))
    if not qty or qty <= 0:
        raise ValueError("卖出数量必须大于 0。")
    if not price or price <= 0:
        raise ValueError("卖出价格必须大于 0。")
    data = load_paper()
    positions = data.setdefault("positions", [])
    position = next((item for item in positions if item.get("id") == position_id), None)
    if not position:
        raise ValueError("虚拟持仓不存在。")
    held = to_float(position.get("qty")) or 0
    if qty > held:
        raise ValueError("卖出数量不能超过持仓数量。")
    entry_price = to_float(position.get("entryPrice")) or 0
    amount = qty * price
    realized = (price - entry_price) * qty
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    trade = {
        "id": uuid.uuid4().hex[:12],
        "side": "SELL",
        "ticker": position.get("ticker"),
        "qty": qty,
        "price": price,
        "amount": round(amount, 2),
        "realizedPnl": round(realized, 2),
        "positionId": position_id,
        "reportId": position.get("reportId", ""),
        "createdAt": now,
    }
    remaining = held - qty
    if remaining <= 0:
        positions.remove(position)
    else:
        position["qty"] = remaining
    data["cash"] = round((to_float(data.get("cash")) or 0) + amount, 2)
    data.setdefault("trades", []).insert(0, trade)
    save_paper(data)
    return enrich_paper(data)


def build_detail(path: Path):
    state = load_state(path)
    debate = state.get("investment_debate_state") or {}
    risk = state.get("risk_debate_state") or {}
    sections = {
        "final": plain_text(state.get("final_trade_decision")),
        "market": plain_text(state.get("market_report")),
        "fundamentals": plain_text(state.get("fundamentals_report")),
        "news": plain_text(state.get("news_report")),
        "sentiment": plain_text(state.get("sentiment_report")),
        "bull": plain_text(debate.get("bull_history")),
        "bear": plain_text(debate.get("bear_history")),
        "researchManager": plain_text(state.get("investment_plan") or debate.get("judge_decision")),
        "trader": plain_text(state.get("trader_investment_decision")),
        "aggressiveRisk": plain_text(risk.get("aggressive_history")),
        "neutralRisk": plain_text(risk.get("neutral_history")),
        "conservativeRisk": plain_text(risk.get("conservative_history")),
        "portfolioManager": plain_text(state.get("final_trade_decision") or risk.get("judge_decision")),
    }
    return {
        "meta": build_summary(path),
        "sections": sections,
    }


def update_task(task_id, **kwargs):
    with TASK_LOCK:
        task = TASKS.get(task_id)
        if not task:
            return
        event = kwargs.pop("event", None)
        task.update(kwargs)
        if event:
            task.setdefault("events", []).append(event)


def task_snapshot():
    with TASK_LOCK:
        queue_ids = list(TASK_QUEUE)
        tasks = []
        for task in TASKS.values():
            item = task.copy()
            item["events"] = list(task.get("events", []))
            if item["status"] == "queued" and item["id"] in queue_ids:
                item["queuePosition"] = queue_ids.index(item["id"]) + 1
            else:
                item["queuePosition"] = 0
            tasks.append(item)
    order = {"running": 0, "queued": 1, "error": 2, "done": 3}
    tasks.sort(key=lambda item: (order.get(item.get("status"), 9), item.get("createdAt", "")))
    return {
        "running": next((item for item in tasks if item["status"] == "running"), None),
        "queued": [item for item in tasks if item["status"] == "queued"],
        "recent": tasks[:20],
        "total": len(tasks),
    }


def find_report(log_root: Path, ticker: str, trade_date: str):
    ticker = ticker.upper()
    for report in scan_reports(log_root):
        if report["ticker"].upper() == ticker and report["date"] == trade_date:
            return report
    return None


def run_analysis_task(task_id, payload, log_root: Path):
    ticker = payload["ticker"].upper()
    trade_date = payload["date"]
    model = payload.get("model") or "gpt-5.5"
    mode = payload.get("mode") or "fast"
    analysts = ["market"] if mode == "fast" else ["market", "social", "news", "fundamentals"]
    try:
        update_task(task_id, status="running", queuePosition=0, stage="准备环境", event="已收到网页请求，正在读取环境变量和项目配置。")
        update_task(task_id, event=load_env_file(".env"))
        from tradingagents.default_config import DEFAULT_CONFIG
        from tradingagents.graph.trading_graph import TradingAgentsGraph

        config = DEFAULT_CONFIG.copy()
        config["llm_provider"] = "openai"
        config["backend_url"] = os.getenv("OPENAI_BASE_URL")
        config["quick_think_llm"] = model
        config["deep_think_llm"] = model
        config["max_debate_rounds"] = 1
        config["max_risk_discuss_rounds"] = 1
        config["output_language"] = "Chinese"
        config["checkpoint_enabled"] = False
        config["results_dir"] = str(log_root)

        update_task(task_id, stage="启动多 Agent", event=f"正在启动 {ticker} 的链路：分析师 → 多空辩论 → 交易员 → 风控 → 组合经理。")
        graph = TradingAgentsGraph(selected_analysts=analysts, debug=False, config=config)
        update_task(task_id, stage="模型分析中", event="模型正在工作，这一步最慢；网页不用等终端，完成后会自动出现报告。")
        graph.propagate(ticker, trade_date)
        report = find_report(log_root, ticker, trade_date)
        if not report:
            raise RuntimeError("分析完成，但没有找到生成的报告文件。")
        update_task(task_id, status="done", stage="已完成", reportId=report["id"], event="分析完成，报告已经同步到网页。")
    except Exception as exc:
        update_task(task_id, status="error", stage="失败", error=str(exc), event=f"运行失败：{exc}")


def task_worker(log_root: Path):
    while True:
        with TASK_CONDITION:
            while not TASK_QUEUE:
                TASK_CONDITION.wait()
            task_id = TASK_QUEUE.popleft()
            task = TASKS.get(task_id)
        if task:
            run_analysis_task(task_id, task, log_root)


def ensure_task_worker(log_root: Path):
    global TASK_WORKER
    with TASK_LOCK:
        if TASK_WORKER and TASK_WORKER.is_alive():
            return
        TASK_WORKER = threading.Thread(target=task_worker, args=(log_root,), daemon=True)
        TASK_WORKER.start()


def start_task(payload, log_root: Path):
    ticker = (payload.get("ticker") or "").strip().upper()
    if not re.match(r"^[A-Z0-9.\-]{1,20}$", ticker):
        raise ValueError("股票代码格式不正确。")
    trade_date = (payload.get("date") or "").strip()
    if not trade_date:
        trade_date = datetime.now().strftime("%Y-%m-%d")
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", trade_date):
        raise ValueError("日期格式必须是 YYYY-MM-DD。")
    task_id = uuid.uuid4().hex[:12]
    task = {
        "id": task_id,
        "ticker": ticker,
        "date": trade_date,
        "model": payload.get("model") or "gpt-5.5",
        "mode": payload.get("mode") or "fast",
        "status": "queued",
        "stage": "排队中",
        "events": ["任务已加入分析队列。"],
        "reportId": "",
        "error": "",
        "createdAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }
    with TASK_CONDITION:
        TASKS[task_id] = task
        TASK_QUEUE.append(task_id)
        task["queuePosition"] = len(TASK_QUEUE)
        TASK_CONDITION.notify()
    ensure_task_worker(log_root)
    return task


HTML = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>TradingAgents 中文投研台</title>
<style>
:root {
  --ink: #f2efe2;
  --muted: #9e9a89;
  --paper: #11120f;
  --panel: rgba(32, 34, 29, .78);
  --panel-2: rgba(17, 18, 15, .68);
  --line: rgba(242, 239, 226, .13);
  --gold: #d6ff52;
  --cyan: #5ce1e6;
  --red: #ff6b6b;
  --green: #8cff9b;
  --orange: #ffb86b;
  --shadow: 0 30px 100px rgba(0,0,0,.42);
}
* { box-sizing: border-box; }
html, body { margin: 0; min-height: 100%; background: var(--paper); color: var(--ink); }
body {
  font-family: "Microsoft YaHei UI", "Segoe UI", sans-serif;
  overflow-x: hidden;
}
body::before {
  content: "";
  position: fixed;
  inset: 0;
  background:
    radial-gradient(circle at 14% 6%, rgba(214,255,82,.20), transparent 27rem),
    radial-gradient(circle at 80% 22%, rgba(92,225,230,.16), transparent 28rem),
    linear-gradient(115deg, rgba(255,255,255,.035) 0 1px, transparent 1px 80px),
    #11120f;
  pointer-events: none;
}
body::after {
  content: "";
  position: fixed;
  inset: 0;
  background-image: repeating-linear-gradient(0deg, rgba(255,255,255,.018) 0 1px, transparent 1px 4px);
  mix-blend-mode: overlay;
  pointer-events: none;
  opacity: .4;
}
button, input, select { font: inherit; }
.shell { position: relative; z-index: 1; display: grid; grid-template-columns: 360px minmax(0, 1fr); min-height: 100vh; }
.sidebar {
  border-right: 1px solid var(--line);
  background: rgba(10,11,9,.68);
  backdrop-filter: blur(22px);
  padding: 28px 22px;
  position: sticky;
  top: 0;
  height: 100vh;
  overflow: auto;
}
.brand { display: flex; align-items: center; gap: 13px; margin-bottom: 28px; }
.mark {
  width: 45px; height: 45px; border-radius: 16px;
  background: conic-gradient(from 210deg, var(--gold), var(--cyan), #fff6b0, var(--gold));
  box-shadow: 0 0 45px rgba(214,255,82,.28);
  position: relative;
}
.mark::after { content: ""; position: absolute; inset: 9px; border-radius: 11px; background: #11120f; }
.brand h1 { margin: 0; font-family: Georgia, "Times New Roman", serif; font-size: 24px; letter-spacing: -.03em; }
.brand p { margin: 2px 0 0; color: var(--muted); font-size: 12px; }
.controls { display: grid; gap: 10px; margin-bottom: 18px; }
.runbox {
  border: 1px solid rgba(214,255,82,.28);
  background: linear-gradient(145deg, rgba(214,255,82,.10), rgba(255,255,255,.035));
  border-radius: 24px;
  padding: 16px;
  margin: 16px 0 18px;
}
.runbox h2 { font-family: Georgia, "Times New Roman", serif; margin: 0 0 7px; font-size: 22px; }
.runbox p { margin: 0 0 12px; color: #cfc9b0; font-size: 13px; line-height: 1.55; }
.formgrid { display: grid; grid-template-columns: 1fr 1fr; gap: 9px; }
.field { display: grid; gap: 5px; }
.field span { color: var(--muted); font-size: 12px; }
.field input, .field select {
  width: 100%;
  border: 1px solid var(--line);
  color: var(--ink);
  background: rgba(255,255,255,.055);
  border-radius: 14px;
  padding: 11px 12px;
  outline: none;
}
.field input:focus, .field select:focus { border-color: rgba(214,255,82,.65); box-shadow: 0 0 0 4px rgba(214,255,82,.08); }
.primary {
  width: 100%;
  margin-top: 11px;
  border: 0;
  border-radius: 16px;
  background: linear-gradient(135deg, #d6ff52, #b9f83a);
  color: #11120f;
  font-weight: 900;
  padding: 12px;
  cursor: pointer;
  box-shadow: 0 12px 32px rgba(214,255,82,.16);
  transition: .18s ease;
}
.primary:hover { transform: translateY(-1px); box-shadow: 0 16px 40px rgba(214,255,82,.22); }
.primary:disabled { opacity: .55; cursor: not-allowed; }
.search {
  width: 100%; border: 1px solid var(--line); color: var(--ink); background: rgba(255,255,255,.055);
  border-radius: 16px; padding: 13px 14px; outline: none;
}
.search:focus { border-color: rgba(214,255,82,.65); box-shadow: 0 0 0 4px rgba(214,255,82,.08); }
.toolbar { display: flex; gap: 8px; }
.pill-btn {
  border: 1px solid var(--line); color: var(--ink); background: rgba(255,255,255,.05); border-radius: 999px;
  padding: 9px 12px; cursor: pointer; transition: .18s ease;
}
.pill-btn:hover { border-color: rgba(214,255,82,.5); transform: translateY(-1px); }
.view-tabs { display: flex; gap: 8px; margin: 0 0 18px; flex-wrap: wrap; }
.view-tab {
  border: 1px solid var(--line); color: var(--ink); background: rgba(255,255,255,.05); border-radius: 999px;
  padding: 10px 14px; cursor: pointer; transition: .18s ease; font-weight: 800;
}
.view-tab.active { background: var(--gold); color: #11120f; border-color: var(--gold); }
.legend-list { display: grid; gap: 6px; }
.legend-row { display: flex; align-items: center; gap: 8px; font-size: 12px; color: var(--ink); }
.legend-row span:last-child { margin-left: auto; color: var(--muted); }
.legend-dot { width: 10px; height: 10px; border-radius: 50%; display: inline-block; }
strong.good, span.good, .good { color: var(--green); }
strong.warn, span.warn, .warn { color: var(--orange); }
.report-list { display: grid; gap: 12px; }
.report-card {
  border: 1px solid var(--line); background: linear-gradient(145deg, rgba(255,255,255,.075), rgba(255,255,255,.035));
  border-radius: 22px; padding: 16px; cursor: pointer; transition: .2s ease; position: relative; overflow: hidden;
}
.report-card::before { content: ""; position: absolute; inset: 0; background: linear-gradient(90deg, transparent, rgba(214,255,82,.09), transparent); transform: translateX(-100%); transition: .5s ease; }
.report-card:hover::before, .report-card.active::before { transform: translateX(100%); }
.report-card:hover, .report-card.active { border-color: rgba(214,255,82,.48); transform: translateY(-2px); box-shadow: 0 18px 50px rgba(0,0,0,.25); }
.card-top { display: flex; justify-content: space-between; align-items: center; gap: 12px; position: relative; }
.ticker { font-family: Georgia, "Times New Roman", serif; font-size: 27px; letter-spacing: -.04em; }
.date { color: var(--muted); font-size: 12px; margin-top: 3px; }
.badge { border: 1px solid currentColor; border-radius: 999px; padding: 5px 9px; font-size: 12px; white-space: nowrap; }
.badge.buy, .badge.overweight, .badge.strong-buy { color: var(--green); }
.badge.hold, .badge.neutral { color: var(--orange); }
.badge.sell, .badge.underweight { color: var(--red); }
.card-summary { color: #c9c4ae; font-size: 13px; line-height: 1.55; margin: 12px 0 0; position: relative; }
.main { padding: 30px; min-width: 0; }
.hero {
  min-height: 246px; border: 1px solid var(--line); border-radius: 34px; padding: 32px;
  background: linear-gradient(135deg, rgba(32,34,29,.88), rgba(17,18,15,.52));
  box-shadow: var(--shadow); position: relative; overflow: hidden;
}
.hero::after { content: ""; position: absolute; width: 520px; height: 520px; right: -170px; top: -245px; border-radius: 50%; background: radial-gradient(circle, rgba(214,255,82,.18), transparent 66%); }
.hero-kicker { color: var(--gold); font-size: 13px; letter-spacing: .16em; text-transform: uppercase; }
.hero-row { display: flex; justify-content: space-between; align-items: end; gap: 22px; margin-top: 12px; position: relative; z-index: 1; }
.hero h2 { margin: 0; font-family: Georgia, "Times New Roman", serif; font-size: clamp(48px, 7vw, 96px); letter-spacing: -.07em; line-height: .9; }
.hero-meta { display: flex; flex-wrap: wrap; gap: 9px; justify-content: flex-end; }
.metric { border: 1px solid var(--line); background: rgba(255,255,255,.055); border-radius: 18px; padding: 12px 14px; min-width: 120px; }
.metric small { display: block; color: var(--muted); font-size: 11px; margin-bottom: 4px; }
.metric strong { display: block; font-size: 18px; }
.summary-strip { margin-top: 24px; color: #d8d3bd; max-width: 980px; line-height: 1.75; position: relative; z-index: 1; }
.plain-strip {
  margin-top: 18px;
  border-left: 4px solid var(--gold);
  background: rgba(214,255,82,.08);
  border-radius: 16px;
  padding: 14px 16px;
  color: #f5f0d2;
  line-height: 1.7;
  position: relative;
  z-index: 1;
}
.task {
  border: 1px solid rgba(92,225,230,.32);
  background: rgba(92,225,230,.075);
  border-radius: 24px;
  padding: 18px;
  margin: 0 0 20px;
}
.task h3 { margin: 0 0 8px; font-family: Georgia, "Times New Roman", serif; font-size: 23px; }
.task-head { display: flex; justify-content: space-between; gap: 12px; align-items: start; flex-wrap: wrap; }
.task-meta { color: var(--muted); font-size: 12px; margin-top: 3px; }
.task-list { display: grid; gap: 10px; margin-top: 12px; }
.task-item { border: 1px solid rgba(255,255,255,.1); background: rgba(255,255,255,.045); border-radius: 16px; padding: 12px; }
.task-item.done { border-color: rgba(140,255,155,.22); }
.task-item.error { border-color: rgba(255,107,107,.25); }
.task-row { display: flex; justify-content: space-between; gap: 10px; align-items: center; }
.task-title { font-weight: 900; }
.task-status { color: var(--muted); font-size: 12px; margin-top: 5px; }
.taskline { height: 8px; background: rgba(255,255,255,.08); border-radius: 999px; overflow: hidden; margin: 13px 0; }
.taskline span {
  display: block;
  height: 100%;
  width: 55%;
  background: linear-gradient(90deg, var(--cyan), var(--gold));
  border-radius: 999px;
  animation: slide 1.4s infinite alternate;
}
@keyframes slide { from { transform: translateX(-35%); } to { transform: translateX(95%); } }
.events { display: grid; gap: 8px; color: #dcd6bd; font-size: 13px; }
.event { border-bottom: 1px solid rgba(255,255,255,.08); padding-bottom: 8px; }
.cockpit { display: grid; gap: 22px; }
.cockpit-hero {
  border: 1px solid var(--line); border-radius: 34px; padding: 32px;
  background: linear-gradient(135deg, rgba(214,255,82,.13), rgba(92,225,230,.08) 45%, rgba(255,255,255,.035));
  box-shadow: var(--shadow); overflow: hidden; position: relative;
}
.cockpit-hero::after { content: ""; position: absolute; right: -130px; top: -130px; width: 360px; height: 360px; border-radius: 50%; background: radial-gradient(circle, rgba(214,255,82,.22), transparent 68%); }
.cockpit-title { position: relative; z-index: 1; max-width: 860px; }
.cockpit-title h2 { margin: 0; font-family: Georgia, "Times New Roman", serif; font-size: clamp(42px, 5vw, 78px); letter-spacing: -.07em; line-height: .95; }
.cockpit-title p { color: #e3ddc4; line-height: 1.75; margin: 16px 0 0; }
.cockpit-grid { display: grid; grid-template-columns: minmax(0, 1.05fr) minmax(320px, .95fr); gap: 22px; }
.rank-list { display: grid; gap: 12px; }
.rank-card {
  border: 1px solid var(--line); background: linear-gradient(145deg, rgba(255,255,255,.075), rgba(255,255,255,.032));
  border-radius: 22px; padding: 16px; cursor: pointer; transition: .18s ease;
}
.rank-card:hover { transform: translateY(-2px); border-color: rgba(214,255,82,.48); }
.rank-top { display: flex; align-items: center; justify-content: space-between; gap: 14px; }
.score { font-family: Georgia, "Times New Roman", serif; font-size: 34px; line-height: 1; color: var(--gold); }
.score small { font-family: inherit; font-size: 13px; color: var(--muted); }
.trade-line { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
.chip { border: 1px solid var(--line); border-radius: 999px; padding: 6px 10px; color: #d8d3bd; font-size: 12px; background: rgba(255,255,255,.04); }
.chip.good { border-color: rgba(140,255,155,.42); color: var(--green); }
.chip.warn { border-color: rgba(255,184,107,.45); color: var(--orange); }
.chip.bad { border-color: rgba(255,107,107,.45); color: var(--red); }
.decision-card {
  margin-top: 22px; border: 1px solid rgba(214,255,82,.30); border-radius: 28px;
  background: rgba(214,255,82,.075); padding: 20px; position: relative; z-index: 1;
}
.decision-main { display: flex; flex-wrap: wrap; justify-content: space-between; gap: 18px; align-items: end; }
.decision-action { font-family: Georgia, "Times New Roman", serif; font-size: clamp(34px, 5vw, 68px); letter-spacing: -.06em; line-height: .95; }
.decision-plan { color: #f5f0d2; line-height: 1.75; margin-top: 14px; }
.pipeline { display: grid; grid-template-columns: repeat(7, minmax(120px, 1fr)); gap: 11px; margin: 22px 0; }
.node {
  border: 1px solid var(--line); background: rgba(255,255,255,.05); border-radius: 20px; padding: 15px 13px;
  min-height: 105px; cursor: pointer; transition: .18s ease; position: relative;
}
.node::after { content: "→"; position: absolute; right: -14px; top: 36px; color: rgba(242,239,226,.28); }
.node:last-child::after { content: ""; }
.node:hover, .node.active { transform: translateY(-3px); border-color: rgba(92,225,230,.55); background: rgba(92,225,230,.075); }
.node-num { color: var(--cyan); font-size: 11px; letter-spacing: .18em; }
.node-title { margin-top: 8px; font-weight: 700; }
.node-sub { margin-top: 8px; color: var(--muted); font-size: 12px; line-height: 1.45; }
.content-grid { display: grid; grid-template-columns: minmax(0, 1.35fr) minmax(320px, .65fr); gap: 22px; }
.panel {
  border: 1px solid var(--line); background: var(--panel); border-radius: 28px; box-shadow: var(--shadow); min-width: 0; overflow: hidden;
}
.panel-head { display: flex; align-items: center; justify-content: space-between; gap: 14px; border-bottom: 1px solid var(--line); padding: 17px 20px; }
.panel-title { font-family: Georgia, "Times New Roman", serif; font-size: 22px; letter-spacing: -.03em; }
.tabs { display: flex; gap: 7px; flex-wrap: wrap; }
.tab {
  border: 1px solid var(--line); color: var(--ink); background: rgba(255,255,255,.04); border-radius: 999px;
  padding: 7px 10px; font-size: 12px; cursor: pointer;
}
.tab.active { color: #11120f; background: var(--gold); border-color: var(--gold); }
.markdown { padding: 24px; max-height: 62vh; overflow: auto; line-height: 1.8; color: #e6e0c8; }
.markdown h1, .markdown h2, .markdown h3 { font-family: Georgia, "Times New Roman", serif; letter-spacing: -.03em; color: var(--ink); }
.markdown h1 { font-size: 34px; }
.markdown h2 { font-size: 27px; margin-top: 30px; }
.markdown h3 { font-size: 21px; margin-top: 24px; }
.markdown p { margin: 0 0 14px; }
.markdown strong { color: #fffbdc; }
.markdown code { color: var(--gold); background: rgba(214,255,82,.09); border-radius: 8px; padding: 2px 6px; }
.side-stack { display: grid; gap: 16px; align-content: start; }
.stat-card { border: 1px solid var(--line); background: var(--panel-2); border-radius: 26px; padding: 20px; }
.stat-card h3 { margin: 0 0 14px; font-family: Georgia, "Times New Roman", serif; font-size: 22px; }
.kv { display: grid; gap: 11px; }
.kv div { display: flex; justify-content: space-between; gap: 16px; border-bottom: 1px solid rgba(242,239,226,.08); padding-bottom: 10px; }
.kv span { color: var(--muted); }
.kv strong { text-align: right; }
.panel-body { padding: 22px; }
.paper-page { display: grid; gap: 24px; width: 100%; max-width: 1360px; margin: 0 auto; padding: 0 clamp(18px, 3vw, 42px); }
.paper-page .hero { min-height: 230px; text-align: left; }
.paper-page .hero-row { align-items: end; justify-content: space-between; flex-direction: row; }
.paper-page .hero-meta { justify-content: flex-end; max-width: 760px; }
.paper-page .metric { min-width: 126px; text-align: center; }
.paper-page .plain-strip { max-width: none; margin-left: 0; margin-right: 0; text-align: left; }
.paper-page .panel-head { justify-content: space-between; text-align: left; flex-direction: row; }
.paper-overview { display: grid; grid-template-columns: minmax(280px, .9fr) minmax(0, 1.1fr); gap: 18px; position: relative; z-index: 1; align-items: stretch; }
.pnl-lead { border: 1px solid rgba(242,239,226,.14); background: rgba(0,0,0,.18); border-radius: 28px; padding: 22px; display: grid; align-content: center; }
.pnl-label { color: var(--muted); font-size: 13px; letter-spacing: .12em; text-transform: uppercase; }
.pnl-value { margin-top: 8px; font-family: Georgia, "Times New Roman", serif; font-size: clamp(42px, 5.5vw, 82px); line-height: .9; letter-spacing: -.07em; }
.pnl-rate { margin-top: 10px; font-size: 20px; font-weight: 900; }
.pnl-status { margin-top: 14px; color: #f5f0d2; line-height: 1.65; }
.paper-metrics { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.paper-metrics .metric { min-width: 0; }
.paper-explain { margin-top: 16px; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
.explain-card { border: 1px solid rgba(242,239,226,.1); background: rgba(255,255,255,.035); border-radius: 18px; padding: 13px; }
.explain-card span { display: block; color: var(--muted); font-size: 12px; margin-bottom: 6px; }
.explain-card strong { display: block; font-size: 18px; }
.paper-layout { display: grid; grid-template-columns: minmax(620px, 1.45fr) minmax(360px, .75fr); gap: 24px; align-items: start; }
.paper-layout.paper-monitor { grid-template-columns: minmax(680px, 1.55fr) minmax(340px, .65fr); }
.paper-form { display: grid; gap: 16px; }
.paper-inputs { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
.paper-actions { display: flex; gap: 10px; flex-wrap: wrap; align-items: center; }
.paper-actions .primary { width: auto; min-width: 220px; margin-top: 0; }
.paper-actions .pill-btn { margin: 0; }
.paper-help { color: #d8d3bd; line-height: 1.7; margin: 0; }
.paper-capital-note { border: 1px solid rgba(92,225,230,.22); background: rgba(92,225,230,.065); border-radius: 18px; padding: 13px 15px; color: #d9fbff; line-height: 1.6; text-align: center; }
.price-status { border: 1px solid rgba(92,225,230,.22); background: rgba(92,225,230,.055); border-radius: 18px; padding: 12px 14px; color: #d9fbff; line-height: 1.55; text-align: center; font-size: 13px; }
.auto-panel { border: 1px solid rgba(214,255,82,.2); background: linear-gradient(145deg, rgba(214,255,82,.09), rgba(255,255,255,.025)); border-radius: 22px; padding: 15px; display: grid; gap: 12px; }
.auto-row { display: flex; justify-content: space-between; gap: 12px; align-items: center; flex-wrap: wrap; }
.auto-row label { display: flex; align-items: center; gap: 7px; color: #f5f0d2; font-size: 13px; }
.auto-events { display: grid; gap: 8px; max-height: 220px; overflow: auto; }
.auto-event { border: 1px solid rgba(242,239,226,.1); background: rgba(0,0,0,.14); border-radius: 14px; padding: 10px; }
.auto-event strong { display: block; font-size: 12px; color: var(--muted); margin-bottom: 4px; }
.allocation-note { border: 1px solid rgba(214,255,82,.22); background: rgba(214,255,82,.075); border-radius: 20px; padding: 14px 16px; color: #f5f0d2; line-height: 1.65; }
.plan-empty { border: 1px dashed rgba(242,239,226,.18); border-radius: 22px; padding: 22px; color: var(--muted); background: rgba(255,255,255,.025); }
.plan-result { width: 100%; margin: 18px 0 0; padding: clamp(18px, 2.2vw, 28px); border: 1px solid rgba(242,239,226,.1); border-radius: 26px; background: rgba(0,0,0,.12); box-sizing: border-box; }
.plan-result > :first-child { margin-top: 0; }
.plan-result .paper-actions { justify-content: center; margin-top: 18px; }
.plan-stats { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-top: 16px; }
.plan-stat { border: 1px solid rgba(242,239,226,.11); background: rgba(255,255,255,.045); border-radius: 18px; padding: 14px 12px; min-width: 0; text-align: center; display: grid; place-items: center; gap: 7px; }
.plan-stat span { display: block; color: var(--muted); font-size: 12px; margin: 0; }
.plan-stat strong { display: block; font-size: 20px; line-height: 1.15; overflow-wrap: anywhere; text-align: center; }
.pick-grid { display: grid; gap: 14px; margin-top: 16px; }
.pick-card { border: 1px solid rgba(242,239,226,.12); background: linear-gradient(145deg, rgba(255,255,255,.07), rgba(255,255,255,.025)); border-radius: 22px; padding: clamp(16px, 2.4vw, 22px); }
.pick-head { display: flex; justify-content: space-between; gap: 14px; align-items: start; }
.pick-title strong { display: block; font-size: 21px; }
.pick-title span { display: block; color: var(--muted); font-size: 12px; margin-top: 4px; }
.pick-cost { text-align: right; color: var(--gold); font-family: Georgia, "Times New Roman", serif; font-size: 26px; line-height: 1; }
.pick-cost small { display: block; color: var(--muted); font-size: 12px; margin-top: 5px; }
.pick-metrics { display: grid; grid-template-columns: repeat(auto-fit, minmax(118px, 1fr)); gap: 8px; margin-top: 14px; }
.pick-metric { border: 1px solid rgba(242,239,226,.09); border-radius: 14px; padding: 10px; background: rgba(0,0,0,.12); }
.pick-metric span { display: block; color: var(--muted); font-size: 11px; margin-bottom: 4px; }
.pick-metric strong { display: block; font-size: 13px; overflow-wrap: anywhere; }
.paper-note { color: #c9c4ae; line-height: 1.65; margin: 12px 0 0; font-size: 13px; }
.position-grid { display: grid; gap: 14px; }
.position-card { border: 1px solid rgba(242,239,226,.12); background: linear-gradient(145deg, rgba(255,255,255,.065), rgba(255,255,255,.025)); border-radius: 24px; padding: 18px; }
.position-head { display: flex; justify-content: space-between; gap: 14px; align-items: start; }
.position-symbol { font-size: 24px; font-weight: 900; letter-spacing: -.03em; }
.position-pnl { text-align: right; font-family: Georgia, "Times New Roman", serif; font-size: 28px; line-height: 1; }
.position-pnl small { display: block; font-size: 12px; color: var(--muted); margin-top: 5px; }
.position-change { margin-top: 12px; border: 1px solid rgba(92,225,230,.18); background: rgba(92,225,230,.055); border-radius: 18px; padding: 12px 14px; color: #d9fbff; line-height: 1.55; }
.position-metrics { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 9px; margin-top: 14px; }
.position-metric { border: 1px solid rgba(242,239,226,.09); background: rgba(0,0,0,.14); border-radius: 14px; padding: 10px; }
.position-metric span { display: block; color: var(--muted); font-size: 11px; margin-bottom: 4px; }
.position-metric strong { display: block; font-size: 14px; overflow-wrap: anywhere; }
.position-trade { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; margin-top: 14px; }
.position-actions { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 12px; }
.position-actions .primary { width: auto; min-width: 150px; margin-top: 0; }
.trade-card { border: 1px solid rgba(242,239,226,.1); background: rgba(255,255,255,.035); border-radius: 18px; padding: 13px; }
.empty { min-height: 70vh; display: grid; place-items: center; text-align: center; color: var(--muted); }
.empty strong { display: block; color: var(--ink); font-size: 28px; margin-bottom: 10px; font-family: Georgia, "Times New Roman", serif; }
.toast { position: fixed; right: 22px; bottom: 22px; z-index: 10; background: #d6ff52; color: #11120f; border-radius: 999px; padding: 12px 16px; font-weight: 800; transform: translateY(80px); transition: .2s ease; }
.toast.show { transform: translateY(0); }
@media (max-width: 1180px) {
  .shell { grid-template-columns: 1fr; }
  .sidebar { position: relative; height: auto; }
  .pipeline { grid-template-columns: repeat(2, 1fr); }
  .node::after { display: none; }
  .content-grid { grid-template-columns: 1fr; }
  .cockpit-grid { grid-template-columns: 1fr; }
  .paper-overview { grid-template-columns: 1fr; }
  .paper-page .hero-row { align-items: center; justify-content: center; flex-direction: column; text-align: center; }
  .paper-page .hero-meta { justify-content: center; }
  .paper-page .panel-head { justify-content: center; text-align: center; flex-direction: column; }
  .paper-layout, .paper-layout.paper-monitor { grid-template-columns: 1fr; }
}
@media (max-width: 640px) {
  .main, .sidebar { padding: 18px; }
  .formgrid { grid-template-columns: 1fr; }
  .paper-inputs, .paper-metrics, .paper-explain, .plan-stats, .pick-metrics, .position-metrics, .position-trade { grid-template-columns: 1fr; }
  .hero { border-radius: 24px; padding: 22px; }
  .hero-row { align-items: start; flex-direction: column; }
  .hero-meta { justify-content: flex-start; }
  .pipeline { grid-template-columns: 1fr; }
}
</style>
</head>
<body>
<div class="shell">
  <aside class="sidebar">
    <div class="brand">
      <div class="mark"></div>
      <div>
        <h1>交易驾驶舱</h1>
        <p>输入代码，自动生成交易计划</p>
      </div>
    </div>
    <section class="runbox">
      <h2>一键查票</h2>
      <p>只输入股票代码即可。日期默认今天，模型和模式自动使用默认值；完整分析会消耗 API/模型额度。</p>
      <label class="field"><span>股票代码</span><input id="runTicker" value="SPY" placeholder="输入 AAPL / NVDA / TSLA 后回车"></label>
      <input id="runDate" type="hidden">
      <input id="runModel" type="hidden" value="gpt-5.5">
      <input id="runMode" type="hidden" value="fast">
      <button id="runBtn" class="primary">自动分析并生成交易计划</button>
    </section>
    <div class="controls">
      <input id="search" class="search" placeholder="搜索股票、日期、评级..." />
      <div class="toolbar">
        <button class="pill-btn" id="refresh">刷新日志</button>
        <button class="pill-btn" id="copyPath">复制路径</button>
      </div>
    </div>
    <div id="reportList" class="report-list"></div>
  </aside>
  <main class="main">
    <div id="taskPanel"></div>
    <div class="view-tabs">
      <button class="view-tab active" data-view="analysis">AI 决策</button>
      <button class="view-tab" data-view="paper">虚拟盘</button>
    </div>
    <div id="app" class="empty"><div><strong>正在读取报告</strong><span>会自动读取本地历史结果，也可以从左侧直接发起新分析。</span></div></div>
  </main>
</div>
<div id="toast" class="toast">已复制</div>
<script>
const state = { reports: [], selected: null, detail: null, activeSection: 'final', activeView: 'analysis', taskQueue: null, timer: null, paperTimer: null, paperAutoBusy: false, paper: null, plan: null, planParams: { capital: 100000, maxLoss: 5000 }, completedTaskIds: new Set() };
const pipeline = [
  ['market', '市场分析师', '先看价格和技术指标'],
  ['bull', '多头研究员', '找上涨和买入理由'],
  ['bear', '空头研究员', '找风险和反对理由'],
  ['researchManager', '研究经理', '综合成投资观点'],
  ['trader', '交易员', '变成入场/止损/仓位'],
  ['neutralRisk', '风控团队', '检查风险收益比'],
  ['portfolioManager', '组合经理', '最终拍板']
];
const sectionTabs = [
  ['final', '最终白话结论'], ['market', '市场分析'], ['researchManager', '研究经理'], ['trader', '交易员'],
  ['portfolioManager', '组合经理'], ['bull', '多头逻辑'], ['bear', '空头逻辑'], ['neutralRisk', '风控逻辑']
];
function cls(value) { return String(value || '').toLowerCase().replace(/\s+/g, '-'); }
function toneByScore(score) {
  if ((Number(score) || 0) >= 70) return 'good';
  if ((Number(score) || 0) >= 45) return 'warn';
  return 'bad';
}
function riskTone(risk) {
  if (risk === '低') return 'good';
  if (risk === '高') return 'bad';
  return 'warn';
}
function toNumber(value) {
  const match = String(value || '').replace(/,/g, '').match(/-?\d+(\.\d+)?/);
  return match ? Number(match[0]) : null;
}
function positionPlan(meta, capital = 100000, riskPct = 2) {
  const entry = toNumber(meta.entry);
  const stop = toNumber(meta.stop);
  if (!entry || !stop || entry === stop) return null;
  const maxLoss = capital * riskPct / 100;
  const unitRisk = Math.abs(entry - stop);
  const shares = Math.floor(maxLoss / unitRisk);
  if (!Number.isFinite(shares) || shares <= 0) return null;
  return {
    capital,
    riskPct,
    maxLoss,
    shares,
    cost: shares * entry,
    loss: shares * unitRisk
  };
}
function money(value) {
  if (!Number.isFinite(value)) return '-';
  return Math.round(value).toLocaleString('zh-CN');
}
function money2(value) {
  const num = Number(value);
  if (!Number.isFinite(num)) return '-';
  return num.toLocaleString('zh-CN', {maximumFractionDigits: 2});
}
function signedMoney(value) {
  const num = Number(value);
  if (!Number.isFinite(num)) return '-';
  return `${num > 0 ? '+' : ''}${money2(num)}`;
}
function escapeHtml(text) {
  return String(text || '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
}
function markdown(text) {
  let s = escapeHtml(text || '暂无内容');
  s = s.replace(/^### (.*)$/gm, '<h3>$1</h3>').replace(/^## (.*)$/gm, '<h2>$1</h2>').replace(/^# (.*)$/gm, '<h1>$1</h1>');
  s = s.replace(/\*\*(.*?)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/`([^`]+)`/g, '<code>$1</code>');
  s = s.replace(/^[-*] (.*)$/gm, '<p>• $1</p>');
  return s.split(/\n{2,}/).map(block => {
    if (/^<h\d|^<p>/.test(block.trim())) return block;
    return '<p>' + block.replace(/\n/g, '<br/>') + '</p>';
  }).join('');
}
function hasCN(text) { return /[\u4e00-\u9fff]/.test(text || ''); }
function stageExplain(key) {
  const map = {
    final: '最终结论：这是组合经理综合所有环节后的拍板结果。',
    market: '市场分析师：先看价格、均线、RSI、MACD、成交量等技术证据，形成第一版判断。',
    bull: '多头研究员：专门找上涨、买入、继续持有的理由。',
    bear: '空头研究员：专门找不能买、风险过高、可能下跌的理由。',
    researchManager: '研究经理：把多头和空头的争论合并成投资观点。',
    trader: '交易员：把投资观点变成入场价、止损、仓位和交易动作。',
    aggressiveRisk: '激进风控：更关注机会和收益。',
    neutralRisk: '风控团队：从激进、中性、保守角度检查风险收益比。',
    conservativeRisk: '保守风控：更关注亏损、回撤和失败情形。',
    portfolioManager: '组合经理：最后拍板，不一定完全听交易员。'
  };
  return map[key] || '这一层负责把前面的信息继续加工。';
}
function readableText(key) {
  const text = state.detail?.sections?.[key] || '';
  if (key === 'final') return state.detail?.meta?.summary || text;
  if (hasCN(text)) return text;
  return `### 白话说明\n${stageExplain(key)}\n\n这部分原始输出可能是英文内部辩论。为了避免你被长文本干扰，页面先给你展示中文解释；真正要查原文时，可以打开本地 JSON 文件。`;
}
function showToast(text) {
  const toast = document.getElementById('toast');
  toast.textContent = text;
  toast.classList.add('show');
  setTimeout(() => toast.classList.remove('show'), 1500);
}
async function api(path, options = {}) {
  const res = await fetch(path, options);
  if (!res.ok) throw new Error(await res.text());
  return res.json();
}
async function loadReports(keepSelection = false) {
  state.reports = await api('/api/reports');
  renderList();
  if (!keepSelection && state.reports.length) await selectReport(state.reports[0].id);
  else if (!state.reports.length) renderCockpit();
}
function filteredReports() {
  const q = document.getElementById('search').value.trim().toLowerCase();
  if (!q) return state.reports;
  return state.reports.filter(r => [r.ticker, r.date, r.ratingZh, r.rating, r.traderActionZh, r.decisionAction, r.tradePlan, r.summary, r.plain].join(' ').toLowerCase().includes(q));
}
function renderList() {
  const box = document.getElementById('reportList');
  const items = filteredReports();
  box.innerHTML = items.map(r => `
    <article class="report-card ${state.selected === r.id ? 'active' : ''}" data-id="${r.id}">
      <div class="card-top">
        <div><div class="ticker">${escapeHtml(r.ticker)}</div><div class="date">${escapeHtml(r.date)}</div></div>
        <div style="text-align:right"><div class="score" style="font-size:28px">${escapeHtml(r.score || 0)}<small>分</small></div><span class="badge ${cls(r.rating)}">${escapeHtml(r.ratingZh || r.rating)}</span></div>
      </div>
      <div class="trade-line">
        <span class="chip ${toneByScore(r.score)}">${escapeHtml(r.decisionAction || '-')}</span>
        <span class="chip ${riskTone(r.risk)}">风险 ${escapeHtml(r.risk || '-')}</span>
        <span class="chip">入场 ${escapeHtml(r.entry || '-')}</span>
        <span class="chip">止损 ${escapeHtml(r.stop || '-')}</span>
      </div>
      <p class="card-summary">${escapeHtml(r.tradePlan || r.plain || r.summary || '暂无摘要')}</p>
    </article>
  `).join('') || '<div class="empty"><div><strong>无匹配结果</strong><span>换个关键词试试</span></div></div>';
  box.querySelectorAll('.report-card').forEach(card => card.addEventListener('click', () => selectReport(card.dataset.id)));
}
async function selectReport(id) {
  state.selected = id;
  state.activeSection = 'final';
  state.activeView = 'analysis';
  updateViewTabs();
  renderList();
  state.detail = await api('/api/report?id=' + encodeURIComponent(id));
  renderDetail();
}
function renderEmpty(title, sub) {
  document.getElementById('app').className = 'empty';
  document.getElementById('app').innerHTML = `<div><strong>${escapeHtml(title)}</strong><span>${escapeHtml(sub)}</span></div>`;
}
function updateViewTabs() {
  document.querySelectorAll('.view-tab').forEach(btn => btn.classList.toggle('active', btn.dataset.view === state.activeView));
}
async function setView(view) {
  state.activeView = view;
  updateViewTabs();
  if (view === 'paper') await loadPaper();
  else {
    syncPaperAutoTimer();
    if (state.detail) renderDetail();
    else renderCockpit();
  }
}
function renderCockpit() {
  const latest = [...state.reports].sort((a, b) => (b.score || 0) - (a.score || 0)).slice(0, 5);
  const riskList = [...state.reports].filter(r => r.risk === '高' || (r.score || 0) < 45).slice(0, 5);
  document.getElementById('app').className = 'cockpit';
  document.getElementById('app').innerHTML = `
    <section class="cockpit-hero">
      <div class="cockpit-title">
        <h2>从“看报告”改成“做决策”</h2>
        <p>输入股票代码后，系统会自动跑 TradingAgents，并把结果压缩成交易动作、机会分、风险等级、入场/止损/目标和仓位参考。这里不直接替你下单，只帮你把交易前必须回答的问题摆清楚。</p>
      </div>
    </section>
    <section class="cockpit-grid">
      <article class="panel">
        <div class="panel-head"><div class="panel-title">机会优先级</div><span class="chip good">按机会分排序</span></div>
        <div class="markdown rank-list">${latest.map(r => `
          <div class="rank-card" data-id="${r.id}">
            <div class="rank-top">
              <div><strong>${escapeHtml(r.ticker)}</strong><div class="date">${escapeHtml(r.date)}</div></div>
              <div class="score">${escapeHtml(r.score || 0)}<small>分</small></div>
            </div>
            <div class="trade-line"><span class="chip ${toneByScore(r.score)}">${escapeHtml(r.decisionAction || '-')}</span><span class="chip ${riskTone(r.risk)}">风险 ${escapeHtml(r.risk || '-')}</span><span class="chip">盈亏比 ${escapeHtml(r.riskReward || '-')}</span></div>
            <p class="card-summary">${escapeHtml(r.tradePlan || r.plain || '')}</p>
          </div>`).join('') || '<p>还没有历史报告，先在左侧输入股票代码。</p>'}</div>
      </article>
      <aside class="side-stack">
        <div class="stat-card">
          <h3>风险警报</h3>
          <div class="rank-list">${riskList.map(r => `
            <div class="rank-card" data-id="${r.id}">
              <div class="rank-top"><strong>${escapeHtml(r.ticker)}</strong><span class="chip ${riskTone(r.risk)}">${escapeHtml(r.risk || '未知')}</span></div>
              <p class="card-summary">${escapeHtml(r.tradePlan || r.plain || '')}</p>
            </div>`).join('') || '<p class="card-summary">暂无高风险报告。</p>'}</div>
        </div>
        <div class="stat-card">
          <h3>怎么用</h3>
          <p class="card-summary">先让系统跑出计划，再只关注四件事：方向是否清晰、入场是否合理、止损是否可承受、风险收益比是否值得。</p>
        </div>
      </aside>
    </section>
  `;
  document.querySelectorAll('.rank-card[data-id]').forEach(card => card.addEventListener('click', () => selectReport(card.dataset.id)));
}
function nodeText(key) {
  const text = stageExplain(key);
  return text.slice(0, 58) + (text.length > 58 ? '...' : '');
}
function renderDetail() {
  const detail = state.detail;
  const meta = detail.meta;
  const currentText = readableText(state.activeSection);
  const plan = positionPlan(meta);
  document.getElementById('app').className = '';
  document.getElementById('app').innerHTML = `
    <section class="hero">
      <div class="hero-kicker">${escapeHtml(meta.date)} · ${escapeHtml(meta.path)}</div>
      <div class="hero-row">
        <h2>${escapeHtml(meta.ticker)}</h2>
        <div class="hero-meta">
          <div class="metric"><small>机会分</small><strong>${escapeHtml(meta.score || 0)} / 100</strong></div>
          <div class="metric"><small>最终判断</small><strong>${escapeHtml(meta.ratingZh || meta.rating)}</strong></div>
          <div class="metric"><small>风险等级</small><strong>${escapeHtml(meta.risk || '-')}</strong></div>
          <div class="metric"><small>建议入场</small><strong>${escapeHtml(meta.entry || '-')}</strong></div>
          <div class="metric"><small>止损</small><strong>${escapeHtml(meta.stop || '-')}</strong></div>
          <div class="metric"><small>目标</small><strong>${escapeHtml(meta.target || '-')}</strong></div>
          <div class="metric"><small>风险收益</small><strong>${escapeHtml(meta.riskReward || '-')}</strong></div>
        </div>
      </div>
      <div class="decision-card">
        <div class="decision-main">
          <div>
            <div class="hero-kicker">TRADING ACTION</div>
            <div class="decision-action">${escapeHtml(meta.decisionAction || '等待更多证据')}</div>
          </div>
          <span class="chip ${toneByScore(meta.score)}">${escapeHtml(meta.ratingZh || meta.rating)}</span>
        </div>
        <div class="decision-plan">${escapeHtml(meta.tradePlan || meta.plain || '暂无交易计划')}</div>
      </div>
      <div class="plain-strip"><strong>一句话：</strong>${escapeHtml(meta.plain || '暂无白话结论')}<br><strong>摘要：</strong>${escapeHtml(meta.summary || '暂无摘要')}</div>
    </section>
    <section class="pipeline">
      ${pipeline.map((n, i) => `<button class="node ${state.activeSection === n[0] ? 'active' : ''}" data-section="${n[0]}">
        <div class="node-num">第 ${i + 1} 步</div>
        <div class="node-title">${n[1]}</div>
        <div class="node-sub">${escapeHtml(nodeText(n[0]))}</div>
      </button>`).join('')}
    </section>
    <section class="content-grid">
      <article class="panel">
        <div class="panel-head">
          <div class="panel-title">当前环节解释</div>
          <div class="tabs">${sectionTabs.map(t => `<button class="tab ${state.activeSection === t[0] ? 'active' : ''}" data-section="${t[0]}">${t[1]}</button>`).join('')}</div>
        </div>
        <div class="markdown"><div class="plain-strip"><strong>你应该怎么看：</strong>${escapeHtml(stageExplain(state.activeSection))}</div>${markdown(currentText)}</div>
      </article>
      <aside class="side-stack">
        <div class="stat-card">
          <h3>AI 决策摘要</h3>
          <div class="kv">
            <div><span>股票</span><strong>${escapeHtml(meta.ticker)}</strong></div>
            <div><span>日期</span><strong>${escapeHtml(meta.date)}</strong></div>
            <div><span>行动</span><strong>${escapeHtml(meta.decisionAction || '-')}</strong></div>
            <div><span>机会分</span><strong>${escapeHtml(meta.score || 0)} / 100</strong></div>
            <div><span>风险等级</span><strong>${escapeHtml(meta.risk || '-')}</strong></div>
            <div><span>风险收益</span><strong>${escapeHtml(meta.riskReward || '-')}</strong></div>
            <div><span>最终判断</span><strong>${escapeHtml(meta.ratingZh || meta.rating)}</strong></div>
            <div><span>交易员动作</span><strong>${escapeHtml(meta.traderActionZh || meta.traderAction || '-')}</strong></div>
            <div><span>建议入场</span><strong>${escapeHtml(meta.entry || '-')}</strong></div>
            <div><span>止损</span><strong>${escapeHtml(meta.stop || '-')}</strong></div>
            <div><span>目标</span><strong>${escapeHtml(meta.target || '-')}</strong></div>
          </div>
        </div>
        <div class="stat-card">
          <h3>仓位参考</h3>
          ${plan ? `<div class="kv">
            <div><span>示例资金</span><strong>${money(plan.capital)}</strong></div>
            <div><span>单笔最大亏损</span><strong>${plan.riskPct}% / ${money(plan.maxLoss)}</strong></div>
            <div><span>参考股数</span><strong>${money(plan.shares)}</strong></div>
            <div><span>占用资金</span><strong>${money(plan.cost)}</strong></div>
            <div><span>触发止损亏损</span><strong>${money(plan.loss)}</strong></div>
          </div><button class="primary" id="paperBuyFromPlan">按建议加入虚拟持仓</button>` : `<p class="card-summary">缺少明确入场价或止损价，暂时不能计算仓位。跑完整模式或查看交易员原文可能会更完整。</p>`}
        </div>
        <div class="stat-card">
          <h3>交易前检查</h3>
          <p class="card-summary">不要只看买卖评级。真正下单前至少确认：价格是否到入场条件、止损亏损是否能承受、风险收益比是否大于你的最低标准、仓位是否不会影响整体账户。</p>
        </div>
      </aside>
    </section>
  `;
  document.querySelectorAll('[data-section]').forEach(btn => btn.addEventListener('click', () => {
    state.activeSection = btn.dataset.section;
    renderDetail();
  }));
  const paperBtn = document.getElementById('paperBuyFromPlan');
  if (paperBtn) paperBtn.addEventListener('click', () => paperBuyFromCurrent(plan));
}
async function loadPaper(refresh) {
  state.paper = await api('/api/paper' + (refresh ? '?refresh=1' : ''));
  renderPaper();
  return state.paper;
}
function pnlTone(value) {
  const v = Number(value) || 0;
  if (v > 0) return 'good';
  if (v < 0) return 'warn';
  return '';
}
function pieSlices(items, totalCash) {
  const total = items.reduce((s, i) => s + i.value, 0) + (totalCash || 0);
  if (total <= 0) return '<circle cx="80" cy="80" r="70" fill="rgba(255,255,255,.05)" stroke="rgba(255,255,255,.1)"/>';
  const palette = ['#d6ff52','#7cd6ff','#ffb86b','#ff7c9c','#b486ff','#5cf7c0','#f7d35c','#9aa0ad'];
  let acc = 0;
  const cx = 80, cy = 80, r = 70;
  const segments = [...items.map((it, i) => ({...it, color: palette[i % palette.length]})), {label: '现金', value: totalCash || 0, color: 'rgba(255,255,255,.18)'}];
  return segments.filter(s => s.value > 0).map(s => {
    const start = (acc / total) * Math.PI * 2;
    acc += s.value;
    const end = (acc / total) * Math.PI * 2;
    const large = end - start > Math.PI ? 1 : 0;
    const x1 = cx + r * Math.sin(start), y1 = cy - r * Math.cos(start);
    const x2 = cx + r * Math.sin(end), y2 = cy - r * Math.cos(end);
    return `<path d="M${cx},${cy} L${x1.toFixed(2)},${y1.toFixed(2)} A${r},${r} 0 ${large} 1 ${x2.toFixed(2)},${y2.toFixed(2)} Z" fill="${s.color}" opacity=".9"></path>`;
  }).join('');
}
function pieLegend(items, totalCash) {
  const palette = ['#d6ff52','#7cd6ff','#ffb86b','#ff7c9c','#b486ff','#5cf7c0','#f7d35c','#9aa0ad'];
  const total = items.reduce((s, i) => s + i.value, 0) + (totalCash || 0);
  return [...items.map((it, i) => ({...it, color: palette[i % palette.length]})), {label: '现金', value: totalCash || 0, color: 'rgba(255,255,255,.4)'}].filter(s => s.value > 0).map(s => `
    <div class="legend-row"><span class="legend-dot" style="background:${s.color}"></span><strong>${escapeHtml(s.label)}</strong><span>${total ? (s.value/total*100).toFixed(1) : 0}% · ${money2(s.value)}</span></div>
  `).join('');
}
function renderPaper() {
  const paper = state.paper || {initialCapital: 0, cash: 0, invested: 0, marketValue: 0, equity: 0, realizedPnl: 0, unrealizedPnl: 0, positions: [], trades: [], auto: {}, autoEvents: []};
  const params = state.planParams;
  const plan = state.plan;
  const plannedCapital = plan ? Number(plan.capital || 0) : Number(params.capital || 0);
  const accountCapital = Number(paper.initialCapital || plannedCapital || paper.equity || 0);
  const configured = Number(paper.invested || 0);
  const priceStatus = paper.priceStatus || {updated: 0, total: 0, at: ''};
  const auto = paper.auto || {};
  const autoEvents = paper.autoEvents || [];
  const equity = Number(paper.equity || 0);
  const totalPnl = equity - accountCapital;
  const totalReturnPct = accountCapital ? (totalPnl / accountCapital * 100) : 0;
  const realizedPnl = Number(paper.realizedPnl || 0);
  const unrealizedPnl = Number(paper.unrealizedPnl || 0);
  const driver = Math.abs(unrealizedPnl) >= Math.abs(realizedPnl) ? '当前持仓浮动盈亏' : '已卖出交易实现盈亏';
  const pnlSentence = totalPnl > 0
    ? `目前整体盈利 ${money2(totalPnl)}，主要变化来自${driver}。`
    : totalPnl < 0
      ? `目前整体亏损 ${money2(Math.abs(totalPnl))}，主要变化来自${driver}。`
      : '目前整体盈亏基本持平，继续观察价格刷新和后续交易。';
  const sliceItems = paper.positions.map(p => ({label: p.ticker, value: Number(p.marketValue || (p.qty * p.entryPrice))}));
  document.getElementById('app').className = 'paper-page';
  document.getElementById('app').innerHTML = `
    <section class="hero">
      <div class="paper-overview">
        <div class="pnl-lead">
          <div class="pnl-label">账户总盈亏</div>
          <div class="pnl-value ${pnlTone(totalPnl)}">${signedMoney(totalPnl)}</div>
          <div class="pnl-rate ${pnlTone(totalPnl)}">${totalReturnPct >= 0 ? '+' : ''}${totalReturnPct.toFixed(2)}%</div>
          <div class="pnl-status">${pnlSentence}</div>
        </div>
        <div>
          <div class="hero-kicker">PAPER TRADING · 虚拟盘账户总览</div>
          <div class="hero-row">
            <h2>虚拟盘</h2>
            <div class="paper-metrics">
              <div class="metric"><small>账户权益</small><strong>${money2(equity)}</strong></div>
              <div class="metric"><small>初始本金</small><strong>${money2(accountCapital)}</strong></div>
              <div class="metric"><small>剩余现金</small><strong>${money2(paper.cash)}</strong></div>
              <div class="metric"><small>持仓市值</small><strong>${money2(paper.marketValue)}</strong></div>
            </div>
          </div>
          <div class="paper-explain">
            <div class="explain-card"><span>已实现盈亏</span><strong class="${pnlTone(realizedPnl)}">${signedMoney(realizedPnl)}</strong></div>
            <div class="explain-card"><span>持仓浮动盈亏</span><strong class="${pnlTone(unrealizedPnl)}">${signedMoney(unrealizedPnl)}</strong></div>
            <div class="explain-card"><span>AI 当前配置</span><strong>${money2(configured)}</strong></div>
          </div>
        </div>
      </div>
      <div class="plain-strip">怎么算：账户总盈亏 = 当前账户权益 ${money2(equity)} - 初始本金 ${money2(accountCapital)}。账户权益 = 剩余现金 + 当前持仓市值。${priceStatus.at ? '最近刷新：' + escapeHtml(priceStatus.at) + '。' : ''}</div>
    </section>

    <section class="paper-layout">
      <article class="panel">
        <div class="panel-head"><div class="panel-title">告诉 AI 你的边界</div><span class="chip">其余参数由 AI 自动决定</span></div>
        <div class="panel-body paper-form">
          <div class="paper-inputs">
            <label class="field"><span>我有多少钱（计划总资金）</span><input id="planCapital" value="${params.capital}"></label>
            <label class="field"><span>最大可承受亏损</span><input id="planMaxLoss" value="${params.maxLoss}"></label>
          </div>
          <div class="paper-capital-note">当前虚拟盘按 ${money2(accountCapital)} 作为资金基准；重新生成并执行方案后，会更新为你填写的新总资金。</div>
          <p class="paper-help">输入你的资金边界后，AI 会按机会分、风险上限、现金保留比例自动计算买几只、每只买多少、止损时最坏亏多少。</p>
          <div class="paper-actions">
            <button class="primary" id="planBuild">生成配置方案</button>
            <button class="pill-btn" id="paperRefresh">刷新行情</button>
          </div>
          <div class="price-status">行情状态：已取到 ${priceStatus.updated || 0}/${priceStatus.total || 0} 个持仓报价${priceStatus.at ? ' · 页面计算时间 ' + escapeHtml(priceStatus.at) : ''}。如果市场休市或 Yahoo 返回延迟价，数值可能不会变化。</div>
          ${plan ? renderPlanResult(plan) : '<div class="plan-empty">还没有配置方案。先确保左侧已经有几只股票的 AI 报告，再点击“生成配置方案”。</div>'}
        </div>
      </article>

      <aside class="side-stack">
        <div class="stat-card">
          <h3>资金分布</h3>
          <div style="display:flex; gap:14px; align-items:center; flex-wrap:wrap">
            <svg width="160" height="160" viewBox="0 0 160 160">${pieSlices(sliceItems, paper.cash)}</svg>
            <div class="legend-list" style="flex:1; min-width:160px">${pieLegend(sliceItems, paper.cash) || '<p class="card-summary">暂无持仓</p>'}</div>
          </div>
        </div>
        <div class="stat-card">
          <h3>使用提示</h3>
          <p class="card-summary">先生成配置方案，再确认是否执行到虚拟盘。现价默认通过 yfinance 获取，A 股有延迟，可以在持仓卡片里覆盖现价。</p>
        </div>
        <div class="stat-card">
          <h3>AI 自动虚拟交易</h3>
          <div class="auto-panel">
            <div class="auto-row">
              <label><input type="checkbox" id="autoEnabled" ${auto.enabled ? 'checked' : ''}> 开启自动巡检</label>
              <span class="chip ${auto.enabled ? 'good' : ''}">${auto.enabled ? '运行中' : '未开启'}</span>
            </div>
            <div class="auto-row">
              <label><input type="checkbox" id="autoSell" ${auto.autoSell !== false ? 'checked' : ''}> 自动止损/止盈</label>
              <label><input type="checkbox" id="autoBuy" ${auto.autoBuy !== false ? 'checked' : ''}> 自动补入新机会</label>
            </div>
            <label class="field"><span>自动补仓亏损上限（%）</span><input id="autoMaxLossPct" value="${escapeHtml(auto.maxLossPct || 8)}"></label>
            <div class="paper-actions">
              <button class="primary" id="autoRun">AI 巡检一次</button>
              <button class="pill-btn" id="autoSave">保存设置</button>
            </div>
            <p class="paper-note">开启后页面每 60 秒自动巡检一次：触发止损全卖，触达目标价先卖一半，现金充足时根据最新报告补入新机会。</p>
          </div>
        </div>
        <div class="stat-card">
          <h3>AI 交易事件</h3>
          <div class="auto-events">${autoEvents.map(e => `
            <div class="auto-event"><strong>${escapeHtml(e.at || '')}</strong>${escapeHtml(e.text || '')}</div>
          `).join('') || '<p class="card-summary">暂无自动交易事件。</p>'}</div>
        </div>
      </aside>
    </section>

    <section class="paper-layout paper-monitor">
      <article class="panel">
        <div class="panel-head"><div class="panel-title">虚拟持仓监控</div><span class="chip">共 ${paper.positions.length} 笔</span></div>
        <div class="panel-body position-grid">${paper.positions.map(p => {
          const cur = p.currentPrice;
          const pnlPct = Number(p.unrealizedPct || 0);
          const entry = Number(p.entryPrice || 0);
          const qty = Number(p.qty || 0);
          const investedCost = entry * qty;
          const priceMovePct = cur != null && entry ? ((Number(cur) - entry) / entry * 100) : 0;
          const stopGap = cur != null && p.stop ? ((Number(cur) - Number(p.stop)) / Number(cur) * 100) : null;
          const targetGap = cur != null && p.target ? ((Number(p.target) - Number(cur)) / Number(cur) * 100) : null;
          const changeText = cur == null
            ? '这只股票还没有取到现价，暂时无法判断最新变化。'
            : `${p.ticker} 当前${Number(p.unrealizedPnl || 0) >= 0 ? '盈利' : '亏损'} ${money2(Math.abs(Number(p.unrealizedPnl || 0)))}，买入后价格变化 ${priceMovePct >= 0 ? '+' : ''}${priceMovePct.toFixed(2)}%。${stopGap != null ? ' 距离止损约 ' + stopGap.toFixed(2) + '%。' : ''}${targetGap != null ? ' 距离目标约 ' + targetGap.toFixed(2) + '%。' : ''}`;
          return `
          <div class="position-card">
            <div class="position-head">
              <div>
                <div class="position-symbol">${escapeHtml(p.ticker)}</div>
                <div class="date">${escapeHtml(p.entryDate || '')} · ${escapeHtml(p.priceSource || '无报价')}${p.marketState ? ' · ' + escapeHtml(p.marketState) : ''}${p.priceAt ? ' · 拉取 ' + escapeHtml(p.priceAt) : ''}</div>
              </div>
              <div class="position-pnl ${pnlTone(p.unrealizedPnl)}">${signedMoney(p.unrealizedPnl)}<small>当前盈亏 · ${pnlPct >= 0 ? '+' : ''}${pnlPct.toFixed(2)}%</small></div>
            </div>
            <div class="position-change">${escapeHtml(changeText)}</div>
            <div class="position-metrics">
              <div class="position-metric"><span>数量</span><strong>${money2(p.qty)}</strong></div>
              <div class="position-metric"><span>投入本金</span><strong>${money2(investedCost)}</strong></div>
              <div class="position-metric"><span>现价</span><strong class="${cur != null ? '' : 'warn'}">${cur != null ? money2(cur) : '未取到'}</strong></div>
              <div class="position-metric"><span>止损</span><strong>${money2(p.stop)}</strong></div>
              <div class="position-metric"><span>目标</span><strong>${money2(p.target)}</strong></div>
              <div class="position-metric"><span>市值</span><strong>${money2(p.marketValue)}</strong></div>
            </div>
            ${p.alert ? `<div class="allocation-note" style="margin-top:12px">${escapeHtml(p.alert)}</div>` : ''}
            <p class="paper-note">${escapeHtml(p.note || '')}</p>
            <div class="position-trade">
              <label class="field"><span>卖出数量</span><input id="sellQty-${p.id}" value="${escapeHtml(p.qty)}"></label>
              <label class="field"><span>卖出价格</span><input id="sellPrice-${p.id}" value="${cur != null ? cur : (p.target || p.entryPrice)}"></label>
              <label class="field"><span>覆盖现价</span><input id="manualPrice-${p.id}" placeholder="可选"></label>
            </div>
            <div class="position-actions">
              <button class="primary paper-sell" data-id="${p.id}">模拟卖出</button>
              <button class="pill-btn paper-set-price" data-ticker="${escapeHtml(p.ticker)}" data-id="${p.id}">提交手动价</button>
            </div>
          </div>`;
        }).join('') || '<div class="plan-empty">还没有虚拟持仓。生成方案后点击“一键执行到虚拟盘”。</div>'}</div>
      </article>
      <aside class="side-stack">
        <div class="stat-card">
          <h3>交易记录</h3>
          <div class="rank-list">${paper.trades.slice(0, 14).map(t => `
            <div class="trade-card">
              <div class="rank-top"><strong>${escapeHtml(t.side)} ${escapeHtml(t.ticker)}</strong><span class="chip ${t.side === 'SELL' ? 'warn' : 'good'}">${money2(t.amount)}</span></div>
              <div class="trade-line">
                <span class="chip">数量 ${money2(t.qty)}</span>
                <span class="chip">价格 ${money2(t.price)}</span>
                ${t.realizedPnl != null ? `<span class="chip ${pnlTone(t.realizedPnl)}">实现 ${money2(t.realizedPnl)}</span>` : ''}
                ${t.source === 'auto' ? '<span class="chip">AI 配置</span>' : ''}
                ${t.source === 'ai_auto' ? '<span class="chip good">AI 自动</span>' : ''}
              </div>
              ${t.reason ? `<p class="paper-note">${escapeHtml(t.reason)}</p>` : ''}
              <div class="date">${escapeHtml(t.createdAt || '')}</div>
            </div>`).join('') || '<p class="card-summary">暂无交易记录。</p>'}</div>
        </div>
      </aside>
    </section>
  `;
  document.getElementById('planBuild').addEventListener('click', buildPlan);
  document.getElementById('paperRefresh').addEventListener('click', () => loadPaper(true).then(paper => {
    const status = paper.priceStatus || {};
    showToast(`行情刷新：${status.updated || 0}/${status.total || 0}`);
  }));
  const exec = document.getElementById('planExecute');
  if (exec) exec.addEventListener('click', executePlan);
  const reset = document.getElementById('planReset');
  if (reset) reset.addEventListener('click', () => { state.plan = null; renderPaper(); });
  document.getElementById('autoRun')?.addEventListener('click', () => runPaperAuto(true));
  document.getElementById('autoSave')?.addEventListener('click', () => savePaperAutoSettings());
  ['autoEnabled','autoSell','autoBuy'].forEach(id => document.getElementById(id)?.addEventListener('change', savePaperAutoSettings));
  document.querySelectorAll('.paper-sell').forEach(btn => btn.addEventListener('click', () => manualPaperSell(btn.dataset.id)));
  document.querySelectorAll('.paper-set-price').forEach(btn => btn.addEventListener('click', () => manualPriceOverride(btn.dataset.ticker, btn.dataset.id)));
  syncPaperAutoTimer();
}
function paperAutoPayload(extra = {}) {
  return {
    enabled: !!document.getElementById('autoEnabled')?.checked,
    autoSell: !!document.getElementById('autoSell')?.checked,
    autoBuy: !!document.getElementById('autoBuy')?.checked,
    maxLossPct: Number(document.getElementById('autoMaxLossPct')?.value) || 8,
    ...extra
  };
}
async function savePaperAutoSettings() {
  try {
    state.paper = await api('/api/paper/auto', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(paperAutoPayload({action: 'settings'}))});
    showToast('自动交易设置已保存');
    renderPaper();
  } catch (err) {
    alert(err.message);
  }
}
async function runPaperAuto(manualRun = false) {
  if (state.paperAutoBusy) return;
  state.paperAutoBusy = true;
  try {
    state.paper = await api('/api/paper/auto', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(paperAutoPayload({manualRun}))});
    showToast(manualRun ? 'AI 巡检完成' : '自动巡检完成');
    renderPaper();
  } catch (err) {
    if (manualRun) alert(err.message);
  } finally {
    state.paperAutoBusy = false;
  }
}
function syncPaperAutoTimer() {
  clearInterval(state.paperTimer);
  state.paperTimer = null;
  if (state.activeView !== 'paper' || !state.paper?.auto?.enabled) return;
  state.paperTimer = setInterval(() => {
    if (state.activeView === 'paper') runPaperAuto(false);
  }, 60000);
}
function renderPlanResult(plan) {
  if (!plan.picks || !plan.picks.length) {
    return `<div class="plan-empty">没有满足条件的标的。${plan.warnings && plan.warnings.length ? '原因：' + escapeHtml(plan.warnings.join('；')) : ''}</div>`;
  }
  const autoBlock = plan.autoNotes && plan.autoNotes.length ? `
    <div class="allocation-note"><strong>AI 自动决策：</strong>${plan.autoNotes.map(escapeHtml).join('；')}</div>
  ` : '';
  return `
    <div class="plan-result">
      ${autoBlock}
      <div class="plan-stats">
        <div class="plan-stat"><span>候选股</span><strong>${plan.candidatesCount}</strong></div>
        <div class="plan-stat"><span>实际买入</span><strong>${plan.picks.length} 只</strong></div>
        <div class="plan-stat"><span>占用资金</span><strong>${money2(plan.totalCost)}</strong></div>
        <div class="plan-stat"><span>剩余现金</span><strong>${money2(plan.cashAfter)}</strong></div>
        <div class="plan-stat"><span>最坏累计亏损</span><strong class="warn">${money2(plan.picks.reduce((s,p)=>s+(Number(p.maxLoss)||0),0))}</strong></div>
        <div class="plan-stat"><span>你的亏损上限</span><strong>${money2(plan.maxLoss)}</strong></div>
      </div>
      <div class="pick-grid">${plan.picks.map(p => `
        <div class="pick-card">
          <div class="pick-head">
            <div class="pick-title"><strong>${escapeHtml(p.ticker)}</strong><span>机会分 ${escapeHtml(p.score)} · ${escapeHtml(p.decisionAction || '-')}</span></div>
            <div class="pick-cost">${money2(p.cost)}<small>仓位 ${p.weight}%</small></div>
          </div>
          <div class="pick-metrics">
            <div class="pick-metric"><span>买入</span><strong>${money2(p.shares)} 股 @ ${money2(p.entry)}</strong></div>
            <div class="pick-metric"><span>止损</span><strong>${money2(p.stop)}</strong></div>
            <div class="pick-metric"><span>目标</span><strong>${money2(p.target)}</strong></div>
            <div class="pick-metric"><span>盈亏比</span><strong>${escapeHtml(p.riskReward || '-')}</strong></div>
            <div class="pick-metric"><span>最大亏损</span><strong class="warn">${money2(p.maxLoss)} · ${p.lossPct}%</strong></div>
            ${p.capped ? `<div class="pick-metric"><span>限制</span><strong>${escapeHtml(p.capped)}</strong></div>` : ''}
          </div>
          <p class="paper-note">${escapeHtml(p.rationale || '')}</p>
        </div>`).join('')}</div>
      ${plan.warnings && plan.warnings.length ? `<p class="paper-note">说明：${escapeHtml(plan.warnings.join('；'))}</p>` : ''}
      <div class="paper-actions">
        <label style="display:flex; align-items:center; gap:6px"><input type="checkbox" id="planResetCash" checked> 执行前重置虚拟盘</label>
        <button class="primary" id="planExecute">一键执行到虚拟盘</button>
        <button class="pill-btn" id="planReset">放弃方案</button>
      </div>
    </div>
  `;
}
async function buildPlan() {
  const params = {
    capital: Number(document.getElementById('planCapital').value) || 0,
    maxLoss: Number(document.getElementById('planMaxLoss').value) || 0,
    auto: true,
  };
  state.planParams = { capital: params.capital, maxLoss: params.maxLoss };
  try {
    state.plan = await api('/api/paper/plan', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(params)});
    showToast('方案已生成');
  } catch (err) {
    alert(err.message);
  }
  renderPaper();
}
async function executePlan() {
  if (!state.plan) return;
  const resetCash = document.getElementById('planResetCash').checked;
  try {
    state.paper = await api('/api/paper/execute', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({plan: state.plan, resetCash})});
    state.plan = null;
    showToast('已写入虚拟盘');
    await loadPaper(true);
  } catch (err) {
    alert(err.message);
  }
}
async function manualPaperSell(positionId) {
  const payload = {
    positionId,
    qty: document.getElementById('sellQty-' + positionId).value,
    price: document.getElementById('sellPrice-' + positionId).value
  };
  try {
    state.paper = await api('/api/paper/sell', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)});
    showToast('模拟卖出成功');
    renderPaper();
  } catch (err) {
    alert(err.message);
  }
}
async function manualPriceOverride(ticker, positionId) {
  const value = document.getElementById('manualPrice-' + positionId).value;
  if (!value) { showToast('请输入价格'); return; }
  try {
    state.paper = await api('/api/paper/manual_price', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ticker, price: value})});
    showToast('已使用手动价');
    renderPaper();
  } catch (err) {
    alert(err.message);
  }
}
function renderTask() {
  const box = document.getElementById('taskPanel');
  const snapshot = state.taskQueue;
  if (!snapshot || (!snapshot.running && !snapshot.queued.length && !snapshot.recent.length)) {
    box.innerHTML = '';
    return;
  }
  const running = snapshot.running;
  const queued = snapshot.queued || [];
  const recent = (snapshot.recent || []).filter(t => t.status === 'done' || t.status === 'error').slice(0, 6);
  const statusText = {running: '运行中', queued: '排队中', done: '已完成', error: '失败'};
  const taskItem = (task, extra = '') => `
    <div class="task-item ${escapeHtml(task.status || '')}">
      <div class="task-row">
        <div>
          <div class="task-title">${escapeHtml(task.ticker)} <span class="date">${escapeHtml(task.date || '')}</span></div>
          <div class="task-status">${escapeHtml(task.stage || statusText[task.status] || '处理中')}${extra}</div>
        </div>
        <span class="chip ${task.status === 'error' ? 'warn' : task.status === 'done' ? 'good' : ''}">${escapeHtml(statusText[task.status] || task.status || '')}</span>
      </div>
      ${task.status === 'running' ? '<div class="taskline"><span></span></div>' : ''}
      ${(task.events || []).length ? `<div class="events">${(task.events || []).slice(-3).map(e => `<div class="event">${escapeHtml(e)}</div>`).join('')}</div>` : ''}
      ${task.error ? `<p class="card-summary">${escapeHtml(task.error || '')}</p>` : ''}
    </div>`;
  box.innerHTML = `
    <section class="task">
      <div class="task-head">
        <div>
          <h3>股票分析队列</h3>
          <div class="task-meta">${running ? '正在分析 ' + escapeHtml(running.ticker) : '当前没有运行中的任务'} · 等待 ${queued.length} 个 · 总计 ${snapshot.total || 0} 个</div>
        </div>
        <span class="chip">FIFO 顺序执行</span>
      </div>
      ${running ? taskItem(running) : ''}
      ${queued.length ? `<div class="task-list">${queued.map(t => taskItem(t, ` · 前面还有 ${Math.max((t.queuePosition || 1) - 1, 0)} 个`)).join('')}</div>` : ''}
      ${recent.length ? `<div class="task-list">${recent.map(t => taskItem(t)).join('')}</div>` : ''}
    </section>
  `;
}
async function refreshTasks() {
  const snapshot = await api('/api/tasks');
  state.taskQueue = snapshot;
  renderTask();
  for (const task of snapshot.recent || []) {
    if ((task.status === 'done' || task.status === 'error') && !state.completedTaskIds.has(task.id)) {
      state.completedTaskIds.add(task.id);
      if (task.status === 'done') {
        await loadReports(true);
        showToast(`${task.ticker} 分析完成`);
        if (task.reportId) await selectReport(task.reportId);
      } else {
        showToast(`${task.ticker} 分析失败`);
      }
    }
  }
  if (!snapshot.running && !(snapshot.queued || []).length) clearInterval(state.timer);
}
function ensureTaskPolling() {
  clearInterval(state.timer);
  state.timer = setInterval(() => refreshTasks().catch(() => {}), 2500);
}
async function startRun() {
  const btn = document.getElementById('runBtn');
  btn.disabled = true;
  try {
    const payload = {
      ticker: document.getElementById('runTicker').value,
      date: document.getElementById('runDate').value,
      model: document.getElementById('runModel').value,
      mode: document.getElementById('runMode').value,
    };
    const task = await api('/api/run', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload),
    });
    document.getElementById('runTicker').select();
    showToast(`${task.ticker} 已加入队列`);
    await refreshTasks();
    ensureTaskPolling();
  } catch (err) {
    showToast('启动失败');
    alert(err.message);
  } finally {
    btn.disabled = false;
  }
}
document.getElementById('runDate').value = new Date().toISOString().slice(0, 10);
document.getElementById('search').addEventListener('input', renderList);
document.getElementById('refresh').addEventListener('click', () => loadReports(true).then(() => showToast('报告已刷新')));
document.getElementById('runBtn').addEventListener('click', startRun);
document.getElementById('runTicker').addEventListener('keydown', event => {
  if (event.key === 'Enter') startRun();
});
document.querySelectorAll('.view-tab').forEach(btn => btn.addEventListener('click', () => setView(btn.dataset.view)));
document.getElementById('copyPath').addEventListener('click', async () => {
  const meta = state.detail?.meta;
  if (!meta) return;
  await navigator.clipboard.writeText(meta.path);
  showToast('路径已复制');
});
loadReports().catch(err => renderEmpty('读取失败', err.message));
refreshTasks().then(() => {
  if (state.taskQueue && (state.taskQueue.running || (state.taskQueue.queued || []).length)) ensureTaskPolling();
}).catch(() => {});
</script>
</body>
</html>'''


class DashboardHandler(BaseHTTPRequestHandler):
    log_root = DEFAULT_LOG_ROOT

    def send_json(self, value, status=200):
        body = json.dumps(value, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_html(self):
        body = HTML.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/":
            self.send_html()
            return
        if parsed.path == "/api/health":
            self.send_json({"ok": True, "logRoot": str(self.log_root)})
            return
        if parsed.path == "/api/reports":
            self.send_json(latest_by_ticker(scan_reports(self.log_root)))
            return
        if parsed.path == "/api/radar":
            self.send_json(build_radar(self.log_root))
            return
        if parsed.path == "/api/portfolio":
            self.send_json(load_portfolio())
            return
        if parsed.path == "/api/paper":
            query = parse_qs(parsed.query)
            if (query.get("refresh") or [""])[0] == "1":
                refresh_paper_prices(force=True)
            self.send_json(enrich_paper(load_paper()))
            return
        if parsed.path == "/api/price":
            query = parse_qs(parsed.query)
            ticker = (query.get("ticker") or [""])[0]
            if not ticker:
                self.send_json({"error": "缺少 ticker 参数。"}, 400)
                return
            self.send_json(refresh_price(ticker, force=True) or {"error": "未取到价格"})
            return
        if parsed.path == "/api/task":
            task_id = (parse_qs(parsed.query).get("id") or [""])[0]
            with TASK_LOCK:
                task = TASKS.get(task_id)
                if task:
                    task = task.copy()
                    task["events"] = list(task.get("events", []))
                    if task["status"] == "queued" and task["id"] in TASK_QUEUE:
                        task["queuePosition"] = list(TASK_QUEUE).index(task["id"]) + 1
                    else:
                        task["queuePosition"] = 0
            if not task:
                self.send_json({"error": "任务不存在。"}, 404)
                return
            self.send_json(task)
            return
        if parsed.path == "/api/tasks":
            self.send_json(task_snapshot())
            return
        if parsed.path == "/api/report":
            query = parse_qs(parsed.query)
            report_id = (query.get("id") or [""])[0]
            try:
                path = decode_id(report_id).resolve()
                root = self.log_root.resolve()
                if root not in path.parents:
                    raise ValueError("report path is outside log root")
                self.send_json(build_detail(path))
            except Exception as exc:
                self.send_json({"error": str(exc)}, 400)
            return
        self.send_error(404)

    def do_POST(self):
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8") if length else "{}"
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            self.send_json({"error": "请求 JSON 格式错误。"}, 400)
            return
        if parsed.path == "/api/run":
            try:
                task = start_task(payload, self.log_root)
                self.send_json(task)
            except Exception as exc:
                self.send_json({"error": str(exc)}, 400)
            return
        if parsed.path == "/api/portfolio/add":
            try:
                position = add_to_portfolio(payload.get("reportId", ""), self.log_root)
                self.send_json(position)
            except Exception as exc:
                self.send_json({"error": str(exc)}, 400)
            return
        if parsed.path == "/api/paper/buy":
            try:
                self.send_json(paper_buy(payload))
            except Exception as exc:
                self.send_json({"error": str(exc)}, 400)
            return
        if parsed.path == "/api/paper/sell":
            try:
                self.send_json(paper_sell(payload))
            except Exception as exc:
                self.send_json({"error": str(exc)}, 400)
            return
        if parsed.path == "/api/paper/plan":
            try:
                self.send_json(build_allocation(payload, self.log_root))
            except Exception as exc:
                self.send_json({"error": str(exc)}, 400)
            return
        if parsed.path == "/api/paper/execute":
            try:
                self.send_json(paper_execute_plan(payload))
            except Exception as exc:
                self.send_json({"error": str(exc)}, 400)
            return
        if parsed.path == "/api/paper/auto":
            try:
                self.send_json(paper_auto_run(payload, self.log_root))
            except Exception as exc:
                self.send_json({"error": str(exc)}, 400)
            return
        if parsed.path == "/api/paper/refresh":
            try:
                refresh_paper_prices(force=True)
                self.send_json(enrich_paper(load_paper()))
            except Exception as exc:
                self.send_json({"error": str(exc)}, 400)
            return
        if parsed.path == "/api/paper/manual_price":
            try:
                ticker = payload.get("ticker") or ""
                set_manual_price(ticker, payload.get("price"))
                self.send_json(enrich_paper(load_paper()))
            except Exception as exc:
                self.send_json({"error": str(exc)}, 400)
            return
        self.send_error(404)

    def log_message(self, format, *args):
        return


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--log-root", default=str(DEFAULT_LOG_ROOT))
    parser.add_argument("--no-open", action="store_true")
    args = parser.parse_args()
    DashboardHandler.log_root = Path(args.log_root).expanduser()
    server = ThreadingHTTPServer((args.host, args.port), DashboardHandler)
    url = f"http://{args.host}:{args.port}"
    print(f"TradingAgents dashboard: {url}")
    print(f"Log root: {DashboardHandler.log_root}")
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
