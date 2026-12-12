"""ORM 模型：源站点、新闻、标签、抓取日志。"""
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


class Source(Base):
    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    region_province: Mapped[str] = mapped_column(String(20), default="广东省")
    region_city: Mapped[str] = mapped_column(String(20), default="")
    region_district: Mapped[str] = mapped_column(String(20), default="")  # 区/县，市级源为空
    region_org: Mapped[str] = mapped_column(String(50), default="")  # 国家部委/机构简称，国家级源专用
    # 港澳台地区专用维度，与广东省省/市/区体系完全隔离；取值见 sources.py 的 AREA_LABELS
    region_area: Mapped[str] = mapped_column(String(20), default="")
    level: Mapped[str] = mapped_column(String(20), default="city")  # national|province|city|district|area
    base_url: Mapped[str] = mapped_column(String(500), default="")
    list_url: Mapped[str] = mapped_column(String(500))
    fetch_type: Mapped[str] = mapped_column(String(10), default="html")  # rss|html
    selector_config: Mapped[dict] = mapped_column(JSON, default=dict)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_fetch_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 增量抓取水位：本源已见过的最新发布日期。只在本源整轮成功后推进。
    last_max_publish: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 连续失败轮次，达到阈值后熔断跳过，避免对异常站点持续施压。
    consecutive_fail: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    news: Mapped[list["News"]] = relationship(back_populates="source")


class News(Base):
    __tablename__ = "news"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(500))
    content_text: Mapped[str] = mapped_column(Text, default="")
    content_html: Mapped[str] = mapped_column(Text, default="")
    url: Mapped[str] = mapped_column(String(1000))
    url_hash: Mapped[str] = mapped_column(String(64), index=True)
    title_hash: Mapped[str] = mapped_column(String(64), index=True)
    simhash: Mapped[int] = mapped_column(Integer, default=0)  # sqlite 下存指纹低 64 位有符号整数
    simhash_hex: Mapped[str] = mapped_column(String(16), default="")  # 便于跨库一致比较

    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    source: Mapped["Source"] = relationship(back_populates="news")

    region_province: Mapped[str] = mapped_column(String(20), default="广东省")
    region_city: Mapped[str] = mapped_column(String(20), default="")
    region_district: Mapped[str] = mapped_column(String(20), default="")
    region_org: Mapped[str] = mapped_column(String(50), default="")
    region_area: Mapped[str] = mapped_column(String(20), default="")
    level: Mapped[str] = mapped_column(String(20), default="city")

    content_type: Mapped[str] = mapped_column(String(20), default="news")
    publish_time: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    fetch_time: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)

    status: Mapped[str] = mapped_column(String(20), default="fetched")  # fetched|interpreted|skipped|failed
    review_status: Mapped[str] = mapped_column(String(20), default="auto")  # auto|pending|reviewed
    version: Mapped[int] = mapped_column(Integer, default=1)

    ai_summary: Mapped[str] = mapped_column(Text, default="")
    ai_key_points: Mapped[list] = mapped_column(JSON, default=list)
    ai_analysis: Mapped[str] = mapped_column(Text, default="")
    ai_confidence: Mapped[float] = mapped_column(Float, default=0.0)
    ai_model: Mapped[str] = mapped_column(String(50), default="")
    ai_error: Mapped[str] = mapped_column(Text, default="")
    # 受益方维度标签：business/family/investor/government/public/none，多个英文逗号分隔
    ai_beneficiary: Mapped[str] = mapped_column(String(30), default="")
    # 行动窗口：YYYY-MM-DD 具体截止日 | ongoing 长期有效 | none 无明确窗口
    ai_action_deadline: Mapped[str] = mapped_column(String(40), default="")
    # 细分关键词（自由词，不受控）：捕捉具体主题如"数据要素""适老化改造"，英文逗号分隔
    ai_keywords: Mapped[str] = mapped_column(Text, default="")
    interpreted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    tags: Mapped[list["Tag"]] = relationship(secondary="news_tags", lazy="selectin")

    __table_args__ = (
        Index("ix_news_publish", "publish_time"),
        Index("ix_news_city", "region_city"),
        Index("ix_news_area", "region_area"),
        Index("ix_news_status", "status"),
    )


class Tag(Base):
    __tablename__ = "tags"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(50), unique=True)
    category: Mapped[str] = mapped_column(String(20), default="theme")  # theme|custom


class AiSetting(Base):
    """AI 运行期配置：后台可填写，覆盖 .env 静态值。

    key-value 存储，只放白名单键（见 app/ai/settings.py 的 EDITABLE_KEYS）。
    API key 是敏感信息，读取返回时由路由层脱敏；写操作仅限本地后台。
    """

    __tablename__ = "ai_settings"

    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.now, onupdate=datetime.now)


class NewsTag(Base):
    __tablename__ = "news_tags"
    news_id: Mapped[int] = mapped_column(ForeignKey("news.id"), primary_key=True)
    tag_id: Mapped[int] = mapped_column(ForeignKey("tags.id"), primary_key=True)


class SkippedURL(Base):
    """已确认无有效正文的条目，短期内抑制重复下载。

    政府站列表里常有纯图片海报页、视频页或已下线的失效链接，正文提取为空。
    这类条目不入库（避免污染新闻流），但下轮仍会被当成新条目重新下载，
    每轮制造一条无意义失败备注。记录后按 TTL 静默跳过，到期自动重试。
    """

    __tablename__ = "skipped_urls"

    url_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    url: Mapped[str] = mapped_column(String(1000), default="")
    reason: Mapped[str] = mapped_column(String(20), default="empty")  # empty|not_found
    hit_count: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)


class FetchLog(Base):
    __tablename__ = "fetch_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"))
    started_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="running")  # running|ok|error
    found: Mapped[int] = mapped_column(Integer, default=0)
    inserted: Mapped[int] = mapped_column(Integer, default=0)
    duplicated: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
