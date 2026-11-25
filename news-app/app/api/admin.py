"""管理后台 API：手动触发、源管理、复核队列、状态日志、执行报告。"""
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select

from ..auth import require_auth
from .. import config
from ..crawler.runner import run_fetch, seed_sources
from ..db import get_db, SessionLocal
from ..models import FetchLog, News, Source
from ..scheduler import (trigger_fetch, trigger_interpret, trigger_report,
                         trigger_backfill, _task_state)

router = APIRouter(prefix="/api/admin", dependencies=[Depends(require_auth)])

REPORTS_DIR = Path(__file__).resolve().parents[2] / "data" / "reports"


def _read_only_guard():
    """线上发布的是只读快照：抓取、推送、改源、复核都留给本地 Mac mini。"""
    if config.PUBLISH_MODE:
        raise HTTPException(status_code=403, detail="线上为只读快照，请在本地服务执行此操作")


@router.get("/reports")
def admin_reports():
    """历史执行报告列表（最新在前）。"""
    items = []
    if REPORTS_DIR.is_dir():
        for p in sorted(REPORTS_DIR.glob("*.html"), reverse=True):
            st = p.stat()
            items.append({
                "name": p.stem,
                "url": "/reports/" + p.name,
                "size": st.st_size,
                "time": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
            })
    return {"reports": items}


@router.post("/generate-report")
async def admin_generate_report():
    """立即生成最近一轮报告并按配置推送（异步）。"""
    _read_only_guard()
    task_id = trigger_report()
    return {"task_id": task_id, "message": "报告生成与推送已启动"}


@router.post("/trigger-fetch")
async def admin_trigger_fetch(max_items: int = 50):
    """异步触发抓取，立即返回任务 ID。"""
    _read_only_guard()
    task_id = trigger_fetch(max_items)
    return {"task_id": task_id, "message": "抓取已启动"}


@router.post("/backfill")
async def admin_backfill(body: dict):
    """按日期区间 + 地域补抓历史新闻。

    body 示例：{"date_from": "2026-10-05", "date_to": "2026-10-05",
               "city": "广州市", "max_pages": 40}
    地域可用 province/city/district/area/org/level；source_id 可限定单个源。
    只扫命中的源，深翻历史列表页，命中日期的入库；不推进水位。
    """
    _read_only_guard()
    from datetime import datetime as _dt

    def _parse_date(value, label):
        if not value:
            return None
        try:
            return _dt.strptime(str(value)[:10], "%Y-%m-%d")
        except ValueError:
            raise HTTPException(400, f"{label} 日期格式应为 YYYY-MM-DD")

    date_from = _parse_date(body.get("date_from"), "date_from")
    date_to = _parse_date(body.get("date_to"), "date_to")
    if date_from is None and date_to is None:
        raise HTTPException(400, "至少指定 date_from 或 date_to")
    if date_from and date_to and date_from > date_to:
        raise HTTPException(400, "date_from 不能晚于 date_to")
    region = {k: body.get(k, "") for k in
              ("province", "city", "district", "area", "org", "level")}
    max_pages = min(max(1, int(body.get("max_pages") or 40)), 80)
    source_ids = body.get("source_ids")  # 可选：分批时指定源 ID 列表
    if source_ids:
        source_ids = [int(x) for x in source_ids if str(x).strip().isdigit()]
    concurrency = body.get("concurrency")
    task_id = trigger_backfill(
        date_from=date_from, date_to=date_to, region=region,
        source_id=body.get("source_id"), max_pages=max_pages,
        source_ids=source_ids or None,
        concurrency=min(max(1, int(concurrency or 3)), 8) if concurrency else None,
    )
    return {"task_id": task_id,
            "message": f"补抓已启动：{date_from or '最早'} ~ {date_to or '最新'}"}


@router.get("/watermarks")
def admin_watermarks(db=Depends(get_db)):
    """各源水位与熔断状态，便于核对增量抓取覆盖情况。"""
    rows = db.execute(select(Source).where(Source.enabled == True)).scalars().all()  # noqa: E712
    return [{"id": s.id, "name": s.name,
             "province": s.region_province or "", "city": s.region_city or "",
             "last_max_publish": s.last_max_publish.isoformat() if s.last_max_publish else None,
             "consecutive_fail": getattr(s, "consecutive_fail", 0) or 0}
            for s in rows]


