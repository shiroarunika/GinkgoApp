"""Sidebar: profil sendiri, grup/broadcast, dan daftar peer."""
import contextlib
import json
import os
import threading
import time
import uuid

try:
    from shiboken6 import isValid as _qt_is_valid
except ImportError:
    def _qt_is_valid(_obj) -> bool:
        return True

from PySide6.QtWidgets import (QWidget, QLabel, QPushButton, QVBoxLayout, QHBoxLayout,
                               QMenu)
from PySide6.QtCore import QSize, Qt, QTimer

from config import reader as configreader
from data.fixed_groups import sanitize_group_settings
from networking.sanitize import MAX_GROUP_MEMBERS
from appearance import theme, qfont
from utils import icons

from .. import peer_prefs
from ..helpers import AVATAR_SIZE, classify_target, plain_label
from ..vpn_badge import make_vpn_badge
from .build_ui import PROFILE_AVATAR_SIZE
from ..create_group_dialog import CreateBroadcastDialog, CreateGroupDialog
from ..dialogs import ChoiceDialog, ListDialog, MemberPickerDialog, PeerProfileDialog
from ..peer_gallery import collect_peer_gallery_items
from data import userdata as userdata

# Jeda penggabungan permintaan refresh. Puluhan peer yang muncul bersamaan
# (gelombang broadcast presence) cukup menghasilkan satu kali render.
PEER_REFRESH_DELAY_MS = 150

# Kunci khusus baris non-peer di dalam daftar.
_KEY_EMPTY = "__empty__"

# Penyimpanan sementara urutan daftar peer (di folder cache/temp lokal).
PEER_ORDER_FILE = os.path.join(userdata.DATA_DIR, "cache", "peer_order.json")
PEER_ORDER_MAX = 500


def _groups_guard(owner):
    lock = getattr(owner, "_groups_lock", None)
    return lock if lock is not None else contextlib.nullcontext()


class _SidebarRow(QWidget):
    """Baris daftar peer/grup/broadcast tanpa siklus referensi pada event mouse."""

    def __init__(self, on_click, on_context=None, parent=None):
        super().__init__(parent)
        self._on_click = on_click
        self._on_context = on_context
        if on_context is not None:
            self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            self.customContextMenuRequested.connect(self._emit_context_menu)

    def _emit_context_menu(self, pt):
        if self._on_context is not None:
            self._on_context(self.mapToGlobal(pt))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setProperty("pressed", True)
            self.style().unpolish(self)
            self.style().polish(self)
            self.update()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event):
        if bool(self.property("pressed")):
            self.setProperty("pressed", False)
            self.style().unpolish(self)
            self.style().polish(self)
            self.update()
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            if self._on_click is not None:
                self._on_click()
            return
        super().mouseReleaseEvent(event)


