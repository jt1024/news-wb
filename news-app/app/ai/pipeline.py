"""AI 解读流水线：批量解读 status=fetched 的新闻。"""
import json
import logging
import random
import re
import time
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import config
from ..db import SessionLocal
from ..models import News, NewsTag, Tag
from .client import AIRefusedError, AIQuotaError, AIRateLimitError, chat
from . import settings

log = logging.getLogger("ai.pipeline")

PROMPT_SYSTEM = (
    "你是中国政务政策分析专家。对给定的政务新闻输出严格 JSON，字段："
    'summary(一句话摘要，80字内)；'
    'key_points(3-5条核心要点，每条是一个可读的自然语言句子，40字内，'
    "把政策对象、关键措施、时间节点、涉及金额自然地写进句子里；"
    "禁止输出字典/JSON/花括号格式)；"
    'analysis(影响与政策信号解读，150字内，客观克制)；'
    'confidence(0到1的置信度)；'
    'tags(1-3个主题标签，只能从给定的可选主题标签列表中逐字选择，'
    "禁止自拟、禁止修改名称、禁止输出列表之外的词)；"
    'keywords(3-6个细分关键词，自由短语，捕捉 tags 装不下的具体主题，'
    '如"数据要素""适老化改造""零基预算"，英文逗号分隔，每个20字内)；'
    'content_type(news|notice|policy|interpretation|procurement其一)；'
    'beneficiary(受益方，从 business=企业|family=家庭|investor=投资者|'
    "government=政府机关|public=社会公众|none=无特定对象 中选1-3个，"
    "英文逗号分隔，如 business,investor)；"
    'action_deadline(文中明确的申报/办理/实施等行动截止日期，输出 YYYY-MM-DD；'
    "长期有效或持续性政策填 ongoing；没有明确行动窗口填 none)。"
    "只输出 JSON，不要其他文字。"
)

# 受控主题词表（25 个）：与 scripts/migrate_tags.py 的 THEMES 保持一致。
# 标签只接受此表内的词，模型自拟的一律丢弃——细分主题走 keywords 自由字段。
ALLOWED_TAGS = ["经济", "金融", "科技", "产业", "农业", "乡村振兴", "民生", "教育",
                "医疗", "养老", "住房", "交通", "营商环境", "招采", "安全", "生态环保",
                "文旅", "体育", "就业", "人事", "党建", "法治", "基层治理", "外交", "其他"]

# 受益方合法取值：超出白名单的输出直接丢弃，避免模型自拟脏值污染筛选维度
ALLOWED_BENEFICIARIES = ("business", "family", "investor", "government", "public", "none")

# 政策文件特征关键词：命中则用强模型精读
POLICY_KEYWORDS = re.compile(
    r"(政策|意见|通知|公告|办法|条例|规定|细则|方案|规划|措施|纲要|征求意见|印发|实施细则|管理办法|行动计划|实施方案|若干措施|白皮书)"
)

# 模型侧明确拒答（如 422 内容审核）属于确定性失败：重试多少次结果都一样。
# 若仍留在 status=fetched，每轮定时任务都会把这批文章重新捞出来，
# 白白耗掉配额和时间，还会让「本轮解读」永远跑不完。429/402 单独处理，不在此列。
# 422（内容被拒）另有降级片段重试兜底，降级也失败才落到这里。
#
# 要覆盖两种 4xx 文本格式：
#   1. httpx 标准：Client error '422' / HTTP 422
#   2. MiniMax 走 chat/completions 时返回体里带的中文文案：
#      "https://api.minimax.chat/v1 返回 422：内容被模型安全策略拒绝"
# 明确排除 402（额度，可恢复）与 429（限流，可恢复）。
PERMANENT_AI_ERROR_RE = re.compile(
    r"Client error '4(?!02|29)\d\d|HTTP 4(?!02|29)\d\d|返回 4(?!02|29)\d\d[：:]"
)


def is_permanent_ai_failure(err: str) -> bool:
    return bool(PERMANENT_AI_ERROR_RE.search(err or ""))


def is_policy_like(news: News) -> bool:
    """标题/URL 预判是否政策文件类，决定用强模型还是轻量模型。"""
    return bool(POLICY_KEYWORDS.search(news.title or ""))


def pick_model(news: News) -> str:
    return settings.strong_model() if is_policy_like(news) else settings.model()