@router.post("/trigger-interpret")
async def admin_trigger_interpret(batch_size: int = 20):
    _read_only_guard()
    task_id = trigger_interpret(batch_size)
    return {"task_id": task_id, "message": "解读已启动"}


@router.get("/status")
def admin_status():
    """任务状态 + 最近抓取日志。"""
    db = SessionLocal()
    try:
        logs = db.execute(select(FetchLog).order_by(FetchLog.id.desc()).limit(20)).scalars().all()
        counts = {}
        for status in ("fetched", "interpreted", "skipped", "failed"):
            counts[status] = db.execute(
                select(News.id).where(News.status == status).order_by(None)
            ).scalars().all().__len__()
        pending_review = db.execute(
            select(News.id).where(News.review_status == "pending").order_by(None)
        ).scalars().all().__len__()
        return {
            "tasks": _task_state(),
            "counts": counts,
            "pending_review": pending_review,
            "recent_logs": [
                {
                    "source_id": l.source_id,
                    "started_at": l.started_at.isoformat(),
                    "finished_at": l.finished_at.isoformat() if l.finished_at else None,
                    "status": l.status,
                    "found": l.found,
                    "inserted": l.inserted,
                    "duplicated": l.duplicated,
                    "error": l.error[:200],
                } for l in logs
            ],
        }
    finally:
        db.close()


# ---- 源站点管理 ----

@router.get("/scheduler")
def scheduler_status():
    """定时任务自检：调度器是否运行、挂了哪些 job、下次触发时间。"""
    from ..scheduler import scheduler

    return {
        "running": scheduler.running,
        "state": str(scheduler.state),
        "timezone": str(scheduler.timezone),
        "jobs": [
            {
                "id": j.id,
                "trigger": str(j.trigger),
                "next_run_time": j.next_run_time.isoformat() if j.next_run_time else None,
                "misfire_grace_time": j.misfire_grace_time,
                "coalesce": j.coalesce,
            }
            for j in scheduler.get_jobs()
        ],
    }


@router.get("/sources")
def list_sources(db=Depends(get_db)):
    sources = db.execute(select(Source)).scalars().all()
    return [{"id": s.id, "name": s.name, "province": s.region_province or "",
             "city": s.region_city,
             "district": s.region_district or "", "org": s.region_org or "",
             "area": s.region_area or "", "level": s.level,
             "list_url": s.list_url, "fetch_type": s.fetch_type, "enabled": s.enabled,
             "last_fetch_at": s.last_fetch_at.isoformat() if s.last_fetch_at else None}
            for s in sources]


@router.post("/sources")
def create_source(body: dict, db=Depends(get_db)):
    _read_only_guard()
    required = ("name", "list_url")
    for k in required:
        if not body.get(k):
            raise HTTPException(400, f"缺少字段 {k}")
    s = Source(
        name=body["name"],
        region_city=body.get("city", ""),
        region_district=body.get("district", "") or "",
        # 港澳台地区不属于任何省，province 必须留空，否则会污染省级统计口径；
        # 省级源可显式指定省份（外省扩容），缺省仍是广东省。
        region_province=("" if body.get("level") == "area"
                         else "全国" if body.get("level") == "national"
                         else body.get("province") or "广东省"),
        region_org=body.get("org", "") or "",
        region_area=body.get("area", "") or "",
        level=body.get("level", "city"),
        base_url=body.get("base_url", ""),
        list_url=body["list_url"],
        fetch_type=body.get("fetch_type", "html"),
        selector_config=body.get("selector_config", {}),
        enabled=True,
    )
    db.add(s)
    db.commit()
    return {"id": s.id}


@router.put("/sources/{source_id}")
def update_source(source_id: int, body: dict, db=Depends(get_db)):
    _read_only_guard()
    s = db.get(Source, source_id)
    if not s:
        raise HTTPException(404)
    if "enabled" in body:
        s.enabled = bool(body["enabled"])
    if "name" in body:
        s.name = body["name"]
    if "list_url" in body:
        s.list_url = body["list_url"]
    db.commit()
    return {"ok": True}


@router.delete("/sources/{source_id}")
def delete_source(source_id: int, db=Depends(get_db)):
    _read_only_guard()
    s = db.get(Source, source_id)
    if not s:
        raise HTTPException(404)
    s.enabled = False  # 软删除：停用而非物理删除
    db.commit()
    return {"ok": True}


# ---- 复核队列 ----

