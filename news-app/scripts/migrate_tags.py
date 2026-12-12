"""标签体系治理：把 1576 个自拟标签归并到 25 个受控主题。

用法：
  .venv/bin/python scripts/migrate_tags.py build   # 规则+AI 生成映射与清洗报告（只读）
  .venv/bin/python scripts/migrate_tags.py apply   # 事务内重写 news_tags、删除非受控标签
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sqlite3  # noqa: E002

# 25 个受控主题词表（= 新 ALLOWED_TAGS，两处保持一致）
THEMES = ["经济", "金融", "科技", "产业", "农业", "乡村振兴", "民生", "教育",
          "医疗", "养老", "住房", "交通", "营商环境", "招采", "安全", "生态环保",
          "文旅", "体育", "就业", "人事", "党建", "法治", "基层治理", "外交", "其他"]

# 规则映射：正则子串命中即归入主题，按顺序先具体后宽泛
RULES = [
    (r"招采|采购|招标|投标|中标|公共资源交易", "招采"),
    (r"营商|审批|放管服|企业服务|行政许可|商事|登记注册|注销", "营商环境"),
    (r"养老|敬老|老龄|适老|助餐|老年", "养老"),
    (r"党建|党风|廉政|廉洁|反腐|腐败|纪检|纪律|巡察|巡视|问责|党务|党课|党史|党性|党纪|党内|党校|党员|支部|党委|统战|统一战线|作风|管党|治党|双拥|拥军|军工|烈属", "党建"),
    (r"法治|普法|司法|依法|法律|宪法|立法|执法|复议|诉讼|监狱|矫正|戒毒|政法|公证|法援", "法治"),
    (r"外交|国际|中美|中俄|中欧|中日|中非|东盟|一带一路|双边|多边|领事|国事|元首|涉外|港澳|两岸|侨|上合|金砖|APEC", "外交"),
    (r"金融|资本市场|证券|基金|保险|银行|上市|期货|外汇|非法集资", "金融"),
    (r"体育|健身|奥运|足球|冰雪|赛事", "体育"),
    (r"医疗|卫生|医保|医院|药|健康|疫苗|疾控|康复|生育|妇幼|中医", "医疗"),
    (r"教育|学校|教师|学前|思政|课后|招生|高考|校园|义务教育|职业培训|培训|技能|研学", "教育"),
    (r"住房|不动产|房产|公积金|物业|棚改|城市更新|旧改|宅基地|征地", "住房"),
    (r"交通|公路|铁路|机场|港口|地铁|轨道|航道|快递|物流", "交通"),
    (r"安全|应急|消防|防灾|防汛|救灾|地震|食品|药品|特种设备|治安|禁毒|扫黑|公安|警察", "安全"),
    (r"农业|粮食|种植|养殖|畜牧|渔业|农机|耕地|高标准农田|惠农|农用地", "农业"),
    (r"乡村|振兴|脱贫|帮扶|三农|集体经济|驻村|东西部协作|对口|易地搬迁", "乡村振兴"),
    (r"生态|环保|环境|污染|绿色|节能|双碳|碳排放|碳达峰|河长|林长|湿地|垃圾|水务|水环境|大气|噪声|动物|鸟类|自然资源|国土|土地|矿产|测绘|林业", "生态环保"),
    (r"文旅|文化|旅游|文物|非遗|博物|艺术|文艺|传媒|媒体|宣传|文明|阅读|出版|社科|英烈|红色", "文旅"),
    (r"信访|社区|网格|基层|治理|政务|协商|民政|社会组织|移风易俗|村务|民主|换届|选举", "基层治理"),
    (r"退役军人|残疾人|妇女|儿童|工会|共青团|慈善|公益|救助|低保|社保|婚姻|殡葬|老龄|妇产", "民生"),
    (r"人事|干部|任免|公务员|编制|人才|招聘|退役军人事务|军队|武装|征兵|国防|兵役", "人事"),
    (r"产业|工业|制造|能源|电力|国企|园区|招商|信息化|互联网|平台经济|烟草|化工|建筑|工程", "产业"),
    (r"经济|财政|税|统计|审计|投资|消费|价格|贸易|外贸|GDP|规划|预算|债务|区域|湾区|开发区", "经济"),
    (r"科技|创新|人工智能|数据|数字|研发|专利|知识产权|航天|科普|标准|数字化", "科技"),
]


def rule_map(name: str) -> str | None:
    for pat, theme in RULES:
        if re.search(pat, name):
            # 规则命中但恰好就是另一个受控主题名（如"民生保障"）→ 用主题名本身
            return theme
    return None


def ai_batch_map(names: list[str], chunk_size: int = 40) -> dict[str, str]:
    """AI 批量归类：每次 40 个标签，轻量模型，输出 JSON 映射。

    带重试与断点续跑：进度写入 data/tag_mapping_ai_progress.json，
    每批完成立即落盘，重跑时跳过已完成批次。
    """
    import time
    from app.ai.client import chat
    from app.ai import settings as ai_settings
    from app.ai.pipeline import parse_llm_json

    progress_path = ROOT / "data" / "tag_mapping_ai_progress.json"
    out: dict[str, str] = {}
    if progress_path.exists():
        out = json.loads(progress_path.read_text(encoding="utf-8"))
    hint = "、".join(THEMES)
    for i in range(0, len(names), chunk_size):
        chunk = [n for n in names[i:i + chunk_size] if n not in out]
        if not chunk:
            continue
        listing = "\n".join(f"{j+1}. {n}" for j, n in enumerate(chunk))
        prompt = (
            f"把下列政务新闻标签各归入且仅归入一个主题。主题词表：{hint}\n"
            f"要求：语义就近，宽泛优先；地名/无意义/无法判断的归「其他」。\n"
            f"标签列表：\n{listing}\n\n"
            '严格输出 JSON：{"map": {"标签1": "主题", ...}}，必须覆盖全部输入标签。只输出 JSON。'
        )
        for attempt in range(4):
            try:
                raw = chat([{"role": "user", "content": prompt}],
                           model=ai_settings.model(), max_tokens=8000)
                data = parse_llm_json(raw)
                got = data.get("map", {})
                for n in chunk:
                    t = str(got.get(n, "其他")).strip()
                    out[n] = t if t in THEMES else "其他"
                progress_path.write_text(
                    json.dumps(out, ensure_ascii=False), encoding="utf-8")
                print(f"  AI 批次 {i//chunk_size+1}: {len(chunk)} 个标签完成（累计 {len(out)}）")
                break
            except Exception as e:  # noqa: BLE001
                wait = 5 * (attempt + 1)
                print(f"  批次 {i//chunk_size+1} 第{attempt+1}次失败: {str(e)[:80]}，{wait}s 后重试")
                time.sleep(wait)
        else:
            print(f"  批次 {i//chunk_size+1} 连续失败，本批标签默认归「其他」")
            for n in chunk:
                out[n] = "其他"
            progress_path.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return out


def load_all_tags(conn) -> list[tuple[int, str, int]]:
    return conn.execute(
        """select t.id, t.name, count(nt.news_id) from tags t
           left join news_tags nt on nt.tag_id=t.id
           group by t.id order by count(nt.news_id) desc"""
    ).fetchall()


def build_mapping(conn) -> dict[str, str]:
    tags = load_all_tags(conn)
    mapping: dict[str, str] = {}
    rest: list[str] = []
    for _, name, _cnt in tags:
        if name in THEMES:
            mapping[name] = name
            continue
        t = rule_map(name)
        if t:
            mapping[name] = t
        else:
            rest.append(name)
    print(f"总标签 {len(tags)}：规则命中 {len(mapping)-len([n for n in mapping if n in THEMES])}，主题名直通 {sum(1 for n in mapping if n in THEMES)}，待 AI {len(rest)}")
    if rest:
        mapping.update(ai_batch_map(rest))
    return mapping


def write_report(conn, mapping: dict[str, str]):
    tags = {name: cnt for _, name, cnt in load_all_tags(conn)}
    themes_count: dict[str, int] = {}
    for name, theme in mapping.items():
        themes_count[theme] = themes_count.get(theme, 0) + tags.get(name, 0)
    lines = [
        "# 标签清洗报告（2026-12-12）",
        "",
        f"- 原始标签：{len(mapping)} 个（受控前）",
        f"- 受控主题：{len(THEMES)} 个",
        "",
        "## 归并后各主题文章量（按旧关联计，同一篇多标签会重复计入）",
        "",
    ]
    for theme, cnt in sorted(themes_count.items(), key=lambda x: -x[1]):
        lines.append(f"- {theme}: {cnt}")
    lines += ["", "## 完整映射表", ""]
    for name in sorted(mapping, key=lambda n: -tags.get(n, 0)):
        mark = "" if mapping[name] != "其他" else " ⚠️"
        lines.append(f"- `{name}` → {mapping[name]}{mark}（{tags.get(name, 0)} 篇）")
    out = ROOT / "data" / "tag_mapping_report.md"
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"报告已写入 {out}")


def apply_migration(conn, mapping: dict[str, str]):
    theme_ids = {}
    for t in THEMES:
        row = conn.execute("select id from tags where name=?", (t,)).fetchone()
        if row:
            theme_ids[t] = row[0]
    for t in THEMES:
        if t not in theme_ids:
            cur = conn.execute("insert into tags(name, category) values(?, 'theme')", (t,))
            theme_ids[t] = cur.lastrowid
            print(f"  新建主题标签: {t}")

    # 先读全部旧关联与标签名映射，再在事务内重建
    name_to_theme = {name: mapping.get(name, "其他") for (name,) in
                     conn.execute("select name from tags").fetchall()}
    old_rels = conn.execute("select news_id, tag_id from news_tags").fetchall()
    tag_name = dict(conn.execute("select id, name from tags").fetchall())

    new_rels: set[tuple[int, int]] = set()
    dropped = 0
    for news_id, tag_id in old_rels:
        theme = name_to_theme.get(tag_name.get(tag_id, ""), "其他")
        new_rels.add((news_id, theme_ids[theme]))

    before = len(old_rels)
    conn.execute("delete from news_tags")
    conn.executemany("insert into news_tags(news_id, tag_id) values(?, ?)",
                     sorted(new_rels))
    # 删除全部非受控标签
    keep = set(THEMES)
    removed = conn.execute(
        "delete from tags where name not in (%s)" % ",".join("?" * len(keep)),
        tuple(keep)).rowcount
    conn.commit()
    print(f"关联：{before} 条 → {len(new_rels)} 条（去重合并 {before - len(new_rels)} 条）")
    print(f"删除非受控标签：{removed} 个")
    final = conn.execute(
        """select t.name, count(nt.news_id) from tags t
           left join news_tags nt on nt.tag_id=t.id
           group by t.id order by count(nt.news_id) desc""").fetchall()
    total_news = conn.execute(
        "select count(distinct news_id) from news_tags").fetchone()[0]
    print(f"迁移后有标签的文章：{total_news} 篇")
    for name, cnt in final:
        print(f"  {name}: {cnt}")


def main():
    cmd = sys.argv[1] if len(sys.argv) > 1 else "build"
    conn = sqlite3.connect(ROOT / "data" / "news.db")
    if cmd == "build":
        mapping = build_mapping(conn)
        (ROOT / "data" / "tag_mapping.json").write_text(
            json.dumps(mapping, ensure_ascii=False, indent=1), encoding="utf-8")
        write_report(conn, mapping)
        print(f"映射已写入 data/tag_mapping.json（{len(mapping)} 条）")
    elif cmd == "refine":
        # 对被截断兜底成「其他」的标签，用更小批次重新归类（规则命中不动）
        progress_path = ROOT / "data" / "tag_mapping_ai_progress.json"
        prog = json.loads(progress_path.read_text(encoding="utf-8"))
        suspects = [n for n, v in prog.items() if v == "其他"]
        print(f"待精修「其他」标签：{len(suspects)} 个")
        if suspects:
            # 先从进度中移除，否则断点续跑会把这些已有条目当"已完成"跳过
            for n in suspects:
                prog.pop(n, None)
            progress_path.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")
            prog.update(ai_batch_map(suspects, chunk_size=15))
            progress_path.write_text(json.dumps(prog, ensure_ascii=False), encoding="utf-8")
        mapping = build_mapping(conn)
        (ROOT / "data" / "tag_mapping.json").write_text(
            json.dumps(mapping, ensure_ascii=False, indent=1), encoding="utf-8")
        write_report(conn, mapping)
        print(f"映射与报告已重建（{len(mapping)} 条）")
    elif cmd == "apply":
        mapping = json.loads((ROOT / "data" / "tag_mapping.json").read_text(encoding="utf-8"))
        apply_migration(conn, mapping)
    else:
        print("用法: build | apply")


if __name__ == "__main__":
    main()
