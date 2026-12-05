"""Security tests for sensitive MIME filtering, socket framing, and UI preview caps."""

from __future__ import annotations

import struct
import sys
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from protocol import (  # noqa: E402
    HEADER_STRUCT,
    MAX_IMAGE_BYTES,
    MAX_TEXT_BYTES,
    MSG_IMAGE_CHANGED,
    MSG_PASTE_TARGET,
    MSG_POSITION_WINDOW,
    MSG_SET_TEXT,
    MSG_SYNC_CURRENT,
    MSG_TEXT_CHANGED,
    POSITION_STRUCT,
    decode_header,
    encode_frame,
    is_sensitive_mime_types,
    max_payload_for_type,
)


class TestSecurityControls(unittest.TestCase):
    def test_sensitive_mime_types_filtered(self) -> None:
        self.assertTrue(is_sensitive_mime_types(["text/plain", "x-kde-passwordManagerHint"]))
        self.assertTrue(is_sensitive_mime_types(["X-KDE-PasswordManagerHint;charset=utf-8"]))
        self.assertTrue(is_sensitive_mime_types(["application/x-keepassxc-secret"]))
        self.assertTrue(is_sensitive_mime_types(["org.nspasteboard.ConcealedType"]))
        self.assertTrue(is_sensitive_mime_types(["org.nspasteboard.TransientType"]))
        self.assertTrue(is_sensitive_mime_types(["x-gnome-passwordManagerHint"]))

        self.assertFalse(is_sensitive_mime_types(["text/plain;charset=utf-8", "UTF8_STRING"]))
        self.assertFalse(is_sensitive_mime_types(["image/png"]))
        self.assertFalse(is_sensitive_mime_types([]))

    def test_binary_protocol_framing_roundtrip_and_bounds(self) -> None:
        frame = encode_frame(MSG_TEXT_CHANGED, b"hello")
        msg_type, length = decode_header(frame[:5])
        self.assertEqual(msg_type, MSG_TEXT_CHANGED)
        self.assertEqual(length, 5)
        self.assertEqual(frame[5:], b"hello")

        pos_frame = encode_frame(MSG_POSITION_WINDOW, POSITION_STRUCT.pack(360, 480))
        p_type, p_len = decode_header(pos_frame[:5])
        self.assertEqual(p_type, MSG_POSITION_WINDOW)
        self.assertEqual(p_len, 8)

        sync_frame = encode_frame(MSG_SYNC_CURRENT, b"")
        self.assertEqual(decode_header(sync_frame), (MSG_SYNC_CURRENT, 0))

        paste_frame = encode_frame(MSG_PASTE_TARGET, b"")
        self.assertEqual(decode_header(paste_frame), (MSG_PASTE_TARGET, 0))

        self.assertEqual(max_payload_for_type(MSG_IMAGE_CHANGED), MAX_IMAGE_BYTES)

        # Reject unknown message types
        with self.assertRaises(ValueError):
            decode_header(HEADER_STRUCT.pack(0xFF, 0))

        # Reject oversized text payload in header before reading body
        with self.assertRaises(ValueError):
            decode_header(HEADER_STRUCT.pack(MSG_SET_TEXT, MAX_TEXT_BYTES + 1))

        # Reject non-empty payload for SYNC_CURRENT / PASTE_TARGET
        with self.assertRaises(ValueError):
            decode_header(HEADER_STRUCT.pack(MSG_SYNC_CURRENT, 1))
        with self.assertRaises(ValueError):
            decode_header(HEADER_STRUCT.pack(MSG_PASTE_TARGET, 1))

        # Reject malformed POSITION_WINDOW length
        with self.assertRaises(ValueError):
            decode_header(HEADER_STRUCT.pack(MSG_POSITION_WINDOW, 4))

    def test_preview_text_length_is_bounded(self) -> None:
        from protocol import MAX_PREVIEW_CHARS, format_preview_text

        huge = "A" * (512 * 1024)
        preview = format_preview_text(huge)
        self.assertLessEqual(len(preview), MAX_PREVIEW_CHARS + 1)
        self.assertTrue(preview.endswith("…"))

        multiline = "\n\n  linha1  \n  linha2 \n\n linha3 \n linha4 \n linha5 \n"
        self.assertEqual(format_preview_text(multiline), "linha1\nlinha2\nlinha3\nlinha4")


if __name__ == "__main__":
    unittest.main()
