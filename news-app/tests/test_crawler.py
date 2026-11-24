"""抓取层：标题清洗、同站过滤、列表解析、噪音行剔除、日期解析、WAF 挑战。"""
import json
import time
import unittest
from datetime import datetime
from types import SimpleNamespace

import httpx

from app.crawler import waf
from app.models import Source

from app.crawler.base import (
    Fetcher,
    _clean_text_lines,
    _clean_title,
    _detail_publish_date,
    _is_footer_only,
    _parse_date,
    _parse_date_from_url,
    _text_from_node,
    _title_from_link,
    same_site,
)
from bs4 import BeautifulSoup


class CleanTitleTests(unittest.TestCase):
    def test_strips_br_tag(self):
        self.assertEqual(
            _clean_title("东莞市召开会议<br/>部署重点工作"),
            "东莞市召开会议 部署重点工作",
        )

    def test_unescapes_entities(self):
        self.assertEqual(
            _clean_title("&quot;十五五&quot;规划编制工作座谈会召开"),
            '"十五五"规划编制工作座谈会召开',
        )

    def test_mixed_html_and_entities(self):
        self.assertEqual(
            _clean_title("<span>关于&nbsp;进一步做好&nbsp; 工作的通知</span>"),
            "关于 进一步做好 工作的通知",
        )

    def test_collapses_whitespace(self):
        self.assertEqual(_clean_title("  甲　乙 \n\t 丙  "), "甲 乙 丙")

    def test_normal_title_unchanged(self):
        t = "市委常委会召开会议 传达学习党的二十届五中全会精神"
        self.assertEqual(_clean_title(t), t)

    def test_non_string_input(self):
        self.assertEqual(_clean_title(123), "123")

    def test_trailing_publish_date_is_stripped(self):
        """交通运输部把日期拼在链接文本尾部，不能进标题。"""
        self.assertEqual(
            _clean_title("全国首个游艇水污染物全接收政策落地三亚 2026-11-06"),
            "全国首个游艇水污染物全接收政策落地三亚",
        )
        self.assertEqual(_clean_title("会议召开 2026年11月6日"), "会议召开")


class StructuredTitleTests(unittest.TestCase):
    """重庆区县站「日期块 + 内容块」列表项：标题不能被拍成日期+摘要长串。"""

    def test_date_plus_con_p(self):
        # 酉阳：date + con>p(真标题) + con>span(摘要)
        html = ('<a href="/x.html"><div class="date"><p>18</p><span>2026.11</span></div>'
                '<div class="con"><p>县委常委会召开扩大会议</p>'
                '<span>11月17日，县委常委会召开扩大会议，学习贯彻…</span></div></a>')
        a = BeautifulSoup(html, "lxml").a
        self.assertEqual(_clean_title(_title_from_link(a)), "县委常委会召开扩大会议")

    def test_date_box_plus_title_box_plain_text(self):
        # 黔江：date-box + title-box(纯文本，无 p 标签)
        html = ('<a href="/y.html"><div class="date-box"><span>20</span>'
                '<span>2026-11</span></div>'
                '<div class="title-box">2026年武陵山片区广电传媒协作体年会在重庆黔江举行</div></a>')
        a = BeautifulSoup(html, "lxml").a
        self.assertEqual(_clean_title(_title_from_link(a)),
                         "2026年武陵山片区广电传媒协作体年会在重庆黔江举行")

    def test_plain_link_unchanged(self):
        a = BeautifulSoup('<a href="/z.html">普通新闻标题测试</a>', "lxml").a
        self.assertEqual(_clean_title(_title_from_link(a)), "普通新闻标题测试")

    def test_no_date_block_keeps_all_text(self):
        # 无日期块时不启用结构化提取，行为与原来一致
        html = '<a href="/w.html"><div class="foo"><p>标题A</p><p>摘要B</p></div></a>'
        a = BeautifulSoup(html, "lxml").a
        self.assertEqual(_clean_title(_title_from_link(a)), "标题A摘要B")


