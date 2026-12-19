"""GroupStore: penyimpanan thread-safe untuk state grup aktif (tetap & sementara).

Memisahkan state & disiplin lock grup dari QWidget LanChatUI sehingga thread jaringan
(`group_lookup`, `group_snapshot`) tidak lagi memanggil balik widget UI secara langsung.
"""
import threading

from data.fixed_groups import expired_group_ids, save_fixed_groups


class GroupStore:
    def __init__(self, initial_fixed: dict | None = None):
        self.lock = threading.RLock()
        self.groups: dict[str, dict] = {}
        if initial_fixed:
            for gid, entry in initial_fixed.items():
                entry["absent"] = set(entry.get("members") or ())
                entry["left"] = set()
                self.groups[gid] = entry

    def init_absent_for_self(self, my_id: str):
        with self.lock:
            for g in self.groups.values():
                g["absent"] = {m for m in (g.get("members") or ()) if m != my_id}

    def lookup(self, group_id: str):
        """Dipasang ke net.group_lookup (dipanggil dari thread jaringan): return salinan aman."""
        with self.lock:
            info = self.groups.get(group_id)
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

    def snapshot(self) -> dict:
        """Dipasang ke net.group_snapshot (dipanggil dari thread jaringan): {group_id: [anggota]}."""
        with self.lock:
            return {gid: list(info.get("members", [])) for gid, info in self.groups.items()}

    def save_fixed(self):
        with self.lock:
            snap = {
                gid: {
                    **info,
                    "members": list(info.get("members") or ()),
                    "settings": dict(info.get("settings") or {}),
                }
                for gid, info in self.groups.items()
            }
        save_fixed_groups(snap)

    def expired_ids(self, my_id: str) -> list[str]:
        with self.lock:
            return list(expired_group_ids(self.groups, my_id))

    def pop(self, group_id: str):
        with self.lock:
            return self.groups.pop(group_id, None)

    def temporary_ids(self) -> list[str]:
        with self.lock:
            return [gid for gid, info in self.groups.items() if info.get("group_type") != "fixed"]

    def has_member(self, peer_id: str) -> bool:
        with self.lock:
            return any(peer_id in (info.get("members") or ()) for info in self.groups.values())