def build_prompt(news: News) -> str:
    tags_hint = "、".join(ALLOWED_TAGS)
    # 外省省级新闻 region_city 为空，只写 city 会让来源变成「（，发布于…）」，
    # 也会让模型误按广东口径解读；按 市 > 省 > 全国 的顺序补全归属。
    place = news.region_city or news.region_province or "全国"
    return (
        f"标题：{news.title}\n"
        f"来源：{news.source.name}（{place}，发布于 {news.publish_time or '未知'}）\n"
        f"正文：\n{news.content_text[:4000]}\n\n"
        f"可选主题标签：{tags_hint}"
    )


def build_prompt_with_body(news: News, body: str) -> str:
    """与 build_prompt 相同，但用指定的正文片段（用于 422 降级重试）。"""
    tags_hint = "、".join(ALLOWED_TAGS)
    place = news.region_city or news.region_province or "全国"
    return (
        f"标题：{news.title}\n"
        f"来源：{news.source.name}（{place}，发布于 {news.publish_time or '未知'}）\n"
        f"正文：\n{body}\n\n"
        f"可选主题标签：{tags_hint}"
    )


def fallback_bodies(news: News) -> list[str]:
    """422（内容被拒）后的降级正文候选，按信息损失从小到大排列。

    模型的安全策略是**片段级**的：同一篇文章，含有领导人讲话原文的前半段会被拒，
    而叙述性的后半段通常能通过。所以整篇被拒时，依次尝试：
      1. 后半段（保留叙述主体，丢掉前面的讲话引用）
      2. 逐块试探（每块 700 字），命中即止
    """
    body = (news.content_text or "").strip()
    if not body:
        return []
    cands: list[str] = []
    half = len(body) // 2
    if half >= 500:
        tail = body[half:]
        if len(tail) > 4000:
            tail = tail[:4000]
        cands.append(tail)
    for start in range(0, min(len(body), 4000), 700):
        chunk = body[start:start + 700]
        if len(chunk) >= 300:
            cands.append(chunk)
    return cands


def parse_llm_json(text: str) -> dict:
    raw = (text or "").strip()
    if not raw:
        raise ValueError("AI 返回空内容")
    # 推理模型（如 MiniMax-M3）会输出 <think>...</think> 思考块，先剥掉，
    # 避免思考内容里的花括号干扰 JSON 提取
    raw = re.sub(r"<think>.*?</think>", "", raw, flags=re.S).strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw).strip()
    # 从每个 { 起尝试解析，取第一个合法 JSON 对象。
    # 这样即使 <think> 未闭合、模型夹带解释文字，也能拿到真正的 JSON。
    decoder = json.JSONDecoder()
    for m in re.finditer(r"\{", raw):
        try:
            obj, _ = decoder.raw_decode(raw[m.start():])
            if isinstance(obj, dict):
                return obj
        except ValueError:
            continue
    raise ValueError(f"AI 返回内容中未找到合法 JSON（前 80 字：{raw[:80]}）")


