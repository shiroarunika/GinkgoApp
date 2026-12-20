# Ginkgo App

**Ginkgo App** is a local area network (LAN) instant messaging application for Windows that lets you chat, share files, make voice calls, and share your screen directly between devices on the same network—without needing a central server or an internet connection.

> **Status:** `v0.1.48-Beta` — This application is currently in active development.

## Key Features

* **Private Chat, Groups & Broadcasts**
  * Send text messages, replies, emoji reactions, typing indicators, and urgent messages.
  * Create **Fixed Groups** (saved across sessions and supporting **Polls**), **Temporary Groups**, or **Broadcast** lists.
  * Reply to messages quickly using the **Quick Reply** window without opening the main app.
* **File Sharing & Voice Notes**
  * Send files, folders, or images via drag-and-drop or by pasting directly from your clipboard.
  * Record and send voice notes right from the chat bar.
* **Voice Calls & Screen Sharing**
  * Make 1-on-1 voice calls and share your screen (up to 1080p) with optional system audio.
* **LAN & VPN Connectivity**
  * Automatically discover peers on your local network, or connect directly using **Invite Tokens** (supports VPN connections).
* **Customization & Windows Integration**
  * Choose between light and dark themes with customizable colors, set custom notification sounds, minimize to the system tray, and easily share network folder links (UNC).

## Security & Privacy

Ginkgo is built to keep your local communication private:

* **Encrypted Communication:** Messages, file transfers, voice calls, and screen shares are encrypted in transit.
* **Flexible Security Levels:** During initial setup, you can choose **Low**, **Medium** (default), or **High** (enforces Forward Secrecy and restricts broadcast discovery).
* **Identity Verification (TOFU):** On first contact over LAN, the app automatically saves a peer's identity key. To verify someone's identity, you can compare fingerprints in **Settings → Privacy**.
* **Secure Local Storage:** Your identity, contacts, and chat history on your PC are protected by the **Local Vault** (Windows local encryption).
* **Transparency Note:** Local network discovery broadcasts basic metadata (username, IP address, and public key) to devices on the same LAN.

## Backup & Data Management

* **Auto-Cleanup:** Set your chat history to automatically clear after 7 days, 30 days, 1 year, or never.
* **Export & Import:** Back up your profile, contacts, and chat history into a single file.
  * Use the **`.ginkgobak` format (with a password)** to keep your backup securely encrypted.
  * *Note:* Avoid sharing unencrypted `.zip` backups, as their contents can be read directly. Currently, exports do not include fixed groups, voice notes, or files in your downloads folder.

## Installation

1. Download the Windows installer from the **Releases** page.
2. Run the installer and follow the **Setup Wizard** (profile setup, security level selection, and network check).
3. Allow **Windows Firewall** access when prompted so Ginkgo can discover and connect to other devices on your network.