class SameSiteTests(unittest.TestCase):
    def test_same_host(self):
        self.assertTrue(same_site("https://www.heyuan.gov.cn/a.html", "https://www.heyuan.gov.cn"))

    def test_sub_and_parent_domain(self):
        self.assertTrue(same_site("https://zwgk.gd.gov.cn/a.html", "https://www.gd.gov.cn"))
        self.assertTrue(same_site("https://gd.gov.cn/a.html", "https://www.gd.gov.cn"))

    def test_external_icon_link_rejected(self):
        self.assertFalse(same_site("https://wza.isc.org.cn/rzpt/x.html", "https://www.yangjiang.gov.cn"))
        self.assertFalse(same_site("https://evil-gov.cn/x.html", "https://www.meizhou.gov.cn"))

    def test_unparsable_host_is_allowed(self):
        self.assertTrue(same_site("/relative/a.html", "https://www.heyuan.gov.cn"))

    def test_public_suffix_is_not_a_parent_domain(self):
        """所有政务站都在 .gov.cn 下；gov.cn 不能当 samr.gov.cn 的父域放行。

        回归：市场监管总局首页曾把中国政府网通稿当成本部新闻抓入库。
        """
        self.assertFalse(same_site("https://www.gov.cn/yaowen/202611/content_1.htm",
                                   "https://www.samr.gov.cn"))
        self.assertFalse(same_site("https://www.gov.cn/zhengce/content/1.htm",
                                   "https://www.mca.gov.cn"))
        # 真实父子域仍然放行
        self.assertTrue(same_site("https://vod.mnr.gov.cn/ztp/1.htm",
                                  "https://www.mnr.gov.cn"))


class ParseListTests(unittest.TestCase):
    def setUp(self):
        self.source = SimpleNamespace(
            name="测试源",
            base_url="https://www.example.gov.cn",
            list_url="https://www.example.gov.cn/ywdt/index.html",
            fetch_type="html",
            selector_config={"item": "a"},
        )

    def test_filters_external_icon_and_index_link(self):
        html = """
        <ul>
          <li><a href="/ywdt/content/post_100.html"
                 title="广州市召开经济工作会议部署四季度重点工作">标题</a>
              <span>2026-11-07</span></li>
          <li><a href="https://wza.isc.org.cn/rzpt/4577.html"
                 title="适老化无障碍服务">图标</a></li>
          <li><a href="/ywdt/index.html" title="返回要闻动态栏目首页">栏目</a></li>
          <li><a href="javascript:;" title="分享到微信朋友圈">分享</a></li>
        </ul>
        """
        items = Fetcher(self.source)._parse_list(html)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "广州市召开经济工作会议部署四季度重点工作")
        self.assertTrue(items[0].url.endswith("/ywdt/content/post_100.html"))
        self.assertEqual(items[0].publish_time, datetime(2026, 11, 7))

    def test_title_attribute_with_html_is_cleaned(self):
        html = '<li><a href="/a/content/post_1.html" title="会议召开<br/>部署重点工作安排">x</a><span>2026-11-06</span></li>'
        items = Fetcher(self.source)._parse_list(html)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].title, "会议召开 部署重点工作安排")

    def test_href_with_leading_space_is_trimmed(self):
        """增城区列表页 href 写成 ' http://...'，不 strip 会让 httpx 报 UnsupportedProtocol。"""
        html = ('<li><a href=" https://www.example.gov.cn/a/content/post_1.html" '
                'title="增城区人大常委会党组召开扩大会议">x</a></li>')
        items = Fetcher(self.source)._parse_list(html)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://www.example.gov.cn/a/content/post_1.html")
        self.assertNotIn(" ", items[0].url)

    def test_date_in_grandparent_container(self):
        """白云区把标题放 div.tit、日期放父级 div.box，逐层向上才能取到日期。"""
        html = ('<li><div class="box"><div class="tit">'
                '<a href="/ywdt/content/post_2.html" title="白云区传达学习贯彻全会精神干部大会召开">x</a>'
                '</div><span>白云时事 2026-11-05</span></div></li>')
        items = Fetcher(self.source)._parse_list(html)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].publish_time, datetime(2026, 11, 5))

    def test_each_item_keeps_its_own_date(self):
        """同属一个 ul 的条目各取各的日期，不会被相邻条目或首条日期覆盖。"""
        html = ('<ul><li><a href="/a/content/post_1.html" title="第一条新闻标题内容足够长">1</a>'
                '<span>2026-01-01</span></li>'
                '<li><a href="/a/content/post_2.html" title="第二条新闻标题内容足够长">2</a>'
                '<span>2026-11-05</span></li></ul>')
        items = Fetcher(self.source)._parse_list(html)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[1].publish_time, datetime(2026, 11, 5))


class FooterOnlyTests(unittest.TestCase):
    def test_detects_footer_text(self):
        raw = "版权所有：广州市南沙区人民政府\n粤ICP备19092744号\n网站标识码：4401150002"
        self.assertTrue(_is_footer_only(raw))

    def test_keeps_short_real_body(self):
        raw = "11月5日，区人大常委会党组召开扩大会议，研究部署下一阶段重点工作。"
        self.assertFalse(_is_footer_only(raw))

    def test_detail_returns_empty_for_footer_only_page(self):
        html = ('<html><body><div class="content">'
                '<p>版权所有：广州市南沙区人民政府</p><p>粤ICP备19092744号</p>'
                '<p>网站标识码：4401150002</p><p>联系电话：020-12345</p>'
                '</div></body></html>')
        src = SimpleNamespace(name="测试源", base_url="https://www.example.gov.cn",
                              list_url="https://www.example.gov.cn/index.html",
                              fetch_type="html", selector_config={})
        self.assertEqual(Fetcher(src)._extract_detail(html).content_text, "")