def interpret_one(db: Session, news: News, retries: int | None = None) -> bool:
    """解读单条新闻（带重试），成功返回 True，失败原因写入 ai_error。

    政策文件类自动使用强模型（AI_MODEL_STRONG），其余用轻量模型。
    """
    retries = config.INTERPRET_RETRIES if retries is None else retries
    model = pick_model(news)
    last_err = ""
    for attempt in range(retries + 1):
        meta: dict = {}
        try:
            raw = chat([
                {"role": "system", "content": PROMPT_SYSTEM},
                {"role": "user", "content": build_prompt(news)},
            ], model=model, meta=meta)
            data = parse_llm_json(raw)
        except AIQuotaError:
            # 额度耗尽时立刻中止整轮，避免把剩余新闻逐条标记失败、白耗请求；
            # 新闻保持 status=fetched，额度恢复后下一轮自动补解读
            news.ai_error = "AI 402：额度不足，本轮解读中止"
            raise
        except AIRateLimitError as e:
            last_err = str(e)[:500]
            # 指数退避 + 随机抖动，避免多进程/多线程同时重试形成同步踩踏。
            # 单 worker 下主要是给供应商限流窗口留恢复时间。
            wait = 3 * (2 ** attempt) + random.uniform(0, 2)  # ~3-5s / 6-8s / 12-14s
            log.warning("interpret #%s rate limited, sleep %.1fs (attempt %d)", news.id, wait, attempt + 1)
            time.sleep(wait)
            continue
        except AIRefusedError as e:
            # 422：整篇内容被模型安全策略拒绝。同模型重试无用，改用降级片段
            # （后半段 / 逐块）重试一次——安全策略是片段级的，通常能通过。
            last_err = str(e)[:500]
            cands = fallback_bodies(news)
            if not cands:
                log.warning("interpret #%s refused (422) and no fallback body", news.id)
                continue
            log.info("interpret #%s refused (422), retry with degraded body", news.id)
            for cand in cands:
                try:
                    raw = chat([
                        {"role": "system", "content": PROMPT_SYSTEM},
                        {"role": "user", "content": build_prompt_with_body(news, cand)},
                    ], model=model, meta=meta)
                    data = parse_llm_json(raw)
                    break
                except AIRefusedError:
                    continue
                except Exception as exc:  # noqa: BLE001
                    last_err = str(exc)[:500]
                    continue
            else:
                continue
            _apply_result(db, news, data, meta.get("model") or model)
            return True
        except Exception as e:  # noqa: BLE001
            last_err = str(e)[:500]
            log.warning("interpret #%s attempt %d failed: %s", news.id, attempt + 1, last_err)
            continue
        # 若本次实际走的是备用通道，记录真实使用的模型名
        _apply_result(db, news, data, meta.get("model") or model)
        return True
    news.ai_error = last_err
    if is_permanent_ai_failure(last_err):
        # 模型安全策略确定性拒答：同模型/片段重试都不会成功。
        # 若留 failed+ai_error，会同时计入「积压」和「AI 错误」，每轮白烧配额，
        # 且需人工跑 resolve_refused.py 兜底。这里直接用标题生成中性兜底摘要，
        # 一步到位标记为 interpreted，保证健康指标可自愈；ai_model 写
        # refused-fallback 便于追溯哪些稿件未生成详情。原文与抓取结果全部保留。
        title = (news.title or "").strip()
        news.ai_summary = (
            f"{title}（该稿件内容受模型安全策略限制，未生成详细摘要）"
            if title else "（原标题为空，内容受模型安全策略限制未生成摘要）"
        )
        news.ai_key_points = []
        news.ai_analysis = ""
        news.ai_confidence = 0.3
        news.ai_model = "refused-fallback"
        news.ai_error = ""
        news.ai_beneficiary = ""
        news.ai_action_deadline = ""
        news.ai_keywords = ""
        news.status = "interpreted"
        news.review_status = "auto"
        news.interpreted_at = datetime.now()
        log.warning("interpret #%s permanently rejected by model, applied fallback summary", news.id)
        return True
    return False


