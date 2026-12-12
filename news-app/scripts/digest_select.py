"""主题精选查询：日报流水线第一步。

从已解读新闻中按 主题 + 去重 + 层级配比 选出"当日值得精读"的文章清单，
输出 Markdown 报告并预估 AI 日报的 token 成本——先验证清单质量，再决定
是否接入 AI 日报（第二步）。

用法（cwd = news-app）：
  .venv/bin/python scripts/digest_select.py                       # 默认今天全部主题
  .venv/bin/python scripts/digest_select.py --days 3              # 近 3 天
  .venv/bin/python scripts/digest_select.py --tag 民生 --days 7   # 指定主题
  .venv/bin/python scripts/digest_select.py --build-prompt        # 额外输出日报 prompt 预览
"""
import argparse
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import News  # noqa: E402

# 与 app/ai/pipeline.py 的 ALLOWED_TAGS 一致
THEMES = ["经济", "金融", "科技", "产业", "农业", "乡村振兴", "民生", "教育",
          "医疗", "养老", "住房", "交通", "营商环境", "招采", "安全", "生态环保",
          "文旅", "体育", "就业", "人事", "党建", "法治", "基层治理", "外交", "其他"]

LEVELS = ["national", "province", "city", "district", "area"]
LEVEL_NAMES = {"national": "部委/中央", "province": "省级", "city": "地市",
               "district": "区县", "area": "园区/开发区"}
# 每主题每层级配额：部委优先（信号源头），区县保留名额（落地信号）
DEFAULT_QUOTA = {"national": 6, "province": 4, "city": 4, "district": 6, "area": 2}
# content_type 优先级：政策文件 > 解读 > 通知 > 招采 > 一般新闻
TYPE_WEIGHT = {"policy": 5, "interpretation": 4, "notice": 3, "procurement": 2, "news": 1}
# 日报输入每篇正文截断长度（字符）
BODY_TRUNC = 1200


def pick_articles(rows: list[News], quota: dict[str, int]) -> tuple[list[News], dict, dict]:
    """按层级配额选文；同层级内按 content_type 权重 > 置信度 > 时间排序。

    去重：title_hash / simhash_hex 完全相同的归为一簇，簇内保留优先级最高的一篇，
    其余计入扩散数（同簇文章数-1）。
    返回 (选中列表, 统计, {news_id: 簇大小})。
    """
    prio = lambda n: (-TYPE_WEIGHT.get(n.content_type, 1),          # noqa: E731
                      -(n.ai_confidence or 0),
                      -(n.publish_time.timestamp() if n.publish_time else 0))
    clusters: dict[str, list[News]] = defaultdict(list)
    for n in rows:
        key = n.title_hash or f"url:{n.url_hash}"
        clusters[key].append(n)
    deduped: list[tuple[News, int]] = []  # (代表文章, 簇大小)
    for members in clusters.values():
        members.sort(key=prio)
        deduped.append((members[0], len(members)))

    by_level: dict[str, list[tuple[News, int]]] = defaultdict(list)
    for n, cluster in deduped:
        by_level[n.level or "city"].append((n, cluster))

    picked: list[News] = []
    cluster_sizes: dict[int, int] = {}
    stats = {"dropped_by_quota": 0}
    for lv in LEVELS:
        cand = sorted(by_level.get(lv, []), key=lambda x: prio(x[0]))
        for n, cluster in cand[:quota.get(lv, 0)]:
            picked.append(n)
            cluster_sizes[n.id] = cluster
        stats["dropped_by_quota"] += max(0, len(cand) - quota.get(lv, 0))
    return picked, stats, cluster_sizes


