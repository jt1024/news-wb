"""轻量回填 ai_beneficiary / ai_keywords / ai_action_deadline 三字段。

只写三个空列，不动 summary / tags（规避重解读覆盖风险）。输入只用
标题 + 已有 ai_summary（约 200 字/篇），批量 20 篇/次调 AI，成本比重解读
低一个量级。只碰 status='interpreted' 且 ai_beneficiary 为空的行，
与解读守护进程（只碰 status='fetched'）的记录集不相交。

特性：白名单校验（复用 pipeline 的 ALLOWED_BENEFICIARIES）、进度文件断点
续跑、限流指数退避、402 额度中止、--dry-run 不写库只出报告。

用法（cwd = news-app）：
  .venv/bin/python scripts/backfill_fields.py --days 7 --dry-run   # 样本报告
  .venv/bin/python scripts/backfill_fields.py --days 7             # 正式回填
  .venv/bin/python scripts/backfill_fields.py --days 90 --limit 5000
"""
import argparse
import json
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from sqlalchemy import select, text  # noqa: E402
from app.db import SessionLocal  # noqa: E402
from app.models import News  # noqa: E402
from app.ai.client import chat, AIQuotaError, AIRateLimitError  # noqa: E402
from app.ai import settings as ai_settings  # noqa: E402
from app.ai.pipeline import (  # noqa: E402
    ALLOWED_BENEFICIARIES, PERMANENT_AI_ERROR_RE,
)

BATCH = 20
MAX_TOKENS = 12000
RATE_RETRIES = 8
SUMMARY_TRUNC = 180
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

PROMPT_TMPL = (
    "以下是编号的政务新闻条目（标题+摘要）。对每条独立判断三个字段：\n"
    "beneficiary：受益方，从 business=企业|family=家庭|investor=投资者|"
    "government=政府机关|public=社会公众|none=无特定对象 中选1-3个，英文逗号分隔；\n"
    "keywords：3-6个细分关键词（自由短语，捕捉主题标签装不下的具体对象，如"
    "「标准化菜市场、公平秤」），每词20字内；\n"
    "action_deadline：文中明确的申报/办理/截止日期输出 YYYY-MM-DD；"
    "长期有效政策填 ongoing；没有明确行动窗口填 none。\n"
    "摘要信息不足时按标题合理判断，beneficiary 拿不准就选最宽泛的 public 或 none。\n"
    "条目：\n{listing}\n\n"
    '严格输出 JSON：{{"items":[{{"id":1,"beneficiary":"...","keywords":[".."],'
    '"deadline":"..."}}]}}，必须覆盖全部编号。只输出 JSON。'
)

PROGRESS_PATH = ROOT / "data" / "backfill_fields_progress.json"


def _strip_think(raw: str) -> str:
    if "</think>" in raw:
        return re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
    return raw.split("<think>", 1)[0].strip()


class PermanentBatchError(RuntimeError):
    """422 内容审核拒绝等确定性失败：重试无用，需拆分批次。"""


def call_batch(listing: str) -> str:
    """调 AI 归类一批；402 抛出中止，422 确定性拒绝立即抛错由上层拆分。"""
    prompt = PROMPT_TMPL.format(listing=listing)
    for attempt in range(RATE_RETRIES):
        try:
            raw = chat([{"role": "user", "content": prompt}],
                       model=ai_settings.model(), max_tokens=MAX_TOKENS)
            text = _strip_think(raw)
            if len(text) >= 50:
                return text
            print(f"    正文为空/过短，重试 {attempt+1}/{RATE_RETRIES}")
        except AIQuotaError:
            raise
        except Exception as e:  # noqa: BLE001
            if PERMANENT_AI_ERROR_RE.search(str(e)):
                raise PermanentBatchError(str(e)) from e
            # 402/429 之外的 4xx 视为确定性拒绝
            if "HTTP 4" in str(e) or "返回 4" in str(e):
                raise PermanentBatchError(str(e)) from e
            wait = min(10 * (attempt + 1), 60)
            print(f"    批次异常（{str(e)[:70]}），{wait}s 后重试 {attempt+1}/{RATE_RETRIES}")
            time.sleep(wait)
    raise RuntimeError("连续失败，放弃本批")


