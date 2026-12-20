# Ginkgo App — Technical Architecture & Specification

> **Version:** `v0.1.48-Beta` | **Target Platform:** Windows | **Status:** Implementation-backed reference (no independent third-party security audit yet)

This document provides a technical overview of **Ginkgo App**'s networking protocol, cryptographic model, local storage lifecycle, backup/restore mechanics, and codebase structure.

---

## 1. Network Protocol & Traffic Architecture

All bandwidth figures below use binary units (**1 KiB = 1,024 bytes**) and represent application-layer payload sizes per direction unless noted otherwise.

### 1.1 Ports & Transports

| Protocol / Port | Purpose | Notes |
| --- | --- | --- |
| **UDP 55201** | LAN discovery (`hello`, `ack`, `bye`), direct/VPN invites, setup firewall probes | Configurable in `Settings → Network` (range `49152–65535`). |
| **TCP 55202** | Control plane: messaging, presence, groups, reactions, polls, EPK exchange, file/call signaling | New TCP connection per target; ACKs/pongs use reverse connections. |
| **TCP 55203** | Data plane: file, folder, image, profile photo, and voice note streams | Streamed after `file_accept` approval. |
| **Dynamic UDP** | Call connectivity probes and voice call audio | OS-assigned ephemeral local ports on both ends. |
| **Dynamic TCP** | Screen sharing video & system audio streams | Sender binds a dynamic port; receiver connects to pull frames. |

### 1.2 Framing & Overhead Formulas

- **UDP Overhead:** Add 28 bytes per IPv4 datagram (IP + UDP headers) before Ethernet/VPN overhead.
- **TCP Control Plane:**
  - **With Forward Secrecy (FS):** `len(json.dumps(payload).encode("utf-8")) + 60 bytes` (4B length + 12B nonce + 8B timestamp + 16B Poly1305 tag + 20B FS header).
  - **Without FS:** `len(...) + 40 bytes`.
- **TCP File Stream (Port 55203):**
  - `36 + H + 20 + S + 20 * ceil(S / 65536)` bytes with FS (prefix drops from 36B to 16B without FS), where `H` is JSON header length and `S` is file size. Each 64 KiB chunk adds 4B length + 16B tag.
- **Screen Share Frame:** Media payload + **38 bytes** (4B length + 18B header + 16B tag).

### 1.3 Discovery, Presence & Messaging Lifecycles

- **LAN Discovery (UDP 55201):**
  - No continuous periodic broadcast loop when idle. Local IP/interface changes are polled locally every **3s**.
  - Triggered on startup, manual refresh, username/avatar change, network recovery, or restore from tray (min 10s cooldown).
  - Sends 2 rounds (at `t = 0s` and `t = 2s`). Total datagrams per full announcement: `2 * (B + V)`, where `B` = unique subnet + global (`255.255.255.255`) broadcast targets, and `V` = eligible online/non-blocked VPN peers.
  - Incoming valid `hello` triggers a unicast `ack` (~426B) after a random **0–0.3s** jitter (coalesced per IP).
- **Direct Presence (TCP 55202):**
  - Opening a private chat sends an immediate `ping` (163B) expecting `pong` (163B).
  - **Adaptive interval:** 10s after status change → 12.5s after 1 unchanged check → **15s** steady-state (~0.64 KiB/min). Any incoming peer activity resets the timer.
  - **Failure detection:** 2.5s timeout → 1s pause → 1 retry (~6s total before marking offline). Paused when minimized/in tray.
  - **Emergency Mode (`ip_reply_presence`):** Off by default. Pings all known non-blocked peers with valid IPs (max 16 concurrent) every **15s** even in tray. Two consecutive failed rounds mark a peer offline.
- **Messaging & Retries:**
  - Max text length: **32,768 characters**.
  - **Typing indicators:** `typing` start (138B) throttled to ≥3s; `typing` stop (137B) sent after 4s idle (receiver auto-clears after 6s).
  - **Delivery:** Waits **8s** for `message_ack` (171B), max **2 attempts** per recipient. Late ACKs remain valid for **120s**. Failed group/broadcast IPs are skipped for **15s**.
- **Groups & Polls:**
  - `group_check` size: `~199 + 36 * N` bytes per target (`N` = member count); `group_ack`: `~215 + 36 * N` bytes.
  - Intervals: **20–30s** (random) while active (60s activity window), **50s** when idle. Paused when unfocused/minimized.
  - **Polls:** Available in Fixed Groups; requires the group admin to be online to process `create`/`vote` and broadcast `state` (5s client rollback timeout).

### 1.4 Voice Calls & Screen Sharing