class SidebarMixin:
    """Sidebar: profil sendiri, grup/broadcast, dan daftar peer.

    Mixin untuk LanChatUI: memakai state (self.net, self.history, dst.) yang dibuat di
    LanChatUI.__init__.
    """

    # Flag penggabungan refresh (instance attribute dibuat saat pertama di-set).
    _peer_refresh_pending = False

    # ------------------------------------------------------------------
    # PROFIL SENDIRI (header sidebar)

    def _load_my_profile_ui(self):
        self.my_pp_label.setPixmap(self.profile.get_pixmap(self.net.my_id, PROFILE_AVATAR_SIZE))

    def _apply_new_username(self, new_name: str):
        """Callback ProfileManager: terapkan nama baru ke UI dan jaringan."""
        self.username = new_name
        self.net.username = new_name
        self.my_name_label.setText(new_name)
        # Tanpa ini peer baru tahu nama baru saat paket discovery berikutnya (bisa lama,
        # karena tidak ada lagi siaran berkala).
        self.net.announce()

    def _on_profile_picture_changed(self):
        """Callback ProfileManager: segarkan UI setelah foto profil sendiri diganti."""
        self._load_my_profile_ui()
        # Dorong foto baru ke semua peer; tanpa ini mereka tidak pernah tahu fotomu berubah.
        self.net.broadcast_pp_update()
        # Versi foto ikut paket hello, jadi peer yang sedang offline/tidak terjangkau
        # tahu fotonya usang begitu melihat kita lagi.
        self.net.announce()

        # Foto profil sendiri juga muncul di sidebar row kalau ada
        # chat private terbuka dengan diri sendiri (jarang, tapi
        # untuk konsistensi) - refresh sidebar & header chat aktif.
        self._refresh_peer_list()
        if self.active_peer_id == self.net.my_id:
            self.chat_header_avatar.setPixmap(self.profile.get_pixmap(self.net.my_id))

    # ------------------------------------------------------------------
    # GRUP / BROADCAST

    def _groups_guard(self):
        return _groups_guard(self)

    def _lookup_group(self, group_id: str):
        """Dipasang ke net.group_lookup. Dipanggil dari thread jaringan: hanya membaca,
        dan mengembalikan salinan supaya list asli tidak ikut terbaca saat diubah."""
        with _groups_guard(self):
            info = self.active_groups.get(group_id)
            if info is None:
                return None
            return {
                "members": list(info.get("members", [])),
                "group_type": info.get("group_type", "temporary"),
                "admin_id": info.get("admin_id", ""),
                "settings": dict(info.get("settings") or {}),
                "admin_hb_ts": float(info.get("admin_hb_ts") or 0.0),
                "admin_hb_sig": str(info.get("admin_hb_sig") or ""),
            }

    def _group_snapshot(self) -> dict:
        """Dipasang ke net.group_snapshot (dibaca thread jaringan): {group_id: [anggota]} berupa salinan."""
        with _groups_guard(self):
            return {gid: list(info.get("members", [])) for gid, info in self.active_groups.items()}

    @staticmethod
    def _group_present(info: dict) -> list:
        """Anggota yang dianggap ada di grup (kita sendiri selalu ada)."""
        absent = info.get("absent", ())
        return [pid for pid in info["members"] if pid not in absent]

    def _group_status_text(self, info: dict) -> str:
        return f"{len(self._group_present(info))} of {len(info['members'])} in group · click to view"

    def _refresh_group_header(self, gid: str):
        """Perbarui teks status header bila grup ini sedang terbuka."""
        info = self.active_groups.get(gid)
        if info is not None and self.active_peer_id == gid:
            self.chat_header_status.setText(self._group_status_text(info))

    def _ips_of(self, peer_ids) -> list:
        """IP peer saat ini (broadcast kustom masih menyimpan IP)."""
        peers = self.net.get_peers()
        return [peers[pid]["ip"] for pid in peer_ids
                if pid in peers and peers[pid].get("ip") and peers[pid].get("ip_state") != "expired"]

    def _members_for(self, kind: str, target_id: str) -> list:
        """Penerima untuk target grup (ID peer) atau broadcast (IP)."""
        if kind == "broadcast_all":
            # IP 'expired' (sudah dipakai peer lain) dan peer tanpa IP dilewati
            return [p["ip"] for p in self.net.get_peers().values()
                    if p.get("ip") and p.get("ip_state") != "expired"]
        if kind == "broadcast_custom":
            binfo = self.active_broadcasts.get(target_id)
            return list(binfo.get("members", [])) if binfo else []
        # Hanya anggota yang dianggap ada di grup yang dikirimi pesan/file.
        ginfo = self.active_groups.get(target_id)
        return self._group_present(ginfo) if ginfo else []

    def _open_create_group_dialog(self):
        peers = self.net.get_peers()
        if not peers:
            self._show_error("Cannot create group", "There are no peers on the network to invite yet.")
            return
        result = CreateGroupDialog(
            self.window(), peers, avatar_fn=self.profile.get_pixmap,
        ).exec()
        if result:
            self._precheck_members(
                "group",
                result["name"],
                result["members"],
                group_type=result.get("group_type", "temporary"),
                settings=result.get("settings"),
            )

    def _show_group_members(self):
        """Klik header chat grup: popup (di dalam jendela) berisi semua anggota grup."""
        gid = self.active_peer_id
        info = self.active_groups.get(gid) if gid else None
        if not info:
            return
        peers = self.net.get_peers()
        is_fixed = info.get("group_type") == "fixed"
        admin_id = info.get("admin_id", "") if is_fixed else ""
        am_i_admin = is_fixed and admin_id == self.net.my_id
        rows = []
        for pid in info["members"]:
            if pid == self.net.my_id:
                name, status = f"{self.username} (you)", "Online"
            else:
                p = peers.get(pid)
                name = p["username"] if p else f"{pid[:8]}…"
                status = {"online": "Online", "offline": "Offline"}.get((p or {}).get("status"), "Status unknown")
            in_group = pid == self.net.my_id or pid not in info.get("absent", ())
            note = ("In group" if in_group else "Not in group") + " · " + status
            row = {"main": name, "note": note}
            if is_fixed and pid == admin_id:
                row["badge"] = "Admin"
            if am_i_admin and pid != self.net.my_id:
                row["action_text"] = "Kick"
                row["on_action"] = lambda p_id=pid: self._kick_group_member(gid, p_id)
            rows.append(row)
        type_label = "Fixed Group" if is_fixed else "Temporary Group"
        ListDialog(self.window(), info["name"], rows,
                   subtitle=f"{type_label} · {len(self._group_present(info))} of {len(rows)} in group").exec()

    def _kick_group_member(self, gid: str, target_pid: str):
        info = self.active_groups.get(gid)
        if not info or info.get("group_type") != "fixed" or info.get("admin_id") != self.net.my_id:
            return
        if target_pid == self.net.my_id or target_pid not in info["members"]:
            return
        with _groups_guard(self):
            if target_pid not in info["members"]:
                return
            info["members"].remove(target_pid)
            info["absent"].discard(target_pid)
            info["left"].discard(target_pid)
            members_copy = list(info["members"])
            settings_copy = dict(info.get("settings") or {})
        self._save_fixed_groups()
        self.net.send_group_kick(gid, target_pid, target_pid)
        others = [pid for pid in members_copy if pid != self.net.my_id]
        if others:
            hb_ts, hb_sig = self.net.sign_group_heartbeat(gid)
            with _groups_guard(self):
                if hb_ts and hb_sig:
                    info["admin_hb_ts"] = hb_ts
                    info["admin_hb_sig"] = hb_sig
                cur_hb_ts = info.get("admin_hb_ts", 0.0)
                cur_hb_sig = info.get("admin_hb_sig", "")
            self.net.send_group_update(
                gid, members_copy, others,
                group_type="fixed", admin_id=self.net.my_id,
                settings=settings_copy,
                admin_hb_ts=cur_hb_ts,
                admin_hb_sig=cur_hb_sig,
            )
        self._append_message(gid, "System", "text", f"You removed {self._peer_name(target_pid)} from the group.", is_me=False)
        self._refresh_peer_list()
        self._refresh_group_header(gid)

    PEER_PROFILE_PHOTO_SIZE = 96

    def _show_peer_profile(self):
        """Klik header chat pribadi: popup profil kontak (foto, nama, notifikasi, catatan, galeri)."""
        pid = self.active_peer_id
        if not pid or classify_target(pid) != "private":
            return
        peer = self.net.get_peers().get(pid)
        name = peer["username"] if peer else f"{pid[:8]}…"
        prefs = peer_prefs.get(pid)

        def save(key: str, value):
            try:
                peer_prefs.set_pref(pid, key, value)
            except OSError as e:
                self._show_error("Cannot save setting", f"The setting could not be saved:\n{e}")

        messages = self.history.cached_messages(pid)
        if not messages and hasattr(self.history, "messages"):
            messages = self.history.messages(pid)
        gallery_items = collect_peer_gallery_items(messages)

        sec_status = self.net.get_peer_security_status(pid) if hasattr(self.net, "get_peer_security_status") else None
        quick_reply_off = configreader.quick_reply_mode == "off"
        PeerProfileDialog(
            self.window(),
            name,
            self.profile.get_pixmap(pid, self.PEER_PROFILE_PHOTO_SIZE),
            prefs["notify"],
            prefs["hide_toast"],
            prefs["sound"],
            on_change=save,
            global_off=not configreader.notification_enabled,
            security_status=sec_status,
            quick_reply=prefs.get("quick_reply", True),
            quick_reply_off=quick_reply_off,
            note=prefs.get("note", ""),
            gallery_items=gallery_items,
            on_open_image=self._open_local_file,
            on_open_file=self._open_local_file,
        ).exec()

    # ------------------------------------------------------------------
    # + ADD PERSON
    def _add_person_to_group(self):
        gid = self.active_peer_id
        info = self.active_groups.get(gid) if gid else None
        if not info:
            return
        is_fixed = info.get("group_type") == "fixed"
        admin_id = info.get("admin_id", "") if is_fixed else ""
        am_i_admin = (not is_fixed) or (admin_id == self.net.my_id)
        settings = info.get("settings") or {}
        if is_fixed and not am_i_admin:
            if not settings.get("allow_members_invite", True):
                self._show_error("Cannot add person", "Only the group admin can invite new members.")
                return
            admin_peer = self.net.get_peers().get(admin_id) or {}
            if admin_peer.get("status") != "online":
                self._show_error("Admin offline", "Members can only be invited when the group admin is online.")
                return
        elif not is_fixed and not settings.get("allow_members_invite", True):
            self._show_error("Cannot add person", "Inviting new members is disabled for this group.")
            return
        # Anggota berstatus "Not in group" (mis. keluar/offline lalu online lagi) boleh diundang ulang.
        absent = info.get("absent", ())
        candidates = {pid: p for pid, p in self.net.get_peers().items()
                      if p.get("status") == "online"
                      and (pid not in info["members"] or pid in absent)}
        if not candidates:
            self._show_error("Cannot add person",
                             "There is nobody online to add. Everyone who is online is already in this group.")
            return
        if len(info["members"]) >= MAX_GROUP_MEMBERS:
            # Penuh: hanya undangan ulang untuk anggota lama yang masih mungkin
            candidates = {pid: p for pid, p in candidates.items() if pid in info["members"]}
            if not candidates:
                self._show_error("Cannot add person", f"A group can have at most {MAX_GROUP_MEMBERS} members.")
                return
        result = MemberPickerDialog(
            self.window(), "Add People", "", candidates, 1, ask_name=False, confirm_text="Add",
        ).exec()
        if result:
            self._add_people(gid, result[1])

    def _add_people(self, gid: str, new_ids: list):
        info = self.active_groups.get(gid)
        if info is None:
            return
        is_fixed = info.get("group_type") == "fixed"
        admin_id = info.get("admin_id", "") if is_fixed else ""
        if is_fixed and admin_id != self.net.my_id:
            # Fixed group non-admin asks Admin to add/invite authoritatively.
            wanted = [pid for pid in dict.fromkeys(new_ids) if pid not in info["members"] or pid in info.get("absent", ())]
            if wanted:
                self.net.send_group_invite_request(gid, admin_id, wanted)
                names = ", ".join(self._peer_name(pid) for pid in wanted)
                self._append_message(gid, "System", "text", f"Invite request sent to admin for {names}.", is_me=False)
            return
        room = MAX_GROUP_MEMBERS - len(info["members"])
        wanted = list(dict.fromkeys(new_ids))
        reinvite = [pid for pid in wanted if pid in info["members"] and pid in info["absent"]]
        fresh = [pid for pid in wanted if pid not in info["members"]][:max(0, room)]
        new_ids = reinvite + fresh
        if not new_ids:
            return
        others = [pid for pid in info["members"] if pid != self.net.my_id and pid not in info["absent"]]
        with _groups_guard(self):
            for pid in fresh:
                info["members"].append(pid)
                info["left"].discard(pid)
            roster = list(info["members"])
            hb_ts = float(info.get("admin_hb_ts") or 0.0)
            hb_sig = str(info.get("admin_hb_sig") or "")
        if is_fixed:
            hb_ts, hb_sig = self.net.sign_group_heartbeat(gid)
            if hb_ts and hb_sig:
                with _groups_guard(self):
                    info["admin_hb_ts"] = hb_ts
                    info["admin_hb_sig"] = hb_sig
            self._save_fixed_groups()
        # Orang baru menerima undangan (daftar lengkap); anggota lama menerima pembaruan daftar.
        self.net.send_group_invite(
            gid, info["name"], roster, target_ids=new_ids,
            group_type=info.get("group_type", "temporary"),
            admin_id=admin_id,
            settings=info.get("settings"),
            admin_hb_ts=hb_ts,
            admin_hb_sig=hb_sig,
        )
        if others:
            self.net.send_group_update(
                gid, roster, others,
                group_type=info.get("group_type", "temporary"),
                admin_id=admin_id,
                settings=info.get("settings"),
                admin_hb_ts=hb_ts,
                admin_hb_sig=hb_sig,
            )
        names = ", ".join(self._peer_name(pid) for pid in new_ids)
        verb = "You added" if fresh else "You invited back"
        self._append_message(gid, "System", "text", f"{verb} {names}.", is_me=False)
        self._refresh_peer_list()
        self._refresh_group_header(gid)
        self.net.check_groups_now(gid)

    def _show_error(self, title: str, message: str):
        """Popup kesalahan di dalam jendela (bukan jendela baru)."""
        ChoiceDialog(self.window(), title, message, [("OK", None, False)]).exec()

    def _precheck_members(self, kind: str, name: str, ids: list,
                          group_type: str = "temporary", settings: dict = None):
        """Sebelum grup/daftar broadcast dibuat, cek dulu (ping presence, di thread latar) siapa
        yang online. kind: "group" atau "broadcast"."""
        if getattr(self, "_group_check_busy", False):
            return
        self._group_check_busy = True
        self.setCursor(Qt.CursorShape.BusyCursor)

        def work():
            try:
                online = self.net.check_peers(ids)
            except Exception as e:
                userdata.log_exception("Group member online check failed", e, "WARN")
                online = {pid: True for pid in ids}   # cek gagal: jangan blokir pembuatan grup
            self.signals.group_check_done.emit({
                "kind": kind,
                "name": name,
                "ids": ids,
                "online": online,
                "group_type": group_type,
                "settings": settings,
            })

        threading.Thread(target=work, name="group-precheck", daemon=True).start()

    def _handle_group_check_done(self, data: dict):
        self._group_check_busy = False
        self.unsetCursor()
        kind, name, ids, online = data["kind"], data["name"], data["ids"], data["online"]
        group_type = data.get("group_type", "temporary")
        settings = data.get("settings")
        label = "group" if kind == "group" else "broadcast list"
        create = (
            (lambda n, member_ids: self._create_group(n, member_ids, group_type=group_type, settings=settings))
            if kind == "group"
            else (lambda n, member_ids: self._create_broadcast(n, self._ips_of(member_ids)))
        )
        offline = [pid for pid in ids if not online.get(pid, True)]
        if not offline:
            create(name, ids)
            return
        lines = "\n".join(f"{self._peer_name(pid)} is offline" for pid in offline)
        remaining = [pid for pid in ids if pid not in offline]
        if remaining:
            choice = ChoiceDialog(
                self.window(), f"Cannot create {label}", lines,
                [(f"Create {label} without offline peers", "skip", False), ("Cancel", None, False)],
            ).exec()
            if choice == "skip":
                create(name, remaining)
        else:
            self._show_error(f"Cannot create {label}", lines + "\n\nAll selected peers are offline.")

    def _open_create_broadcast_dialog(self):
        peers = self.net.get_peers()
        if not peers:
            self._show_error("Cannot create broadcast list", "There are no peers on the network to broadcast to yet.")
            return
        result = CreateBroadcastDialog(self.window(), peers, avatar_fn=self.profile.get_pixmap).exec()
        if result:
            self._precheck_members("broadcast", *result)

    # Aksi pengguna di bawah memakai immediate=True: _open_chat_with / UI
    # setelahnya mengandalkan baris sidebar yang sudah ada saat itu juga.

    def _create_group(self, name: str, selected_ids: list,
                      group_type: str = "temporary", settings: dict = None):
        members = list(dict.fromkeys([self.net.my_id] + list(selected_ids)))
        group_id = f"GROUP-{uuid.uuid4().hex[:6].upper()}"
        is_fixed = group_type == "fixed"
        clean_settings = sanitize_group_settings(settings)
        admin_id = self.net.my_id if is_fixed else ""
        hb_ts, hb_sig = (self.net.sign_group_heartbeat(group_id) if is_fixed else (0.0, ""))
        with _groups_guard(self):
            self.active_groups[group_id] = {
                "name": name,
                "members": members,
                "absent": set(),
                "left": set(),
                "group_type": "fixed" if is_fixed else "temporary",
                "admin_id": admin_id,
                "settings": clean_settings,
                "admin_hb_ts": hb_ts,
                "admin_hb_sig": hb_sig,
                "created_at": time.time(),
            }
        if is_fixed:
            self._save_fixed_groups()
        self.net.send_group_invite(
            group_id, name, members,
            group_type=self.active_groups[group_id]["group_type"],
            admin_id=admin_id,
            settings=clean_settings,
            admin_hb_ts=hb_ts,
            admin_hb_sig=hb_sig,
        )
        self.net.check_groups_now(group_id)
        self._refresh_peer_list(immediate=True)
        self._open_chat_with(group_id, is_group=True)

    def _create_broadcast(self, name: str, selected_ips: list):
        bcast_id = f"BCAST-{uuid.uuid4().hex[:6].upper()}"
        self.active_broadcasts[bcast_id] = {"name": name, "members": selected_ips}
        self._refresh_peer_list(immediate=True)
        self._open_chat_with(bcast_id, is_broadcast=True)

    def _leave_group(self, group_id: str):
        with _groups_guard(self):
            if group_id not in self.active_groups:
                return
            info = self.active_groups[group_id]
            members_ids = list(info["members"])
            del self.active_groups[group_id]
        self.net.send_leave_group(group_id, members_ids)
        self.unread_peers.discard(group_id)
        self._clear_staged_for_target(group_id)
        if info.get("group_type") == "fixed":
            self._save_fixed_groups()
        self.history.delete(group_id)       # grup yang dihapus tidak meninggalkan riwayat di disk
        if self.active_peer_id == group_id:
            self._deactivate_chat()
        self._refresh_peer_list(immediate=True)

    # ------------------------------------------------------------------
    # HAPUS PEER (klik kanan pada baris peer)
    def _styled_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.setStyleSheet(f"""
            QMenu {{ background-color: {theme.popup.background}; color: {theme.text.primary};
                     border: 1px solid {theme.border.default}; border-radius: 8px; padding: 4px; }}
            QMenu::item {{ padding: 7px 22px; border-radius: 5px; background: transparent; }}
            QMenu::item:selected {{ background-color: {theme.popup.item_hover}; color: {theme.text.primary}; }}
        """)
        return menu

    def _show_peer_menu(self, peer_id: str, global_pos):
        info = self.net.get_peers().get(peer_id) or {}
        menu = self._styled_menu()
        try:
            if info.get("blocked") or (self.net.get_key_info(peer_id) or {}).get("blocked"):
                menu.addAction("Unblock", lambda: self._unblock_peer(peer_id))
            menu.addAction("Remove peer…", lambda: self._remove_peer(peer_id))
            menu.exec(global_pos)
        finally:
            if _qt_is_valid(menu):
                menu.deleteLater()

    def _unblock_peer(self, peer_id: str):
        self.net.unblock_peer(peer_id)
        self._refresh_peer_list(immediate=True)

    def _remove_peer(self, peer_id: str):
        """Hapus peer dari daftar, dengan atau tanpa riwayat chatnya (seperti hapus pesan:
        hanya lokal, tidak memberi tahu peer itu)."""
        name = self._peer_name(peer_id)
        choice = ChoiceDialog(
            self.window(), "Remove peer",
            f"Remove peer \"{name}\"?\n\n"
            "The peer is removed from the list together with its profile photo. If its app is still running, "
            "it will appear again as a new peer. Its trusted key and block status are also lost. "
            "This only happens on this computer.",
            [("Remove peer and chat history", "all", True),
             ("Remove peer only", "peer", True),
             ("Cancel", None, False)],
        ).exec()
        if choice not in ("all", "peer"):
            return

        self.net.remove_peer(peer_id)
        self.profile.forget_peer(peer_id)
        self.unread_peers.discard(peer_id)
        self._drop_peer_order(peer_id)
        self.__dict__.get("_chat_drafts", {}).pop(peer_id, None)
        t_in = getattr(self, "_typing_in", {}).pop(peer_id, None)
        if t_in is not None:
            try:
                t_in.stop()
            except Exception:
                pass
        from .. import quick_reply
        quick_reply.close_quick_reply(peer_id)
        self._clear_staged_for_target(peer_id)
        if choice == "all":
            self.history.delete(peer_id)
            self.rendered_msg_count.pop(peer_id, None)
        if self.active_peer_id == peer_id:
            self._deactivate_chat()
        self._refresh_peer_list(immediate=True)

    def _remove_broadcast(self, bcast_id: str):
        self.active_broadcasts.pop(bcast_id, None)
        self.unread_peers.discard(bcast_id)
        self.__dict__.get("_chat_drafts", {}).pop(bcast_id, None)
        self._clear_staged_for_target(bcast_id)
        if self.active_peer_id == bcast_id:
            self._deactivate_chat()
        self._refresh_peer_list(immediate=True)

    # ------------------------------------------------------------------
    # URUTAN PEER STABIL (tersimpan di file sementara cache/peer_order.json)

    def _peer_order_list(self) -> list:
        order = self.__dict__.get("_peer_order")
        if order is not None:
            return order
        loaded = []
        try:
            with open(PEER_ORDER_FILE, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, list):
                seen = set()
                for item in raw:
                    if isinstance(item, str) and item and item not in seen:
                        seen.add(item)
                        loaded.append(item)
                        if len(loaded) >= PEER_ORDER_MAX:
                            break
        except (OSError, ValueError):
            pass
        self._peer_order = loaded
        return loaded

    def _save_peer_order(self):
        order = self.__dict__.get("_peer_order")
        if order is None:
            return
        try:
            os.makedirs(os.path.dirname(PEER_ORDER_FILE), exist_ok=True)
            payload = json.dumps(order[:PEER_ORDER_MAX], ensure_ascii=False).encode("utf-8")
            userdata.atomic_write_bytes(PEER_ORDER_FILE, payload)
        except OSError as _exc:
            userdata.log_ignored("_save_peer_order", _exc)

    def _bump_peer_order(self, peer_id: str):
        """Pindahkan peer ke posisi paling atas hanya saat kita mengirim/menerima chat."""
        if not peer_id or classify_target(peer_id) != "private":
            return
        order = self._peer_order_list()
        if order and order[0] == peer_id:
            return
        try:
            order.remove(peer_id)
        except ValueError:
            pass
        order.insert(0, peer_id)
        if len(order) > PEER_ORDER_MAX:
            del order[PEER_ORDER_MAX:]
        self._save_peer_order()

    def _drop_peer_order(self, peer_id: str):
        if not peer_id:
            return
        order = self._peer_order_list()
        if peer_id in order:
            order.remove(peer_id)
            self._save_peer_order()

    # ------------------------------------------------------------------
    # RENDER DAFTAR PEER
    #
    # Dua lapis optimasi:
    #   1. Coalescing: banyak panggilan _refresh_peer_list() dalam jendela
    #      PEER_REFRESH_DELAY_MS digabung menjadi SATU render. Timer tidak
    #      di-restart, jadi latensi maksimum tetap terbatas walau peer
    #      terus berdatangan.
    #   2. Reuse widget: baris yang datanya tidak berubah dipakai ulang.
    #      Hanya baris baru/berubah yang dibuat, dan baris yang hilang
    #      dibuang. Peer ke-41 yang masuk membuat 1 widget, bukan 41.

    def _refresh_peer_list(self, immediate: bool = False):
        """Minta render ulang daftar peer.

        Default: digabung (debounce). immediate=True untuk aksi pengguna
        yang langsung membutuhkan hasilnya.
        """
        if immediate:
            self._peer_refresh_pending = False
            self._rebuild_peer_list()
            return
        if self._peer_refresh_pending:
            return
        self._peer_refresh_pending = True
        QTimer.singleShot(PEER_REFRESH_DELAY_MS, self, self._flush_peer_refresh)

    def _flush_peer_refresh(self):
        if not self._peer_refresh_pending:
            return  # sudah dirender lewat jalur immediate
        self._peer_refresh_pending = False
        self._rebuild_peer_list()

    def _discard_sidebar_row(self, widget: QWidget):
        self.peer_list_layout.removeWidget(widget)
        widget.hide()
        widget.deleteLater()

    def _collect_peer_list_specs(self) -> list:
        """Susun daftar baris yang seharusnya tampil: [(key, signature, builder)].

        signature = semua hal yang mempengaruhi tampilan baris. Kalau sama dengan
        render sebelumnya, widget lama dipakai ulang.
        """
        search_query = self.peer_search.text().strip().lower() if hasattr(self, "peer_search") else ""

        def matches(name: str) -> bool:
            return not search_query or search_query in name.lower()

        specs = []
        theme_sig = theme.sidebar.row_background  # ikut berubah kalau tema diganti saat berjalan

        for bid, binfo in self.active_broadcasts.items():
            if not matches(binfo["name"]):
                continue
            subtitle = f"{len(binfo['members'])} Member"
            specs.append((
                bid,
                ("bc", binfo["name"], subtitle, theme_sig),
                lambda bid=bid, name=binfo["name"], subtitle=subtitle: self._make_sidebar_row(
                    icon="📢", title=name, subtitle=subtitle,
                    on_click=lambda bid=bid: self._open_chat_with(bid, is_broadcast=True),
                    on_remove=lambda bid=bid: self._remove_broadcast(bid),
                ),
            ))

        group_pm = self.profile.get_group_pixmap(AVATAR_SIZE)    # supportfile/grub_profile.png
        for gid, ginfo in self.active_groups.items():
            if not matches(ginfo["name"]):
                continue
            subtitle = f"{len(ginfo['members'])} Member"
            has_unread = gid in self.unread_peers
            specs.append((
                gid,
                ("grp", ginfo["name"], subtitle, theme_sig, group_pm is not None, has_unread),
                lambda gid=gid, name=ginfo["name"], subtitle=subtitle, has_unread=has_unread: self._make_sidebar_row(
                    icon=None if group_pm is not None else "👥", pixmap=group_pm,
                    title=name, subtitle=subtitle, show_unread=has_unread,
                    on_click=lambda gid=gid: self._open_chat_with(gid, is_group=True),
                    on_remove=lambda gid=gid: self._leave_group(gid),
                ),
            ))

        peers = self.net.get_peers()
        visible_peers = {pid: info for pid, info in peers.items() if matches(info.get("username", ""))}

        if not visible_peers and not specs:
            text = "No peers yet..." if not search_query else "No results found."

            def build_empty(text=text):
                lbl = QLabel(text)
                lbl.setStyleSheet(f"color: {theme.text.secondary}; padding: 10px;")
                return lbl

            specs.append((_KEY_EMPTY, ("empty", text, theme_sig), build_empty))
            return specs

        # Daftar peer tidak bergerak saat status online/offline berubah. Urutan mengikuti
        # riwayat chat terbaru (tersimpan di cache sementara); peer baru ditambahkan di bawah.
        order = self._peer_order_list()
        rank = {pid: idx for idx, pid in enumerate(order)}
        new_peers = [
            (pid, info) for pid, info in visible_peers.items() if pid not in rank
        ]
        if new_peers:
            new_peers.sort(key=lambda kv: (str(kv[1].get("username", "")).lower(), kv[0]))
            for pid, _info in new_peers:
                rank[pid] = len(order)
                order.append(pid)
            if len(order) > PEER_ORDER_MAX:
                del order[PEER_ORDER_MAX:]
            self._save_peer_order()

        sorted_peers = sorted(visible_peers.items(), key=lambda kv: rank.get(kv[0], len(order)))

        for pid, info in sorted_peers:
            status = info.get("status") or "unknown"
            title = info.get("username", pid)
            subtitle = info.get("ip", "")
            unread = pid in self.unread_peers
            vpn = bool(info.get("is_vpn"))      # ditentukan jaringan (PeerRegistry.view); UI hanya membaca
            pixmap = self.profile.get_pixmap(pid)
            # cacheKey() berubah kalau pixmap benar-benar diganti, sehingga
            # foto baru otomatis memicu pembuatan ulang baris itu saja.
            pm_key = pixmap.cacheKey() if pixmap is not None else None
            specs.append((
                pid,
                ("peer", title, subtitle, status, unread, pm_key, theme_sig, vpn),
                lambda pid=pid, pixmap=pixmap, title=title, subtitle=subtitle,
                       status=status, unread=unread, vpn=vpn: self._make_sidebar_row(
                    pixmap=pixmap, title=title, subtitle=subtitle,
                    on_click=lambda pid=pid: self._open_chat_with(pid, is_group=False),
                    status=status, show_unread=unread, vpn=vpn,
                    on_context=lambda pos, pid=pid: self._show_peer_menu(pid, pos),
                ),
            ))

        return specs

    def _rebuild_peer_list(self):
        """Sinkronkan layout dengan data terbaru: pakai ulang, buat, buang, urutkan."""
        rows = self.__dict__.setdefault("_sidebar_rows", {})  # key -> (signature, widget)
        layout = self.peer_list_layout

        container = layout.parentWidget()
        if container is not None:
            container.setUpdatesEnabled(False)  # satu repaint di akhir, bukan per widget
        try:
            specs = self._collect_peer_list_specs()

            new_rows = {}
            for key, sig, build in specs:
                entry = rows.get(key)
                if entry is not None and entry[0] == sig:
                    new_rows[key] = entry
                    continue
                if entry is not None:
                    self._discard_sidebar_row(entry[1])
                new_rows[key] = (sig, build())

            for key, entry in rows.items():
                if key not in new_rows:
                    self._discard_sidebar_row(entry[1])

            # Susun ulang hanya kalau urutan memang berbeda (item terakhir = stretch).
            desired_widgets = [new_rows[key][1] for key, _, _ in specs]
            current_widgets = [layout.itemAt(i).widget() for i in range(layout.count() - 1)]
            if current_widgets != desired_widgets:
                for w in desired_widgets:
                    layout.removeWidget(w)
                for index, w in enumerate(desired_widgets):
                    layout.insertWidget(index, w)

            rows.clear()
            rows.update(new_rows)

            # peer_rows hanya berisi baris peer/grup/broadcast kustom (seperti sebelumnya).
            self.peer_rows.clear()
            for key, (_, widget) in new_rows.items():
                if key != _KEY_EMPTY:
                    self.peer_rows[key] = widget
            self._sync_active_sidebar_row()
        finally:
            if container is not None:
                container.setUpdatesEnabled(True)
                container.update()

    def _sync_peer_dot(self, peer_id: str, status: str):
        """Pastikan indikator titik online/offline di sidebar langsung sinkron dengan status terbaru."""
        status = status or "unknown"
        rows = self.__dict__.get("_sidebar_rows") or {}
        entry = rows.get(peer_id)
        if entry is None:
            return
        sig, widget = entry
        if len(sig) >= 4 and sig[0] == "peer" and sig[3] != status:
            self._refresh_peer_list(immediate=True)
            return
        dot = getattr(widget, "_status_dot", None)
        if dot is not None:
            new_color = self._status_color(status)
            if getattr(widget, "_dot_color", None) != new_color:
                widget._dot_color = new_color
                is_active = bool(widget.property("active"))
                border_bg = theme.sidebar.row_active if is_active else theme.sidebar.row_background
                dot.setStyleSheet(
                    f"background-color: {new_color}; border-radius: 5px; border: 2px solid {border_bg};"
                )
                dot.update()

    def _sync_active_sidebar_row(self):
        active_id = getattr(self, "active_peer_id", None)
        for key, widget in self.peer_rows.items():
            is_active = (key == active_id)
            if bool(widget.property("active")) != is_active:
                widget.setProperty("active", is_active)
                widget.style().unpolish(widget)
                widget.style().polish(widget)
                widget.update()
                dot = getattr(widget, "_status_dot", None)
                dot_color = getattr(widget, "_dot_color", None)
                if dot is not None and dot_color:
                    border_bg = theme.sidebar.row_active if is_active else theme.sidebar.row_background
                    dot.setStyleSheet(
                        f"background-color: {dot_color}; border-radius: 5px; border: 2px solid {border_bg};"
                    )

    @staticmethod
    def _status_color(status: str) -> str:
        """Warna titik/teks status. "unknown" (belum dikonfirmasi) abu-abu, beda dari offline."""
        if status == "online":
            return theme.status.online
        if status == "offline":
            return theme.status.offline
        return theme.text.secondary

    def _make_sidebar_row(self, title, subtitle, on_click, icon=None, pixmap=None,
                           on_remove=None, status=None, show_unread=False, on_context=None,
                           vpn=False) -> QWidget:
        row = _SidebarRow(on_click, on_context=on_context)
        row.setFixedHeight(52)
        row.setCursor(Qt.CursorShape.PointingHandCursor)

        layout = QHBoxLayout(row)
        layout.setContentsMargins(10, 6, 10, 6)
        layout.setSpacing(8)

        avatar_wrap = QWidget()
        avatar_wrap.setFixedSize(AVATAR_SIZE, AVATAR_SIZE)
        avatar_wrap.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        avatar_wrap.setStyleSheet("background: transparent;")
        if icon:
            icon_label = QLabel(icon, avatar_wrap)
            icon_label.setFont(qfont("Regular", 16))
            icon_label.setGeometry(0, 0, AVATAR_SIZE, AVATAR_SIZE)
            icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        elif pixmap is not None:
            img_label = QLabel(avatar_wrap)
            img_label.setPixmap(pixmap)
            img_label.setGeometry(0, 0, AVATAR_SIZE, AVATAR_SIZE)

        dot = None
        if status is not None:
            dot_color = self._status_color(status)
            dot = QLabel(avatar_wrap)
            dot.setFixedSize(10, 10)
            dot.setStyleSheet(f"background-color: {dot_color}; border-radius: 5px; border: 2px solid {theme.sidebar.row_background};")
            dot.move(AVATAR_SIZE - 10, AVATAR_SIZE - 10)

        layout.addWidget(avatar_wrap)

        text_layout = QVBoxLayout()
        text_layout.setSpacing(0)
        name_lbl = plain_label(title)
        name_lbl.setFont(qfont("SemiBold", 10))
        sub_lbl = plain_label(subtitle)
        sub_lbl.setFont(qfont("Regular", 8))
        sub_lbl.setStyleSheet(f"color: {theme.text.muted};")
        if vpn:
            name_row = QHBoxLayout()           # nama + badge VPN di sampingnya
            name_row.setContentsMargins(0, 0, 0, 0)
            name_row.setSpacing(5)
            name_row.addWidget(name_lbl)
            name_row.addWidget(make_vpn_badge(), 0, Qt.AlignmentFlag.AlignVCenter)
            name_row.addStretch(1)
            text_layout.addLayout(name_row)
        else:
            text_layout.addWidget(name_lbl)
        text_layout.addWidget(sub_lbl)
        layout.addLayout(text_layout, stretch=1)

        if show_unread:
            unread_dot = QLabel("●")
            unread_dot.setStyleSheet(f"color: {theme.status.unread};")
            layout.addWidget(unread_dot)

        if on_remove:
            btn_remove = QPushButton()
            btn_remove.setFixedSize(28, 28)
            btn_remove.setCursor(Qt.CursorShape.PointingHandCursor)
            close_ic = icons.icon("close", 13, tint=theme.text.primary)
            if close_ic is not None:
                btn_remove.setIcon(close_ic)
                btn_remove.setIconSize(QSize(13, 13))
            else:
                btn_remove.setText("✕")
            btn_remove.setStyleSheet(
                f"QPushButton {{ color: {theme.text.primary}; background: transparent; border: none; font-weight: bold; padding: 0; }}"
                f"QPushButton:hover {{ background-color: {theme.sidebar.remove_hover}; border-radius: 14px; }}"
            )
            # clicked mengirim argumen "checked" (bool); jangan sampai menimpa default lambda pemanggil
            btn_remove.clicked.connect(lambda _checked=False, cb=on_remove: cb())
            layout.addWidget(btn_remove)

        row.setObjectName("sidebarRow")
        row.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        row.setProperty("active", False)
        row.setProperty("pressed", False)
        row._status_dot = dot
        row._dot_color = dot_color if status is not None else None
        row.setStyleSheet(f"""
            QWidget#sidebarRow {{ background-color: {theme.sidebar.row_background}; }}
            QWidget#sidebarRow:hover {{ background-color: {theme.sidebar.row_hover}; }}
            QWidget#sidebarRow[active="true"] {{ background-color: {theme.sidebar.row_active}; }}
            QWidget#sidebarRow[pressed="true"] {{ background-color: {theme.sidebar.row_pressed}; }}
        """)
        for child in row.findChildren(QLabel):
            if child is dot:
                continue   # titik status memakai background-color sendiri; jangan ditimpa transparan
            child.setStyleSheet(child.styleSheet() + " background: transparent;")

        return row
