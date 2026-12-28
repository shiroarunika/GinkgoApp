from dataclasses import dataclass
import os
import subprocess
import sys

from config import reader as configreader
from core.paths import resource_path
from data import userdata

PHOTO_VIEWER_ID = "photo_viewer"

PHOTO_VIEWER_EXTENSIONS = frozenset({
    # Standard image formats supported by Raw Viewer
    ".jpg", ".jpeg", ".jfif", ".png", ".webp", ".tif", ".tiff", ".bmp", ".gif", ".ico",
    # Camera RAW formats supported by Raw Viewer (LibRaw)
    ".3fr", ".ari", ".arw", ".bay", ".cap", ".cine", ".cr2", ".cr3", ".crm", ".crw",
    ".dc2", ".dcr", ".dcs", ".dng", ".erf", ".fff", ".gpr", ".ia", ".iiq", ".k25",
    ".kdc", ".mdc", ".mef", ".mos", ".mrw", ".nef", ".nrw", ".orf", ".ori", ".pef",
    ".ptx", ".pxn", ".qtk", ".raf", ".raw", ".rdc", ".rw2", ".rwl", ".sr2", ".srf",
    ".srw", ".sti", ".x3f",
})


@dataclass(frozen=True)
class AddonSpec:
    id: str
    name: str
    description: str
    executable: str
    viewer_label: str
    icon_name: str = "addon"
    installer_note: str = "Install together with GinkgoApp Setup to add this add-on."


ADDONS: tuple[AddonSpec, ...] = (
    AddonSpec(
        id=PHOTO_VIEWER_ID,
        name="Photo Viewer",
        description="Opens photos in Ginkgo with Raw Viewer.",
        executable="Raw Viewer.exe",
        viewer_label="Raw Viewer",
        icon_name="photo_viewer",
        installer_note="Select Photo Viewer during GinkgoApp Setup to install Raw Viewer.",
    ),
)

_ADDON_BY_ID = {spec.id: spec for spec in ADDONS}


def list_specs() -> tuple[AddonSpec, ...]:
    return ADDONS


def get_spec(addon_id: str) -> AddonSpec | None:
    return _ADDON_BY_ID.get(str(addon_id or "").strip().lower())


def addon_dir_candidates() -> list[str]:
    candidates: list[str] = []
    is_packaged = bool(getattr(sys, "frozen", False)) or ("__compiled__" in globals())
    if is_packaged and sys.executable:
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "add-on"))
    candidates.append(resource_path("add-on"))

    seen = set()
    unique: list[str] = []
    for path in candidates:
        norm = os.path.normcase(os.path.abspath(path))
        if norm not in seen:
            seen.add(norm)
            unique.append(os.path.abspath(path))
    return unique


def executable_path(addon_id: str) -> str:
    spec = get_spec(addon_id)
    if spec is None:
        return ""
    for folder in addon_dir_candidates():
        candidate = os.path.join(folder, spec.executable)
        if os.path.isfile(candidate):
            return candidate
    return ""


def is_installed(addon_id: str) -> bool:
    return bool(executable_path(addon_id))


def is_added(addon_id: str) -> bool:
    spec = get_spec(addon_id)
    return spec is not None and configreader.is_addon_added(spec.id)


def is_enabled(addon_id: str) -> bool:
    spec = get_spec(addon_id)
    return spec is not None and configreader.is_addon_added(spec.id) and configreader.get_addon_enabled(spec.id)


def is_active(addon_id: str) -> bool:
    return is_enabled(addon_id) and is_installed(addon_id)


def add_addon(addon_id: str) -> bool:
    spec = get_spec(addon_id)
    if spec is None:
        raise ValueError(f"Unknown add-on: {addon_id!r}")
    if not is_installed(spec.id):
        raise FileNotFoundError(f"{spec.name} ({spec.executable}) is not installed.")
    configreader.add_addon(spec.id)
    return True


def remove_addon(addon_id: str) -> None:
    spec = get_spec(addon_id)
    if spec is None:
        return
    configreader.remove_addon(spec.id)


def set_enabled(addon_id: str, enabled: bool) -> None:
    spec = get_spec(addon_id)
    if spec is None:
        raise ValueError(f"Unknown add-on: {addon_id!r}")
    if enabled:
        if not configreader.is_addon_added(spec.id):
            raise ValueError(f"Add-on {spec.name!r} has not been added yet.")
        if not is_installed(spec.id):
            raise FileNotFoundError(f"{spec.name} ({spec.executable}) is not installed.")
    configreader.set_addon_enabled(spec.id, bool(enabled))


def get_addon_entries() -> list[dict]:
    entries = []
    for spec in ADDONS:
        exe = executable_path(spec.id)
        installed = bool(exe)
        added = configreader.is_addon_added(spec.id)
        enabled = added and configreader.get_addon_enabled(spec.id)
        entries.append({
            "id": spec.id,
            "name": spec.name,
            "description": spec.description,
            "executable": spec.executable,
            "viewer_label": spec.viewer_label,
            "icon_name": spec.icon_name,
            "installer_note": spec.installer_note,
            "installed": installed,
            "exe_path": exe,
            "added": added,
            "enabled": enabled,
            "active": installed and enabled,
        })
    return entries


def is_photo_viewer_file(path: str) -> bool:
    if not path:
        return False
    return os.path.splitext(str(path))[1].lower() in PHOTO_VIEWER_EXTENSIONS


def open_photo_with_addon(path: str) -> bool:
    if not path or os.path.isdir(path) or not is_photo_viewer_file(path):
        return False
    if not is_active(PHOTO_VIEWER_ID):
        return False
    exe = executable_path(PHOTO_VIEWER_ID)
    if not exe:
        return False

    kwargs = {
        "cwd": os.path.dirname(exe) or None,
        "close_fds": True,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True

    try:
        subprocess.Popen([exe, os.path.abspath(path)], **kwargs)
        return True
    except OSError as exc:
        userdata.log(f"[ADDONS] open_photo_with_addon | Failed to launch {exe}: {exc}", "WARN")
        return False