- **Call Setup:** TCP signaling (`call_invite`, `call_accept`, `call_reject`, `call_end`, 30s caller / 35s callee ring timeout). Upon accept, both sides run a 1s bidirectional UDP probe (50 datagrams × 669B = 32.67 KiB) and exchange TCP `call_report`.
- **Voice Audio (UDP):** PCM16 mono 16 kHz, 50 packets/sec. Frame = 640B audio + 13B header + 16B tag = **669B** (**32.67 KiB/s** or ~1.96 MiB/min per direction). Muting still sends silence frames. Calls drop after **8s** without media.
- **Screen Sharing (Dynamic TCP):**
  - **Smooth (720p @ 30fps):** ~2,500 kbps target (~305.18 KiB/s video).
  - **Sharp (1080p @ 20fps):** ~4,000 kbps target (~488.28 KiB/s video).
  - **Low bandwidth (720p @ 15fps):** ~1,200 kbps target (~146.48 KiB/s video).
  - **Optional System Audio:** 20ms PCM chunks. Smooth/Sharp use 48 kHz stereo (**189.36 KiB/s**); Low bandwidth uses 24 kHz mono (**48.73 KiB/s**).

---

## 2. Cryptography & Security Model

### 2.1 Identity & Trust (TOFU)

- **Keys:** Generated on first run and stored in `secrets.dat` (vault-encrypted):
  - **UUID** (32-char device/user ID)
  - **Ed25519** keypair (identity & signing)
  - **Static X25519** keypair (key agreement)
- **Trust On First Use (TOFU):** First-seen peer keys over LAN are automatically recorded. Manual out-of-band verification compares **32-hex-digit Ed25519 fingerprints** (`Settings → Privacy → Verify`).
- **Expected Fingerprints:** Invite tokens and group updates can pin expected fingerprints (24-hour default TTL). Conflicts with trusted keys abort token connections.
- **Clock Skew Tolerance:** **60s** for signed UDP discovery and TCP EPK exchanges; **120s** for TCP messages.

### 2.2 Transport Encryption & Replay Protection

| Channel | Mechanism | Replay / Rotation Details |
| --- | --- | --- |
| **UDP Discovery** | Ed25519 signature + timestamp | Metadata (username, IP, UUID, public keys, photo version) is **cleartext** on LAN. |
| **TCP Messages & Control** | X25519 + HKDF → **ChaCha20-Poly1305** | 120s timestamp window + in-memory nonce cache. |
| **Ephemeral Keys (FS)** | Signed TCP EPK exchange (~340B) | Rotated every **1 hour** (120s grace period for previous key) or on network change. Checked every 3s. |
| **File Transfers** | Fresh per-stream salt + ChaCha20-Poly1305 | Separate AEAD framing for header and 64 KiB chunks; validated against `file_accept` state. |
| **Voice Calls** | Ephemeral per-call directional keys | Authenticated UDP packets with **128-packet sliding replay window**. |
| **Screen Share** | ChaCha20-Poly1305 | Session key derived from the active call session. |

### 2.3 Security Presets (`apply_setup_config`)

| Control | Low | Medium (Default) | High |
| --- | :---: | :---: | :---: |
| Warn on identity key change | No | Yes | Yes |
| Require Ed25519 signed discovery | No | Yes | Yes |
| Auto-accept safe files | Yes | Yes | No |
| Allow peer IP roaming | Yes | Yes | No |
| Send UDP broadcast announcements | Yes | Yes | No |
| Allow discovery via broadcast | Yes | Yes | No |
| Enforce Forward Secrecy (FS) | No | No | Yes |
| Confirm before opening UNC paths | No | No | Yes |

### 2.4 File & Link Sanitization

- **Folder Transfers:** Hard limits of **5,000 files**, **16 directory levels**, and **150-character** relative paths. Writes to `.part` temporary files before atomic rename to unique filenames.
- **Auto-Accept:** Governed by size limit (default 10 MB) and extension allowlist (does not inspect file magic/contents). Folders always require manual approval. Profile photos from known non-blocked peers auto-accept up to **1 MiB**.

---

## 3. Local Storage, Vault & Data Lifecycle

### 3.1 Paths & Overrides

- **App Data Root:** `%APPDATA%\GinkgoApp` (overridable via `GINKGO_DATA_DIR` env var before module load for testing/isolation).
- **Default Downloads:** Windows `Documents\GinkgoApp` (fallback: `<data_dir>/downloads/`). Custom path stored in `storage.json`.

### 3.2 Local Vault

- **Encryption:** Fernet symmetric encryption (`src/core/vault.py`).
- **Key Protection:** Master key stored in `vault.dat`, encrypted via **Windows DPAPI** (bound to the current Windows user account). *Note: Non-Windows dev environments store the key without DPAPI.*
- **Scope:** Protects data at rest only; does not provide in-app screen locking or isolation from other processes running under the same Windows user.

### 3.3 File Inventory

| Path | Contents | Vault | Exported |
| --- | --- | :---: | :---: |
| `vault.dat` | Local vault master key | DPAPI | No |
| `secrets.dat` | UUID, Ed25519 & X25519 private keys | Yes | Yes |
| `peers.json` | Contacts, IPs, public keys, trust/block state | Yes | Yes |
| `peer_prefs.json` | Private notes, per-peer notification/Quick Reply prefs | Yes | Yes |
| `fixed_groups.json` | Fixed groups, members, admins, settings, heartbeat | Yes | **No** |
| `history/<id>.json` | Per-target message history (text, reactions, polls, paths) | Yes | Yes |
| `thumbs/*.thm` | Cached image/video thumbnails (regenerable) | Yes | No |
| `config.conf` | App settings, theme, network, audio, privacy | No | Yes |
| `profile/`, `peer_photos/`, `clipboard/` | Avatars and pasted clipboard images | No | Yes |
| `voicenotes/` | Recorded & received WAV files (PCM16 mono 8 kHz) | No | **No** |
| `logs/ginkgo.log`, `faulthandler.log` | App logs (1 MiB rotation, 2 backups) & native crash logs (256 KiB) | No | No |
| `cache/`, `window_state.json`, `storage.json`, `ginkgo.lock` | UI state, peer order, download path, single-instance lock | No | No |

