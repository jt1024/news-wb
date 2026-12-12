"""AI 主题日报生成：日报流水线第二步。

复用 digest_select 的精选逻辑，按主题逐个调 AI 输出日报（当日脉络 /
异常发现 / 市场映射 / 经营雷达 / 行动信号），写入 data/digest/<日期>-<主题>-日报.md，并生成索引。
精选数量不足 --min-picked 的主题自动跳过，控制成本。

用法（cwd = news-app）：
  .venv/bin/python scripts/digest_report.py                    # 默认昨天全部主题
  .venv/bin/python scripts/digest_report.py --tags 科技,民生   # 指定主题
  .venv/bin/python scripts/digest_report.py --date 2026-12-10 --min-picked 8
"""
import argparse
import re
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from sqlalchemy import select  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import News  # noqa: E402
from app.ai.client import chat, AIQuotaError, AIRateLimitError  # noqa: E402
from app.ai import settings as ai_settings  # noqa: E402
from digest_select import THEMES, DEFAULT_QUOTA, pick_articles, build_digest_prompt  # noqa: E402

REPORT_SYSTEM = (
    "你是顶级政经分析师，为中国政务新闻情报库撰写每日主题日报。"
    "基于给定的当日精选政务新闻（已按层级排列，正文可能截断），输出中文日报，包含五部分："
    "## 一、当日脉络（按信号强度梳理这一天该主题的政策动向，指明谁先发、谁跟进、谁缺位）"
    "## 二、异常发现（明确标注：措辞温差=不同层级对同一事项的表述差异；阶段跃迁=某事项从征求意见直接跳到落实等异常推进；试点首现=某地首次出现的做法；没有发现就如实说没有）"
    "## 三、市场映射（证券投资人视角：把当日政策映射到 A股/港股板块与产业链环节，"
    "分小点输出：受益板块=政策利好直接指向的板块与环节；承压板块=受监管/限产/管制影响的板块；"
    "传导时点=业绩兑现路径与未来催化剂（申报/招标/试点扩围等时间节点）。"
    "只映射到板块与环节层面，不推荐个股、不构成投资建议；输入信息不足时如实说明）"
    "## 四、经营雷达（面向已有企业的防守视角，四类信号分小点，没有的类别如实说没有："
    "成本合规=社保/环保/数据安全/税务等将抬高经营成本的监管动向；"
    "产业链=上下游所在地区的限产/置换/园区/行业监管动向；"
    "申报窗口=补贴、专项资金、资质申报的开放与截止信息；"
    "竞争情报=座谈会/表彰/扶持名单中暴露的企业与项目信息）"
    "## 五、行动信号（列出未来30天内的具体行动线索，分两组："
    "企业向=值得企业跟进/申报/投标/BD的线索；家庭向=值得个人办事/申领/规避风险的线索；"
    "每条标注出处，格式统一为中文全角【层级｜地区】，层级用中文词（部委/省级/地市/区县/园区），"
    "地区用中文地名，例如【部委｜全国】【区县｜惠州市】，禁止使用英文方括号、英文层级代码和半角冒号）"
    "要求：客观克制，结论必须能对应到输入中的具体文章，不编造；总长1200-1800字。"
    "全文使用规范中文书写：正文引用出处一律用【层级｜地区】全角格式（层级：部委/省级/地市/区县/园区），"
    "不出现英文层级代码、英文方括号或半角冒号拼接中文的情况。"
)

MAX_ARTICLES = 80
MAX_OUTPUT_TOKENS = 16000
RATE_RETRIES = 4


def _strip_think(raw: str) -> str:
    """剥离思考块；未闭合的 <think>（被截断）整段丢弃。"""
    if "</think>" in raw:
        return re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
    return raw.split("<think>", 1)[0].strip()


