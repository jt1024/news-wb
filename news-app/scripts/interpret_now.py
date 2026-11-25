"""立即解读所有待解读新闻（status=fetched），遇 402 才等额度窗口续跑。

与 interpret_until_done.py 的区别：首轮不等窗口、探活通过就直接开跑，
适合额度当前可用、想马上消化积压的场景。

用法：.venv/bin/python scripts/interpret_now.py [恢复时间1 ...]
  例：.venv/bin/python scripts/interpret_now.py 00:01 05:01
"""
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

DB = os.path.join(ROOT, "data", "news.db")
WORKERS = 5
BATCH = 20
PREFIX = "interpret_now_w"


def pending() -> int:
    c = sqlite3.connect(DB)
    n = c.execute("select count(*) from news where status='fetched'").fetchone()[0]
    c.close()
    return n


def quota_ok() -> bool:
    from app.ai.client import chat, AIQuotaError
    try:
        chat([{"role": "user", "content": "回复OK"}], max_tokens=2000)
        return True
    except AIQuotaError:
        return False


def next_slot(times, after: datetime):
    cands = []
    for t in times:
        h, m = map(int, t.split(":"))
        for day in (0, 1, 2):
            cand = after.replace(hour=h, minute=m, second=0, microsecond=0) + timedelta(days=day)
            if cand > after:
                cands.append(cand)
                break
    return min(cands) if cands else None


def run_wave(tag: str) -> bool:
    """启动 5 个分片 worker 并等待结束。返回是否需续跑（402 或异常退出）。"""
    procs = []
    for k in range(WORKERS):
        log = open(os.path.join(ROOT, "data", f"{PREFIX}{k}.log"), "a")
        p = subprocess.Popen(
            [sys.executable, "-u", os.path.join(ROOT, "scripts", "interpret_worker.py"),
             str(WORKERS), str(k), str(BATCH)],
            stdout=log, stderr=subprocess.STDOUT, cwd=ROOT)
        procs.append(p)
    exits = [p.wait() for p in procs]
    aborted_402, crashed = False, []
    for k, rc in enumerate(exits):
        with open(os.path.join(ROOT, "data", f"{PREFIX}{k}.log"), "rb") as f:
            tail = f.read()[-2500:].decode("utf-8", "ignore")
        if "ABORT" in tail and "402" in tail:
            aborted_402 = True
        elif rc != 0:
            crashed.append((k, rc))
    state = "402中止" if aborted_402 else ("异常退出" if crashed else "正常完成")
    if crashed:
        print(f"[guard] {tag} worker 异常退出: {crashed}", flush=True)
    print(f"[guard] {tag} 本轮结束 {state} 剩余={pending()}", flush=True)
    return aborted_402 or bool(crashed)


def main():
    times = sys.argv[1:] or ["00:01", "05:01", "12:01", "17:01"]
    p0 = pending()
    print(f"[guard] START {datetime.now():%m-%d %H:%M:%S} 待解读={p0} 恢复时间表={times}", flush=True)
    first = True
    while pending() > 0:
        if not quota_ok():
            if not first:
                print(f"[guard] {datetime.now():%H:%M} 探活仍 402，等窗口", flush=True)
        else:
            print(f"[guard] {datetime.now():%H:%M} 探活通过，启动 worker", flush=True)
            aborted = run_wave(datetime.now().strftime("%H:%M"))
            if pending() == 0:
                break
            if not aborted:
                print(f"[guard] STOP 非402原因停止，剩余={pending()}，需人工检查", flush=True)
                break
        first = False
        slot = next_slot(times, datetime.now())
        if slot is None:
            print(f"[guard] STOP 时间表用尽仍有剩余={pending()}", flush=True)
            break
        wait_s = (slot - datetime.now()).total_seconds()
        print(f"[guard] 等待额度窗口 {slot:%m-%d %H:%M}（{wait_s/60:.0f} 分钟）", flush=True)
        time.sleep(wait_s)
    p = pending()
    print(f"[guard] DONE {datetime.now():%m-%d %H:%M:%S} | "
          f"{'全部解读完成' if p == 0 else f'剩余 {p} 篇未解读'}", flush=True)


if __name__ == "__main__":
    main()
