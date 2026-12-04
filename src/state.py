"""In-memory clipboard history state engine (LRU, pin, deduplication, RAM guards)."""

from __future__ import annotations

import hashlib
import struct
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Literal, Optional

from protocol import MAX_IMAGE_BYTES, MAX_TEXT_BYTES

DEFAULT_MAX_UNPINNED = 30
DEFAULT_MAX_PINNED = 20
DEFAULT_MAX_TOTAL_BYTES = 64 * 1024 * 1024  # 64 MiB compressed RAM budget

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_IMAGE_DIM = 8192
MAX_IMAGE_PIXELS = 16_777_216  # 16 MP (~64 MiB uncompressed RGBA)

ContentType = Literal["text", "image"]
ObserverCallback = Callable[[list["ClipboardItem"]], None]


def is_safe_png(
    data: Optional[bytes],
    max_bytes: int = MAX_IMAGE_BYTES,
    max_dim: int = MAX_IMAGE_DIM,
    max_pixels: int = MAX_IMAGE_PIXELS,
) -> bool:
    """Validate PNG signature and IHDR dimensions before decoding pixels in GTK/GDK."""
    if not data or len(data) > max_bytes or len(data) < 24:
        return False
    if data[:8] != PNG_SIGNATURE or data[12:16] != b"IHDR":
        return False
    width, height = struct.unpack(">II", data[16:24])
    if width == 0 or height == 0:
        return False
    if width > max_dim or height > max_dim:
        return False
    return (width * height) <= max_pixels


def compute_content_hash(
    content_type: ContentType,
    text: Optional[str] = None,
    image_bytes: Optional[bytes] = None,
) -> str:
    """Compute a deterministic SHA-256 hash for clipboard content."""
    hasher = hashlib.sha256()
    if content_type == "text":
        hasher.update(b"text:")
        hasher.update((text or "").encode("utf-8"))
    elif content_type == "image":
        hasher.update(b"image:")
        hasher.update(image_bytes or b"")
    else:
        raise ValueError(f"Unsupported content_type: {content_type!r}")
    return hasher.hexdigest()


@dataclass
class ClipboardItem:
    """Single volatile clipboard entry held exclusively in RAM."""

    content_type: ContentType
    text: Optional[str] = None
    image_bytes: Optional[bytes] = None
    pinned: bool = False
    timestamp: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: str(uuid.uuid4()))

    def payload_bytes(self) -> int:
        """Return the payload size in bytes for memory budgeting."""
        if self.content_type == "text":
            return len((self.text or "").encode("utf-8"))
        return len(self.image_bytes or b"")

    def content_hash(self) -> str:
        """Return the SHA-256 digest representing this item's payload."""
        return compute_content_hash(
            self.content_type,
            text=self.text,
            image_bytes=self.image_bytes,
        )