class TextCleaningTests(unittest.TestCase):
    def test_removes_layout_noise_but_keeps_body(self):
        lines = [
            "首页 > 要闻动态", "汕头市召开全市高质量发展大会", "2026-11-07",
            "来源：汕头日报", "分享到：", "【字体大小： 大 中 小】",
            "会议强调，要坚持以高质量发展为首要任务，推动产业转型升级。",
        ]
        out = _clean_text_lines(lines)
        self.assertIn("会议强调，要坚持以高质量发展为首要任务，推动产业转型升级。", out)
        self.assertNotIn("分享到：", out)
        self.assertNotIn("2026-11-07", out)
        self.assertNotIn("来源：汕头日报", out)

    def test_parse_date_formats(self):
        for text, expected in [
            ("发布时间：2026-11-07", datetime(2026, 11, 7)),
            ("2026年11月7日", datetime(2026, 11, 7)),
            ("2026/3/9", datetime(2026, 3, 9)),
            ("2026.12.01", datetime(2026, 12, 1)),
            ("无日期", None),
        ]:
            self.assertEqual(_parse_date(text), expected)


class DistrictSourceConfigTests(unittest.TestCase):
    """广州 11 区源配置的完整性与唯一性（seed 按 name 幂等，重名会静默漏源）。"""

    EXPECTED = {"越秀区", "海珠区", "荔湾区", "天河区", "白云区", "黄埔区",
                "花都区", "番禺区", "南沙区", "从化区", "增城区"}

    def test_eleven_gz_districts_covered(self):
        from app.crawler.sources import SEED_SOURCES

        # 只按广州过滤：其他省（如山东第一批 17 源）也用 district 维度，
        # 不能用全局 district 集合断言，否则每接入一个省都要改测试。
        districts = [c for c in SEED_SOURCES
                     if c.get("region_district") and c.get("region_city") == "广州市"]
        self.assertEqual({c["region_district"] for c in districts}, self.EXPECTED)
        self.assertEqual(len(districts), 11)
        for c in districts:
            self.assertEqual(c["level"], "district")
            self.assertTrue(c["list_url"].startswith(("http://", "https://")))

    def test_shandong_district_first_batch(self):
        """山东第一批 17 区县源：归属完整、层级正确、名称无重复。"""
        from app.crawler.sources import SEED_SOURCES

        # 按第一批三市过滤：后续批次（青岛/济南/烟台/潍坊）也用 district 维度，
        # 不能用全局山东省 district 集合断言，否则每加一批都要改此测试。
        first_cities = {"淄博市", "威海市", "临沂市"}
        sd = [c for c in SEED_SOURCES
              if c.get("level") == "district" and c.get("region_province") == "山东省"
              and c.get("region_city") in first_cities]
        self.assertEqual(len(sd), 17)
        for c in sd:
            self.assertTrue(c["region_city"])
            self.assertTrue(c["region_district"])
            self.assertEqual(c["region_area"], "")
            self.assertEqual(c["region_org"], "")
        names = [c["name"] for c in SEED_SOURCES]
        self.assertEqual(len(names), len(set(names)), "源名称重复会导致 seed 静默漏源")

    def test_shandong_district_second_batch(self):
        """山东第二批 41 区县源：四市分布、归属完整、规范名匹配、无重复。"""
        import json
        from app.crawler.sources import SEED_SOURCES
        from app.crawler.shandong_district_batch2 import SHANDONG_DISTRICT_BATCH2

        self.assertEqual(len(SHANDONG_DISTRICT_BATCH2), 41)
        sd = [c for c in SEED_SOURCES
              if c.get("level") == "district" and c.get("region_province") == "山东省"
              and c.get("region_city") in {"烟台市", "青岛市", "济南市", "潍坊市"}]
        self.assertEqual(len(sd), 41)
        from collections import Counter
        self.assertEqual(
            dict(Counter(c["region_city"] for c in sd)),
            {"青岛市": 10, "济南市": 10, "烟台市": 9, "潍坊市": 12},
        )
        # 区县规范名必须与前台区划树一致，否则三级筛选命中不到
        regions = json.load(open("app/data/regions.json", encoding="utf-8"))
        sd_prov = [p for p in regions["provinces"] if p["name"] == "山东省"][0]
        name_map = {city["name"]: {d["name"] for d in city["districts"]}
                    for city in sd_prov["cities"]}
        for c in sd:
            self.assertEqual(c["region_province"], "山东省")
            self.assertEqual(c["region_area"], "")
            self.assertEqual(c["region_org"], "")
            self.assertIn(c["region_district"], name_map[c["region_city"]])
            self.assertTrue(c["list_url"].startswith(("http://", "https://")))

    def test_seed_names_are_unique(self):
        from app.crawler.sources import SEED_SOURCES

        names = [c["name"] for c in SEED_SOURCES]
        self.assertEqual(len(names), len(set(names)))

    def test_all_sources_have_valid_level(self):
        from app.crawler.sources import SEED_SOURCES

        for c in SEED_SOURCES:
            self.assertIn(c["level"], ("national", "province", "city", "district", "area"))


