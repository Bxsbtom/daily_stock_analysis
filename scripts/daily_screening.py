#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""每日选股 + 策略跟踪（短线风格：趋势质量 + 放量突破）。

- 用项目自带选股引擎（src/services/screening）按两个策略筛候选池，
  纯因子评分，不调用 LLM，不消耗模型额度。
- 每日候选记录到 data/strategy_tracking.csv（由工作流提交回仓库持久化）。
- 跟踪历史候选在 1/3/5/10 个运行日后的涨跌与胜率，汇总推送 Telegram。
- 候选池仅供研究跟踪，不是荐股。
"""
from __future__ import annotations

import csv
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TRACKING_CSV = ROOT / "data" / "strategy_tracking.csv"
REPORTS_DIR = ROOT / "reports"
STRATEGIES = [
    ("momentum_quality", "趋势质量"),
    ("volume_breakout", "放量突破"),
]
MAX_OUTPUT = 5
HORIZONS = (1, 3, 5, 10)
FIELDS = ["date", "strategy", "code", "name", "rank", "score", "pick_price"]
BEIJING = timezone(timedelta(hours=8))


def beijing_today() -> date:
    return datetime.now(BEIJING).date()


def is_trading_day(today: date) -> bool:
    """用 exchange-calendars 判断 A 股交易日；不可用时退回工作日判断。"""
    try:
        import exchange_calendars as xcals

        cal = xcals.get_calendar("XSHG")
        return bool(cal.is_session(today.isoformat()))
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] trading calendar unavailable ({exc}); falling back to weekday check")
        return today.weekday() < 5


def load_tracking() -> list[dict]:
    if not TRACKING_CSV.exists():
        return []
    with TRACKING_CSV.open(newline="", encoding="utf-8") as fh:
        return [row for row in csv.DictReader(fh) if row.get("date")]


def save_tracking(rows: list[dict]) -> None:
    TRACKING_CSV.parent.mkdir(parents=True, exist_ok=True)
    rows = sorted(rows, key=lambda r: (r["date"], r["strategy"], int(r["rank"])))
    with TRACKING_CSV.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in FIELDS})


def run_screening() -> dict[str, list[dict]]:
    """运行两个策略，返回 {strategy: [pick dict, ...]}。"""
    os.environ.setdefault("SCREENING_ENABLED", "true")
    sys.path.insert(0, str(ROOT))
    from src.services.screening.pipeline import screen

    results: dict[str, list[dict]] = {}
    for strategy, _label in STRATEGIES:
        result = screen(strategy, market="cn", max_output=MAX_OUTPUT, use_llm=False)
        picks = []
        for pick in result.picks:
            picks.append(
                {
                    "rank": pick.rank,
                    "code": str(pick.code).zfill(6),
                    "name": pick.name,
                    "score": round(float(pick.final_score), 2),
                    "price": float(pick.price),
                    "change_pct": float(pick.change_pct),
                }
            )
        results[strategy] = picks
        print(
            f"[screen] {strategy}: snapshot={result.snapshot_count} "
            f"after_filter={result.after_filter_count} picks={len(picks)}"
        )
    return results


def current_prices() -> dict[str, float]:
    """全市场快照现价，用于计算历史候选涨跌。失败时返回空。"""
    try:
        sys.path.insert(0, str(ROOT))
        from src.services.screening.config import Config
        from src.services.screening.snapshot import fetch_snapshot_with_fallback

        config = Config.from_env()
        df = fetch_snapshot_with_fallback(
            config.snapshot_source_priority,
            required_columns=["code", "price"],
            fallback_snapshot_path=config.fallback_snapshot_path,
            fallback_max_age_hours=config.snapshot_fallback_max_age_hours,
            cache_ttl_seconds=config.snapshot_cache_ttl_seconds,
            market="cn",
        )
        prices: dict[str, float] = {}
        for code, price in zip(df["code"], df["price"]):
            try:
                prices[str(code).zfill(6)] = float(price)
            except (TypeError, ValueError):
                continue
        return prices
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] price snapshot failed; tracking returns unavailable: {exc}")
        return {}


def tracking_stats(rows: list[dict], prices: dict[str, float]) -> list[str]:
    """按运行日序号计算各策略在不同持有期的平均涨跌与胜率。"""
    dates = sorted({r["date"] for r in rows})
    if len(dates) < 2:
        return ["策略跟踪：样本积累中（需至少 2 个运行日）"]
    date_index = {d: i for i, d in enumerate(dates)}
    latest = len(dates) - 1
    lines = ["策略跟踪（选出后涨跌，候选池口径）:"]
    for strategy, label in STRATEGIES:
        parts = []
        for horizon in HORIZONS:
            returns = []
            for row in rows:
                if row["strategy"] != strategy:
                    continue
                if latest - date_index[row["date"]] != horizon:
                    continue
                price_now = prices.get(str(row["code"]).zfill(6))
                try:
                    pick_price = float(row["pick_price"])
                except (TypeError, ValueError):
                    continue
                if price_now and pick_price > 0:
                    returns.append((price_now / pick_price - 1) * 100)
            if returns:
                avg = sum(returns) / len(returns)
                win = sum(1 for r in returns if r > 0) / len(returns) * 100
                parts.append(f"{horizon}日 avg {avg:+.2f}% 胜率 {win:.0f}% (n={len(returns)})")
        lines.append(f"· {label}：" + ("；".join(parts) if parts else "样本积累中"))
    return lines


def build_message(today: date, results: dict[str, list[dict]], stats_lines: list[str]) -> str:
    lines = [f"📋 每日选股 · {today.isoformat()}（短线候选池）"]
    for strategy, label in STRATEGIES:
        lines.append("")
        lines.append(f"【{label}】")
        picks = results.get(strategy) or []
        if not picks:
            lines.append("今日无符合条件候选")
        for pick in picks:
            lines.append(
                f"{pick['rank']}. {pick['code']} {pick['name']} "
                f"现价 {pick['price']:.2f} ({pick['change_pct']:+.2f}%) 评分 {pick['score']:.1f}"
            )
    lines.append("")
    lines.extend(stats_lines)
    lines.append("")
    lines.append("候选池仅供研究跟踪，不是荐股；策略价值以跟踪胜率与平均涨跌为准。")
    return "\n".join(lines)


def send_telegram(text: str) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("[warn] Telegram not configured; skipping push")
        return False
    import requests

    ok = True
    for start in range(0, len(text), 4000):
        chunk = text[start : start + 4000]
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": chunk},
            timeout=30,
        )
        if not resp.ok:
            print(f"[error] Telegram push failed: {resp.status_code} {resp.text[:200]}")
            ok = False
    return ok


def main() -> int:
    today = beijing_today()
    force = os.environ.get("FORCE_RUN", "").lower() == "true"
    if not force and not is_trading_day(today):
        print(f"{today} not a trading day; skipping screening")
        return 0

    results = run_screening()

    rows = load_tracking()
    today_str = today.isoformat()
    # 同日重跑覆盖当日记录，避免重复样本
    rows = [r for r in rows if r["date"] != today_str]
    for strategy, _label in STRATEGIES:
        for pick in results.get(strategy) or []:
            rows.append(
                {
                    "date": today_str,
                    "strategy": strategy,
                    "code": pick["code"],
                    "name": pick["name"],
                    "rank": pick["rank"],
                    "score": pick["score"],
                    "pick_price": pick["price"],
                }
            )
    save_tracking(rows)

    prices = current_prices()
    # 今日候选现价优先用选股快照价，保证与记录一致
    for picks in results.values():
        for pick in picks:
            prices.setdefault(pick["code"], pick["price"])

    message = build_message(today, results, tracking_stats(rows, prices))
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report_path = REPORTS_DIR / f"screening-{today_str}.md"
    report_path.write_text(message + "\n", encoding="utf-8")
    print(message)
    sent = send_telegram(message)
    print(f"[done] telegram_sent={sent} report={report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