@router.get("/review-queue")
def review_queue(db=Depends(get_db)):
    rows = db.execute(
        select(News).where(News.review_status == "pending").order_by(News.id).limit(50)
    ).scalars().all()
    return [{"id": n.id, "title": n.title, "summary": n.ai_summary,
             "analysis": n.ai_analysis, "confidence": n.ai_confidence,
             "city": n.region_city, "district": n.region_district or ""} for n in rows]


@router.post("/review/{news_id}")
def review_news(news_id: int, body: dict, db=Depends(get_db)):
    _read_only_guard()
    n = db.get(News, news_id)
    if not n:
        raise HTTPException(404)
    n.review_status = "reviewed"
    if body.get("summary") is not None:
        n.ai_summary = body["summary"]
    if body.get("analysis") is not None:
        n.ai_analysis = body["analysis"]
    db.commit()
    return {"ok": True}


@router.delete("/review/{news_id}")
def reject_news(news_id: int, db=Depends(get_db)):
    """复核不通过：重置为待解读。"""
    _read_only_guard()
    n = db.get(News, news_id)
    if not n:
        raise HTTPException(404)
    n.review_status = "auto"
    n.status = "fetched"
    n.ai_summary = ""
    n.ai_key_points = []
    n.ai_analysis = ""
    db.commit()
    return {"ok": True}


# ===== AI 模型配置（后台可填写，覆盖 .env）=====

@router.get("/ai-settings")
def admin_get_ai_settings():
    """返回当前生效的 AI 配置（API Key 脱敏）。"""
    from ..ai import settings
    cfg = settings.public_config()
    return {
        "settings": cfg,
        "masked_keys": sorted(settings.SECRET_KEYS),
        "editable_keys": sorted(settings.EDITABLE_KEYS),
        "providers": [
            {"id": p, "base_url": u, "default_model": m}
            for p, u, m in (
                (k, v, config.AI_DEFAULT_MODELS.get(k, ""))
                for k, v in config.AI_BASE_URLS.items()
            )
        ],
    }


@router.post("/ai-settings")
def admin_save_ai_settings(body: dict):
    """保存后台填写的配置。空字符串跳过（保留 .env 值），需清空请用 clear。"""
    _read_only_guard()
    from ..ai import settings
    values = body.get("settings") if isinstance(body.get("settings"), dict) else body
    written = settings.save_settings(values)
    return {"ok": True, "written": written, "message": f"已保存 {len(written)} 项配置，下条请求即生效"}


@router.post("/ai-settings/clear")
def admin_clear_ai_settings(body: dict):
    """清除覆盖，回退 .env 静态配置。"""
    _read_only_guard()
    from ..ai import settings
    keys = body.get("keys") or []
    if not isinstance(keys, list):
        raise HTTPException(400, "keys 必须是数组")
    removed = settings.clear_settings(keys)
    return {"ok": True, "removed": removed}


@router.post("/ai-settings/test")
def admin_test_ai_settings(body: dict | None = None):
    """用当前生效配置探活；不传 body 用已保存配置，传 channel=fallback 测备用通道。

    不写库、不影响解读进度；返回实际使用的模型名与耗时。
    """
    _read_only_guard()
    import time
    from ..ai import settings
    from ..ai.client import AIQuotaError, _post_chat

    body = body or {}
    channel = body.get("channel", "primary")
    if channel == "fallback":
        if not settings.fallback_enabled():
            raise HTTPException(400, "备用通道未配置完整（Provider / Key / Base URL）")
        base = settings.fallback_base_url()
        key = settings.get_setting("AI_FALLBACK_API_KEY")
        model = body.get("model") or settings.fallback_model()
    else:
        if not settings.enabled():
            raise HTTPException(400, "主通道未配置完整（Provider / Key）")
        base = settings.base_url()
        key = settings.get_setting("AI_API_KEY")
        model = body.get("model") or settings.model()
    t0 = time.time()
    try:
        content = _post_chat(base, key, model,
                             [{"role": "user", "content": "只回复两个字：正常"}],
                             temperature=0.1, max_tokens=100)
    except AIQuotaError as e:
        raise HTTPException(402, str(e))
    except Exception as e:
        raise HTTPException(400, f"探活失败：{type(e).__name__}: {str(e)[:120]}")
    return {"ok": True, "channel": channel, "model": model,
            "elapsed_ms": int((time.time() - t0) * 1000), "reply": content[:80]}