class UrlDateTests(unittest.TestCase):
    """部委站列表页多不显示日期，靠 URL 里的发布日期兜底。"""

    def test_energy_admin_date_dir(self):
        self.assertEqual(
            _parse_date_from_url("https://www.nea.gov.cn/20261105/abc123/c.html"),
            datetime(2026, 11, 5),
        )

    def test_trs_article_id(self):
        self.assertEqual(
            _parse_date_from_url("https://www.mof.gov.cn/x/202611/t20261105_4004145.htm"),
            datetime(2026, 11, 5),
        )

    def test_urite_article_path(self):
        self.assertEqual(
            _parse_date_from_url("https://www.nhsa.gov.cn/art/2026/9/23/art_14_22334.html"),
            datetime(2026, 9, 23),
        )

    def test_no_date_in_url(self):
        self.assertIsNone(_parse_date_from_url("https://www.gov.cn/yaowen/202611/content_1.htm"))
        self.assertIsNone(_parse_date_from_url("https://www.samr.gov.cn/xw/zj/art/2026/art_abc.html"))


class JsonListTests(unittest.TestCase):
    def setUp(self):
        self.source = SimpleNamespace(
            name="中国政府网 - 要闻", base_url="https://www.gov.cn",
            list_url="https://www.gov.cn/yaowen/liebiao/", fetch_type="json",
            selector_config={"list_api": "https://www.gov.cn/yaowen/liebiao/YAOWENLIEBIAO.json"},
        )

    def test_gov_cn_array_format_and_external_filter(self):
        import json

        raw = json.dumps([
            {"TITLE": "国务院常务会议部署四季度经济工作",
             "URL": "https://www.gov.cn/yaowen/202611/content_7085000.htm",
             "DOCRELPUBTIME": "2026-11-07"},
            {"TITLE": "外站视频新闻不应被收录进本平台",
             "URL": "https://tv.cctv.com/2026/11/07/VIDEabc.shtml",
             "DOCRELPUBTIME": "2026-11-07"},
            {"TITLE": "国务院发布关于进一步优化营商环境的通知",
             "URL": "https://www.gov.cn/zhengce/content/202611/content_7085001.htm",
             "DOCRELPUBTIME": "2026-11-06"},
        ], ensure_ascii=False)
        items = Fetcher(self.source)._parse_json_list(raw)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].publish_time, datetime(2026, 11, 7))
        self.assertTrue(all("gov.cn" in i.url for i in items))

    def test_legacy_postmeta_format_still_works(self):
        import json

        zhuhai = SimpleNamespace(
            name="珠海市人民政府 - 珠海要闻", base_url="https://www.zhuhai.gov.cn",
            list_url="https://www.zhuhai.gov.cn/postmeta/i/4013.json", fetch_type="json",
            selector_config={},
        )
        raw = json.dumps({"articles": [{
            "title": "珠海市召开推进粤港澳大湾区建设工作会议",
            "url": "https://www.zhuhai.gov.cn/xw/content/post_123.html",
            "publish_time": 1762502400000,
        }]}, ensure_ascii=False)
        items = Fetcher(zhuhai)._parse_json_list(raw)
        self.assertEqual(len(items), 1)
        self.assertIsNotNone(items[0].publish_time)


class DetailDateTests(unittest.TestCase):
    def test_pubdate_meta(self):
        html = ('<html><head><meta name="PubDate" content="2026-11-07 10:22"></head>'
                '<body><p>市场监管总局发布合规提示。</p></body></html>')
        self.assertEqual(_detail_publish_date(BeautifulSoup(html, "lxml"), html),
                         datetime(2026, 11, 7))

    def test_labeled_inline_date(self):
        html = '<html><body><span>发布时间：2026-11-05</span><p>正文内容</p></body></html>'
        self.assertEqual(_detail_publish_date(BeautifulSoup(html, "lxml"), html),
                         datetime(2026, 11, 5))

    def test_historical_date_in_body_is_ignored(self):
        html = '<html><body><p>根据2020年1月1日印发的暂行办法，现就有关事项通知如下。</p></body></html>'
        self.assertIsNone(_detail_publish_date(BeautifulSoup(html, "lxml"), html))


