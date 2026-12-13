# GinkgoApp v0.1.47-Beta — Folder Structure

```
GinkgoApp v0.1.47-Beta/
├── .gitignore
├── Backup.bat
├── Target.txt
├── README.md
├── pyproject.toml
├── requirements.txt
├── folderstructure.md
│
├── assets/                              # Static assets
│   ├── fonts/                           # Application font files (.ttf)
│   │   ├── Black.ttf, BlackItalic.ttf
│   │   ├── Bold.ttf, BoldItalic.ttf
│   │   ├── ExtraBold.ttf, ExtraBoldItalic.ttf
│   │   ├── ExtraLight.ttf, ExtraLightItalic.ttf
│   │   ├── Italic.ttf
│   │   ├── Light.ttf, LightItalic.ttf
│   │   ├── Medium.ttf, MediumItalic.ttf
│   │   ├── Regular.ttf
│   │   ├── SemiBold.ttf, SemiBoldItalic.ttf
│   │   └── Thin.ttf, ThinItalic.ttf
│   ├── icons/                           # UI icons (.png, .ico)
│   │   ├── icon.ico, icon_logo.png
│   │   ├── chat.png, phone.png, mic.png, Send.png, Sent.png
│   │   ├── settings.png, theme.png, security.png
│   │   ├── broadcast.png, Data.png, Emoji.png, link.png
│   │   ├── close_phone.png, create.png, exit.png, exit_setting.png
│   │   ├── failed.png, refresh.png, sending.png, voicenote_icon.png
│   └── images/                          # Image assets
│       ├── send_document.png
│       ├── send_file.png
│       └── send_folder.png
│
├── config/                              # Application configuration
│   └── config.conf
│
├── dist_nuitka/                         # Nuitka build output (compiled binary)
│   ├── main.build/                      # Intermediate build artifacts
│   └── main.dist/                       # Distributable output (GinkgoApp.exe + DLLs)
│
├── docs/                                # Documentation / patches
│   ├── GinkgoApp_group_file_fix.zip
│   ├── GinkgoApp_notification_sound.zip
│   ├── GinkgoApp_remove_urgent_ping.zip
│   └── GinkgoApp_voice_call.zip
│
├── installer/                           # Installer scripts
│   └── GinkgoApp.iss                    # Inno Setup script
│
├── scripts/                             # Build / maintenance scripts
│   ├── clean_appdata.bat
│   └── Nuitka_build.bat
│
├── src/                                 # Source code (Python package: ginkgoapp)
│   ├── __init__.py
│   ├── main.py                          # Application entry point
│   │
│   ├── appearance/                      # UI theming & styling
│   │   ├── __init__.py
│   │   ├── fonts.py
│   │   ├── loader.py
│   │   ├── paths.py
│   │   ├── schema.py
│   │   ├── styles.py
│   │   └── theme.py
│   │
│   ├── config/                          # Configuration reader
│   │   ├── __init__.py
│   │   └── reader.py
│   │
│   ├── core/                            # Core system modules
│   │   ├── __init__.py
│   │   ├── crashlog.py
│   │   ├── explorer_menu.py
│   │   ├── explorer_menu_win11.py
│   │   ├── network_profiles.py
│   │   ├── paths.py
│   │   ├── single_instance.py
│   │   ├── startup.py
│   │   ├── vault.py
│   │   ├── version.py
│   │   └── window_state.py
│   │
│   ├── data/                            # Data storage & crypto
│   │   ├── __init__.py
│   │   ├── data_transfer.py
│   │   ├── history_crypto.py
│   │   ├── storage_info.py
│   │   └── userdata.py
│   │
│   ├── networking/                      # Network stack (LAN chat & file transfer)
│   │   ├── __init__.py
│   │   ├── call_media.py
│   │   ├── calls.py
│   │   ├── cipher.py
│   │   ├── context.py
│   │   ├── discovery.py
│   │   ├── facade.py
│   │   ├── file_transfer.py
│   │   ├── folder.py
│   │   ├── ft_helpers.py
│   │   ├── ft_offers.py
│   │   ├── ft_profile.py
│   │   ├── ft_receiver.py
│   │   ├── ft_sender.py
│   │   ├── groups.py
│   │   ├── messaging.py
│   │   ├── msg_delivery.py
│   │   ├── msg_incoming.py
│   │   ├── msg_transport.py
│   │   ├── peer_presence.py
│   │   ├── peer_store.py
│   │   ├── peer_trust.py
│   │   ├── peers.py
│   │   ├── presence.py
│   │   ├── sanitize.py
│   │   └── shared.py
│   │
│   ├── ui/                              # User interface (PySide6)
│   │   ├── __init__.py
│   │   ├── main_window.py
│   │   ├── sound_player.py
│   │   │
│   │   ├── components/                  # Reusable UI widgets
│   │   │   ├── __init__.py
│   │   │   ├── blocked_overlay.py
│   │   │   ├── checkbox_style.py
│   │   │   ├── peer_list_box.py
│   │   │   ├── step_slider.py
│   │   │   ├── toggle_switch.py
│   │   │   └── verify_key_dialog.py
│   │   │
│   │   ├── chat/                        # Chat module
│   │   │   ├── __init__.py
│   │   │   ├── attachment_strip.py
│   │   │   ├── bubble.py
│   │   │   ├── call_audio.py
│   │   │   ├── call_window.py
│   │   │   ├── chat_input.py
│   │   │   ├── constants.py
│   │   │   ├── crop_dialog.py
│   │   │   ├── datechip.py
│   │   │   ├── dialogs.py
│   │   │   ├── emoji_data.py
│   │   │   ├── header_profile.py
│   │   │   ├── helpers.py
│   │   │   ├── history.py
│   │   │   ├── mixins/
│   │   │   │   ├── __init__.py
│   │   │   │   ├── attachments.py
│   │   │   │   ├── build_ui.py
│   │   │   │   ├── calls.py
│   │   │   │   ├── chat_view.py
│   │   │   │   ├── cleanup.py
│   │   │   │   ├── composer.py
│   │   │   │   ├── net_events.py
│   │   │   │   ├── reply.py
│   │   │   │   ├── scrolling.py
│   │   │   │   ├── sidebar.py
│   │   │   │   ├── transfers.py
│   │   │   │   ├── typing.py
│   │   │   │   └── voice_note.py
│   │   │   ├── password_dialog.py
│   │   │   ├── peer_prefs.py
│   │   │   ├── profile.py
│   │   │   ├── scroll.py
│   │   │   ├── signals.py
│   │   │   ├── status_indicator.py
│   │   │   ├── thumbnails.py
│   │   │   ├── typing_bubble.py
│   │   │   ├── urgent_popup.py
│   │   │   ├── voice.py
│   │   │   ├── vpn_badge.py
│   │   │   └── widgets.py
│   │   │
│   │   └── pages/                       # Main application pages
│   │       ├── __init__.py
│   │       ├── data.py
│   │       ├── discovery.py
│   │       ├── lan_chat.py
│   │       ├── security.py
│   │       ├── settings.py
│   │       └── theme.py
│   │
│   └── utils/                           # Utility modules
│       ├── __init__.py
│       ├── icons.py
│       ├── notif_helper.py
│       ├── notif_sound.py
│       ├── unc_detect.py
│       └── unc_paths.py
│
├── tests/                               # Test suite (pytest)
│   ├── __pycache__/
│   ├── conftest.py
│   ├── helpers.py
│   ├── test_call_ui.py
│   ├── test_calls.py
│   ├── test_chat_input_paste.py
│   ├── test_cipher.py
│   ├── test_explorer_menu.py
│   ├── test_explorer_menu_win11.py
│   ├── test_facade_and_lint.py
│   ├── test_file_helpers.py
│   ├── test_file_transfer_service.py
│   ├── test_folder.py
│   ├── test_group_file_transfer.py
│   ├── test_groups.py
│   ├── test_messaging.py
│   ├── test_notif_sound.py
│   ├── test_peers.py
│   ├── test_sanitize.py
│   ├── test_shared.py
│   ├── test_toast_click.py
│   ├── test_unc_detect.py
│   └── test_window_startup.py
│
└── .venv/                               # Python virtual environment (ignored)
```

