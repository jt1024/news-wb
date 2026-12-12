"""新闻浏览 API：列表/详情/字典。"""
import json
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, joinedload

from ..auth import require_auth
from ..crawler.sources import AREA_LABELS, PROVINCE_LABELS
from ..db import get_db
from ..models import News, Source, Tag

router = APIRouter(dependencies=[Depends(require_auth)])


@lru_cache(maxsize=1)
def _regions() -> list[dict]:
    """全国行政区划三级树（34 省级 + 地级市 + 区县），随项目打包。"""
    path = Path(__file__).resolve().parents[1] / "data" / "regions.json"
    return json.loads(path.read_text(encoding="utf-8"))["provinces"]


def _brief(n: News) -> dict:
    return {
        "id": n.id,
        "title": n.title,
        "summary": n.ai_summary or (n.content_text[:120] if n.content_text else ""),
        "province": n.region_province or "",
        "city": n.region_city,
        "district": n.region_district or "",
        "org": n.region_org or "",
        "area": n.region_area or "",
        "level": n.level,
        "source": n.source.name if n.source else "",
        "content_type": n.content_type,
        "beneficiary": n.ai_beneficiary or "",
        "action_deadline": n.ai_action_deadline or "",
        "keywords": n.ai_keywords or "",
        "tags": [t.name for t in n.tags],
        "publish_time": n.publish_time.isoformat() if n.publish_time else None,
        "url": n.url,
        "status": n.status,
        "confidence": n.ai_confidence,
    }


@router.get("/api/news")
def list_news(
    province: str = "",
    city: str = "",
    district: str = "",
    level: str = "",
    org: str = "",
    area: str = "",
    type_: str = Query("", alias="type"),
    tag: str = "",
    # 受益方筛选：business/family/investor/government/public/none，按逗号分隔存储 LIKE 匹配
    beneficiary: str = "",
    kw: str = "",
    q: str = "",
    start: str = "",
    end: str = "",
    # 第二套独立地区筛选（中部三级标签）：与上部条件 AND 叠加
    b_province: str = "",
    b_city: str = "",
    b_district: str = "",
    b_level: str = "",
    b_org: str = "",
    b_area: str = "",
    page: int = 1,
    size: int = 20,
    db: Session = Depends(get_db),
):
    stmt = select(News).options(joinedload(News.source), joinedload(News.tags))
    if province:
        stmt = stmt.where(News.region_province == province)
    if city:
        stmt = stmt.where(News.region_city == city)
    if district:
        stmt = stmt.where(News.region_district == district)
    if level:
        stmt = stmt.where(News.level == level)
    if org:
        stmt = stmt.where(News.region_org == org)
    if area:
        stmt = stmt.where(News.region_area == area)
    if b_province:
        stmt = stmt.where(News.region_province == b_province)
    if b_city:
        stmt = stmt.where(News.region_city == b_city)
    if b_district:
        stmt = stmt.where(News.region_district == b_district)
    if b_level:
        stmt = stmt.where(News.level == b_level)
    if b_org:
        stmt = stmt.where(News.region_org == b_org)
    if b_area:
        stmt = stmt.where(News.region_area == b_area)
    if type_:
        stmt = stmt.where(News.content_type == type_)
    if tag:
        stmt = stmt.where(News.tags.any(Tag.name == tag))
    if beneficiary:
        stmt = stmt.where(News.ai_beneficiary.like(f"%{beneficiary}%"))
    if kw:
        # 细分关键词检索：匹配 ai_keywords 自由字段（逗号分隔短语）
        stmt = stmt.where(News.ai_keywords.like(f"%{kw}%"))
    if q:
        like = f"%{q}%"
        stmt = stmt.where(or_(News.title.like(like), News.content_text.like(like), News.ai_summary.like(like)))
    if start:
        stmt = stmt.where(News.publish_time >= datetime.fromisoformat(start))
    if end:
        stmt = stmt.where(News.publish_time <= datetime.fromisoformat(end + "T23:59:59") if len(end) == 10 else datetime.fromisoformat(end))
    stmt = stmt.order_by(News.publish_time.desc().nullslast(), News.id.desc())

    total_n = len(db.execute(stmt.with_only_columns(News.id).order_by(None)).scalars().all())
    size = min(max(size, 1), 100)  # 前端每页 10/20/50/100，后端兜底防超大查询
    rows = db.execute(stmt.offset((page - 1) * size).limit(size)).scalars().unique().all()
    return {"total": total_n, "page": page, "size": size, "items": [_brief(n) for n in rows]}


