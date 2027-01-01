> **No security app can guarantee 100% protection for your data. Ginkgo’s security depends on the security of your PC. Enable Argon2id App Lock and use a strong, unique passphrase to protect your local vault.**

# Ginkgo

Ginkgo is a peer-to-peer messenger for Windows 11 x64. Chat, share files, make voice calls and share your screen over a local network or a reachable VPN. Ginkgo does not require a central messaging server.

[Getting started](#getting-started) · [Features](#features) · [Hidden menus](#hidden-menus) · [Encryption](#encryption) · [Backups](#backups) · [Release verification](#release-verification)

## Getting started

1. Open Ginkgo. Choose **Setup new user** to create a profile or **Import backup data** to restore an existing one.
2. Set your display name and profile picture. Choose a security preset, check the network adapter and firewall, then finish setup and restart.
3. Open **Lan Chat** to find nearby contacts. If the other device does not appear, exchange an invite token through **Discovery**. Both devices need a working network route to each other.
4. Compare the other person's Ed25519 fingerprint over a channel you already trust. Review unexpected identity or address changes under **Settings → Security**.
5. To require a passphrase at startup, press **Ctrl+Shift+A**, open **Security** and enable **Lock app at login (Argon2id)**. Create a password-protected backup before changing vault or TPM settings.

### First-run security presets

The [setup wizard](src/ui/pages/setup_wizard.py) starts with **Medium** selected. These presets configure networking, peer trust and file handling. App Lock is a separate setting.

| Setting | Low | Medium | High |
|---|---|---|---|
| Require signed discovery | No | Yes | Yes |
| Warn about a changed identity key | No | Yes | Yes |
| Device ID change | Notify | Ask | Verify |
| UDP broadcast and discovery by broadcast | On | On | Off |
| Allow peer IP roaming | On | On | Off |
| Auto-accept eligible files | On | On | Off |
| Require forward secrecy | No | No | Yes |
| Confirm before opening network paths | No | No | Yes |

With **High**, use an invite token if broadcast discovery is unavailable. A preset describes the initial settings. Later changes and per-contact exceptions can affect the connection you actually use.

## Features

### Conversations and contacts

- **Direct messages** include typing indicators, delivery status, replies, forwarding, emoji reactions, voice notes and image captions. Expand long messages, jump to the latest message or select several messages to copy, forward or delete.
- **Voice notes** use the microphone button that appears when the composer is empty and no images are staged. Click to record, then send or cancel the recording.
- **Urgent messages** are available by right-clicking **Send** in a private chat with text and no attachments. Recipients can configure quick replies for all messages, urgent messages only or Windows notifications, or turn them off.
- **Search** supports exact and typo-tolerant matching. Press **Ctrl+F** to search a conversation. Use **Enter** to send a message, **Shift+Enter** for a new line and **Esc** to cancel a selection.
- **Contact profiles** show identity and connection information, a shared media and file gallery, and a private note. Customize notification popups, sounds and quick replies per contact.
- **Contact management** lets you review pending identities, block or unblock peers, remove a contact with or without local history, and automatically remove peers unseen for 30 days. Removing a peer also removes the local trust record. A device still on the network can reappear.

### Groups, broadcasts and polls

- Create a **Fixed Group** to keep its local definition across restarts or a **Temporary Group** for a short-lived conversation.
- Manage invitations, approval, membership and removal. Group settings control member invitations, file sharing, the maximum file size and a five-second slow mode.
- Create single-choice or multiple-choice polls and view votes. Some poll updates need the group administrator to be online.
- Create a named broadcast list, select recipients or send to all available peers. A broadcast list lets you reach multiple people without creating a shared group conversation.

### Calls and screen sharing

- Make and receive one-to-one voice calls. Ginkgo checks connection quality before the call. Choose microphone and output devices, adjust volume, mute audio and set a ringtone.
- Preview and choose a monitor, set resolution, frame rate and bitrate, and use True Color mode. The screen stream supports H.264 and JPEG.
- Share system audio, adjust shared audio separately from call volume, expand the call window or enter full screen. Stop screen sharing while keeping the voice call active.

### Files, images and Windows integration

- Send files, folders, pasted images and voice notes. Drag items into the composer, preview attachments, browse grouped images as albums and open shared media from the gallery.
- Use the image viewer to copy a picture, save a separate copy or open it externally. Opening a protected image in another application can create a temporary decrypted file.
- Accept or reject incoming transfers, choose where to save them, and pause, resume, cancel or request a resend when available. Configure automatic resume, the auto-download size limit and the approval timeout.
- Ginkgo can warn before opening executable files. **Block executable files** adds transfer restrictions, including checks on items inside folders. File checks cannot establish that a file is safe to run.
- Convert shared local folder paths to clickable Windows network paths (UNC). Choose whether to ask, convert automatically or paste unchanged. Options include device names, advanced share detection, opening in a new window and confirmation before opening.
- Enable **Show copy folder link in explorer** for the File Explorer context menu. On some systems it appears under **Show more options**.
- Manage supported add-ons in Settings. The optional Raw Viewer integration opens supported photos in an external application.

### Discovery and network controls

| Default port | Transport | Purpose |
|---|---|---|
| 55201 | UDP | Peer discovery and presence |
| 55202 | TCP | Messages, control traffic and call signaling |
| 55203 | TCP | File and folder transfers |

The [default configuration](config/config.conf) defines these ports. Calls negotiate UDP media ports and screen sharing negotiates a TCP stream port separately.

- Inspect primary and secondary IP addresses, physical and virtual adapters, VPN indicators and Windows network profiles. Set a preferred IP or bind to a specific adapter in Advanced Settings.
- Copy or enter a `ginkgo://` invite containing a peer ID, IP address and identity fingerprint. You can control outgoing broadcasts and whether broadcast searches can find your device.
- Run firewall and broadcast checks, manage Windows Network Discovery, change ports and optionally use a TCP response as an additional presence signal. Reachability alone does not verify identity.

### Appearance, notifications and storage

- Change your name, crop your picture, choose a default avatar, switch between dark and light themes, import theme JSON, edit colors, adjust zoom or disable animations.
- Configure Windows notifications and message previews, import notification sounds and ringtones, close to the system tray, launch at Windows sign-in and export diagnostic logs.
- Choose a download folder, inspect storage usage, clear the image cache and set automatic history cleanup to **Never**, **7 Days**, **1 Month** or **1 Year**.

## Hidden menus

Type the complete command in **Search contact** in the Lan Chat sidebar. Matching ignores capitalization and surrounding spaces. The action starts as soon as the search text matches.

| Command | Keyboard shortcut | What opens |
|---|---|---|
| `Start:Incognito` | — | Select one online contact and click **Start** to invite them to a temporary conversation. |
| `start:about` | — | The About dialog with application, version and developer details. |
| `start:advancedsettings` | **Ctrl+Shift+A** | Advanced Settings for memory, security, adapters and chat handling. |
| `start:securitymonitoring` | **Ctrl+Shift+M** | Security Monitoring with status checks and an event viewer. |

**Only the last two commands also work in the message composer.** Enter the command by itself and press Send. Ginkgo intercepts it locally. Typing `Start:Incognito` or `start:about` into a message can send that text to the recipient. See the [contact search handler](src/ui/chat/mixins/incognito.py), [composer](src/ui/chat/mixins/composer.py) and [window shortcuts](src/ui/main_window.py).

### Incognito

The recipient can accept or decline the invitation. Only one session can be pending or active at a time. Incognito messages use a temporary in-memory history separate from the normal SQLite history. Select **End Incognito** to end the session. A lost connection can also end it. Recipients can still copy content, capture the screen or keep files they saved.

### Advanced Settings

| Tab | Controls and effects |
|---|---|
| RAM Management | Inspect the process memory footprint, evict inactive caches and enable Strict RAM Usage. The history cache changes from 32 MiB for 300 seconds to 8 MiB for 60 seconds. The thumbnail limit drops from 300 to 24 items. Total process memory can exceed these cache limits. |
| Security | Request screen capture protection, enable App Lock, change its passphrase, manage TPM and DPAPI vault modes, and separate or merge vault subkeys. Some controls depend on the build and hardware. |
| Adapters | Inspect interfaces, bind to one adapter or reset to automatic selection. |
| Chat Handling | Clear inactive chats after an offline grace period of 0, 30 or 60 seconds, configure deferred deletion, purge retained messages and block executable transfers. |

**Settings that reduce protection**

- **Force GVA1S** moves an eligible service-bound vault to DPAPI-only protection. It is mutually exclusive with Force TPM.
- **Disable file encryption** stores newly written managed media and thumbnails in plaintext. It leaves the identity vault and encrypted message history in place.
- **Force disable Ephemeral key** switches chat and file transfers to static X25519 keys and disables forward secrecy negotiation.
- **Disable GinkgoVaultService** is locked in signed service-bound builds. Development builds expose the option.

### Security Monitoring

Use **Run Security Check** to refresh build integrity, vault status, process and RAM protection, network settings and chat security. **View Event** opens a searchable event list with category and severity filters, pause, resume and clear controls. The [event buffer](src/core/security_events.py) holds up to 1,000 entries in memory.

A passing check applies to the individual item tested. For example, the media scan checks file prefixes and the RAM indicator checks for protected buffers. Neither check verifies every byte of storage or process memory.

## Encryption

Ginkgo uses separate keys for network traffic, local storage and exported backups. A received message is decrypted for display, encrypted again if saved to local history and protected by the backup password when exported to an encrypted archive.

### Network traffic

| Component | How it works |
|---|---|
| [Device identity](src/config/reader.py) | Ed25519 signs discovery announcements and temporary key bundles. The displayed fingerprint is the first 32 hexadecimal characters of SHA-256 over the Ed25519 public key. Discovery metadata such as device ID, name and IP address is visible on the network. |
| [Chat and control messages](src/networking/cipher.py) | X25519 establishes shared secrets. HKDF-SHA256 derives 32-byte keys for specific purposes. ChaCha20-Poly1305 encrypts and authenticates messages using a 12-byte nonce and 16-byte tag. The receiver checks timestamps and repeated peer–nonce pairs. |
| [Groups and broadcasts](src/networking/msg_delivery.py) | Ginkgo sends messages over individual peer channels. Each recipient receives a separately protected copy. |
| [File transfers](src/networking/ft_sender.py) | Each stream uses a fresh 16-byte salt and HKDF-SHA256. ChaCha20-Poly1305 protects headers and data frames. The authenticated data includes the participants and frame sequence. |
| [Voice calls](src/networking/call_media.py) | A fresh X25519 exchange per call and HKDF-SHA256 produce separate ChaCha20-Poly1305 keys for each direction. A replay window accepts eligible late UDP packets. |
| [Screen and system audio](src/networking/call_media.py) | Keys are derived from the call secret, call and stream IDs, direction and participants. The native receiver authenticates frame headers and checks the sequence. |

**Forward secrecy.** When both peers provide usable temporary keys, Ginkgo combines temporary and static X25519 secrets. Temporary chat keys rotate on a one-hour schedule with a two-minute transition for the previous key. Several messages can share the same key period. If temporary keys are unavailable, the normal policy can allow encrypted static-key communication. Strict mode refuses that fallback unless an exception or override applies.

### Local storage and App Lock

| Layer | Purpose |
|---|---|
| [Argon2id App Lock](src/core/vault_lock.py) | Derives a 32-byte key from the passphrase using a random 16-byte salt, 64 MiB of memory, three iterations and four lanes by default. ChaCha20-Poly1305 wraps the existing `vault.dat` contents and authenticates the header. New passphrases require at least eight characters. |
| [Windows vault](src/core/vault.py) | A local Windows build uses user DPAPI (`DPAPI1:`). A service-bound vault uses user and service DPAPI (`GVA1S`). TPM mode (`GVA1T`) adds RSA-2048 with OAEP-SHA256 through the Windows Platform Crypto Provider. |
| [Vault subkeys](src/security/fernet.hpp) | Optional HKDF-SHA256 separation derives five keys from one master key for identity, history, indexes, media and state. Switching modes rewrites protected files and rebuilds history indexes. |
| [Stored data](src/core/vault_media.py) | Fernet uses AES-128-CBC and HMAC-SHA256 for protected records and files. Managed media includes voice notes, clipboard images, avatars, profile photos and thumbnails. Ordinary downloads and exported plaintext remain readable outside the vault. |
| [SQLite history](src/data/_history_native.cpp) | Message JSON and conversation metadata are encrypted individually. Search indexes use HMAC-SHA256 truncated to 128 bits. Table structure, row counts, ordering and some time information remain visible. |
| [Memory protection](src/data/_history_native.cpp) | Windows `CryptProtectMemory` protects selected native history buffers in the same process. Displayed messages and data in use can exist in readable memory. |

**What happens when you lock Windows?** Ginkgo clears selected caches. With App Lock enabled it hides the main window and requests the passphrase again on return. The process and vault session can remain active. Choose **Quit** from the tray menu when you need the session closed.

**Which protections apply to the running app?** [Windows process controls](src/core/process_hardening.py) include DLL search restrictions, process mitigation policies, access controls and optional screen capture protection. These controls cannot guarantee confidentiality on a compromised PC.

**What happens if the TPM becomes unavailable?** A TPM-bound vault can remain on disk but become unreadable without the original TPM key. Turning off Force TPM does not remove the existing TPM layer. Moving to DPAPI-only mode requires an accessible vault. On development builds, the Force TPM hardware check alone does not convert a local DPAPI vault to a TPM-bound vault. See the [Windows vault service](src/security/vault_service.cpp).

## Backups

Open **Settings → Data management** to export or import a profile. You can also restore a backup from the first-run wizard.

| Export | Protection |
|---|---|
| `.ginkgobak` | The backup password is independent of App Lock. scrypt derives a 32-byte key with a random 16-byte salt, N = 131,072, r = 8 and p = 1. ChaCha20-Poly1305 protects the ZIP stream in 1 MiB chunks. |
| `.zip` | Leaving the password blank and confirming the warning produces an **unencrypted archive**. It can contain private identity keys as well as conversations and media. |

- The [exporter](src/data/data_transfer.py) can include settings, themes, private identity material, contacts, peer preferences, chat history, profile pictures, clipboard images and voice notes. Check the skipped-file report after export.
- The export list excludes the original `vault.dat`, the subkey marker, ordinary downloads, cached thumbnails, transfer resume state and the separate `fixed_groups.json` file. A group's message history and its saved membership settings are different records.
- Import checks manifest entries against their sizes and SHA-256 digests, stages the data and applies it on restart. Protected entries are encrypted with the destination vault. Keep the archive password available for recovery.
- **Deferred deletion** can retain deleted messages for 7, 14 or 30 days. The default is immediate removal from active storage. During retention, deleted messages can be included in an export with a `deleted` flag. Purge deferred messages before exporting if they should be excluded. Previously created backups remain unchanged.

### Optional Backup Viewer

The separate Windows **Ginkgo Backup Viewer** opens supported ZIP and password-protected Ginkgo archives without importing them into the live profile. It can search conversations, display retained deleted messages in red, play available media and export one or all conversations to plaintext. A message absent from the archive cannot be recovered by the viewer.

The portable viewer creates a temporary session on the backup drive. Opening `E:\Archives\Chat.ginkgobak` uses `E:\Temp\Chat\` or a separate suffixed folder if that name is taken. The session holds the runtime, isolated profile, thumbnails, extracted media and any encrypted spill buffer. The drive must be writable. Extracted media can be readable while the session is open. The launcher attempts cleanup on exit. Check for leftover files after power loss, drive removal or a forced shutdown of the entire process tree.

## Release verification

Signed builds use a root Ed25519 key to authorize release keys. Ginkgo checks the signed release manifest and SHA-256 digests of covered components at startup. Release signing keys are separate from chat identity keys.

Keep the installer and its matching `.exe.sig` file together. Before running an update, use a trusted Ed25519-enabled installation to verify the installer.

```powershell
& "C:\Program Files\Ginkgo App\GinkgoApp.exe" --verify-update "C:\Downloads\GinkgoApp_Setup_VERSION.exe"
```

Replace the example paths with your actual paths. The [verifier](src/core/release_trust.py) checks the Ed25519 authorization chain, installer digest, product and version. It rejects older installers and shows the release key fingerprint on success. Opening the installer directly skips this step. For a first installation, establish trust in the signing root through an independent source before relying on the package.