## Module Overview by Purpose

| Directory | Purpose |
|-----------|---------|
| `src/main.py` | Application entry point |
| `src/appearance/` | Qt theming, fonts, stylesheet loading |
| `src/config/` | INI-style config reading (`configparser`) |
| `src/core/` | Single-instance lock, crash logging, vault, startup, window state, paths |
| `src/data/` | User data, data transfer, history encryption, storage info |
| `src/networking/` | LAN discovery, messaging, file transfer, voice calls, encryption, peer trust |
| `src/ui/` | PySide6 main window, pages, chat UI, components, sound player |
| `src/ui/chat/` | Chat bubbles, input, voice, calls, emoji, history, mixins |
| `src/ui/pages/` | LAN chat, settings, security, discovery, data, theme pages |
| `src/utils/` | Icons, notifications, UNC path helpers |
| `tests/` | pytest test suite |

## Build Artifacts

- `dist_nuitka/main.build/` — Nuitka intermediate compilation output
- `dist_nuitka/main.dist/` — Final standalone `GinkgoApp.exe` with bundled DLLs
- `installer/GinkgoApp.iss` — Inno Setup installer script

## Configuration Files

- `pyproject.toml` — Project metadata & pytest config
- `requirements.txt` — Runtime dependencies (PySide6, cryptography, win11toast, pywin32, PyInstaller)
- `config/config.conf` — Application runtime configuration