class NationalSourceConfigTests(unittest.TestCase):
    def test_national_sources_are_well_formed(self):
        from app.crawler.sources import SEED_SOURCES

        national = [c for c in SEED_SOURCES if c.get("level") == "national"]
        # 23 个首批部委源 + 5 个 WAF/接口攻坚源（海关总署默认禁用）
        self.assertEqual(len(national), 28)
        for c in national:
            self.assertEqual(c["region_province"], "全国")
            self.assertEqual(c["region_city"], "")
            self.assertEqual(c.get("region_district", ""), "")
            self.assertTrue(c["region_org"], c["name"])
            self.assertTrue(c["list_url"].startswith(("http://", "https://")))
            self.assertTrue(c["base_url"])

    def test_covers_27_ministry_orgs(self):
        from app.crawler.sources import SEED_SOURCES

        orgs = {c["region_org"] for c in SEED_SOURCES if c.get("level") == "national"}
        self.assertEqual(len(orgs), 27)
        for name in ("国家发展改革委", "财政部", "商务部", "中国人民银行",
                     "市场监管总局", "中国政府网", "国家数据局",
                     # 二次攻坚：WAF / JS 接口站点
                     "国家卫生健康委", "国家药监局", "人力资源社会保障部",
                     "金融监管总局", "海关总署"):
            self.assertIn(name, orgs)

    def test_extract_detail_carries_publish_date(self):
        f = Fetcher(SimpleNamespace(
            name="t", base_url="https://www.samr.gov.cn",
            list_url="https://www.samr.gov.cn/xw/index.html",
            fetch_type="html", selector_config={"item": "a"},
        ))
        html = ('<html><head><meta name="PubDate" content="2026-11-07"></head>'
                '<body><div id="zoom">'
                '<p>市场监管总局发布合规提示，规范网络集中促销经营活动，要求平台企业严格落实主体责任。</p>'
                '<p>各地市场监管部门要加强督促检查，重点查处先提价后打折、虚假宣传等违法行为，'
                '维护公平有序的网络交易秩序和消费者合法权益。</p></div></body></html>')
        d = f._extract_detail(html)
        self.assertEqual(d.publish_time, datetime(2026, 11, 7))
        self.assertGreater(len(d.content_text), 10)


class WafChallengeTests(unittest.TestCase):
    """三类反爬挑战的识别与求解（纯本地，不联网）。"""

    def setUp(self):
        waf._clearance.clear()
        waf._chrome_html.clear()

    def tearDown(self):
        waf._clearance.clear()
        waf._chrome_html.clear()

    def test_identifies_three_challenge_types(self):
        self.assertTrue(waf.is_challenge(
            521, "<script>window.onload=setTimeout('fn(1)',200); var oo = [1,2];</script>"))
        self.assertFalse(waf.is_challenge(200, "<html><body>正常新闻正文</body></html>"))
        self.assertTrue(waf.is_wzws_challenge(412, "<script>var $_ts={};r='m';</script>"))
        self.assertFalse(waf.is_wzws_challenge(412, "no js here"))
        eo = "<html><body><script>document[\"cookie\"]='EO_Bot_Ssid=1';</script></body></html>"
        self.assertTrue(waf.is_eo_challenge(200, eo))
        self.assertFalse(waf.is_eo_challenge(200, "<html>" + "正文" * 5000 + "</html>"))

    def test_eo_cookie_attributes_not_sent_as_cookies(self):
        url = "https://www.mohrss.gov.cn/xx/"
        body = ('<script>document["cookie"]="EO_Bot_Ssid=12345; path=/";'
                'document["cookie"]="__tst_status=1; path=/";</script>')
        ck = waf.solve_eo(url, body)
        self.assertIn("EO_Bot_Ssid=12345", ck)
        self.assertIn("__tst_status=1", ck)
        with httpx.Client() as client:
            waf.apply_cookie(client, url)
            names = {c.name for c in client.cookies.jar}
        self.assertIn("EO_Bot_Ssid", names)
        self.assertNotIn("path", names)

    def test_cookie_cache_invalidate(self):
        url = "https://www.nhc.gov.cn/xwdt/list.shtml"
        waf._cache("www.nhc.gov.cn", "a=1", 600)
        self.assertEqual(waf.cookie_header(url), "a=1")
        waf.invalidate(url)
        self.assertIsNone(waf.cookie_header(url))

    def test_take_chrome_html_is_one_shot(self):
        url = "https://www.nmpa.gov.cn/a.html"
        waf._chrome_html[url] = ("<html>ok</html>", time.time())
        self.assertEqual(waf.take_chrome_html(url), "<html>ok</html>")
        self.assertIsNone(waf.take_chrome_html(url))
        waf._chrome_html[url] = ("<html>old</html>", time.time() - 200)
        self.assertIsNone(waf.take_chrome_html(url))


