import ctypes
import errno
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts.publish_download import publish_download


class PublishDownloadTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.temporary = folder / ".qas-tls-example.part"
        self.destination = folder / "示例.S01E04.mkv"
        self.temporary.write_bytes(b"verified")

    def test_hard_link_keeps_temporary_for_caller_cleanup(self):
        with patch.object(ctypes, "CDLL") as library:
            publish_download(self.temporary, self.destination)
            self.assertTrue(self.temporary.samefile(self.destination))
            with self.assertRaises(FileExistsError):
                publish_download(self.temporary, self.destination)
            library.assert_not_called()
        self.assertEqual(self.destination.read_bytes(), b"verified")

    def test_rejects_different_directories(self):
        folder = self.temporary.parent / "other"
        folder.mkdir()
        with self.assertRaises(OSError) as caught:
            publish_download(self.temporary, folder / self.destination.name)
        self.assertEqual(caught.exception.errno, errno.EXDEV)
        self.assertEqual(list(folder.iterdir()), [])

    def test_no_fallback_on_other_platforms_or_unrelated_errors(self):
        for platform, code in (("win32", errno.EINVAL), ("linux", errno.EEXIST),
                               ("linux", errno.EACCES), ("linux", errno.EPERM), ("linux", errno.EIO)):
            error = OSError(code, "link failed")
            with self.subTest(platform=platform, code=code), patch.object(sys, "platform", platform), \
                    patch.object(os, "link", side_effect=error), patch.object(ctypes, "CDLL") as library:
                with self.assertRaises(OSError) as caught:
                    publish_download(self.temporary, self.destination)
                self.assertIs(caught.exception, error)
                library.assert_not_called()

    @patch.object(sys, "platform", "linux")
    def test_unsupported_link_uses_renameat2_with_noreplace(self):
        for code in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP, errno.ENOTSUP):
            with self.subTest(code=code), patch.object(ctypes, "CDLL") as library, \
                    patch.object(os, "link", side_effect=OSError(code, "unsupported")) as link:
                renameat2 = library.return_value.renameat2
                renameat2.return_value = 0
                publish_download(self.temporary, self.destination)
                link.assert_called_once_with(self.temporary, self.destination, follow_symlinks=False)
                library.assert_called_once_with(None, use_errno=True)
                renameat2.assert_called_once_with(-100, os.fsencode(self.temporary), -100,
                                                  os.fsencode(self.destination), 1)

    @patch.object(sys, "platform", "linux")
    @patch.object(os, "link", side_effect=OSError(errno.EINVAL, "unsupported"))
    def test_renameat2_missing_or_failed_preserves_both_files(self, link):
        self.destination.write_bytes(b"concurrent")
        for code in (errno.ENOSYS, errno.EINVAL, errno.EEXIST):
            with self.subTest(code=code), patch.object(ctypes, "CDLL") as library, \
                    patch.object(ctypes, "get_errno", return_value=code):
                if code == errno.ENOSYS:
                    del library.return_value.renameat2
                else:
                    library.return_value.renameat2.return_value = -1
                with self.assertRaises(OSError) as caught:
                    publish_download(self.temporary, self.destination)
                self.assertEqual(caught.exception.errno, code)
                self.assertEqual(self.temporary.read_bytes(), b"verified")
                self.assertEqual(self.destination.read_bytes(), b"concurrent")

    @unittest.skipUnless(sys.platform == "linux", "需要 Linux renameat2")
    @patch.object(os, "link", side_effect=OSError(errno.EINVAL, "unsupported"))
    def test_linux_renameat2_moves_once_and_rejects_conflicts(self, link):
        publish_download(self.temporary, self.destination)
        self.assertFalse(self.temporary.exists())
        self.temporary.write_bytes(b"later")
        with self.assertRaises(FileExistsError):
            publish_download(self.temporary, self.destination)
        self.assertEqual(self.destination.read_bytes(), b"verified")
        self.assertEqual(self.temporary.read_bytes(), b"later")

        dangling = self.destination.with_suffix(".mp4")
        dangling.symlink_to("missing")
        with self.assertRaises(FileExistsError):
            publish_download(self.temporary, dangling)
        self.assertTrue(dangling.is_symlink())
        self.assertEqual(self.temporary.read_bytes(), b"later")