def fmt_entry(n: News, cluster: int) -> str:
    place = n.region_city or n.region_province or ""
    kw = (n.ai_keywords or "")[:40]
    extra = f"（同文指纹 {cluster} 篇）" if cluster > 1 else ""
    return (f"- `{n.id}` {n.level}:{place} {n.source.name if n.source else ''} | "
            f"{n.content_type} | {str(n.publish_time or '')[:16]}{extra}\n"
            f"  **{n.title}**\n"
            f"  摘要：{(n.ai_summary or '')[:80]}\n"
            f"  受益：{n.ai_beneficiary or '-'} 截止：{n.ai_action_deadline or '-'} "
            f"关键词：{kw}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=datetime.now().strftime("%Y-%m-%d"))
    ap.add_argument("--days", type=int, default=1)
    ap.add_argument("--tag", default="")
    ap.add_argument("--quota", default="")
    ap.add_argument("--build-prompt", action="store_true")
    args = ap.parse_args()

    quota = dict(DEFAULT_QUOTA)
    if args.quota:
        for kv in args.quota.split(","):
            k, v = kv.split(":")
            quota[k] = int(v)

    start = datetime.strptime(args.date, "%Y-%m-%d") - timedelta(days=args.days - 1)
    end = datetime.strptime(args.date, "%Y-%m-%d") + timedelta(days=1)
    topics = [args.tag] if args.tag else THEMES

    db = SessionLocal()
    try:
        rows = db.execute(
            select(News).where(
                News.status == "interpreted",
                News.publish_time >= start,
                News.publish_time < end,
            ).order_by(News.publish_time.desc())
        ).scalars().all()

        # 标签存 relationship，这里在内存里按 tags 过滤（近几天量级可行）
        by_tag: dict[str, list[News]] = defaultdict(list)
        for n in rows:
            for t in n.tags:
                if t.name in topics:
                    by_tag[t.name].append(n)

        out_lines = [
            f"# 主题精选清单 {start:%Y-%m-%d} ~ {args.date}",
            f"- 候选池：{len(rows)} 篇已解读文章；主题：{'、'.join(topics)}",
            f"- 层级配额：{quota}",
            "",
        ]
        picked_all: list[News] = []
        cluster_all: dict[int, int] = {}
        for tag in topics:
            pool = by_tag.get(tag, [])
            if not pool:
                continue
            picked, stats, cluster_sizes = pick_articles(pool, quota)
            picked_all.extend(picked)
            cluster_all.update(cluster_sizes)
            out_lines.append(f"## {tag}（候选 {len(pool)} → 选 {len(picked)}，配额截掉 {stats['dropped_by_quota']}）")
            cur_level = None
            for n in picked:
                if n.level != cur_level:
                    cur_level = n.level
                    out_lines.append(f"### {LEVEL_NAMES.get(cur_level, cur_level)}")
                out_lines.append(fmt_entry(n, cluster_all.get(n.id, 0)))
            out_lines.append("")
    finally:
        db.close()

    # 汇总与成本预估（同一篇多主题只算一次）
    uniq = {n.id: n for n in picked_all}
    total_chars = sum(len((n.content_text or "")[:BODY_TRUNC]) for n in uniq.values())
    est_tokens = int(total_chars / 1.4) + len(uniq) * 120  # 正文 + 标题/摘要/指令开销
    out_lines += [
        "## 汇总",
        f"- 去重后精选：{len(uniq)} 篇（多主题文章在清单中会跨节出现，组 prompt 时按 id 去重）",
        f"- 日报输入量预估：正文截断 {BODY_TRUNC} 字/篇，共 {total_chars} 字 ≈ {est_tokens} tokens",
        f"- 粗略成本：轻量模型约 {est_tokens * 2.5 / 1e6:.2f} 分/日（输入+输出按 2.5 倍估）",
    ]

    out_dir = ROOT / "data" / "digest"
    out_dir.mkdir(exist_ok=True)
    suffix = f"-{args.tag}" if args.tag else ""
    out_path = out_dir / f"{args.date}{suffix}.md"
    out_path.write_text("\n".join(out_lines), encoding="utf-8")
    print(f"清单已写入 {out_path}")
    print(f"精选 {len(uniq)} 篇 / 候选 {len(rows)} 篇，预估输入 ~{est_tokens} tokens")

    if args.build_prompt:
        prompt_path = out_path.with_suffix(".prompt.md")
        prompt_path.write_text(build_digest_prompt(list(uniq.values()), args.date),
                               encoding="utf-8")
        print(f"日报 prompt 预览已写入 {prompt_path}")


# 日报 prompt 组装：供 --build-prompt 预览与 digest_report.py 复用
DIGEST_INSTRUCTION = (
    "以下是中国政务新闻当日精选（按层级排列）。"
)

def build_digest_prompt(articles: list, date_label: str) -> str:
    parts = [
        f"主题日报输入（{date_label}）。{DIGEST_INSTRUCTION}"
    ]
    for n in articles[:80]:
        place = n.region_city or n.region_province or "全国"
        parts.append(
            f"### [{n.level}:{place}] {n.title}\n"
            f"来源 {n.source.name if n.source else ''} | {str(n.publish_time or '')[:10]}\n"
            f"摘要：{n.ai_summary or ''}\n正文：{(n.content_text or '')[:BODY_TRUNC]}"
        )
    return "\n\n".join(parts)


if __name__ == "__main__":
    main()