### 3.4 Write Coalescing, Caching & Retention

- **Atomic Writes:** Critical files write to temporary files before replacing the target. Corrupt files may be quarantined as `<name>.corrupt-<timestamp>`.
- **Write Debouncing:** Chat history coalesces writes over **0.3s**; `peers.json` debounces over **2s** (15s retry on read failure).
- **Thumbnail Cache:** 300-item in-memory LRU; **64 MiB** disk target checked every 50 writes.
- **Retention & Cleanup:**
  - **Chat Auto-Cleanup:** 7d, 30d, 365d, or Never (runs on startup, setting change, and hourly).
  - **Temporary Groups:** Purged on clean shutdown and startup (any `group-*` history not in `fixed_groups.json`).
  - **Fixed Groups:** Checked on startup and every 24h; expire on non-admin clients after **30 days** without an admin heartbeat.
  - **Stale Temps:** `.tmp` and `.part` files older than **24h** are purged on startup (including in the downloads folder).

---

## 4. Backup, Export & Restore Internals

- **Export Process (`src/data/data_transfer.py`):** Flushes pending history writes, decrypts vault-protected files, and packages `ROOT_FILES` (`config.conf`, `secrets.dat`, `peers.json`, `peer_prefs.json`) and `ROOT_DIRS` (`history/`, `profile/`, `peer_photos/`, `clipboard/`).
- **Formats:**
  - **`.ginkgobak` (Password-protected):** Min 8-char password → **scrypt** KDF → **ChaCha20-Poly1305** in 1 MiB chunks.
  - **`.zip` (Unencrypted):** Plaintext archive containing `secrets.dat` and decrypted chat history.
- **Import & Atomic Swap:**
  1. Validates manifest, paths, sizes, and hashes; stages files in `import_pending/staged/` with `plan.json`.
  2. Re-encrypts sensitive files using the destination machine's local vault.
  3. On restart, moves existing top-level targets to `backups/pre-import-YYYYMMDD-HHMMSS/` (retains 2 latest) and swaps in staged files. **Replaces entire directories (no merging).**
  4. On failure, attempts rollback and moves staging remnants to `import_failed-<timestamp>/`.
- **Known Limitations:** `fixed_groups.json`, `voicenotes/`, and user download folders are currently excluded from exports. Restoring onto a fresh profile without `fixed_groups.json` may cause restored group histories to be pruned on startup.

---

## 5. Codebase Map & Verification

### 5.1 Key Modules

| Subsystem | Source Paths |
| --- | --- |
| **Core & Config** | `src/main.py`, `src/config/reader.py`, `src/core/vault.py`, `src/core/firewall.py`, `src/core/crashlog.py` |
| **Storage & Backup** | `src/data/userdata.py`, `src/data/history_crypto.py`, `src/data/data_transfer.py`, `src/data/fixed_groups.py`, `src/data/storage_info.py` |
| **Networking & Crypto** | `src/networking/facade.py`, `src/networking/cipher.py`, `src/networking/shared.py`, `src/networking/discovery.py`, `src/networking/peers.py`, `src/networking/peer_trust.py`, `src/networking/presence.py` |
| **Messaging & Groups** | `src/networking/messaging.py`, `src/networking/msg_delivery.py`, `src/networking/msg_incoming.py`, `src/networking/groups.py` |
| **Transfers & Media** | `src/networking/ft_sender.py`, `src/networking/ft_receiver.py`, `src/networking/ft_offers.py`, `src/networking/folder.py`, `src/networking/sanitize.py`, `src/networking/calls.py`, `src/networking/call_media.py`, `src/networking/call_screen.py`, `src/ui/chat/_screen_share_native.cpp` |
| **UI & Installer** | `src/ui/main_window.py`, `src/ui/pages/lan_chat.py`, `src/ui/pages/setup_wizard.py`, `src/ui/pages/settings_tabs/`, `installer/GinkgoApp.iss` |

### 5.2 Test & Verification Notes

- **Automated Tests:** 4 functional test modules (`tests/test_cipher.py`, `tests/test_file_helpers.py`, `tests/test_file_transfer_service.py`, `tests/test_group_file_transfer.py`) pass (**92 passed**) using isolated temporary directories via `tests/conftest.py`.
- **Synthetic Export/Import Tests:** Verified both `.zip` and `.ginkgobak` round-trips via `GINKGO_DATA_DIR`.
- **Untested Areas:** Live multi-machine Wireshark captures, cross-account DPAPI recovery, two-machine call/screen-share stress tests, and power-loss recovery.