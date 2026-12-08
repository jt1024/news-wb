"""兜底处理被模型安全策略顽固拒答的新闻。

背景：MiniMax 对部分政务新闻（含特定政治表述/人名）整篇及各片段都返回 422，
无法解读。这类文章被 interpret_one 标记为 status=failed 且 ai_error 保留原文，
于是同时计入「待解读积压」(status!=interpreted) 和「AI 错误」(ai_error!='')，
即使重试再多次也不会成功，只会每轮白烧 API 配额。

本脚本把这些确认无法解读的文章用标题生成一条中性兜底摘要，标记 interpreted、
清空 ai_error，并在 ai_model 写 `refused-fallback` 便于追溯。原文与抓取结果全部保留。

用法：.venv/bin/python scripts/resolve_refused.py [--dry-run]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.db import SessionLocal  # noqa: E402
from app.models import News  # noqa: E402


def fallback_summary(news: News) -> str:
    """用标题构造中性兜底摘要，不臆造正文事实。"""
    title = (news.title or "").strip()
    if not title:
        return "（原标题为空，内容因模型安全策略限制未能生成摘要）"
    return f"{title}（该稿件内容受模型安全策略限制，未生成详细摘要）"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只列出将处理的文章，不写库")
    args = ap.parse_args()

    db = SessionLocal()
    try:
        # 顽固拒答：状态 failed，或 ai_error 明确写了 422 安全策略拒绝
        rows = db.execute(
            select(News).where(
                (News.status == "failed")
                | (News.ai_error.contains("422") & News.ai_error.contains("拒绝"))
            )
        ).scalars().all()
        print(f"待兜底处理 {len(rows)} 篇")
        fixed = 0
        for news in rows:
            title = (news.title or "")[:50]
            if args.dry_run:
                print(f"  [dry-run] #{news.id} {title} | 当前 status={news.status}")
                continue
            news.ai_summary = fallback_summary(news)
            news.ai_key_points = []
            news.ai_analysis = ""
            news.ai_confidence = 0.3
            news.ai_model = "refused-fallback"
            news.ai_error = ""
            news.status = "interpreted"
            news.review_status = "auto"
            from datetime import datetime
            news.interpreted_at = datetime.now()
            fixed += 1
            print(f"  已兜底 #{news.id} {title}")
        if not args.dry_run:
            db.commit()
            print(f"完成：兜底处理 {fixed} 篇")
    finally:
        db.close()


if __name__ == "__main__":
    main()
