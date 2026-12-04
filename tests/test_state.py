"""Unit tests for the in-memory ClipboardState engine and PNG bomb validation."""

from __future__ import annotations

import struct
import sys
import unittest
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from state import (  # noqa: E402
    ClipboardItem,
    ClipboardState,
    compute_content_hash,
    is_safe_png,
)


def make_png_bytes(width: int = 100, height: int = 100, extra: bytes = b"") -> bytes:
    """Build a minimal PNG signature + IHDR header suitable for dimension validation."""
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr_data + extra


class TestClipboardState(unittest.TestCase):
    def test_insert_at_index_zero_for_text_and_image(self) -> None:
        state = ClipboardState()
        png = make_png_bytes(16, 16)
        first = state.add_item("text", text="primeiro")
        second = state.add_item("image", image_bytes=png)
        third = state.add_text("terceiro")

        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertIsNotNone(third)
        self.assertEqual([i.id for i in state.items], [third.id, second.id, first.id])
        self.assertEqual(state.items[0].content_type, "text")
        self.assertEqual(state.items[1].content_type, "image")

    def test_rejects_empty_and_oversized_items(self) -> None:
        state = ClipboardState(max_text_bytes=10, max_image_bytes=32)

        self.assertIsNone(state.add_text(None))
        self.assertIsNone(state.add_text(""))
        self.assertIsNone(state.add_text("   \n\t  "))
        self.assertIsNone(state.add_text("12345678901"))  # 11 bytes UTF-8
        self.assertIsNone(state.add_text("áéíóú!"))  # > 10 UTF-8 bytes

        self.assertIsNone(state.add_image(None))
        self.assertIsNone(state.add_image(b""))
        self.assertIsNone(state.add_image(make_png_bytes(16, 16, b"x" * 20)))  # > 32 bytes

        self.assertEqual(state.items, [])
        self.assertIsNotNone(state.add_text("1234567890"))
        self.assertIsNotNone(state.add_image(make_png_bytes(16, 16)))  # 29 bytes
        self.assertEqual(len(state.items), 2)

    def test_png_bomb_and_header_validation(self) -> None:
        state = ClipboardState()

        # Invalid signature / truncated / wrong chunk
        self.assertFalse(is_safe_png(b"not-a-png-at-all-1234567890"))
        self.assertFalse(is_safe_png(b"\x89PNG\r\n\x1a\nshort"))
        self.assertFalse(is_safe_png(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dXXXX" + b"\x00" * 16))

        # Zero dimensions
        self.assertFalse(is_safe_png(make_png_bytes(0, 100)))
        self.assertFalse(is_safe_png(make_png_bytes(100, 0)))

        # Exceeds max dimension (> 8192)
        self.assertFalse(is_safe_png(make_png_bytes(10000, 100)))
        self.assertFalse(is_safe_png(make_png_bytes(100, 10000)))

        # Exceeds max total pixel budget (> 16 MP): 5000 x 5000 = 25 MP
        self.assertFalse(is_safe_png(make_png_bytes(5000, 5000)))
        self.assertIsNone(state.add_image(make_png_bytes(5000, 5000)))

        # Safe 1920x1080 (~2 MP) passes
        valid_fhd = make_png_bytes(1920, 1080)
        self.assertTrue(is_safe_png(valid_fhd))
        self.assertIsNotNone(state.add_image(valid_fhd))

    def test_deduplication_moves_existing_item_to_zero_preserving_id_and_pin(self) -> None:
        state = ClipboardState()
        a = state.add_text("alpha")
        b = state.add_text("beta")
        c = state.add_text("gamma")
        assert a and b and c

        state.toggle_pin(a.id)
        c_dup = state.add_text("gamma")
        self.assertEqual(c_dup.id, c.id)
        self.assertEqual([i.text for i in state.items], ["gamma", "beta", "alpha"])

        a_dup = state.add_text("alpha")
        self.assertEqual(a_dup.id, a.id)
        self.assertTrue(a_dup.pinned)
        self.assertEqual([i.text for i in state.items], ["alpha", "gamma", "beta"])

    def test_image_deduplication(self) -> None:
        state = ClipboardState()
        png1 = make_png_bytes(32, 32, b"one")
        png2 = make_png_bytes(64, 64, b"two")
        item1 = state.add_image(png1)
        item2 = state.add_image(png2)
        assert item1 and item2

        dup1 = state.add_image(png1)
        self.assertEqual(dup1.id, item1.id)
        self.assertEqual([i.id for i in state.items], [item1.id, item2.id])

    def test_select_item_promotes_lru_and_handles_missing(self) -> None:
        state = ClipboardState()
        a = state.add_text("one")
        b = state.add_text("two")
        c = state.add_text("three")
        assert a and b and c
        state.toggle_pin(a.id)

        selected = state.select_item(a.id)
        self.assertIsNotNone(selected)
        self.assertEqual(selected.id, a.id)
        self.assertEqual([i.id for i in state.items], [a.id, c.id, b.id])
        self.assertIsNone(state.select_item("non-existent-id"))

    def test_capacity_limit_evicts_oldest_unpinned_and_protects_pinned(self) -> None:
        state = ClipboardState(max_unpinned=3)
        p1 = state.add_text("pinned-old")
        assert p1
        state.toggle_pin(p1.id)

        u1 = state.add_text("u1")
        u2 = state.add_text("u2")
        u3 = state.add_text("u3")
        u4 = state.add_text("u4")
        assert u1 and u2 and u3 and u4

        texts = [i.text for i in state.items]
        self.assertEqual(texts, ["u4", "u3", "u2", "pinned-old"])
        self.assertNotIn("u1", texts)

        state.toggle_pin(p1.id)
        self.assertEqual([i.text for i in state.items], ["u4", "u3", "u2"])

    def test_global_total_bytes_budget_and_max_pinned_cap(self) -> None:
        state = ClipboardState(max_unpinned=10, max_pinned=2, max_total_bytes=20)
        p1 = state.add_text("aaaa")  # 4 bytes
        p2 = state.add_text("bbbb")  # 4 bytes
        u1 = state.add_text("cccc")  # 4 bytes
        assert p1 and p2 and u1

        self.assertIsNotNone(state.toggle_pin(p1.id))
        self.assertIsNotNone(state.toggle_pin(p2.id))
        # Third pin exceeds max_pinned=2
        self.assertIsNone(state.toggle_pin(u1.id))
        self.assertFalse(u1.pinned)

        # Adding 12-byte unpinned item pushes total to 24 -> evicts u1 ("cccc"), keeps pinned
        u2 = state.add_text("d" * 12)
        assert u2
        self.assertLessEqual(state.total_bytes, 20)
        self.assertEqual([i.id for i in state.items], [u2.id, p2.id, p1.id])

        # Adding an item that wouldn't fit alongside pinned_bytes (8 + 13 = 21 > 20) is rejected
        self.assertIsNone(state.add_text("e" * 13))

    def test_remove_clear_unpinned_and_clear_all(self) -> None:
        state = ClipboardState()
        a = state.add_text("keep-pinned")
        b = state.add_text("drop-1")
        c = state.add_text("drop-2")
        d = state.add_text("remove-me")
        assert a and b and c and d

        state.toggle_pin(a.id)
        self.assertTrue(state.remove_item(d.id))
        self.assertFalse(state.remove_item(d.id))

        removed_count = state.clear_unpinned()
        self.assertEqual(removed_count, 2)
        self.assertEqual([i.id for i in state.items], [a.id])
        self.assertEqual(state.clear_unpinned(), 0)

        self.assertEqual(state.clear_all(), 1)
        self.assertEqual(state.items, [])
        self.assertEqual(state.total_bytes, 0)

    def test_observer_notifications_and_unsubscribe(self) -> None:
        state = ClipboardState()
        snapshots: list[list[ClipboardItem]] = []

        unsub = state.subscribe(lambda items: snapshots.append(items))
        item = state.add_text("hello")
        assert item
        state.toggle_pin(item.id)
        state.select_item(item.id)
        state.add_text("   ")
        state.clear_unpinned()
        self.assertEqual(len(snapshots), 3)

        unsub()
        state.remove_item(item.id)
        self.assertEqual(len(snapshots), 3)

    def test_content_hash_differs_by_type(self) -> None:
        h_text = compute_content_hash("text", text="abc")
        h_img = compute_content_hash("image", image_bytes=b"abc")
        self.assertNotEqual(h_text, h_img)


if __name__ == "__main__":
    unittest.main()
