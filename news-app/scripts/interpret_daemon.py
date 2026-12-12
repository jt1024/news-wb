"""解读常驻服务：持续消化待解读新闻，与抓取完全解耦。

背景（2026-12-12 事故）：
  原先解读只有两个触发点——服务内 `_run_pipeline`（串在抓取之后，抓取卡死就
  永远轮不到）和会话里手动起的守护脚本（会话一结束就没了）。结果 12-08
  之后连续四天没有任何解读在跑，积压到 4778 篇；期间 12-11 12:00 的定时
  轮次又因抓取阶段卡在 502 站点上跑了 17 小时，把后续所有轮次饿死。

本脚本是 launchd 常驻服务（com.jt.gov-news-interpret），特征：
  * 永不退出：消化完就休眠，有新稿进来继续干活；
  * 单实例：flock 互斥，多开也不会重复解读；
  * 遇到 402/429 自动退避等待，不崩溃、不烧配额；
  * 只读 status='fetched' 的行，与抓取轮次互不干扰。

用法：.venv/bin/python scripts/interpret_daemon.py [--once] [--interval 120]
  --once     只消化一轮就退出（测试/排障用）
  --interval 空闲时的轮询间隔秒数（默认取 config.INTERPRET_DAEMON_IDLE_SECONDS）
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import fcntl
import logging
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
sys.path.insert(0, str(ROOT))

from app import config  # noqa: E402

DB = ROOT / "data" / "news.db"
LOCK_PATH = ROOT / "data" / "interpret.lock"
LOG_PATH = ROOT / "data" / "interpret_daemon.log"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(name)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger("interpret.daemon")


def pending() -> int:
    """待解读篇数（status='fetched'）。"""
    try:
        with sqlite3.connect(DB, timeout=10) as c:
            return c.execute("select count(*) from news where status='fetched'").fetchone()[0]
    except Exception as e:  # noqa: BLE001
        log.warning("查询待解读失败: %s", e)
        return 0


def acquire_lock():
    """抢单实例锁；抢不到说明已有实例在跑，返回 None。"""
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fh = open(LOCK_PATH, "a+", encoding="utf-8")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return None
    fh.seek(0)
    fh.truncate()
    fh.write(f"pid={os.getpid()}\n")
    fh.flush()
    return fh


def quota_ok() -> bool:
    """探活：额度/限流可用返回 True。任何异常都只返回 False，不向外抛。"""
    from app.ai.client import chat, AIQuotaError, AIRateLimitError
    try:
        chat([{"role": "user", "content": "回复OK"}], max_tokens=200)
        return True
    except (AIQuotaError, AIRateLimitError):
        return False
    except Exception:  # noqa: BLE001
        return False


def interpret_once() -> dict:
    """消化一轮待解读（走 pipeline.run_interpret，自带重试与降级）。"""
    from app.ai.pipeline import run_interpret
    return run_interpret(0)


def _interpret_one_isolated(news_id: int) -> tuple[bool, str]:
    """在独立 Session 里解读单篇（Session 非线程安全，不能跨线程共享）。

    返回 (是否成功, 错误摘要)。
    """
    from app.db import SessionLocal
    from app.models import News
    from app.ai.pipeline import interpret_one

    db = SessionLocal()
    try:
        news = db.get(News, news_id)
        if news is None or news.status != "fetched":
            return True, ""
        ok = interpret_one(db, news)
        db.commit()
        return ok, "" if ok else (news.ai_error or "")[:120]
    except Exception as e:  # noqa: BLE001
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False, f"{type(e).__name__}: {str(e)[:100]}"
    finally:
        db.close()


def interpret_pool(limit: int, workers: int) -> dict:
    """并发消化最多 limit 篇待解读。

    每篇用独立 Session + 独立线程；遇 429/402 由 pipeline 内部退避重试。
    单篇失败只记日志，不影响其它篇，也不中断整轮。
    """
    from sqlalchemy import select

    from app.db import SessionLocal
    from app.models import News

    db = SessionLocal()
    try:
        ids = [r[0] for r in db.execute(
            select(News.id).where(News.status == "fetched").order_by(News.id).limit(limit)
        ).all()]
    finally:
        db.close()

    if not ids:
        return {"processed": 0, "ok": 0, "failed": 0}

    ok = failed = 0
    errors: list[str] = []
    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        for success, err in ex.map(_interpret_one_isolated, ids):
            if success:
                ok += 1
            else:
                failed += 1
                if err:
                    errors.append(err)
    if errors:
        log.warning("本轮 %d 篇失败，样例: %s", failed, errors[:3])
    return {"processed": len(ids), "ok": ok, "failed": failed}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只跑一轮就退出")
    ap.add_argument("--interval", type=int, default=None,
                    help="空闲轮询间隔秒数（默认 config.INTERPRET_DAEMON_IDLE_SECONDS）")
    ap.add_argument("--workers", type=int, default=None,
                    help="并发线程数（默认 config.INTERPRET_DAEMON_WORKERS）")
    ap.add_argument("--limit", type=int, default=None,
                    help="单轮最多消化篇数（默认 config.INTERPRET_DAEMON_BATCH）")
    args = ap.parse_args()

    idle = args.interval if args.interval is not None else config.INTERPRET_DAEMON_IDLE_SECONDS
    workers = args.workers if args.workers is not None else config.INTERPRET_DAEMON_WORKERS
    limit = args.limit if args.limit is not None else config.INTERPRET_DAEMON_BATCH

    lock = acquire_lock()
    if lock is None:
        log.info("已有解读实例在运行，本实例退出")
        return 0

    log.info("解读守护启动 pid=%s 待解读=%d 空闲间隔=%ds 并发=%d 单轮上限=%d",
             os.getpid(), pending(), idle, workers, limit)
    try:
        while True:
            n = pending()
            if n <= 0:
                log.info("无积压，休眠 %ds", idle)
                if args.once:
                    break
                time.sleep(idle)
                continue

            if not quota_ok():
                # 额度耗尽或限流：等一会儿再试，不要连续探活把限流打得更死。
                log.warning("探活未通过（额度/限流），%ds 后重试，待解读=%d", idle, n)
                if args.once:
                    break
                time.sleep(idle)
                continue

            log.info("开始消化积压 %d 篇", n)
            t0 = time.time()
            try:
                r = interpret_pool(limit, workers)
            except Exception as e:  # noqa: BLE001
                # 任何单轮异常都不能让守护进程退出，否则又退回"没人解读"的状态。
                log.exception("本轮解读异常: %s", e)
                r = {"processed": 0, "ok": 0, "failed": 0}
            left = pending()
            log.info("本轮完成 处理=%s 成功=%s 失败=%s 剩余=%d 耗时=%.0fs 速率=%.1f篇/分",
                     r.get("processed"), r.get("ok"), r.get("failed"), left, time.time() - t0,
                     (r.get("processed") / max(time.time() - t0, 1)) * 60)

            if args.once:
                break
            if left <= 0:
                time.sleep(min(idle, 60))
            else:
                # 仍有积压：稍作喘息再继续，避免连续打满触发限流。
                time.sleep(5)
    finally:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            lock.close()
        except OSError:
            pass
        log.info("解读守护退出")
    return 0


if __name__ == "__main__":
    sys.exit(main())
