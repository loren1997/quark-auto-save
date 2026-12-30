import unittest

from quark_auto_save import resource_description_matches


class ResourceTitleLabelTests(unittest.TestCase):
    lingjing = {"taskname": "灵境行者 (2026)", "replace": "{TASKNAME}.S01E{E}.{EXT}"}
    xulie = {"taskname": "第一序列 第二季 (2026)", "replace": "{TASKNAME}.S02E{E}.{EXT}"}
    zhuxian = {"taskname": "诛仙(2022)", "replace": "{TASKNAME}.S04E{E}.{EXT}"}

    def test_channel_release_and_episode_labels(self):
        for task, title in (
            (self.lingjing, "灵境行者 4K臻彩MAX [1080p高码率][更新至18集]"),
            (self.lingjing, "名称:灵境行者 4K臻彩MAX [1080p高码率][更新至18集]"),
            (self.lingjing, "灵境行者 (2026) 4K SDR 10Bit DDP2.0+HiFi 中字【1GB/集】"),
            (self.xulie, "名称:第一序列 4K [SDR增强][2026][无标][第二季][更新至03集]"),
            (self.xulie, "名称:第一序列 第二季(2026)【更03集】【4K】"),
            (self.xulie, "第一序列 第二季(2026) 4K 更新至03集"),
            (self.xulie, "第一序列 第二季(2026) 4K 高码率 更至EP03"),
            (self.zhuxian, "名称:诛仙 第四季 最终季(2026)4K 10bit S04 HIFI声"),
            (self.zhuxian, "诛仙 第四季 (2026) 4K SDR 更新EP26"),
            (self.zhuxian, "诛仙 第四季 (2026) 4K 臻彩MAX [26集全]"),
            (self.zhuxian, "诛仙 最终季 (2026) 4K SDR DDP2.0+HIFI 中字【1GB/集】全26集 超前完结"),
        ):
            with self.subTest(title=title):
                self.assertTrue(resource_description_matches(task, {"taskname": title}, []))

    def test_cloudsaver_flattened_description_checks_both_titles(self):
        for task, title in (
            (self.lingjing, "灵境行者 4K臻彩MAX [1080p高码率][更新至18集]"),
            (self.xulie, "第一序列 第二季(2026)4K更新至03集"),
            (self.zhuxian, "诛仙 最终季（2026）4K 更新至26集完结"),
        ):
            row = {"source": "CloudSaver", "taskname": title, "content": f"名称：{title}描述：其他作品 第3季"}
            self.assertTrue(resource_description_matches(task, row, []))
            self.assertFalse(resource_description_matches(task, dict(row, taskname="其他作品"), []))
            self.assertFalse(resource_description_matches(task, dict(row, content=f"名称：其他作品描述：{title}"), []))

    def test_labels_do_not_mask_wrong_seasons_other_works_or_unknown_words(self):
        for task, title in (
            (self.lingjing, "灵境行者 第二季 4K臻彩MAX [1080p高码率]"),
            (self.lingjing, "灵境行者 [小说] 4K臻彩MAX [1080p高码率]"),
            (self.lingjing, "灵境行者2 4K SDR 10Bit DDP2.0+HiFi 中字"),
            (self.xulie, "名称:第一序列 4K [SDR增强][2026][无标][第三季][更新至03集]"),
            (self.xulie, "第一序列 外传 第二季 4K 更至EP03"),
            (self.xulie, "第一序列 第二季 [无标记] 更至EP03"),
            (self.zhuxian, "诛仙 第四季 最终季 4K 10bit S03 HIFI声"),
            (self.zhuxian, "诛仙传 第四季 4K SDR 更新EP26"),
        ):
            with self.subTest(title=title):
                self.assertFalse(resource_description_matches(task, {"taskname": title}, []))

    def test_only_the_heading_for_this_link_can_match(self):
        title = "名称:第一序列 4K [SDR增强][2026][无标][第二季][更新至03集]"
        self.assertTrue(resource_description_matches(self.xulie, {"taskname": "网站资源", "content": title}, []))
        mention = {"taskname": "网站资源", "content": f"简介：今日推荐\n{title}"}
        self.assertFalse(resource_description_matches(self.xulie, mention, []))

        root = "https://pan.quark.cn/s/collection01#/list/share/"
        wrong, right = root + "a" * 32, root + "b" * 32
        body = f"名称:其他作品\n相关推荐：第一序列 第二季\n{wrong}\n{title}\n链接：{right}"
        for url, expected in ((wrong, False), (right, True), (root + "c" * 32, False)):
            row = {"taskname": title, "content": body, "shareurl": url}
            with self.subTest(url=url):
                self.assertEqual(resource_description_matches(self.xulie, row, []), expected)