@router.get("/api/news/{news_id}")
def news_detail(news_id: int, db: Session = Depends(get_db)):
    n = db.get(News, news_id)
    if not n:
        raise HTTPException(404, "not found")
    d = _brief(n)
    d.update({
        "content_text": n.content_text,
        "ai_key_points": n.ai_key_points,
        "ai_analysis": n.ai_analysis,
        "ai_model": n.ai_model,
        "review_status": n.review_status,
        "version": n.version,
        "fetch_time": n.fetch_time.isoformat(),
    })
    return d


@router.post("/api/news/{news_id}/interpret")
async def interpret_single(news_id: int, db: Session = Depends(get_db)):
    """手动触发单篇 AI 解读（前台详情页按钮）。"""
    import asyncio

    from ..ai import settings
    from ..ai.pipeline import interpret_one

    if not settings.enabled():
        raise HTTPException(400, "AI 未配置：请在后台「AI 模型配置」填写 Provider 与 API Key")
    n = db.get(News, news_id)
    if not n:
        raise HTTPException(404, "not found")
    ok = await asyncio.to_thread(interpret_one, db, n)
    db.commit()
    return {"ok": ok, "error": n.ai_error if not ok else ""}


@router.get("/api/meta")
def meta(db: Session = Depends(get_db)):
    cities = [r[0] for r in db.execute(select(News.region_city).distinct()).all() if r[0]]
    # 省份下拉从「启用源」取：新接入的省还没抓到文章时也要有选项；
    # 国家级源的 province 是「全国」，不作为省份选项；港澳台地区用独立维度。
    present_provinces = {
        r[0] for r in db.execute(
            select(Source.region_province).where(Source.enabled == True).distinct()  # noqa: E712
        ).all()
        if r[0] and r[0] != "全国"
    }
    provinces = [p for p in PROVINCE_LABELS if p in present_provinces] + sorted(
        present_provinces - set(PROVINCE_LABELS)
    )
    # 从源配置取而非新闻表：新接入的区还没抓到文章时，筛选下拉也要有选项
    districts = [r[0] for r in db.execute(select(Source.region_district).distinct()).all() if r[0]]
    orgs = [r[0] for r in db.execute(select(Source.region_org).distinct()).all() if r[0]]
    # 地区下拉按 AREA_LABELS 固定顺序展示，避免中文排序把「港澳综合」挤到前面
    present_areas = {r[0] for r in db.execute(select(Source.region_area).distinct()).all() if r[0]}
    areas = [a for a in AREA_LABELS if a in present_areas] + sorted(present_areas - set(AREA_LABELS))
    tags = [t.name for t in db.execute(select(Tag)).scalars()]
    sources = [{"id": s.id, "name": s.name, "city": s.region_city,
                "district": s.region_district or "", "org": s.region_org or "",
                "area": s.region_area or "", "level": s.level, "enabled": s.enabled}
               for s in db.execute(select(Source)).scalars()]
    return {"provinces": provinces, "cities": sorted(cities), "districts": sorted(districts),
            "orgs": sorted(orgs), "areas": areas, "tags": tags, "sources": sources,
            "regions": _regions(),  # 完整行政区划树：34 省级（含港澳台）+ 地级市 + 区县
            "types": [
                {"key": "news", "label": "新闻动态"},
                {"key": "notice", "label": "通知公告"},
                {"key": "policy", "label": "政策文件"},
                {"key": "interpretation", "label": "政策解读"},
                {"key": "procurement", "label": "招采公示"},
            ]}
