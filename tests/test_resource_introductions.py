import unittest

from app.sdk.cloudsaver import CloudSaver
from app.sdk.common import share_introductions, share_location
from app.sdk.websearch import _Page
from quark_auto_save import resource_description_matches


class ResourceIntroductionTests(unittest.TestCase):
    task = {"taskname": "诛仙(2022)", "replace": "{TASKNAME}.S04E{E}.{EXT}"}

    def matches(self, **row):
        return resource_description_matches(self.task, row, [])

    def test_channel_post_heading_and_explicit_fields_override_mentions(self):
        for title in ("[🧸动漫] 无上神帝 (2020) 更新至662集", "诛仙传", "[📺 剧集] 诛仙 第三季"):
            with self.subTest(title=title):
                self.assertFalse(self.matches(taskname=title, content="同类推荐《诛仙》\n#诛仙"))
        self.assertFalse(self.matches(taskname="诛仙", content="片名：无上神帝"))
        self.assertFalse(self.matches(content="#国漫 #无上神帝 #诛仙"))
        self.assertFalse(self.matches(content="#国漫 #动作 #诛仙"))
        for title in ("[📺 剧集] 诛仙 第4季 (2026) 更新至12集", "诛仙"):
            self.assertTrue(self.matches(taskname=title))

    def test_links_to_different_folders_in_one_share_cannot_inherit_page_title(self):
        root = "https://pan.quark.cn/s/collection01#/list/share/"
        wrong, right = root + "a"*32, root + "b"*32
        body = f"无上神帝 {wrong}\n诛仙 第四季 {right}"
        self.assertFalse(self.matches(taskname="诛仙", content=body, shareurl=wrong))
        self.assertTrue(self.matches(taskname="无标题合集", content=body, shareurl=right))
        self.assertFalse(self.matches(taskname="诛仙", content=body, shareurl=root+"c"*32))
        body = f"无上神帝\n简介：今日推荐\n诛仙 {wrong}\n诛仙 第四季\n#推荐 #无上神帝\n链接：{right}"
        self.assertFalse(self.matches(taskname="诛仙", content=body, shareurl=wrong))
        self.assertTrue(self.matches(taskname="合集", content=body, shareurl=right))
        body = f"无上神帝\n本帖也提到了另一部动画\n诛仙 {wrong}\n诛仙 第四季 {right}"
        self.assertFalse(self.matches(taskname="合集", content=body, shareurl=wrong))
        self.assertTrue(self.matches(taskname="合集", content=body, shareurl=right))

    def test_oscar_search_headings_only_match_the_same_work_and_season(self):
        for heading in ("[🧸 动漫] 诛仙 第4季 诛仙 最终季 诛仙4 (2026)",
                        "[🧸 动漫] 诛仙 (2026) 更新至 18 集", "诛仙4 (2026)"):
            self.assertTrue(self.matches(taskname=heading), heading)
        for heading in ("无上神帝", "诛仙 第4季 无上神帝", "诛仙3全集", "诛仙全集 无上神帝", "【诛仙】无上神帝",
                        "诛仙 第4季 诛仙 最终季 诛仙3", "#诛仙", "网站资源", ""):
            self.assertFalse(self.matches(taskname=heading, content="简介：诛仙\n#动漫 #诛仙"), heading)
        self.assertFalse(self.matches(content="无上神帝\n相关推荐\n片名：诛仙"))
        self.assertTrue(self.matches(taskname="诛仙 第4季", content="简介：作品介绍\n相关推荐\n片名：无上神帝"))

    def test_telegram_card_title_with_publication_date_and_resource_id(self):
        self.assertTrue(self.matches(taskname="📺 [2026-11-29] 诛仙 第4季 · ID 60757"))
        self.assertTrue(self.matches(taskname="[📺 剧集] 诛仙 第4季 (2026) 更新中"))
        for heading in ("无上神帝", "诛仙传", "诛仙 第3季", "无上神帝 · 推荐诛仙"):
            self.assertFalse(self.matches(taskname=f"📺 [2026-11-29] {heading} · ID 60757"))

    def test_cloudsaver_preserves_source_heading_and_links_in_a_collection(self):
        a, b = "https://pan.quark.cn/s/other123", "https://pan.quark.cn/s/right123"
        def parse(title, body):
            return CloudSaver("https://example.com").clean_search_results([{"list": [{"title": title, "content": body}]}])
        for title in ("无上神帝\n推荐标题：诛仙", "网站资源"):
            row, = parse(title, f"简介：名称：诛仙\n链接：{a}")
            self.assertFalse(self.matches(**row))
        wrong, right = parse("诛仙", f"无上神帝 {a}\n<mark class=\"highlight\">诛仙</mark> 第4季 {b}")
        self.assertFalse(self.matches(**wrong))
        self.assertTrue(self.matches(**right))

    def test_web_list_binds_each_anchor_title_before_cutting_page_snippet(self):
        right = "https://pan.quark.cn/s/right0000001"
        wrong = "https://pan.quark.cn/s/wrong0000001"
        body = f'<title>诛仙</title><p><a href="{wrong}">无上神帝</a></p>' + "说明"*1000 + f'<p><a href="{right}">诛仙 第4季</a></p>'
        labels = share_introductions("".join(_Page(body).text))
        self.assertEqual(labels[share_location(wrong)], "无上神帝")
        self.assertEqual(labels[share_location(right)], "诛仙 第4季")