def _apply_result(db: Session, news: News, data: dict, model: str = ""):
    news.ai_summary = str(data.get("summary", ""))[:500]
    kp = data.get("key_points", [])
    # 兼容模型偶尔输出 dict 的情况：转成可读句子
    points = []
    for x in (kp if isinstance(kp, list) else [])[:6]:
        if isinstance(x, dict):
            x = "；".join(f"{k}：{v}" for k, v in x.items())
        x = str(x).strip()
        if x:
            points.append(x[:120])
    news.ai_key_points = points
    news.ai_analysis = str(data.get("analysis", ""))[:2000]
    try:
        news.ai_confidence = max(0.0, min(1.0, float(data.get("confidence", 0.5))))
    except (TypeError, ValueError):
        news.ai_confidence = 0.5
    news.ai_model = model or settings.model()
    news.ai_error = ""
    news.content_type = data.get("content_type", "news")
    if news.content_type not in ("news", "notice", "policy", "interpretation", "procurement"):
        news.content_type = "news"

    # 受益方与行动窗口：白名单过滤，模型自拟的脏值直接丢弃；
    # 中文逗号兼容处理；最多保留 3 个受益方
    raw_b = str(data.get("beneficiary", "")).lower().replace("，", ",")
    benefs = [v.strip() for v in raw_b.split(",") if v.strip() in ALLOWED_BENEFICIARIES]
    news.ai_beneficiary = ",".join(benefs[:3])
    deadline = str(data.get("action_deadline", "")).strip()[:40]
    news.ai_action_deadline = deadline

    # 细分关键词（自由词）：list 或逗号/顿号分隔字符串均可，最多 6 个、每个 20 字
    raw_k = data.get("keywords", [])
    if isinstance(raw_k, str):
        parts = re.split(r"[,，、;；]", raw_k)
    elif isinstance(raw_k, list):
        parts = [str(x) for x in raw_k]
    else:
        parts = []
    kws = [p.strip()[:20] for p in parts if p.strip()]
    news.ai_keywords = ",".join(kws[:6])

    # 打标签（受控词表）：模型自拟的词直接丢弃，不建新 Tag 行
    # 重解读时先清空旧关联再写入：新一次解读结果完整代表当前文章，
    # 避免「旧主题残留 + 新主题追加」越叠越多、超出 1-3 个的约束
    from sqlalchemy import delete as _delete
    # 重解读时整体替换旧标签：先删 DB 关联行，再让 relationship 缓存失效，
    # 后续 append 按空集合重建。不用 clear()：它会把刚被 SQL 删掉的行
    # 再排一次 ORM 删除，flush 时行已不存在而触发 StaleDataError。
    db.execute(_delete(NewsTag).where(NewsTag.news_id == news.id))
    db.expire(news, ["tags"])
    existing_tag_ids: set[int] = set()
    for name in (data.get("tags") or [])[:3]:
        name = str(name).strip()[:40]
        if not name:
            continue
        # 受控词表硬过滤：词表外的自拟标签不落库（细分主题由 keywords 字段承接）
        if name not in ALLOWED_TAGS:
            continue
        tag = db.execute(select(Tag).where(Tag.name == name)).scalar_one_or_none()
        if not tag:
            # 并发下另一个会话可能刚建了同名标签，flush 会撞 tags.name 唯一约束。
            # 用保存点隔离，避免 rollback 把本篇已写入的摘要等字段一起回滚。
            try:
                with db.begin_nested():
                    tag = Tag(name=name, category="theme")
                    db.add(tag)
                    db.flush()
            except IntegrityError:
                tag = db.execute(select(Tag).where(Tag.name == name)).scalar_one_or_none()
                if tag is None:
                    continue
        if tag.id not in existing_tag_ids:
            news.tags.append(tag)
            existing_tag_ids.add(tag.id)

    news.status = "interpreted"
    news.review_status = "pending" if news.ai_confidence < 0.6 else "auto"
    news.interpreted_at = datetime.now()


# ---- 粗略解读（旧闻批量档）----
# 分界日之前的旧新闻：一次 AI 调用打包多篇，只出短摘要，不算要点/影响分析，
# 不打标签、不进人工复核队列。token 省约 2/3，速度提升数倍。

ROUGH_SYSTEM_PROMPT = (
    "你是政务新闻编辑。输入若干篇政务新闻（每篇以 [数字id] 开头）。"
    '为每一篇输出一个80字内的中文短摘要，严格输出 JSON 对象：'
    '{"items": [{"id": 数字, "summary": "短摘要"}]}，'
    "items 数组必须覆盖全部输入 id，顺序不限。只输出 JSON，不要其他文字。"
)


def rough_cutoff() -> datetime:
    try:
        return datetime.strptime(config.ROUGH_INTERPRET_CUTOFF, "%Y-%m-%d")
    except (ValueError, TypeError):
        return datetime(2026, 10, 1)


def is_rough(news: News) -> bool:
    """分界日之前的旧闻走粗略档；无日期的按细致档处理，不误伤。"""
    pt = news.publish_time
    return pt is not None and pt < rough_cutoff()


def _rough_item_text(news: News) -> str:
    text = (news.content_text or "").strip()
    if len(text) < 40:
        text = f"{news.title} {text}".strip()
    return text[:500]


