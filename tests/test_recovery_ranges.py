from contextlib import nullcontext
import hashlib
import io
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts import recover_aria2_tls as tls


def response(content_range, length, chunks):
    headers = {"Content-Length": str(length)}
    if content_range:
        headers["Content-Range"] = content_range
    reply = Mock(status_code=206 if content_range else 200, headers=headers)
    reply.iter_content.return_value = chunks
    return nullcontext(reply)


class RecoveryRangeTests(unittest.TestCase):
    content = b"abcdefghijk"

    def setUp(self):
        self.enterContext(patch.object(tls, "RANGE_SIZE", 4))
        self.enterContext(patch("sys.stderr", new_callable=io.StringIO))
        self.session = self.enterContext(patch.object(tls.requests, "Session"))
        self.get = self.session.return_value.__enter__.return_value.get
        self.output = io.BytesIO()
        self.digest = hashlib.md5(usedforsecurity=False)
        self.expected = hashlib.md5(self.content, usedforsecurity=False).hexdigest()

    def stream(self):
        link = ("https://example.invalid/video", "test=1", self.expected)
        tls.stream_video(self.output, SimpleNamespace(USER_AGENT="test"), SimpleNamespace(size=len(self.content)),
                         link, tls.time.monotonic() + 60, self.digest)

    def ranges(self):
        return [call.kwargs["headers"]["Range"] for call in self.get.call_args_list]

    def test_consecutive_ranges_include_zero_and_short_last_segment(self):
        self.get.side_effect = [
            response("bytes 0-3/11", 4, [b"a", b"bcd"]),
            response("bytes 4-7/11", 4, [b"efgh"]),
            response("bytes 8-10/11", 3, [b"ijk"]),
        ]
        self.stream()
        self.session.assert_called_once_with()
        self.session.return_value.__exit__.assert_called_once()
        self.assertEqual(self.ranges(), ["bytes=0-3", "bytes=4-7", "bytes=8-10"])
        self.assertEqual(self.output.getvalue(), self.content)
        self.assertEqual(self.digest.hexdigest(), self.expected)

    def test_wrong_start_end_total_or_length_rejected_before_writing(self):
        for header, length in (("bytes 1-4/11", 4), ("bytes 0-4/11", 4),
                               ("bytes 0-3/12", 4), ("bytes 0-3/11", 3)):
            with self.subTest(header=header, length=length):
                self.get.side_effect = [response(header, length, [b"abcd"])]
                with self.assertRaises(tls.RecoveryError):
                    self.stream()
                self.assertEqual(self.output.getvalue(), b"")

    def test_oversized_chunk_cannot_cross_segment_boundary(self):
        self.get.side_effect = [response("bytes 0-3/11", 4, [b"abcde"])]
        with self.assertRaises(tls.RecoveryError):
            self.stream()
        self.assertEqual(self.output.getvalue(), b"")

    def test_early_eof_is_retryable_without_advancing_to_next_segment(self):
        self.get.side_effect = [response("bytes 0-3/11", 4, [b"ab"])]
        with self.assertRaises(tls.requests.exceptions.ChunkedEncodingError):
            self.stream()
        self.assertEqual(self.ranges(), ["bytes=0-3"])
        self.assertEqual(self.output.getvalue(), b"ab")

    def test_http_200_restarts_full_file_and_digest(self):
        self.get.side_effect = [
            response("bytes 0-3/11", 4, [b"xxxx"]),
            response(None, 11, [self.content]),
        ]
        self.stream()
        self.assertEqual(self.ranges(), ["bytes=0-3", "bytes=4-7"])
        self.assertEqual(self.output.getvalue(), self.content)

    def test_interrupted_segment_resumes_at_actual_offset_and_hashes_every_byte(self):
        def interrupted():
            yield b"ef"
            raise tls.requests.ConnectionError()

        self.get.side_effect = [
            response("bytes 0-3/11", 4, [b"abcd"]),
            response("bytes 4-7/11", 4, interrupted()),
            response("bytes 6-9/11", 4, [b"ghij"]),
            response("bytes 10-10/11", 1, [b"k"]),
        ]
        with self.assertRaises(tls.requests.ConnectionError):
            self.stream()
        self.assertEqual(self.output.getvalue(), b"abcdef")
        self.stream()
        self.assertEqual(self.ranges(), ["bytes=0-3", "bytes=4-7", "bytes=6-9", "bytes=10-10"])
        self.assertEqual(self.output.getvalue(), self.content)
        self.assertEqual(self.digest.hexdigest(), self.expected)

    def test_correct_lengths_cannot_hide_corrupt_middle_segment(self):
        self.get.side_effect = [
            response("bytes 0-3/11", 4, [b"abcd"]),
            response("bytes 4-7/11", 4, [b"xxxx"]),
            response("bytes 8-10/11", 3, [b"ijk"]),
        ]
        with self.assertRaisesRegex(tls.RecoveryError, "MD5"):
            self.stream()


class CrcTests(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux liblzma")
    def test_native_crc64_reads_all_bytes_from_start(self):
        data = io.BytesIO(b"123456789")
        data.seek(4)
        self.assertEqual(tls.file_crc64(data, tls.time.monotonic() + 10), 0x995DC9BBDF1939FA)
        self.assertEqual(data.tell(), 9)

    def test_missing_native_library_fails_closed(self):
        with patch.object(tls.sys, "platform", "linux"), patch("ctypes.CDLL", side_effect=OSError):
            with self.assertRaisesRegex(tls.RecoveryError, "liblzma"):
                tls.file_crc64(io.BytesIO(b"123"), tls.time.monotonic() + 10)
