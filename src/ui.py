"""Floating translucent GTK4/libadwaita pop-up window for WayV."""

from __future__ import annotations

from typing import Optional

import gi

gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("GLib", "2.0")
gi.require_version("Gtk", "4.0")
gi.require_version("Pango", "1.0")

from gi.repository import Adw, Gdk, GLib, Gtk, Pango  # noqa: E402

from clipboard_monitor import ClipboardMonitor  # noqa: E402
from protocol import MAX_PREVIEW_CHARS, format_preview_text  # noqa: E402
from state import ClipboardItem, ClipboardState  # noqa: E402

WINDOW_WIDTH = 360
WINDOW_HEIGHT = 480
THUMBNAIL_MAX_HEIGHT = 90


_format_preview_text = format_preview_text


class WayVWindow(Adw.ApplicationWindow):
    """Undecorated translucent pop-up window modeled after Windows 11 Win+V."""

    def __init__(
        self,
        application: Adw.Application,
        state: ClipboardState,
        monitor: ClipboardMonitor,
    ) -> None:
        super().__init__(
            application=application,
            title="Área de Transferência",
            default_width=WINDOW_WIDTH,
            default_height=WINDOW_HEIGHT,
            resizable=False,
            decorated=False,
        )
        self._state = state
        self._monitor = monitor
        self._style_manager = Adw.StyleManager.get_default()
        self._thumb_cache: dict[str, Gdk.Texture] = {}
        self._post_present_idle_id: int = 0
        self._reposition_timeout_id: int = 0

        self.add_css_class("wayv-window")
        self._sync_theme_class()
        self._style_manager.connect("notify::dark", self._on_theme_changed)

        self.connect("close-request", self._on_close_request)

        key_controller = Gtk.EventControllerKey()
        key_controller.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        key_controller.connect("key-pressed", self._on_key_pressed)
        self.add_controller(key_controller)

        self._listbox: Gtk.ListBox
        self._clear_button: Gtk.Button
        self._pause_button: Gtk.ToggleButton
        self._stack: Gtk.Stack
        self._scroll: Gtk.ScrolledWindow

        self._build_ui()
        self._unsubscribe = self._state.subscribe(self._on_state_changed)
        self._render_items(self._state.items)

    # ------------------------------------------------------------------
    # Public visibility & lifecycle controls
    # ------------------------------------------------------------------

    def _cancel_pending_timers(self) -> None:
        if self._post_present_idle_id:
            GLib.source_remove(self._post_present_idle_id)
            self._post_present_idle_id = 0
        if self._reposition_timeout_id:
            GLib.source_remove(self._reposition_timeout_id)
            self._reposition_timeout_id = 0

    def show_popup(self) -> None:
        """Present the pop-up, refresh clipboard, focus list, and position window."""
        if self._monitor.is_screen_locked:
            return
        self._cancel_pending_timers()
        self._monitor.capture_now()
        self.present()

        self._post_present_idle_id = GLib.idle_add(
            self._post_present_focus_and_position
        )
        self._reposition_timeout_id = GLib.timeout_add(
            35, self._reposition_near_cursor
        )

    def hide_popup(self) -> None:
        """Hide the window without destroying it so the daemon stays instant."""
        self._cancel_pending_timers()
        self.set_visible(False)

    def toggle_popup(self) -> None:
        """Toggle visibility between shown and hidden."""
        if self.get_visible():
            self.hide_popup()
        else:
            self.show_popup()

    def clear_cache(self) -> None:
        """Release cached Gdk.Texture thumbnails from RAM."""
        self._thumb_cache.clear()

    # ------------------------------------------------------------------
    # UI Construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        shell = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        shell.add_css_class("wayv-shell")
        shell.set_vexpand(True)
        shell.set_hexpand(True)

        header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=4)
        header.add_css_class("wayv-header")

        title_label = Gtk.Label(label="Área de Transferência")
        title_label.add_css_class("wayv-title")
        title_label.set_xalign(0.0)
        title_label.set_hexpand(True)
        header.append(title_label)

        self._pause_button = Gtk.ToggleButton()
        self._pause_button.set_icon_name("media-playback-pause-symbolic")
        self._pause_button.add_css_class("flat")
        self._pause_button.add_css_class("wayv-pause-btn")
        self._pause_button.set_tooltip_text("Pausar captura (modo privado)")
        self._pause_button.connect("toggled", self._on_pause_toggled)
        header.append(self._pause_button)

        self._clear_button = Gtk.Button(label="Limpar tudo")
        self._clear_button.add_css_class("flat")
        self._clear_button.add_css_class("wayv-clear-btn")
        self._clear_button.set_tooltip_text("Remover itens não fixados")
        self._clear_button.connect("clicked", self._on_clear_clicked)
        header.append(self._clear_button)

        close_button = Gtk.Button.new_from_icon_name("window-close-symbolic")
        close_button.add_css_class("flat")
        close_button.add_css_class("wayv-close-btn")
        close_button.set_tooltip_text("Fechar (Esc)")
        close_button.connect("clicked", lambda _btn: self.hide_popup())
        header.append(close_button)

        header_handle = Gtk.WindowHandle()
        header_handle.add_css_class("wayv-header-handle")
        header_handle.set_child(header)
        shell.append(header_handle)

        self._listbox = Gtk.ListBox()
        self._listbox.add_css_class("wayv-list")
        self._listbox.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self._listbox.set_activate_on_single_click(True)
        self._listbox.connect("row-activated", self._on_row_activated)

        self._scroll = Gtk.ScrolledWindow()
        self._scroll.add_css_class("wayv-scroll")
        self._scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        self._scroll.set_vexpand(True)
        self._scroll.set_child(self._listbox)

        empty_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        empty_box.add_css_class("wayv-empty")
        empty_box.set_valign(Gtk.Align.CENTER)
        empty_box.set_halign(Gtk.Align.CENTER)

        empty_icon = Gtk.Image.new_from_icon_name("edit-paste-symbolic")
        empty_icon.set_pixel_size(32)
        empty_box.append(empty_icon)

        empty_title = Gtk.Label(label="Histórico vazio")
        empty_title.add_css_class("wayv-empty-title")
        empty_box.append(empty_title)

        empty_sub = Gtk.Label(
            label="Copie textos ou capturas de tela para vê-los aqui."
        )
        empty_sub.add_css_class("wayv-empty-subtitle")
        empty_sub.set_wrap(True)
        empty_sub.set_justify(Gtk.Justification.CENTER)
        empty_box.append(empty_sub)

        self._stack = Gtk.Stack()
        self._stack.set_vexpand(True)
        self._stack.add_named(self._scroll, "list")
        self._stack.add_named(empty_box, "empty")

        shell.append(self._stack)
        self.set_content(shell)

    def _create_row(self, item: ClipboardItem) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row.add_css_class("wayv-row")
        row.item_id = item.id  # type: ignore[attr-defined]

        card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        card.add_css_class("wayv-card")

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        content_box.set_hexpand(True)
        content_box.set_valign(Gtk.Align.CENTER)

        if item.content_type == "text" and item.text is not None:
            label = Gtk.Label(label=_format_preview_text(item.text))
            label.set_use_markup(False)
            label.add_css_class("wayv-card-text")
            label.set_xalign(0.0)
            label.set_yalign(0.5)
            label.set_wrap(True)
            label.set_wrap_mode(Pango.WrapMode.WORD_CHAR)
            label.set_lines(3)
            label.set_ellipsize(Pango.EllipsizeMode.END)
            content_box.append(label)
        elif item.content_type == "image" and item.image_bytes is not None:
            thumb_widget = self._create_thumbnail_widget(item.id, item.image_bytes)
            content_box.append(thumb_widget)

        card.append(content_box)

        actions = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        actions.add_css_class("wayv-actions")
        actions.set_valign(Gtk.Align.START)

        pin_btn = Gtk.Button.new_from_icon_name("view-pin-symbolic")
        pin_btn.add_css_class("flat")
        pin_btn.add_css_class("wayv-action-btn")
        pin_btn.add_css_class("wayv-pin-btn")
        if item.pinned:
            pin_btn.add_css_class("pinned")
            pin_btn.set_tooltip_text("Desafixar")
        else:
            pin_btn.set_tooltip_text("Fixar")
        pin_btn.set_focusable(False)
        pin_btn.connect("clicked", lambda _btn, iid=item.id: self._state.toggle_pin(iid))
        actions.append(pin_btn)

        delete_btn = Gtk.Button.new_from_icon_name("window-close-symbolic")
        delete_btn.add_css_class("flat")
        delete_btn.add_css_class("wayv-action-btn")
        delete_btn.set_tooltip_text("Excluir")
        delete_btn.set_focusable(False)
        delete_btn.connect("clicked", lambda _btn, iid=item.id: self._on_delete_clicked(iid))
        actions.append(delete_btn)

        card.append(actions)
        row.set_child(card)
        return row

    def _create_thumbnail_widget(self, item_id: str, image_bytes: bytes) -> Gtk.Widget:
        try:
            texture = self._thumb_cache.get(item_id)
            if texture is None:
                texture = Gdk.Texture.new_from_bytes(GLib.Bytes.new(image_bytes))
                self._thumb_cache[item_id] = texture

            picture = Gtk.Picture.new_for_paintable(texture)
            picture.add_css_class("wayv-thumb")
            picture.set_content_fit(Gtk.ContentFit.CONTAIN)
            picture.set_can_shrink(True)
            picture.set_halign(Gtk.Align.START)
            picture.set_valign(Gtk.Align.CENTER)
            picture.set_size_request(-1, THUMBNAIL_MAX_HEIGHT)

            frame = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            frame.add_css_class("wayv-thumb-frame")
            frame.set_overflow(Gtk.Overflow.HIDDEN)
            frame.set_size_request(-1, THUMBNAIL_MAX_HEIGHT)
            frame.append(picture)
            return frame
        except GLib.Error:
            fallback = Gtk.Label(label="[Imagem]")
            fallback.set_use_markup(False)
            fallback.add_css_class("wayv-card-text")
            fallback.set_xalign(0.0)
            return fallback

    # ------------------------------------------------------------------
    # State Rendering & Event Handlers
    # ------------------------------------------------------------------

    def _on_state_changed(self, items: list[ClipboardItem]) -> None:
        if GLib.MainContext.default().is_owner():
            self._render_items(items)
        else:
            GLib.idle_add(self._render_items_idle, items)

    def _render_items_idle(self, items: list[ClipboardItem]) -> bool:
        self._render_items(items)
        return GLib.SOURCE_REMOVE

    def _render_items(self, items: list[ClipboardItem]) -> None:
        active_ids = {item.id for item in items}
        for cached_id in list(self._thumb_cache.keys()):
            if cached_id not in active_ids:
                del self._thumb_cache[cached_id]

        selected_row = self._listbox.get_selected_row()
        selected_id: Optional[str] = (
            getattr(selected_row, "item_id", None) if selected_row is not None else None
        )

        child = self._listbox.get_first_child()
        while child is not None:
            next_child = child.get_next_sibling()
            self._listbox.remove(child)
            child = next_child

        has_unpinned = any(not item.pinned for item in items)
        self._clear_button.set_sensitive(has_unpinned)

        if not items:
            self._stack.set_visible_child_name("empty")
            return

        self._stack.set_visible_child_name("list")

        row_to_select: Optional[Gtk.ListBoxRow] = None
        for idx, item in enumerate(items):
            row = self._create_row(item)
            self._listbox.append(row)
            if idx == 0:
                row_to_select = row
            if selected_id and item.id == selected_id:
                row_to_select = row

        if row_to_select is not None:
            self._listbox.select_row(row_to_select)

    def _on_pause_toggled(self, button: Gtk.ToggleButton) -> None:
        paused = button.get_active()
        self._monitor.set_paused(paused)
        if paused:
            button.set_tooltip_text("Retomar captura (modo privado ativo)")
        else:
            button.set_tooltip_text("Pausar captura (modo privado)")

    def _on_delete_clicked(self, item_id: str) -> None:
        items = self._state.items
        if items and items[0].id == item_id:
            self._monitor.suppress_current(items[0])
        self._state.remove_item(item_id)

    def _on_clear_clicked(self, _button: Gtk.Button) -> None:
        top_unpinned = next(
            (item for item in self._state.items if not item.pinned), None
        )
        self._monitor.suppress_current(top_unpinned)
        self._state.clear_unpinned()

    def _on_row_activated(
        self, _listbox: Gtk.ListBox, row: Gtk.ListBoxRow
    ) -> None:
        item_id = getattr(row, "item_id", None)
        if item_id:
            self._activate_item(item_id)

    def _activate_item(self, item_id: str) -> None:
        item = self._state.select_item(item_id)
        if item is not None:
            self._monitor.copy_to_system(item, trigger_paste=True)
        first_row = self._listbox.get_row_at_index(0)
        if first_row is not None:
            self._listbox.select_row(first_row)
        vadj = self._scroll.get_vadjustment()
        if vadj is not None:
            vadj.set_value(0.0)

    def _on_key_pressed(
        self,
        _controller: Gtk.EventControllerKey,
        keyval: int,
        _keycode: int,
        _state: Gdk.ModifierType,
    ) -> bool:
        if keyval == Gdk.KEY_Escape:
            self.hide_popup()
            return True

        if keyval in (Gdk.KEY_Up, Gdk.KEY_KP_Up):
            self._move_selection(-1)
            return True

        if keyval in (Gdk.KEY_Down, Gdk.KEY_KP_Down):
            self._move_selection(1)
            return True

        if keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter):
            row = self._listbox.get_selected_row()
            if row is None:
                row = self._listbox.get_row_at_index(0)
            if row is not None:
                item_id = getattr(row, "item_id", None)
                if item_id:
                    self._activate_item(item_id)
            return True

        return False

    def _move_selection(self, delta: int) -> None:
        first_row = self._listbox.get_row_at_index(0)
        if first_row is None:
            return

        current = self._listbox.get_selected_row()
        if current is None:
            self._listbox.select_row(first_row)
            first_row.grab_focus()
            return

        next_idx = max(0, current.get_index() + delta)
        target = self._listbox.get_row_at_index(next_idx)
        if target is not None:
            self._listbox.select_row(target)
            target.grab_focus()

    def _on_close_request(self, _window: Gtk.Window) -> bool:
        self.hide_popup()
        return True

    def _post_present_focus_and_position(self) -> bool:
        self._post_present_idle_id = 0
        self._monitor.position_window_near_cursor(WINDOW_WIDTH, WINDOW_HEIGHT)
        first_row = self._listbox.get_row_at_index(0)
        if first_row is not None:
            self._listbox.select_row(first_row)
            first_row.grab_focus()
        else:
            self.grab_focus()
        vadj = self._scroll.get_vadjustment()
        if vadj is not None:
            vadj.set_value(0.0)
        return GLib.SOURCE_REMOVE

    def _reposition_near_cursor(self) -> bool:
        self._reposition_timeout_id = 0
        if self.get_visible():
            self._monitor.position_window_near_cursor(WINDOW_WIDTH, WINDOW_HEIGHT)
        return GLib.SOURCE_REMOVE

    def _on_theme_changed(self, _manager: Adw.StyleManager, _pspec: object) -> None:
        self._sync_theme_class()

    def _sync_theme_class(self) -> None:
        if self._style_manager.get_dark():
            self.remove_css_class("wayv-light")
            self.add_css_class("wayv-dark")
        else:
            self.remove_css_class("wayv-dark")
            self.add_css_class("wayv-light")
