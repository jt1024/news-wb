"""修复乱码新闻数据：删除乱码记录并用修好的编码解析重新抓取。

背景：政务站常在 HTTP 头里不带 charset、只在 HTML 写 <meta charset=gb2312>，
解析器默认按 utf-8 解码导致中文全成乱码（源 512 云南元江整站 46 篇都是乱码）。
app/crawler/base.py 的 _detect_encoding 已修复编码探测，本脚本负责把历史脏数据清掉重抓。

用法：.venv/bin/python scripts/fix_mojibake.py [--dry-run]
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402

from app.db import SessionLocal  # noqa: E402
from app.models import News, Source  # noqa: E402

BAD = "�"  # Unicode 替换字符：解码失败留下的痕迹


def find_mojibake():
    """找出含乱码的新闻及其来源。"""
    db = SessionLocal()
    try:
        rows = db.execute(
            select(News.id, News.source_id, News.title, News.content_text)
            .where((News.title.contains(BAD)) | (News.content_text.contains(BAD)))
        ).all()
        return rows
    finally:
        db.close()


async def refetch_source(source_id: int) -> tuple[int, int]:
    """清掉该源的乱码记录后重新抓一遍。返回(删除数, 新增数)。"""
    from app.crawler.runner import fetch_source

    db = SessionLocal()
    try:
        source = db.get(Source, source_id)
        if source is None:
            return 0, 0
        dirty = db.execute(
            select(News).where(
                (News.source_id == source_id)
                & ((News.title.contains(BAD)) | (News.content_text.contains(BAD)))
            )
        ).scalars().all()
        urls = [n.url for n in dirty]
        for n in dirty:
            db.delete(n)
        db.commit()
        deleted = len(dirty)

        # 顺手清掉这批 url 的抑制记录，否则重抓会被「已抑制」直接跳过
        from app.dedup import url_hash
        from app.models import SkippedURL
        for u in urls:
            if not u:
                continue
            row = db.get(SkippedURL, url_hash(u))
            if row is not None:
                db.delete(row)
        db.commit()

        fl = await fetch_source(source, db, max_items=50)
        return deleted, fl.inserted
    finally:
        db.close()


def main():
    ap = argparse.ArgumentParser(description="修复乱码新闻数据")
    ap.add_argument("--dry-run", action="store_true", help="只报告不修改")
    args = ap.parse_args()

    rows = find_mojibake()
    if not rows:
        print("没有乱码数据需要修复")
        return 0

    by_source: dict[int, int] = {}
    for nid, sid, title, body in rows:
        by_source[sid] = by_source.get(sid, 0) + 1
    print(f"发现乱码记录 {len(rows)} 条，涉及 {len(by_source)} 个源：")
    db = SessionLocal()
    try:
        for sid, cnt in sorted(by_source.items(), key=lambda x: -x[1]):
            s = db.get(Source, sid)
            name = s.name if s else f"源#{sid}"
            print(f"  {sid:>3}  {cnt:>4} 条  {name}")
    finally:
        db.close()

    if args.dry_run:
        print("\n(dry-run，未做任何修改)")
        return 0

    total_del = total_new = 0
    for sid in sorted(by_source, key=lambda x: -by_source[x]):
        try:
            d, n = asyncio.run(refetch_source(sid))
            total_del += d
            total_new += n
            print(f"  源 {sid}: 删除乱码 {d} 条，重新抓取新增 {n} 条")
        except Exception as e:  # noqa: BLE001
            print(f"  源 {sid}: 失败 {type(e).__name__}: {str(e)[:100]}")

    print(f"\n合计：删除乱码 {total_del} 条，重新抓取新增 {total_new} 条")

    left = find_mojibake()
    print(f"剩余乱码记录: {len(left)} 条")
    return 0


if __name__ == "__main__":
    sys.exit(main())