def make_listing(batch) -> str:
    return "\n".join(
        f"{i}. id={nid} 标题：{t}｜摘要：{s}"
        for i, (nid, t, s) in enumerate(batch, 1))


def process_group(batch, depth=0) -> dict[int, dict]:
    """422 时对半拆分重试（安全策略是片段级的）；单篇仍被拒就跳过。"""
    if not batch:
        return {}
    try:
        raw = call_batch(make_listing(batch))
    except PermanentBatchError:
        if len(batch) == 1:
            print(f"    单篇 id={batch[0][0]} 被安全策略拒绝，跳过（下次重跑再试）")
            return {}
        mid = len(batch) // 2
        print(f"    批次 {len(batch)} 篇被拒，对半拆分重试（{mid}+{len(batch)-mid}）")
        time.sleep(2)
        out = process_group(batch[:mid], depth + 1)
        out.update(process_group(batch[mid:], depth + 1))
        return out
    parsed = parse_batch(raw)
    out = {}
    for i, (nid, _t, _s) in enumerate(batch, 1):
        if i in parsed:
            out[nid] = parsed[i]
        elif nid in parsed:
            out[nid] = parsed[nid]
    return out


def parse_batch(raw: str) -> dict[int, dict]:
    """容错解析 AI JSON，返回 {id: {beneficiary, keywords, deadline}}（已校验）。"""
    from app.ai.pipeline import parse_llm_json
    data = parse_llm_json(raw)
    out: dict[int, dict] = {}
    for item in data.get("items", []):
        try:
            nid = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        # beneficiary：白名单过滤（兼容中文逗号）
        raw_b = str(item.get("beneficiary", "")).replace("，", ",")
        b = ",".join(dict.fromkeys(
            v.strip() for v in raw_b.split(",") if v.strip() in ALLOWED_BENEFICIARIES))
        # keywords：字符串列表，去空去重，钳制 6 个、每词 20 字
        kws = []
        for k in (item.get("keywords") or []):
            k = str(k).strip()[:20]
            if k:
                kws.append(k)
        kws = list(dict.fromkeys(kws))[:6]
        # deadline：仅接受 YYYY-MM-DD / ongoing / none
        d = str(item.get("deadline", "")).strip()[:40]
        if not (DATE_RE.match(d) or d in ("ongoing", "none")):
            d = ""
        out[nid] = {"beneficiary": b, "keywords": ",".join(kws), "deadline": d}
    return out


def load_progress() -> set[int]:
    if PROGRESS_PATH.exists():
        return set(json.loads(PROGRESS_PATH.read_text()))
    return set()


