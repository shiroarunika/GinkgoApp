# Features

A Windows 11 app for private communication over a local network or VPN, with no external server required.

## Chat
* Private chats, groups, and broadcasts
* Reply, forward, emoji reactions, and voice notes
* Group polls
* Urgent messages with quick-reply popups
* Delivery status: sending, delivered, or failed
* Typo-tolerant search
* Jump to latest message, expandable typing box, and collapsible images
* Automatic message cleanup

## Calls & Sharing
* Voice calls with audio controls
* Screen sharing with true color
* Send files, images, and folders, with pause and cancel
* Local shared folder paths become clickable network (UNC) links
* Right-click option for folders in File Explorer

## Privacy & Security
* End-to-end encryption using Ed25519, X25519, HKDF-SHA256, and ChaCha20-Poly1305
* Forward secrecy with unique keys for each session
* Local data encrypted using Windows protection
* Password-protected backups
* Contact verification by identity fingerprint
* Warning before opening potentially dangerous executable files

### Release verification

Keep the installer and its matching `.exe.sig` file together. Before running an update, use a trusted Ed25519-enabled installation to verify it.

```powershell
& "C:\Program Files\Ginkgo App\GinkgoApp.exe" --verify-update "C:\Downloads\GinkgoApp_Setup_VERSION.exe"
```

Replace the example path with the downloaded installer. For a first installation, use the [standalone verification and signing guide](Ed25519SignAstras.md#9-panduan-operasional-setelah-implementasi) with a separately verified root fingerprint. Opening the installer directly skips this verification.

## Network
* Automatic peer discovery
* VPN support
* Choose network adapters and ports
* Automatic cleanup of inactive contacts

## Personalization
* Display name, profile photo, color themes, and interface scaling
* Custom notification sounds and ringtones
* Desktop notifications, system tray, and optional start with Windows