def interpret_rough_batch(db: Session, news_list: list[News],
                          retries: int | None = None) -> tuple[int, int]:
    """一次 AI 调用粗略解读多篇旧闻。返回 (ok, failed)。

    失败语义：解析失败/漏掉的条目保持 status=fetched，下一轮自动重试，
    不写终态 ai_error（旧闻价值低，不值得为它们烧重试额度）。
    """
    retries = config.INTERPRET_RETRIES if retries is None else retries
    by_id = {n.id: n for n in news_list}
    prompt = "\n\n".join(f"[{n.id}] {n.title}\n{_rough_item_text(n)}" for n in news_list)
    last_err = ""
    for attempt in range(retries + 1):
        meta: dict = {}
        try:
            raw = chat(
                [{"role": "system", "content": ROUGH_SYSTEM_PROMPT},
                 {"role": "user", "content": prompt}],
                model=settings.model(), meta=meta, max_tokens=4000,
            )
            data = parse_llm_json(raw)
        except AIQuotaError:
            # 与细致档一致：额度耗尽立即中止，新闻保持 fetched 等下轮
            raise
        except AIRateLimitError as e:
            last_err = str(e)[:500]
            wait = 3 * (2 ** attempt) + random.uniform(0, 2)
            log.warning("rough batch rate limited, sleep %.1fs (attempt %d)", wait, attempt + 1)
            time.sleep(wait)
            continue
        except AIRefusedError as e:
            # 打包摘要里只要有一篇触发安全策略，整批都会 422——打包重试无用。
            # 降级为逐篇走细致档 interpret_one：它带片段降级，能救回大部分；
            # 真正顽固的会被标记 failed 终态，不再每轮反复捞起烧额度。
            last_err = str(e)[:500]
            log.warning("rough batch refused (422), falling back to per-article interpret")
            ok = 0
            for news in news_list:
                if interpret_one(db, news):
                    ok += 1
            return ok, len(news_list) - ok
        except Exception as e:  # noqa: BLE001
            last_err = str(e)[:500]
            log.warning("rough batch attempt %d failed: %s", attempt + 1, last_err)
            continue
        arr = (data.get("items") or data.get("summaries")
               or data.get("results") or [])
        if not arr and data.get("id") is not None:
            # 模型偶尔无视包装直接返回单个条目对象
            arr = [data]
        if not isinstance(arr, list) or not arr:
            last_err = f"返回结构异常: {str(data)[:200]}"
            log.warning("rough batch parse failed: %s", last_err)
            continue
        ok = 0
        for entry in arr:
            if not isinstance(entry, dict):
                continue
            news = by_id.get(entry.get("id"))
            if news is None or news.status != "fetched":
                continue
            news.ai_summary = str(entry.get("summary", "")).strip()[:300]
            news.ai_key_points = []
            news.ai_analysis = ""
            news.ai_confidence = 0.4
            news.ai_model = meta.get("model") or settings.model()
            news.ai_error = ""
            news.content_type = "news"
            news.ai_beneficiary = ""
            news.ai_action_deadline = ""
            news.ai_keywords = ""
            news.tags = list(news.tags)  # 不新增标签
            news.status = "interpreted"
            news.review_status = "auto"
            news.interpreted_at = datetime.now()
            ok += 1
        db.commit()
        return ok, len(news_list) - ok
    log.warning("rough batch gave up after retries: %s", last_err)
    return 0, len(news_list)


def run_interpret(batch_size: int = 20, progress_cb=None) -> dict:
    """处理一批待解读新闻。batch_size 不传时使用配置默认值。

    2026-11-19 起按日期两档路由：分界日之前走粗略批量解读，之后逐篇细致解读。
    """
    batch_size = batch_size or config.INTERPRET_BATCH_SIZE
    db: Session = SessionLocal()
    try:
        pending = db.execute(
            select(News).where(News.status == "fetched").order_by(News.id).limit(batch_size)
        ).scalars().all()
        total = len(pending)
        ok = failed = 0
        rough = [n for n in pending if is_rough(n)]
        detail = [n for n in pending if not is_rough(n)]

        def _progress(done: int, current: str):
            if progress_cb:
                progress_cb({"phase": "解读中", "done": done, "total": total,
                             "current": current[:24]})

        done = 0
        chunk_size = max(1, config.ROUGH_INTERPRET_BATCH)
        for i in range(0, len(rough), chunk_size):
            chunk = rough[i:i + chunk_size]
            _progress(done, chunk[0].title)
            c_ok, c_fail = interpret_rough_batch(db, chunk)
            ok += c_ok
            failed += c_fail
            done += len(chunk)
            db.commit()
        for news in detail:
            _progress(done, news.title)
            if interpret_one(db, news):
                ok += 1
            else:
                failed += 1
            done += 1
            db.commit()
        return {"processed": total, "ok": ok, "failed": failed}
    finally:
        db.close()
