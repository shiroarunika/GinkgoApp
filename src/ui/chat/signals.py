"""Signal bridge: satu-satunya cara aman background thread menyentuh UI."""
from PySide6.QtCore import QObject, Signal


class ChatSignals(QObject):
    file_send_done = Signal(str, str, bool, str)         # target_id, filepath, ok, transfer_id
    caption_ready = Signal(str, str, bool)               # target_id, job_id, ada gambar yang terkirim?
    file_request_received = Signal(str, str)             # peer_id, transfer_id: penerima minta file dikirim ulang
    file_progress = Signal(object)                       # event progres transfer dari networking
    peer_found = Signal(str, dict)
    peer_left = Signal(str)
    message_received = Signal(str, str, str, object, bool)  # sender_id, text, msg_id, reply_to, urgent
    call_event = Signal(dict)                         # telepon suara (networking/calls.py): incoming / state / ended
    file_received = Signal(str, str)                    # sender_id, filepath
    pp_received = Signal(str, str)                       # sender_id, filepath
    message_status_changed = Signal(str, str)            # msg_id, status
    file_offer_received = Signal(str, dict)              # sender_id, packet
    group_invite_received = Signal(dict)
    group_message_received = Signal(dict)
    group_file_received = Signal(str, str, str)          # sender_id, group_id, filepath
    group_leave_received = Signal(dict)
    group_kick_received = Signal(dict)
    group_poll_received = Signal(dict)
    reaction_received = Signal(dict)
    group_invite_request_received = Signal(dict)
    group_presence_changed = Signal(dict)                # {"group_id","id","present"}
    group_members_received = Signal(dict)                # {"group_id","id","members_ids","explicit"}
    network_lost = Signal()                              # IP lokal hilang/berubah: semua grup dihapus
    group_check_done = Signal(object)                    # hasil cek online anggota sebelum grup dibuat
    typing_changed = Signal(str, bool)                   # peer_id, sedang mengetik?
    startup_warning = Signal(str)
    data_warning = Signal(str)                           # masalah baca/tulis data lokal (histori dll.)
    security_event = Signal(str, str, str)               # kind, peer_id, username
    secrecy_verify_done = Signal(str, bool)              # peer_id, ok
    toast_clicked = Signal(str)                          # target_id: toast pesan diklik (dari thread Windows)