class ClipboardState:
    """In-memory LRU clipboard state with pin, deduplication, and RAM budget guards."""

    def __init__(
        self,
        max_unpinned: int = DEFAULT_MAX_UNPINNED,
        max_text_bytes: int = MAX_TEXT_BYTES,
        max_image_bytes: int = MAX_IMAGE_BYTES,
        max_pinned: int = DEFAULT_MAX_PINNED,
        max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    ) -> None:
        if max_unpinned < 1:
            raise ValueError("max_unpinned must be >= 1")
        if max_pinned < 0:
            raise ValueError("max_pinned must be >= 0")
        if max_text_bytes < 1:
            raise ValueError("max_text_bytes must be >= 1")
        if max_image_bytes < 1:
            raise ValueError("max_image_bytes must be >= 1")
        if max_total_bytes < 1:
            raise ValueError("max_total_bytes must be >= 1")

        self.max_unpinned = max_unpinned
        self.max_pinned = max_pinned
        self.max_text_bytes = max_text_bytes
        self.max_image_bytes = max_image_bytes
        self.max_total_bytes = max_total_bytes
        self._items: list[ClipboardItem] = []
        self._subscribers: list[ObserverCallback] = []

    @property
    def items(self) -> list[ClipboardItem]:
        """Return a shallow copy of the current clipboard items ordered LRU-first."""
        return list(self._items)

    @property
    def total_bytes(self) -> int:
        """Return total compressed payload bytes currently stored in RAM."""
        return sum(item.payload_bytes() for item in self._items)

    def add_text(self, text: Optional[str]) -> Optional[ClipboardItem]:
        """Convenience wrapper to insert a text item."""
        return self.add_item("text", text=text)

    def add_image(self, image_bytes: Optional[bytes]) -> Optional[ClipboardItem]:
        """Convenience wrapper to insert a PNG image item."""
        return self.add_item("image", image_bytes=image_bytes)

    def add_item(
        self,
        content_type: ContentType,
        text: Optional[str] = None,
        image_bytes: Optional[bytes] = None,
    ) -> Optional[ClipboardItem]:
        """Insert a validated item at index 0, deduplicating existing identical content."""
        if not self._validate_payload(content_type, text, image_bytes):
            return None

        existing_idx = self._find_duplicate_index(content_type, text, image_bytes)
        now = time.time()

        if existing_idx is not None:
            existing = self._items.pop(existing_idx)
            existing.timestamp = now
            self._items.insert(0, existing)
            self._notify()
            return existing

        item = ClipboardItem(
            content_type=content_type,
            text=text if content_type == "text" else None,
            image_bytes=image_bytes if content_type == "image" else None,
            pinned=False,
            timestamp=now,
        )

        item_size = item.payload_bytes()
        pinned_bytes = sum(i.payload_bytes() for i in self._items if i.pinned)
        if pinned_bytes + item_size > self.max_total_bytes:
            return None

        self._items.insert(0, item)
        self._enforce_limit()
        self._notify()
        return item

    def select_item(self, item_id: str) -> Optional[ClipboardItem]:
        """Promote an item by ID to index 0 (LRU) and return it."""
        idx = self._find_index_by_id(item_id)
        if idx is None:
            return None
        item = self._items.pop(idx)
        item.timestamp = time.time()
        self._items.insert(0, item)
        self._notify()
        return item

    def toggle_pin(self, item_id: str) -> Optional[ClipboardItem]:
        """Toggle the pinned state of an item; enforces pinned & unpinned caps."""
        idx = self._find_index_by_id(item_id)
        if idx is None:
            return None
        item = self._items[idx]
        if not item.pinned:
            pinned_count = sum(1 for entry in self._items if entry.pinned)
            if pinned_count >= self.max_pinned:
                return None
            item.pinned = True
        else:
            item.pinned = False
            self._enforce_limit()
        self._notify()
        return item

    def remove_item(self, item_id: str) -> bool:
        """Delete an item by ID regardless of pinned status."""
        idx = self._find_index_by_id(item_id)
        if idx is None:
            return False
        self._items.pop(idx)
        self._notify()
        return True

    def clear_unpinned(self) -> int:
        """Remove all unpinned items while preserving pinned items in their order."""
        original_len = len(self._items)
        kept = [item for item in self._items if item.pinned]
        removed = original_len - len(kept)
        if removed > 0:
            self._items = kept
            self._notify()
        return removed

    def clear_all(self) -> int:
        """Remove all items (including pinned) and clear references from RAM."""
        removed = len(self._items)
        if removed > 0:
            self._items.clear()
            self._notify()
        return removed

    def subscribe(self, callback: ObserverCallback) -> Callable[[], None]:
        """Register an observer called with the updated items snapshot on mutations."""
        if callback not in self._subscribers:
            self._subscribers.append(callback)
        return lambda: self.unsubscribe(callback)

    def unsubscribe(self, callback: ObserverCallback) -> None:
        """Remove a previously registered observer."""
        try:
            self._subscribers.remove(callback)
        except ValueError:
            pass

    def _validate_payload(
        self,
        content_type: ContentType,
        text: Optional[str],
        image_bytes: Optional[bytes],
    ) -> bool:
        if content_type == "text":
            if text is None or not text.strip():
                return False
            return len(text.encode("utf-8")) <= self.max_text_bytes
        if content_type == "image":
            return is_safe_png(image_bytes, max_bytes=self.max_image_bytes)
        raise ValueError(f"Unsupported content_type: {content_type!r}")

    def _find_duplicate_index(
        self,
        content_type: ContentType,
        text: Optional[str],
        image_bytes: Optional[bytes],
    ) -> Optional[int]:
        for idx, item in enumerate(self._items):
            if item.content_type != content_type:
                continue
            if content_type == "text" and item.text == text:
                return idx
            if content_type == "image" and item.image_bytes == image_bytes:
                return idx
        return None

    def _find_index_by_id(self, item_id: str) -> Optional[int]:
        for idx, item in enumerate(self._items):
            if item.id == item_id:
                return idx
        return None

    def _enforce_limit(self) -> None:
        """Drop oldest unpinned items until unpinned count and total bytes are within caps."""
        unpinned_count = sum(1 for item in self._items if not item.pinned)
        total_bytes = self.total_bytes
        if unpinned_count <= self.max_unpinned and total_bytes <= self.max_total_bytes:
            return

        for idx in range(len(self._items) - 1, -1, -1):
            if unpinned_count <= self.max_unpinned and total_bytes <= self.max_total_bytes:
                break
            if not self._items[idx].pinned:
                removed = self._items.pop(idx)
                unpinned_count -= 1
                total_bytes -= removed.payload_bytes()

    def _notify(self) -> None:
        snapshot = list(self._items)
        for callback in list(self._subscribers):
            callback(snapshot)
