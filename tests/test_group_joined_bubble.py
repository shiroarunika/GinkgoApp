import atexit
import os
import shutil
import sys
import tempfile
import threading
import unittest

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SRC_DIR = os.path.join(_REPO_ROOT, "src")
if _SRC_DIR not in sys.path:
    sys.path.insert(0, _SRC_DIR)

if not os.environ.get("GINKGO_DATA_DIR"):
    _TEST_DATA_DIR = tempfile.mkdtemp(prefix="ginkgo_group_join_test_")
    os.environ["GINKGO_DATA_DIR"] = _TEST_DATA_DIR
    atexit.register(shutil.rmtree, _TEST_DATA_DIR, True)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from data import fixed_groups, userdata  # noqa: E402
from ui.chat.bubble import ChatBubble  # noqa: E402
from ui.chat.group_store import GroupStore  # noqa: E402
from ui.chat.history import HistoryManager  # noqa: E402
from ui.chat.mixins.net_events import NetEventsMixin  # noqa: E402
from ui.chat.mixins.sidebar import SidebarMixin  # noqa: E402

_APP = QApplication.instance() or QApplication([])


class _FakeNet:
    def __init__(self, my_id: str, peers: dict):
        self.my_id = my_id
        self._peers = peers
        self.groups = type("G", (), {"verify_heartbeat": staticmethod(lambda *_a: True)})()

    def get_peers(self) -> dict:
        return self._peers

    def sign_group_heartbeat(self, _gid: str):
        return (123456.0, "sig_test")

    def send_group_invite(self, *_a, **_kw):
        pass

    def send_group_update(self, *_a, **_kw):
        pass

    def send_group_kick(self, *_a, **_kw):
        pass

    def check_groups_now(self, *_a, **_kw):
        pass


class _GroupHostHarness(SidebarMixin, NetEventsMixin):
    def __init__(self, history_dir: str, my_id: str, peers: dict):
        self.username = "Creator"
        self.net = _FakeNet(my_id, peers)
        self.history = HistoryManager(base_dir=history_dir)
        self._group_store = GroupStore()
        self._groups_lock = threading.RLock()
        self.active_groups = self._group_store.groups
        self.active_peer_id = None
        self.chat_header_status = QLabel()
        self.bubble_by_msg_id = {}
        self.unread_peers = set()

    def close(self):
        self.history.stop()

    def _peer_name(self, peer_id: str) -> str:
        return self.net.get_peers().get(peer_id, {}).get("username", peer_id)

    def _save_fixed_groups(self):
        self._group_store.save_fixed()

    def _refresh_peer_list(self, immediate: bool = False):
        pass

    def _open_chat_with(self, target_id: str, **_kw):
        self.active_peer_id = target_id

    def _clear_staged_for_target(self, _target_id: str):
        pass

    def _deactivate_chat(self):
        self.active_peer_id = None

    def _refresh_poll_availability(self, _peer_id: str):
        pass

    def _update_private_header_status(self, _peer_id: str):
        pass

    def _append_message(self, target_id: str, sender: str, msg_type: str, content: str,
                        is_me: bool = False, force_sender_id: str = None, msg_id: str = None,
                        reply_to: dict = None, track_status: bool = True, extra: dict = None):
        msg_data = {
            "timestamp": "12:00",
            "epoch": 1700000000.0,
            "sender": sender,
            "type": msg_type,
            "content": content,
            "is_me": is_me,
            "force_id": force_sender_id if force_sender_id else target_id,
            "msg_id": msg_id,
            "status": None,
            "reply_to": reply_to,
        }
        if extra:
            msg_data.update(extra)
        self.history.append(target_id, msg_data)
        if self.active_peer_id == target_id:
            bubble = ChatBubble(msg_data, True, None, target_id, 420)
            if msg_id:
                self.bubble_by_msg_id[msg_id] = bubble
        return msg_data


class GroupJoinedBubbleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="ginkgo_grp_join_")
        self._orig_fixed_file = userdata.FIXED_GROUPS_FILE
        userdata.FIXED_GROUPS_FILE = os.path.join(self._tmp, "fixed_groups.json")

    def tearDown(self):
        userdata.FIXED_GROUPS_FILE = self._orig_fixed_file
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_shorten_long_names(self):
        self.assertEqual(SidebarMixin._shorten_joined_name("Username"), "Username")
        self.assertEqual(SidebarMixin._shorten_joined_name("xxxx"), "xxxx")
        self.assertEqual(
            SidebarMixin._shorten_joined_name("Shiro Arunika Armadhani Putri"),
            "Shiro Arunika AP",
        )
        short_two = SidebarMixin._shorten_joined_name("Shiro Arunikaamardaniputri")
        self.assertLessEqual(len(short_two), 16)
        self.assertTrue(short_two.startswith("Shiro Aru"))
        self.assertTrue(short_two.endswith("...tri"))

    def test_creator_single_joined_bubble_updates_in_place(self):
        peers = {
            "peer_alice": {"username": "Shiro Arunika Armadhani Putri", "status": "online", "ip": "192.168.1.11"},
            "peer_bob": {"username": "xxxx", "status": "online", "ip": "192.168.1.12"},
            "peer_cara": {"username": "Shiro Arunikaamardaniputri", "status": "online", "ip": "192.168.1.13"},
        }
        host = _GroupHostHarness(os.path.join(self._tmp, "history"), "peer_me", peers)
        try:
            host._create_group("Dev Team", ["peer_alice", "peer_bob"], group_type="fixed")
            gid = host.active_peer_id
            self.assertIsNotNone(gid)
            ginfo = host.active_groups[gid]
            msg_id = host._joined_system_msg_id(gid)

            # Immediately on creation, all invited members are shown as Pending with aligned colons.
            self.assertEqual(ginfo["absent"], {"peer_alice", "peer_bob"})
            msgs = host.history.messages(gid)
            self.assertEqual(len(msgs), 1)
            self.assertEqual(msgs[0]["msg_id"], msg_id)
            self.assertEqual(msgs[0]["sender"], "System")
            self.assertEqual(
                msgs[0]["joined_rows"],
                [
                    {"name": "Shiro Arunika AP", "status": "Pending"},
                    {"name": "xxxx", "status": "Pending"},
                ],
            )
            lines = msgs[0]["content"].splitlines()
            self.assertEqual(len({line.index(":") for line in lines}), 1)

            first_bubble = host.bubble_by_msg_id[msg_id]
            self.assertIsNone(first_bubble._react_btn)
            self.assertIn("<table", first_bubble._text_lbl.text())
            self.assertIn("Shiro Arunika AP", first_bubble._text_lbl.text())
            self.assertIn("Pending", first_bubble._text_lbl.text())

            # First peer joins -> exact same bubble updates in-place to Joined while other remains Pending.
            host._handle_group_presence({"group_id": gid, "id": "peer_alice", "present": True})
            msgs = host.history.messages(gid)
            self.assertEqual(len(msgs), 1)
            self.assertIs(host.bubble_by_msg_id[msg_id], first_bubble)
            self.assertEqual(
                msgs[0]["joined_rows"],
                [
                    {"name": "Shiro Arunika AP", "status": "Joined"},
                    {"name": "xxxx", "status": "Pending"},
                ],
            )
            self.assertIn("Joined", first_bubble._text_lbl.text())
            self.assertIn("Pending", first_bubble._text_lbl.text())

            # Second peer joins -> both Joined in the same bubble.
            host._handle_group_presence({"group_id": gid, "id": "peer_bob", "present": True})
            self.assertEqual(len(host.history.messages(gid)), 1)
            self.assertEqual(
                host.history.find_message(gid, msg_id)["joined_rows"],
                [
                    {"name": "Shiro Arunika AP", "status": "Joined"},
                    {"name": "xxxx", "status": "Joined"},
                ],
            )

            # Temporary offline presence change does not revert Joined back to Pending.
            host._handle_group_presence({"group_id": gid, "id": "peer_alice", "present": False})
            self.assertEqual(
                host.history.find_message(gid, msg_id)["joined_rows"][0]["status"],
                "Joined",
            )

            # Username update in peer discovery updates the bubble live.
            peers["peer_bob"]["username"] = "BBBBB"
            host._handle_peer_found("peer_bob", {"status": "online"})
            self.assertEqual(
                host.history.find_message(gid, msg_id)["joined_rows"][1],
                {"name": "BBBBB", "status": "Joined"},
            )

            # Creator adds Cara -> Cara appears immediately as Pending, then flips to Joined.
            host._add_people(gid, ["peer_cara"])
            self.assertIn("peer_cara", ginfo["absent"])
            cara_short = SidebarMixin._shorten_joined_name("Shiro Arunikaamardaniputri")
            self.assertEqual(
                host.history.find_message(gid, msg_id)["joined_rows"][2],
                {"name": cara_short, "status": "Pending"},
            )
            host._handle_group_presence({"group_id": gid, "id": "peer_cara", "present": True})
            self.assertEqual(
                host.history.find_message(gid, msg_id)["joined_rows"][2],
                {"name": cara_short, "status": "Joined"},
            )

            # Fixed group persistence saves joined list.
            loaded_fixed = fixed_groups.load_fixed_groups()
            self.assertEqual(loaded_fixed[gid]["joined"], ["peer_alice", "peer_bob", "peer_cara"])

            # Leaving removes member from the status list in-place.
            host._handle_group_leave({"group_id": gid, "id": "peer_bob"})
            self.assertEqual(
                host.history.find_message(gid, msg_id)["joined_rows"],
                [
                    {"name": "Shiro Arunika AP", "status": "Joined"},
                    {"name": cara_short, "status": "Joined"},
                ],
            )
        finally:
            host.close()

    def test_non_creator_does_not_create_creator_joined_bubble(self):
        peers = {
            "peer_admin": {"username": "Admin", "status": "online", "ip": "192.168.1.10"},
            "peer_bob": {"username": "Bob", "status": "online", "ip": "192.168.1.12"},
        }
        host = _GroupHostHarness(os.path.join(self._tmp, "history_member"), "peer_me", peers)
        try:
            gid = "GROUP-ABCDEF"
            host._join_group(
                gid, "Project", ["peer_admin", "peer_me", "peer_bob"],
                sender_id="peer_admin", group_type="fixed", admin_id="peer_admin",
            )
            host._handle_group_presence({"group_id": gid, "id": "peer_bob", "present": True})
            msg_id = host._joined_system_msg_id(gid)
            self.assertIsNone(host.history.find_message(gid, msg_id))
        finally:
            host.close()


if __name__ == "__main__":
    unittest.main()