def save_progress(done: set[int]):
    PROGRESS_PATH.write_text(json.dumps(sorted(done)), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--limit", type=int, default=0, help="最多处理 N 篇，0=不限")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    cutoff = datetime.now() - timedelta(days=args.days)
    db = SessionLocal()
    rows = []
    try:
        rows = db.execute(
            select(News).where(
                News.status == "interpreted",
                News.ai_beneficiary.is_(None) | (News.ai_beneficiary == ""),
                News.publish_time >= cutoff,
            ).order_by(News.publish_time.desc())
        ).scalars().all()
        # 会话内取出所需字段，避免 DetachedInstanceError
        items = [
            (n.id, n.title, (n.ai_summary or "")[:SUMMARY_TRUNC])
            for n in rows
        ]
        if args.limit:
            items = items[:args.limit]
    finally:
        db.close()

    done = load_progress()
    todo = [(i, t, s) for i, t, s in items if i not in done]
    mode = "DRY-RUN（不写库）" if args.dry_run else "正式回填"
    print(f"[{mode}] 命中 {len(items)} 篇（近{args.days}天），待处理 {len(todo)} 篇"
          f"{'，已完成跳过 ' + str(len(done)) if done else ''}")

    results: dict[int, dict] = {}
    t0 = time.time()
    processed = 0
    aborted = None
    failed_batches = 0
    for bi in range(0, len(todo), BATCH):
        batch = todo[bi:bi + BATCH]
        try:
            batch_results = process_group(batch)
            results.update(batch_results)
        except AIQuotaError as e:
            aborted = f"额度不足中止：{str(e)[:60]}"
            print(aborted)
            break
        except Exception as e:  # noqa: BLE001
            failed_batches += 1
            print(f"  批次 {bi//BATCH+1} 放弃（{str(e)[:60]}），该批留待重跑补上")
            time.sleep(3)
            continue
        written = 0
        if not args.dry_run:
            # 短事务逐批写库，与守护进程互不阻塞
            for nid, r in batch_results.items():
                if nid in done:
                    continue
                db.execute(text(
                    "update news set ai_beneficiary=:b, ai_keywords=:k, "
                    "ai_action_deadline=:d where id=:i"),
                    {"b": r["beneficiary"], "k": r["keywords"],
                     "d": r["deadline"], "i": nid})
                done.add(nid)
                written += 1
            db.commit()
            save_progress(done)
        processed += len(batch)
        elapsed = time.time() - t0
        print(f"  批次 {bi//BATCH+1}: 解析 {len(batch_results)}/写库 {written}"
              f"（累计落盘 {len(done)}，{elapsed/60:.1f} 分钟）")
        time.sleep(1)  # 温和限速

    if not args.dry_run:
        save_progress(done)

    # 质量报告
    out_lines = [
        f"# 回填样本质量报告（近{args.days}天，{mode}）",
        f"- 处理 {processed} 篇 / 成功解析 {len(results)} 篇 / 放弃批次 {failed_batches}"
        f" / 耗时 {(time.time()-t0)/60:.1f} 分钟",
    ]
    if aborted:
        out_lines.append(f"- ⚠️ {aborted}")
    if failed_batches:
        out_lines.append("- ⚠️ 放弃的批次未写进度文件，重跑同一命令即可自动补上")
    if results:
        from collections import Counter
        bc: Counter = Counter()
        kw_n = dl_date = dl_ongoing = dl_none = dl_empty = 0
        kw_examples = []
        for r in results.values():
            bc.update(r["beneficiary"].split(",") if r["beneficiary"] else ["(空)"])
            if r["keywords"]:
                kw_n += 1
                if len(kw_examples) < 8:
                    kw_examples.append(r["keywords"])
            d = r["deadline"]
            if DATE_RE.match(d): dl_date += 1
            elif d == "ongoing": dl_ongoing += 1
            elif d == "none": dl_none += 1
            else: dl_empty += 1
        total = len(results)
        out_lines += [
            f"- beneficiary 分布：{dict(bc.most_common())}",
            f"- keywords 覆盖：{kw_n}/{total}（{kw_n*100//total}%）",
            f"- deadline：具体日期 {dl_date} / ongoing {dl_ongoing} / none {dl_none} / 空 {dl_empty}",
            "- keywords 样例：",
        ]
        out_lines += [f"  - {k}" for k in kw_examples]
        out_lines.append("- 抽查明细（前 30 条）：")
        for nid, r in list(results.items())[:30]:
            title = next((t for i, t, _s in items if i == nid), "")[:28]
            out_lines.append(
                f"  - id={nid} {title}｜b={r['beneficiary']}｜"
                f"kw={r['keywords'][:36]}｜d={r['deadline']}")
    out_lines.append("")
    report = ROOT / "data" / "backfill_sample_report.md"
    report.write_text("\n".join(out_lines), encoding="utf-8")
    print(f"\n质量报告已写入 {report}")


if __name__ == "__main__":
    main()
