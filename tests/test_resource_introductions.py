import unittest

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
        self.assertTrue(self.matches(content="#国漫 #动作 #诛仙"))
        for title in ("[📺 剧集] 诛仙 第4季 (2026) 更新至12集", "诛仙"):
            self.assertTrue(self.matches(taskname=title))

    def test_links_to_different_folders_in_one_share_cannot_inherit_page_title(self):
        root = "https://pan.quark.cn/s/collection01#/list/share/"
        wrong, right = root + "a"*32, root + "b"*32
        body = f"无上神帝 {wrong}\n诛仙 第四季 {right}"
        self.assertFalse(self.matches(taskname="诛仙", content=body, shareurl=wrong))
        self.assertTrue(self.matches(taskname="无标题合集", content=body, shareurl=right))
        self.assertFalse(self.matches(taskname="诛仙", content=body, shareurl=root+"c"*32))

    def test_telegram_card_title_with_publication_date_and_resource_id(self):
        self.assertTrue(self.matches(taskname="📺 [2026-11-29] 诛仙 第4季 · ID 60757"))
        self.assertTrue(self.matches(taskname="[📺 剧集] 诛仙 第4季 (2026) 更新中"))
        for heading in ("无上神帝", "诛仙传", "诛仙 第3季", "无上神帝 · 推荐诛仙"):
            self.assertFalse(self.matches(taskname=f"📺 [2026-11-29] {heading} · ID 60757"))

    def test_web_list_binds_each_anchor_title_before_cutting_page_snippet(self):
        right = "https://pan.quark.cn/s/right0000001"
        wrong = "https://pan.quark.cn/s/wrong0000001"
        body = f'<title>诛仙</title><p><a href="{wrong}">无上神帝</a></p>' + "说明"*1000 + f'<p><a href="{right}">诛仙 第4季</a></p>'
        labels = share_introductions("".join(_Page(body).text))
        self.assertEqual(labels[share_location(wrong)], "无上神帝")
        self.assertEqual(labels[share_location(right)], "诛仙 第4季")