def call_report(prompt: str) -> str:
    """调 AI 出日报，限流自动退避重试；额度耗尽抛 AIQuotaError 由上层中止。
    空结果（思考耗尽输出预算、正文为空）也触发重试。"""
    for attempt in range(RATE_RETRIES):
        try:
            raw = chat(
                [{"role": "system", "content": REPORT_SYSTEM},
                 {"role": "user", "content": prompt}],
                model=ai_settings.strong_model(), max_tokens=MAX_OUTPUT_TOKENS,
            )
            report = _strip_think(raw)
            if len(report) >= 200:
                return report
            print(f"    正文为空/过短（思考耗尽输出预算，raw {len(raw)} 字符），重试 {attempt+1}/{RATE_RETRIES}")
        except AIQuotaError:
            raise
        except AIRateLimitError as e:
            wait = 15 * (2 ** attempt) + 3
            print(f"    限流，{wait}s 后重试（{attempt+1}/{RATE_RETRIES}）：{str(e)[:60]}")
            time.sleep(wait)
    raise RuntimeError("连续失败（限流或空输出），放弃本主题")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=(datetime.now().date() - timedelta(days=1)).isoformat())
    ap.add_argument("--days", type=int, default=1)
    ap.add_argument("--tags", default="")
    ap.add_argument("--min-picked", type=int, default=6)
    args = ap.parse_args()

    start = datetime.strptime(args.date, "%Y-%m-%d") - timedelta(days=args.days - 1)
    end = datetime.strptime(args.date, "%Y-%m-%d") + timedelta(days=1)
    topics = [t.strip() for t in args.tags.split(",") if t.strip()] or THEMES

    db = SessionLocal()
    prompts: dict[str, str] = {}
    picked_counts: dict[str, int] = {}
    try:
        rows = db.execute(
            select(News).where(
                News.status == "interpreted",
                News.publish_time >= start,
                News.publish_time < end,
            ).order_by(News.publish_time.desc())
        ).scalars().all()
        by_tag: dict[str, list[News]] = defaultdict(list)
        for n in rows:
            for t in n.tags:
                if t.name in topics:
                    by_tag[t.name].append(n)
        # 会话内完成选文与 prompt 组装（LazyLoad 需要会话）
        for tag in topics:
            pool = by_tag.get(tag, [])
            picked, _stats, _cs = pick_articles(pool, DEFAULT_QUOTA) if pool else ([], {}, {})
            picked_counts[tag] = len(picked)
            if len(picked) >= args.min_picked:
                prompts[tag] = build_digest_prompt(picked, f"{tag} · {args.date}")
    finally:
        db.close()

    out_dir = ROOT / "data" / "digest"
    out_dir.mkdir(exist_ok=True)
    index_lines = [f"# 主题日报索引 {args.date}", ""]
    done = skipped = failed = 0
    t0 = time.time()

    for tag in topics:
        if tag not in prompts:
            print(f"[{tag}] 精选 {picked_counts.get(tag, 0)} 篇 < {args.min_picked}，跳过")
            index_lines.append(f"- {tag}：精选仅 {picked_counts.get(tag, 0)} 篇，未生成")
            skipped += 1
            continue
        prompt = prompts[tag]
        try:
            report = call_report(prompt)
        except AIQuotaError as e:
            print(f"[{tag}] AI 额度不足，中止本批：{str(e)[:80]}")
            index_lines.append(f"- {tag}：额度不足中止（已生成 {done} 份）")
            failed += 1
            break
        except Exception as e:  # noqa: BLE001
            print(f"[{tag}] 生成失败：{str(e)[:100]}")
            index_lines.append(f"- {tag}：生成失败（{str(e)[:60]}）")
            failed += 1
            continue
        path = out_dir / f"{args.date}-{tag}-日报.md"
        path.write_text(f"# 政务情报日报 · {tag} · {args.date}\n\n{report}\n", encoding="utf-8")
        done += 1
        print(f"[{tag}] 完成：精选 {len(picked)} 篇 → {path.name}（{len(report)} 字）")
        index_lines.append(f"- [{tag}]({path.name})：精选 {len(picked)} 篇，日报 {len(report)} 字")

    elapsed = time.time() - t0
    index_lines += ["", f"生成 {done} 份 / 跳过 {skipped} / 失败 {failed}，耗时 {elapsed/60:.1f} 分钟"]
    idx = out_dir / f"{args.date}-日报索引.md"
    idx.write_text("\n".join(index_lines) + "\n", encoding="utf-8")
    print(f"\n索引已写入 {idx}")
    print(f"生成 {done} 份 / 跳过 {skipped} / 失败 {failed}，耗时 {elapsed/60:.1f} 分钟")


if __name__ == "__main__":
    main()
