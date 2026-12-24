"""命令行：python -m q_platform.sentiment news | themes | industry | report | study | outlook | fill

    python -m q_platform.sentiment news        # 快讯、人气榜、新闻联播（可以一天跑很多次）
    python -m q_platform.sentiment themes      # 题材成分快照（每天一次）
    python -m q_platform.sentiment industry    # 申万行业时点归属（偶尔更新）
    python -m q_platform.sentiment report      # 验证到期预测、生成日报 data/sentiment/<日期>.md
    python -m q_platform.sentiment study       # 历史检验
    python -m q_platform.sentiment outlook     # 明日参考：重算 2010 年以来每天的情绪各项（mood_days），并把相似日规则的历史成绩单重跑一遍
    python -m q_platform.sentiment fill        # 用 5 分钟线补算最近几天缺失的盘中走势（采集程序会自动补，一般不用手动跑）
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from q_platform.sentiment import daily, industry, outlook, store, study
from q_platform.sentiment import mood as moods
from q_platform.universe.pool import PoolData


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m q_platform.sentiment", description="市场情绪、热门题材与消息面（只做研究，不下单）")
    parser.add_argument("--db", default="data/sentiment.db")
    parser.add_argument("--clean", default="data/clean.db")
    parser.add_argument("--cache", default=None)
    parser.add_argument("--out", default="data/sentiment")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("news", "快讯、人气榜、新闻联播"), ("themes", "题材成分快照"), ("industry", "申万行业时点归属"), ("report", "日报")):
        sub.add_parser(name, help=text)
    sub.add_parser("study", help="历史检验").add_argument("--save-model", action="store_true")
    sub.add_parser("outlook", help="明日参考：重算历史情绪并重跑相似日规则的成绩单")
    watch = sub.add_parser("live", help="常驻采集快讯、公告和盘面（用 scripts/live.sh 启停）")
    watch.add_argument("--once", action="store_true", help="只跑一轮")
    fill = sub.add_parser("fill", help="用 5 分钟线补算最近几天缺失的盘中走势")
    fill.add_argument("--days", type=int, default=5, choices=range(1, 21), metavar="1~20")
    fill.add_argument("--workers", type=int, default=16)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.command == "live":
        from q_platform.sentiment import live

        live.run(args.db, args.clean, Path("data/live"), once=args.once, cache=args.cache)
        return 0
    conn = store.connect(args.db)
    if args.command == "fill":
        from q_platform.sentiment import intraday

        try:
            print("盘中走势补算：", intraday.fill(conn, args.clean, Path("data/live/quotes.json"), args.days, args.workers))
            return 0
        finally:
            conn.close()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    failed = 0
    try:
        if args.command in ("news", "themes", "industry"):
            from q_platform.data.transport import limited_http

            if args.command == "industry":
                print("申万行业归属：", industry.store(conn, *industry.download()))
                return 0
            with limited_http(120, timeout=(15, 60) if args.command == "themes" else (8, 25)):
                if args.command == "themes":
                    print("题材成分：", store.record_members(conn, store.fetch_members(), store.now().strftime("%Y-%m-%d"), industry.all_names(conn)))
                else:
                    import akshare as ak  # type: ignore

                    got = store.collect_news(conn, ak)
                    failed += sum(isinstance(v, str) for v in got.values())
                    print("快讯新增：", got)
                    names = store.stock_names(Path(args.clean).with_name("market.db"))
                    for label, job in (("人气榜", lambda: store.collect_hot(conn, names)), ("新闻联播", lambda: store.collect_cctv(conn, ak, store.recent_days(3)))):
                        try:
                            print(label + "：", job())
                        except Exception as exc:  # noqa: BLE001
                            failed += 1
                            print("{}失败：{}".format(label, str(exc)[:120]), file=sys.stderr)
            return 2 if failed else 0
        with PoolData(args.clean, cache_dir=args.cache) as data:
            if args.command == "study":
                r = study.run(data, industry.load(conn))
                if args.save_model:
                    study.save_model(r["weights"])
                text = study.report(r)
                (out / "study.md").write_text(text, encoding="utf-8")
                print(text)
                return 0
            if args.command == "outlook":
                panel = moods.load_panel(data)
                flags = moods.limit_flags(panel)
                mood = moods.mood(panel, flags)
                mood["intraday"] = moods.day_moves(panel, flags)
                saved, settled, report = outlook.save_mood(conn, mood), outlook.settle(conn), outlook.study(mood)
                (out / "outlook_study.json").write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
                print("情绪历史 {} 天（到 {}），对上 {} 条判断的答案".format(saved, report["as_of"], settled))
                for r in report["rows"]:
                    print("{segment}  {label}  {days} 天  次日中位数 {mean}  上涨的日子 {up}  t {t}  开盘到收盘 {open_mean}  t {open_t}".format(
                        **dict(r, mean=outlook.signed(r["mean"]), up="—" if r["up"] is None else "{:.0%}".format(r["up"]), t="—" if r["t"] is None else "{:.2f}".format(r["t"]),
                               open_mean=outlook.signed(r["open_mean"]), open_t="—" if r["open_t"] is None else "{:.2f}".format(r["open_t"]))))
                return 0
            store.reclassify(conn, industry.all_names(conn))
            checked = daily.verify(data, conn)
            result = daily.analyse(data, conn)
            outlook.save_mood(conn, result["mood"], tail=60)             # 明日参考用的情绪历史：每晚补上最近的日子，再给到期的判断对答案
            outlook.settle(conn)
            added = daily.freeze(conn, result)
            text = daily.render(result, conn)
            path = out / (result["day"] + ".md")
            path.write_text(text, encoding="utf-8")
            (out / "latest.md").write_text(text, encoding="utf-8")
            (out / "latest.json").write_text(json.dumps(daily.as_json(result, conn), ensure_ascii=False), encoding="utf-8")
            print("验证 {} 组到期预测，新增 {} 条预测 → {}".format(checked, added, path))
            return 0
    except daily.SentimentError as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
