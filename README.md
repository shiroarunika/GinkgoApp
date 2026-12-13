# Ginkgo App

A Windows desktop app for **chat and file transfer over a local network (LAN)**, built with Python and PySide6.
There is no server: computers find and talk to each other directly (peer-to-peer), and all conversation content
is encrypted between peers.

> **Status:** Beta (0.1.45). Not independently audited. Read [Known limitations](#known-limitations)
> before using it for highly sensitive data.

> **Security Disclaimer:**
> Please treat and use this application **as if it has no security implemented at all**. While multiple layers of security have already been built into the architecture, they have **not yet been thoroughly tested across various real-world scenarios** or independently audited.

---

## Table of contents

- [Features](#features)
- [How it works](#how-it-works)
- [Security and encryption](#security-and-encryption)
- [Requirements](#requirements)
- [Running from source](#running-from-source)
- [Build and installer](#build-and-installer)
- [Testing](#testing)
- [Data locations](#data-locations)
- [Project structure](#project-structure)
- [License](#license)

---

## Features

### Messaging
- **Private chat, groups, and broadcast.** Groups are created by users and all members are equal (no owner or admin).
  Broadcast sends to all online peers or to a selection of your own.
- **Reply to messages**, **typing indicator**, and **delivery status** (pending, delivered, failed).
- **Emoji picker** and messages up to 32 KB.
- **Voice notes:** record and play back inside the chat (WAV 16 kHz mono, up to 5 minutes), with input and output device selection.
- Delete a message from your local history (this does not recall it from the recipient).
- Group invites can be set to **ask for your approval (Accept / Decline)** first.

### Files and folders
- Send **files, images, and whole folders** to a peer, a group, or a broadcast. The recipient approves first.
- **Auto-accept safe files:** small files with extensions considered safe are accepted automatically (default limit 10 MB, adjustable).
  Files that can run as programs (for example `.exe`, `.bat`) always ask for confirmation before opening.
- Transfer progress, image thumbnails, and profile photos (with cropping).
- Paste a local path inside a shared folder and it is converted into a **UNC link** (`\\computer\share\...`) that
  colleagues on the same network can click. It can be turned off, always ask, or run automatically.
- **Copy folder link in Windows Explorer** (Settings, off by default): right-click a file or folder to copy its path for chat.
  Local paths are copied as they are (the chat converts them to UNC when pasted); paths that are already UNC are wrapped in
  backticks. The entry is in the classic menu ("Show more options" on Windows 11). On Windows 11 builds that ship
  `GinkgoExplorerCmd.dll` it is also added to the main menu, which needs the signed package from the installer (`scripts/build_explorer_msix.bat`, admin once at install) or Developer Mode (see `native/explorer_cmd/README.md`).

### Network and connectivity
- **Automatic peer discovery** over UDP, with no configuration.
- **Emergency mode:** a peer counts as online if its IP replies (TCP), for networks that block UDP.
- **VPN / direct connection support** through *invite tokens* (`ginkgo://<ip>|<id>|<fingerprint>`), with a VPN badge in the contact list.
- **IP roaming:** a peer that changes IP is still recognized through its cryptographic key.
- Ports can be changed in Settings.

### Security
- Identity fingerprint, **Trusted / Pending / Blocked** lists, key verification, and peer blocking.
- Settings: *Allow Peer IP Roaming*, *Require Signed Discovery*, *Auto-Accept Safe Files*, and *Show context on notification*.
- Full details are in [Security and encryption](#security-and-encryption).

### Data and appearance
- Chat history is **encrypted on disk**, with automatic retention (7 days, 1 month, 1 year, or never).
- **Export and import** all data to a single backup file (password optional).
- Storage management page, image cache, and a changeable destination folder for received files.
- **Dark and light themes** with a color editor.
- **Windows notifications (toast)** configurable per contact (toast, sound, taskbar flash).
- **Voice calls** (one to one): a phone button in the header of a private chat. Audio is encrypted per packet (ChaCha20-Poly1305, fresh X25519 keys for every call, so recorded calls cannot be opened later) and sent over UDP. Before a call connects, both apps run a **1-second network check** (50 test packets each way): if there is too much packet loss (more than 5%), too much jitter (more than 30 ms) or a packet that fails authentication, the call is cancelled on both sides with a warning. Buttons use `assets/icons/phone.png` and `assets/icons/close_phone.png` (a text fallback is used if they are missing).
- **Notification sound**: a global on/off switch and a choice between the Windows default sound and your own imported sounds (wav, mp3, m4a, aac, wma, ogg, opus; up to 5 MB and 5 seconds, a sound of up to 7 seconds is cut to 5). Imported sounds are copied unencrypted into the app data folder (`notification_sounds`).
- Tray icon, start at login, single running instance, and restart from inside the app.
- **Logs** and crash logs that never contain message text, passwords, or keys. They can be exported from Settings.

---

## How it works

| Function | Protocol | Default port |
|---|---|---|
| Peer discovery (hello / ack / bye) | UDP (broadcast and unicast sweep) | 55201 |
| Messages and control packets | TCP | 55202 |
| File and folder transfer | TCP | 55203 |

Ports can be changed in Settings. Allow the app through **Windows Firewall** on private networks when prompted.

One TCP connection carries one message or packet. The sender is identified by the source IP address of the connection, matched
against the peer list, and a packet can only be opened by the correct pair key. Group and broadcast messages are sent as
separate copies to each member, each encrypted with that pair's key.

---

## Security and encryption

Summary: **Ed25519 identity, per-pair X25519 + HKDF-SHA256 keys, ChaCha20-Poly1305 encryption**, with replay protection
and encrypted local storage using Windows DPAPI.

### 1. Identity and trust

- Every installation has an **Ed25519 identity key** (created automatically, stored encrypted).
- Peer discovery packets are **signed with Ed25519** (with a domain-separation prefix). The signature proves who sent
  the packet; it does **not** hide the contents. Maximum clock skew is 60 seconds.
- **TOFU (trust on first use):** the first key seen for an ID is trusted and recorded. If a later packet carries the same
  ID with a different key, the old key is **not replaced** and the user is warned.
- A **fingerprint** (32 hexadecimal characters, 128 bits) of the public key is shown in Settings and can be compared directly
  with a colleague to confirm nobody is impersonating them.
- An **invite token** contains the IP, ID, and fingerprint, so a connection over VPN is bound to the expected key from the start.
- Group members introducing each other also carry fingerprints, so a stranger cannot pose as a new member.
- Flood limits: the number of new peers per IP and overall is capped, and blocked peers are ignored on every path.

### 2. Messages and control packets

A secret key **unique to each pair of peers**:

1. A static **X25519** key is derived from the Ed25519 identity seed through HKDF. No extra secret is stored.
   The X25519 public key is broadcast in the signed discovery packet, so it is bound to the identity.
2. Two peers compute the X25519 shared secret in memory (never written to disk), then derive **two separate keys**
   through HKDF-SHA256, using both public keys (sorted) as the salt:
   - `ginkgo-chat-v1` for messages and control packets
   - `ginkgo-file-v1` for file transfer
3. Content is encrypted with **ChaCha20-Poly1305** (encryption and authentication in one step).

Packet format (inside a frame prefixed with a 4-byte length):

```
[ random 12-byte nonce ][ ciphertext + 16-byte tag ]

plaintext = [ sender time, 8 bytes (ms) ][ JSON body ]
AAD       = domain label + sender id + receiver id
```

- The **AAD** binds a packet to its sender and receiver, so it cannot be redirected or reflected back.
- **Anti-replay:** packets with a timestamp outside ±120 seconds are rejected, and nonces that were already opened are remembered
  for that window, so a recorded packet cannot be replayed.
- Frames are read with size, time, and per-IP connection limits **before** the sender is authenticated.

### 3. File and folder transfer

```
[ random 16-byte salt ] followed by frames: [ 4-byte length ][ ciphertext + 16-byte tag ]
```

- Stream key = HKDF(pair file key, salt, label + sender + receiver). **Every stream and every direction uses its own key.**
- The nonce is a **counter** (collisions are impossible). The sequence number is also part of the AAD and is **not sent**:
  the receiver counts it itself, so a frame that is repeated, dropped, or reordered fails verification.
- The file JSON header is encrypted too (the first frame), and the receiver matches it against the offer that was already
  approved (sender, size, and IP).
- Files are written to a `.part` file and renamed atomically when finished.
- File names and paths from the network are sanitized (Windows device names, direction-flipping characters, `..`, symlinks, folder
  depth and file count limits) before they touch the disk. Voice notes and images are checked by content, not just by extension.

### 4. Data on your computer

A single **data key** (Fernet: AES-128-CBC + HMAC-SHA256) is created automatically and is **always on**. The key is stored in `vault.dat`,
which is wrapped with **Windows DPAPI** using application-specific entropy: only the same Windows account on the same PC can open it.

| Encrypted | Not encrypted |
|---|---|
| `secrets.dat` (identity key), `peers.json`, chat history, image cache | `config.conf` (theme, ports, preferences), files sent or received, profile photos |

Copying the data folder to another PC, or reinstalling Windows, makes the encrypted data **unreadable**. This is intentional:
there is no key backup. Use the export feature to make a backup. Outside Windows (development only), the key is stored
without DPAPI and the log shows a warning.

### 5. Backup files (export and import)

- With a password: the whole archive is encrypted in 1 MiB chunks with **ChaCha20-Poly1305**, and the key is derived from the password
  through **scrypt** (N = 2^17, r = 8, p = 1, 16-byte salt). Decrypted content never touches the disk.
- **An empty password produces an unencrypted zip** that contains your chats and identity key. The app warns about this.
- On import, the entire content is authenticated before it is read, old data is moved to `backups/pre-import-<time>` (not deleted),
  and the import is applied the next time the app starts.

### Known limitations

- **No forward secrecy.** Pair keys are derived from static keys. If someone's identity key leaks, traffic that was previously
  recorded to and from them can be decrypted.
- **TOFU:** the first contact is trusted as-is. An attacker on the network at exactly that moment could impersonate. Compare
  fingerprints over another channel (for example in person or by phone) for important contacts.
- **Metadata is not hidden.** Discovery packets (UDP) are signed but not encrypted, so names, IPs, IDs, and public keys are
  visible to anyone on the same network. The size and timing of TCP traffic can also be observed.
- There is no confidentiality **against group members**: every group member receives a copy of the message and can forward it.
- There has been no independent security audit. Do not treat it as equivalent to an audited application.
- Local data security depends on your Windows account. Anyone who signs in as the same account can open it.

---

## Requirements

- **Windows 10/11** (DPAPI, startup registry entry, and toast notifications are only available on Windows).
- **Python 3.10+** to run from source.
- Dependencies (see `requirements.txt`): `PySide6>=6.6`, `cryptography>=42`, `win11toast`, `pywin32`.

## Running from source

```bat
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
python src\main.py
```

## Build and installer

Build scripts are in the `scripts/` folder (`Nuitka_build.bat`, and `build.bat` for PyInstaller). The installer is built with
**Inno Setup** from `installer\GinkgoApp.iss`:

```bat
ISCC.exe /DAppVersion=0.1.40 installer\GinkgoApp.iss
```

The installer places the app in a single folder (not a single exe). User data stays in `%APPDATA%\GinkgoApp`
across updates and reinstalls.

## Testing

Tests use **pytest** and a temporary data folder (the `GINKGO_DATA_DIR` environment variable), so they never touch your real data.

```bat
pip install pytest
python -m pytest
```

Coverage: pair cryptography and file streams, packet reception and sender verification, the peer registry (TOFU, key conflicts,
blocking, anti-replay), network input sanitizing, folder scanning, and main window startup. UI tests use Qt without a display
(`QT_QPA_PLATFORM=offscreen`) and are skipped automatically if PySide6 is not installed.

## Data locations

| Data | Location |
|---|---|
| User data (chats, contacts, keys, logs, settings) | `%APPDATA%\GinkgoApp` |
| Received files (changeable in Settings) | `Documents\GinkgoApp` |
| Window position and size | `%TEMP%\GinkgoApp\window_state.json` |
| Application log | `%APPDATA%\GinkgoApp\logs\ginkgo.log` |

## Project structure

```
src/
  main.py            # entry point
  networking/        # discovery, messaging, groups, file transfer, cryptography (cipher.py), peer registry
  ui/                # main window, chat/settings/security/data/theme pages, components
  core/              # vault (DPAPI), single instance, startup, Explorer menu, crash log, window state
  data/              # storage, encrypted history, backup export/import
  appearance/        # theme system
  config/, utils/    # configuration reader and utilities
config/config.conf   # default theme, ports, and preferences
installer/           # Inno Setup script
scripts/             # build scripts
tests/               # pytest tests
```