class NewSourceParsingTests(unittest.TestCase):
    """金融监管总局 JSON 接口 + 部委公文正文清洗。"""

    def _fetcher(self, selectors):
        return Fetcher(SimpleNamespace(
            name="t", base_url="https://www.nfra.gov.cn",
            list_url="https://www.nfra.gov.cn/cbircweb/DocInfo/Select",
            fetch_type="json", selector_config=selectors,
        ))

    def test_json_rows_with_url_template(self):
        f = self._fetcher({
            "url_template": "https://www.nfra.gov.cn/cn/view/pages/ItemDetail.html"
                            "?docId={docId}&itemId=915",
        })
        raw = json.dumps({"data": {"rows": [
            {"docTitle": "国家金融监督管理总局就任职资格管理办法公开征求意见",
             "publishDate": "2026-11-06", "docId": "1234567"},
        ]}}, ensure_ascii=False)
        items = f._parse_json_list(raw)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].publish_time, datetime(2026, 11, 6))
        self.assertIn("docId=1234567", items[0].url)

    def test_api_detail_merges_word_spans(self):
        raw = json.dumps({"data": {
            "publishDate": "2026-11-06",
            "docClob": "<p>为 进一步完善 保险 公司 董事任职 管理， "
                       "金融监管总局 修订 形成 了 办法。</p>",
        }}, ensure_ascii=False)
        d = self._fetcher({})._extract_api_detail(raw)
        self.assertEqual(d.publish_time, datetime(2026, 11, 6))
        self.assertIn("为进一步完善保险公司董事任职管理", d.content_text)
        self.assertIn("金融监管总局修订形成了", d.content_text)

    def test_short_body_with_explicit_content_selector(self):
        f = Fetcher(SimpleNamespace(
            name="t", base_url="https://www.mohrss.gov.cn",
            list_url="https://www.mohrss.gov.cn/", fetch_type="html",
            selector_config={"item": "a", "content": ".TRS_Editor"},
        ))
        html = ('<html><body><div class="TRS_Editor">'
                '<p>国务院任免国家工作人员。</p>'
                '<p>免去王志军的国务院副秘书长职务；'
                '免去莫高义的国务院新闻办公室主任职务。</p>'
                '</div></body></html>')
        d = f._extract_detail(html)
        self.assertIn("免去王志军", d.content_text)
        self.assertGreater(len(d.content_text), 30)

    def test_metadata_table_lines_stripped(self):
        lines = ["XZXK-2026-10238", "主题分类", "工作动态", "标题",
                 "雷平率队赴上海参加第九届进博会", "发布日期",
                 "雷平率队赴上海参加第九届进博会",
                 "11月4日至6日，调研组赴上海参加第九届进博会并开展座谈交流。"]
        out = _clean_text_lines(lines)
        self.assertNotIn("XZXK-2026-10238", out)
        self.assertNotIn("主题分类", out)
        self.assertNotIn("发布日期", out)
        self.assertIn("11月4日至6日，调研组赴上海参加第九届进博会并开展座谈交流。", out)
        # 重复标题只保留一次
        self.assertEqual(out.count("雷平率队赴上海参加第九届进博会"), 1)


class GuangdongDistrictFetchTests(unittest.TestCase):
    """广东区县接入新增的三类能力：公众号外链放行、微信文章日期、gkml 跳转壳重写。"""

    def _source(self, selector_config):
        return SimpleNamespace(
            name="测试区县源", base_url="https://www.example.gov.cn",
            list_url="https://www.example.gov.cn/zwyw/index.html",
            fetch_type="html", selector_config=selector_config,
        )

    def test_wechat_external_link_rejected_by_default(self):
        html = ('<li><a href="https://mp.weixin.qq.com/s/abcDEF123" '
                'title="区领导调研百千万工程推进情况">x</a></li>')
        items = Fetcher(self._source({}))._parse_list(html)
        self.assertEqual(items, [])

    def test_wechat_external_link_allowed_by_config(self):
        html = ('<li><a href="https://mp.weixin.qq.com/s/abcDEF123" '
                'title="区领导调研百千万工程推进情况">x</a></li>')
        src = self._source({"allow_external_hosts": ["mp.weixin.qq.com"]})
        items = Fetcher(src)._parse_list(html)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://mp.weixin.qq.com/s/abcDEF123")

    def test_unlisted_external_host_still_rejected(self):
        html = ('<li><a href="https://mp.weixin.qq.com/s/abcDEF123" '
                'title="区领导调研百千万工程推进情况">x</a></li>'
                '<li><a href="https://evil.example.com/s/x" '
                'title="另一条外站新闻标题内容">y</a></li>')
        src = self._source({"allow_external_hosts": ["mp.weixin.qq.com"]})
        items = Fetcher(src)._parse_list(html)
        self.assertEqual(len(items), 1)

    def test_wechat_publish_time_from_ct_var(self):
        raw = '<html><head><meta name="description" content="文章摘要"/></head>' \
              '<body><div id="js_content"><p>正文内容。</p></div>' \
              '<script>var ct = "1763251200";</script></body></html>'
        pub = _detail_publish_date(BeautifulSoup(raw, "lxml"), raw)
        from datetime import datetime as dt
        self.assertEqual(pub, dt.fromtimestamp(1763251200))

    def test_content_dir_rewrite(self):
        url = "http://www.nanao.gov.cn/na/gkml/zwgk/zwdt/content/post_2585213.html"
        out = Fetcher(self._source({}))._rewrite_content_dir(
            url, "/gkmlpt/content/", "http://www.nanao.gov.cn")
        self.assertEqual(
            out, "http://www.nanao.gov.cn/gkmlpt/content/2/2585/post_2585213.html")

    def test_content_dir_rewrite_no_match_returns_none(self):
        out = Fetcher(self._source({}))._rewrite_content_dir(
            "https://www.example.gov.cn/ywdt/content/post_1.html", "", "https://www.example.gov.cn")
        self.assertIsNone(out)


