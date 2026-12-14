"""Pemicu popup ID/IP berubah untuk uji tampilan, TANPA jaringan.

Jalankan dari folder proyek:   python scripts/trigger_verify_popup.py

Halaman chat, popup, dan tombol Verify adalah kode asli aplikasi; hanya LANMessenger yang diganti
tiruan. Tidak ada socket yang dibuka, dan data disimpan di folder sementara (data aslimu aman).
"""
import atexit
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest import mock

# HARUS sebelum modul proyek diimpor.
DATA_DIR = tempfile.mkdtemp(prefix="ginkgo-popup-")
os.environ["GINKGO_DATA_DIR"] = DATA_DIR
atexit.register(shutil.rmtree, DATA_DIR, ignore_errors=True)

HERE = Path(__file__).resolve().parent
SRC = next((p / "src" for p in (HERE, *HERE.parents) if (p / "src" / "ui").is_dir()), None)
if SRC is None:
    sys.exit("Folder src/ tidak ditemukan. Taruh file ini di dalam folder proyek Ginkgo.")
sys.path.insert(0, str(SRC))

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QCheckBox, QHBoxLayout, QPushButton, QVBoxLayout, QWidget

app = QApplication(sys.argv)

import ui.pages.lan_chat as lan_chat
from ui.chat.mixins import chat_view

PEER = "PEER-TEST"
OLD_KEY = "A1B2 C3D4 E5F6 0718 293A 4B5C 6D7E 8F90"
NEW_KEY = "9F8E 7D6C 5B4A 3928 1706 F5E4 D3C2 B1A0"
OLD_IP, NEW_IP = "192.168.1.10", "192.168.1.77"


class FakePeer:
    """Status satu peer tiruan; meniru jawaban LANMessenger."""

    def __init__(self):
        self.old_online = False
        self.reset()

    def reset(self):
        self.pending_key = self.pending_ip = ""
        self.key, self.ip = OLD_KEY, OLD_IP
        self.blocked = False
        self.key_state = "trusted"

    def peers(self):
        return {PEER: {"username": "Budi (uji)", "ip": self.ip, "blocked": self.blocked,
                       "status": "online" if self.old_online else "offline",
                       "key_state": self.key_state}}

    def key_info(self, peer_id):
        if peer_id != PEER:
            return None
        return {"username": "Budi (uji)", "state": self.key_state, "blocked": self.blocked,
                "fingerprint": self.key, "pending_fingerprint": self.pending_key,
                "online": self.old_online, "ip": self.ip, "pending_ip": self.pending_ip}

    def trust_key(self, peer_id, fingerprint):
        self.key, self.pending_key = fingerprint, ""
        print("[uji] kunci baru dipercaya")
        return True

    def trust_ip(self, peer_id, ip):
        self.ip, self.pending_ip = ip, ""
        print("[uji] IP baru diterima")
        return True

    def block(self, peer_id):
        self.blocked, self.pending_key, self.pending_ip = True, "", ""
        print("[uji] peer diblokir")
        return True


peer = FakePeer()
net = mock.MagicMock()
net.my_id = "ME-TEST"
net.start.return_value = []
net.is_checking.return_value = False
net.get_peers.side_effect = peer.peers
net.get_key_info.side_effect = peer.key_info
net.trust_new_key.side_effect = peer.trust_key
net.trust_new_ip.side_effect = peer.trust_ip
net.block_peer.side_effect = peer.block

with mock.patch.object(lan_chat, "LANMessenger", return_value=net):
    chat = lan_chat.LanChatUI("Penguji")


def trigger(key=False, ip=False):
    peer.reset()
    peer.pending_key = NEW_KEY if key else ""
    peer.pending_ip = NEW_IP if ip else ""
    chat._open_chat_with(PEER)
    # Sama seperti kejadian asli: satu event per jenis perubahan.
    if key:
        chat._handle_security_event("key_changed", PEER, "Budi (uji)")
    if ip and peer.pending_ip:
        chat._handle_security_event("ip_changed", PEER, "Budi (uji)")


def trigger_unverified():
    peer.reset()
    peer.key_state = "unverified"
    with mock.patch.object(chat_view, "require_signed_discovery", return_value=True):
        chat._open_chat_with(PEER)          # membuka chat menjadwalkan popup
        QApplication.processEvents()


window = QWidget()
window.setWindowTitle("Uji popup Verify (tanpa jaringan)")
window.setStyleSheet(chat.styleSheet())
root = QVBoxLayout(window)
root.setContentsMargins(0, 0, 0, 0)
bar = QHBoxLayout()
bar.setContentsMargins(8, 8, 8, 0)
for text, action in (("ID key berubah", lambda: trigger(key=True)),
                     ("IP berubah", lambda: trigger(ip=True)),
                     ("Keduanya", lambda: trigger(key=True, ip=True)),
                     ("Belum verified", trigger_unverified)):
    button = QPushButton(text)
    button.clicked.connect(lambda _=False, a=action: a())
    bar.addWidget(button)
online = QCheckBox("Identitas lama masih online")
online.toggled.connect(lambda state: setattr(peer, "old_online", state))
bar.addWidget(online)
bar.addStretch(1)
root.addLayout(bar)
root.addWidget(chat, 1)
window.resize(1000, 700)
window.show()

code = app.exec()
chat.history.stop()
sys.exit(code)