class TextFromNodeTests(unittest.TestCase):
    """正文抽取：span 拆分的行内文字应拼接，块级/表格应分行。"""

    def test_span_split_docnum_joined(self):
        # 政务公文文号被拆成一堆 span（西城送达公告的真实结构）
        html = (
            '<div><p>标题</p>'
            '<p><span>京</span><span>西</span><span>民</span><span>先公</span>'
            '<span>告﹝</span><span>2026</span><span>﹞</span><span>50</span><span>号</span></p>'
            '<p>根据日常管理检查发现线索，依法立案调查。</p></div>'
        )
        node = BeautifulSoup(html, "lxml").div
        out = _text_from_node(node)
        self.assertIn("京西民先公告﹝2026﹞50号", out)
        lines = [x for x in out.split("\n") if x.strip()]
        self.assertNotIn("京", lines)  # 不应有单字独立成行

    def test_normal_paragraphs_keep_lines(self):
        html = "<div><p>第一段正文内容。</p><p>第二段正文内容。</p></div>"
        node = BeautifulSoup(html, "lxml").div
        lines = [x for x in _text_from_node(node).split("\n") if x.strip()]
        self.assertEqual(lines, ["第一段正文内容。", "第二段正文内容。"])

    def test_table_rows_preserved(self):
        # 表格名单必须逐行保留，不能被合并成一段
        html = "<table><tr><td>张三</td><td>甲</td></tr><tr><td>李四</td><td>乙</td></tr></table>"
        node = BeautifulSoup(html, "lxml").table
        out = _text_from_node(node)
        self.assertIn("张三", out)
        self.assertIn("李四", out)
        self.assertGreaterEqual(len([x for x in out.split("\n") if x.strip()]), 2)

    def test_nested_span_in_paragraph_not_broken(self):
        # 数字被 span 包裹不应单独断行（"月" "日" 单字行问题）
        html = '<div><p>11月<span>1</span>日，大会召开，<span>2026</span>年目标明确。</p></div>'
        node = BeautifulSoup(html, "lxml").div
        out = _text_from_node(node)
        self.assertIn("11月1日，大会召开，2026年目标明确。", out)


class ProxyErrorFallbackTests(unittest.TestCase):
    """httpx.ProxyError 必须走 curl 兜底（2026-11-23 福建漳州 10 站修复）。

    ProxyError 与 ConnectError 同为 TransportError 的平行子类，若不捕获，
    站点经代理返回 502 时会直接抛出、无法走 curl 直连兜底。
    """

    def test_proxy_error_is_captured_in_fallback_list(self):
        import inspect
        from app.crawler.base import Fetcher as F
        src = inspect.getsource(F.get)
        self.assertIn("httpx.ProxyError", src)

    def test_proxy_error_subclass_relation(self):
        # 确认 ProxyError 确实不在 ConnectError 分支里（这正是原 bug 根因）
        self.assertFalse(issubclass(httpx.ProxyError, httpx.ConnectError))
        self.assertTrue(issubclass(httpx.ProxyError, httpx.TransportError))

    def test_curl_get_supports_noproxy_retry(self):
        import inspect
        from app.crawler.base import Fetcher as F
        src = inspect.getsource(F._curl_get)
        self.assertIn("--noproxy", src)
        self.assertIn("attempts", inspect.signature(F._curl_get).parameters)


class LmclChallengeTests(unittest.TestCase):
    """window.open 一次性参数型 WAF 挑战（福建南平系等）。"""

    CHALLENGE = (
        '<html><body><script>'
        'var tN="http://www.example.gov.cn/", VK="";'
        'function xFC(a,b,c){var x=[];x[0]=1;'
        'window.open(tN+"?LMCL=ABCDEF"+VK,"_self");}'
        'xFC(27,"","");'
        '</script></body></html>'
    )

    def test_detects_small_obfuscated_page(self):
        self.assertTrue(waf.is_lmcl_challenge(200, self.CHALLENGE))

    def test_normal_page_not_flagged(self):
        normal = "<html><body>" + ("正常内容" * 900) + "</body></html>"
        self.assertFalse(waf.is_lmcl_challenge(200, normal))

    def test_non_200_not_flagged(self):
        self.assertFalse(waf.is_lmcl_challenge(404, self.CHALLENGE))

    def test_solve_extracts_target_url(self):
        target = waf.solve_lmcl("http://www.example.gov.cn/", self.CHALLENGE)
        if waf.quickjs is None:
            self.skipTest("quickjs 未安装")
        self.assertIsNotNone(target)
        self.assertIn("LMCL=", target)


class FujianHttpOnlyHostTests(unittest.TestCase):
    """福建政务站仅支持 http，_prefer_https 升级后不可达，必须留在白名单。"""

    HOSTS = [
        "www.xc.gov.cn", "www.lwq.gov.cn", "www.yunxiao.gov.cn", "www.zhangpu.gov.cn",
        "www.zhaoan.gov.cn", "www.dongshandao.gov.cn", "www.fjnj.gov.cn",
        "www.pinghe.gov.cn", "www.huaan.gov.cn", "www.fjsc.gov.cn",
    ]

    def test_zzhou_sources_in_http_only_hosts(self):
        for h in self.HOSTS:
            self.assertIn(h, Fetcher.HTTP_ONLY_HOSTS, f"{h} 缺 http-only 白名单")

    def test_prefer_https_keeps_http_for_whitelisted(self):
        for h in self.HOSTS:
            url = Fetcher._prefer_https(f"http://{h}/x")
            self.assertTrue(url.startswith("http://"), f"{h} 被升级成了 https")


if __name__ == "__main__":
    unittest.main()


class EmbeddedJsonListTests(unittest.TestCase):
    """从 HTML 内嵌 JS 数据块提取文章列表（云南大理/楚雄等 CMS）。

    这类站的列表 DOM 里锚文本为空（标题由前端 JS 填充），数据放在
    `var articleList = [{...}]` 里，字段含 title/showTitle、pubDate、
    urls.pc（注意 urls 常是 JSON 字符串而非对象）。
    """

    def _src(self):
        return Source(
            name="t", region_province="云南省", region_city="大理白族自治州",
            region_district="漾濞彝族自治县", level="district",
            base_url="http://www.yangbi.gov.cn/",
            list_url="http://www.yangbi.gov.cn/ybxrmzf/c102199/pc/list.html",
            fetch_type="html", selector_config={}, enabled=1)

    def _html(self):
        return (
            '<html><body><script>var articleList = ['
            '{"title":"漾濞亮相大理特色产业嘉年华","pubDate":"2026-11-20 00:05",'
            '"urls":"{\\"pc\\":\\"/ybxrmzf/c102199/pc/content/2125025616/content_2125025616.html\\"}"},'
            '{"title":"州庆成就展上的漾濞：一颗核桃","pubDate":"2026-11-19 10:00",'
            '"urls":"{\\"pc\\":\\"/ybxrmzf/c102199/pc/content/2125025617/content_2125025617.html\\"}"}'
            '];</script></body></html>'
        )

    def test_extracts_articles_from_embedded_json(self):
        f = Fetcher(self._src())
        items = f._parse_embedded_json_list(self._html())
        self.assertEqual(len(items), 2)
        self.assertIn("漾濞", items[0].title)
        self.assertIn("content_2125025616", items[0].url)
        self.assertTrue(items[0].url.startswith("http://www.yangbi.gov.cn/"))

    def test_parses_publish_time(self):
        f = Fetcher(self._src())
        items = f._parse_embedded_json_list(self._html())
        self.assertIsNotNone(items[0].publish_time)
        self.assertEqual(items[0].publish_time.strftime("%Y-%m-%d"), "2026-11-20")

    def test_no_embedded_json_returns_empty(self):
        f = Fetcher(self._src())
        self.assertEqual(f._parse_embedded_json_list("<html><body>普通页面</body></html>"), [])

    def test_urls_as_dict_also_supported(self):
        html = ('<script>var articleList = [{"title":"标题内容足够长测试",'
                '"pubDate":"2026-11-20","urls":{"pc":"/a/content_1.html"}}];</script>')
        f = Fetcher(self._src())
        items = f._parse_embedded_json_list(html)
        self.assertEqual(len(items), 1)
        self.assertIn("content_1.html", items[0].url)
