import base64
import hashlib
import ipaddress
import json
import os
import re
import socket
import struct
import sys
import threading
import time

from data.handled_log import log_handled as _log_handled

from config import reader as configreader
from data import userdata as userdata

from . import cipher
from .cipher import SecureChannelError, my_x25519_public_b64   # noqa: F401

try:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey, Ed25519PublicKey)
except ImportError:
    serialization = Ed25519PrivateKey = Ed25519PublicKey = None

DISCOVERY_PORT = int(configreader.discovery_portu1)
MESSAGE_PORT = int(configreader.message_portu1)
FILE_PORT = int(configreader.file_portu1)

DISCOVERY_PROTO_VERSION = 3
DISCOVERY_SIG_DOMAIN = b"fwpt-disc-v1\n"
DISCOVERY_MAX_SKEW = 60
EPK_SIG_DOMAIN = b"fwpt-epk-v1\n"
EPK_MAX_SKEW = 60
EPK_REQ_MAGIC = b"\x04EPQ"
EPK_RESP_MAGIC = b"\x04EPR"
KEY_CONFLICT_RENOTIFY = 600.0

PRESENCE_INTERVAL = 15
ANNOUNCE_DELAYS = (0.0, 2.0)
ACK_MAX_DELAY = 0.3
PRESENCE_FAIL_THRESHOLD = 2
PRESENCE_ACTIVE_INTERVAL = 10
PRESENCE_ACTIVE_MIN_INTERVAL = 10.0
PRESENCE_ACTIVE_MAX_INTERVAL = 15.0
PING_TIMEOUT = 2.5
PRESENCE_RETRY_DELAY = 1.0

NET_WATCH_INTERVAL = 3.0

MAX_MESSAGE_SIZE = 1024 * 1024
MESSAGE_FRAME_DEADLINE = 15.0
MAX_CONNECTIONS_PER_IP = 8
MAX_PEERS = 1000
NEW_PEERS_PER_IP = 3
NEW_PEERS_PER_IP_WINDOW = 60.0
NEW_PEERS_GLOBAL = 300
MAX_FILE_HEADER_SIZE = 64 * 1024
MAX_PP_BYTES = 1024 * 1024


DOWNLOAD_DIR = userdata.DOWNLOAD_DIR
PEER_PHOTO_DIR = userdata.PEER_PHOTO_DIR
PEERS_FILE = userdata.PEERS_FILE


_channel = None


def set_channel(channel):
    global _channel
    _channel = channel


def get_channel():
    if _channel is None:
        raise SecureChannelError("the secure channel is not initialized yet")
    return _channel


def is_usable_ip(ip) -> bool:
    return bool(ip) and ip != "0.0.0.0" and not ip.startswith("127.")


_VIRTUAL_IFACE_KEYWORDS = (
    "virtualbox", "vbox", "vmware", "hyper-v", "vethernet", "virtual", "wsl", "qemu", "host-only",
)


def _win_list_ipv4_adapters() -> list:
    if sys.platform != "win32":
        return []
    try:
        import ctypes
        from ctypes import wintypes

        AF_INET = 2
        GAA_FLAG_INCLUDE_PREFIX = 0x0010
        IP_ADAPTER_DHCP_ENABLED = 0x0004
        IfOperStatusUp = 1

        class _SOCKADDR(ctypes.Structure):
            _fields_ = [("sa_family", ctypes.c_ushort), ("sa_data", ctypes.c_byte * 14)]

        class _SOCKET_ADDRESS(ctypes.Structure):
            _fields_ = [("lpSockaddr", ctypes.POINTER(_SOCKADDR)), ("iSockaddrLength", ctypes.c_int)]

        class _UNICAST(ctypes.Structure):
            pass

        _UNICAST._fields_ = [
            ("Length", wintypes.ULONG),
            ("Flags", wintypes.DWORD),
            ("Next", ctypes.POINTER(_UNICAST)),
            ("Address", _SOCKET_ADDRESS),
            ("PrefixOrigin", ctypes.c_int),
            ("SuffixOrigin", ctypes.c_int),
            ("DadState", ctypes.c_int),
            ("ValidLifetime", wintypes.ULONG),
            ("PreferredLifetime", wintypes.ULONG),
            ("LeaseLifetime", wintypes.ULONG),
            ("OnLinkPrefixLength", ctypes.c_ubyte),
        ]

        class _ADAPTER(ctypes.Structure):
            pass

        _ADAPTER._fields_ = [
            ("Length", wintypes.ULONG),
            ("IfIndex", wintypes.DWORD),
            ("Next", ctypes.POINTER(_ADAPTER)),
            ("AdapterName", ctypes.c_char_p),
            ("FirstUnicastAddress", ctypes.POINTER(_UNICAST)),
            ("FirstAnycastAddress", ctypes.c_void_p),
            ("FirstMulticastAddress", ctypes.c_void_p),
            ("FirstDnsServerAddress", ctypes.c_void_p),
            ("DnsSuffix", wintypes.LPWSTR),
            ("Description", wintypes.LPWSTR),
            ("FriendlyName", wintypes.LPWSTR),
            ("PhysicalAddress", ctypes.c_ubyte * 8),
            ("PhysicalAddressLength", wintypes.DWORD),
            ("Flags", wintypes.DWORD),
            ("Mtu", wintypes.DWORD),
            ("IfType", wintypes.DWORD),
            ("OperStatus", ctypes.c_int),
        ]

        size = wintypes.ULONG(32768)
        buf = ctypes.create_string_buffer(size.value)
        fn = ctypes.windll.iphlpapi.GetAdaptersAddresses
        ret = fn(AF_INET, GAA_FLAG_INCLUDE_PREFIX, None, buf, ctypes.byref(size))
        if ret == 111:
            buf = ctypes.create_string_buffer(size.value)
            ret = fn(AF_INET, GAA_FLAG_INCLUDE_PREFIX, None, buf, ctypes.byref(size))
        if ret != 0:
            return []

        out = []
        ptr = ctypes.cast(buf, ctypes.POINTER(_ADAPTER))
        while ptr:
            a = ptr.contents
            if a.OperStatus == IfOperStatusUp:
                is_static = not bool(a.Flags & IP_ADAPTER_DHCP_ENABLED)
                fname = a.FriendlyName or ""
                desc = a.Description or ""
                u = a.FirstUnicastAddress
                while u:
                    uc = u.contents
                    if uc.Address.lpSockaddr:
                        sa = uc.Address.lpSockaddr.contents
                        if sa.sa_family == AF_INET:
                            ip = socket.inet_ntoa(bytes(b & 0xFF for b in sa.sa_data[2:6]))
                            plen = int(uc.OnLinkPrefixLength)
                            if 0 <= plen <= 32:
                                mask = str(ipaddress.IPv4Network(f"0.0.0.0/{plen}", strict=False).netmask)
                            else:
                                mask = "255.255.255.0"
                            out.append({
                                "ip": ip,
                                "mask": mask,
                                "iface": fname or desc or "Adapter",
                                "desc": desc,
                                "is_static": is_static,
                            })
                    u = uc.Next
            ptr = a.Next
        return out
    except Exception as _exc:
        userdata.log_ignored("_win_list_ipv4_adapters", _exc)
        return []


def _all_local_ipv4_set() -> set:
    ips = set()
    for a in _win_list_ipv4_adapters():
        if is_usable_ip(a["ip"]):
            ips.add(a["ip"])
    if ips:
        return ips
    try:
        import psutil
        for addrs in psutil.net_if_addrs().values():
            for a in addrs:
                if a.family == socket.AF_INET and is_usable_ip(a.address):
                    ips.add(a.address)
    except Exception:
        _log_handled("[SHARED] _all_local_ipv4_set | Could not list local addresses")
    return ips


def list_local_ipv4_interfaces(check_static: bool = True) -> list:
    items = []
    seen = set()

    win_adapters = _win_list_ipv4_adapters()
    if win_adapters:
        for a in win_adapters:
            ip = a["ip"]
            if not is_usable_ip(ip) or ip in seen:
                continue
            addr = _ipv4(ip)
            if addr is None or addr.is_loopback or addr.is_link_local:
                continue
            seen.add(ip)
            low = f"{a['iface']} {a['desc']}".lower()
            is_vpn = any(kw in low for kw in _VPN_IFACE_KEYWORDS)
            is_virtual = (not is_vpn) and any(kw in low for kw in _VIRTUAL_IFACE_KEYWORDS)
            is_lan = (not is_vpn) and addr.is_private and (addr not in VPN_CGNAT_NET)
            items.append({
                "ip": ip,
                "mask": a["mask"] or "255.255.255.0",
                "iface": a["iface"],
                "desc": a["desc"],
                "is_lan": is_lan,
                "is_virtual": is_virtual,
                "is_static": a["is_static"],
            })
    else:
        try:
            import psutil
            stats = {}
            try:
                stats = psutil.net_if_stats()
            except Exception:
                _log_handled("[SHARED] list_local_ipv4_interfaces | Could not read interface status")
            for iface, addrs in psutil.net_if_addrs().items():
                if iface in stats and not stats[iface].isup:
                    continue
                low = iface.lower()
                is_vpn = any(kw in low for kw in _VPN_IFACE_KEYWORDS)
                is_virtual = (not is_vpn) and any(kw in low for kw in _VIRTUAL_IFACE_KEYWORDS)
                for a in addrs:
                    if a.family != socket.AF_INET or not is_usable_ip(a.address) or a.address in seen:
                        continue
                    addr = _ipv4(a.address)
                    if addr is None or addr.is_loopback or addr.is_link_local:
                        continue
                    seen.add(a.address)
                    is_lan = (not is_vpn) and addr.is_private and (addr not in VPN_CGNAT_NET)
                    items.append({
                        "ip": a.address,
                        "mask": a.netmask or "255.255.255.0",
                        "iface": iface,
                        "desc": "",
                        "is_lan": is_lan,
                        "is_virtual": is_virtual,
                        "is_static": False,
                    })
        except Exception as _exc:
            userdata.log_ignored("list_local_ipv4_interfaces", _exc)

    if not items:
        fallback = get_local_ip()
        if is_usable_ip(fallback):
            items.append({
                "ip": fallback, "mask": get_netmask(fallback), "iface": "Default", "desc": "",
                "is_lan": True, "is_virtual": False, "is_static": False,
            })
    items.sort(key=lambda d: (
        not (d["is_lan"] and d["is_static"] and not d["is_virtual"]),
        not (d["is_lan"] and not d["is_virtual"]),
        not d["is_virtual"],
        d["ip"],
    ))
    return items


def get_bound_adapter_info() -> dict | None:
    """Return live info for the configured bound adapter, or None if in Auto mode."""
    try:
        bound_name, bound_ip = configreader.get_bound_adapter()
    except Exception:
        return None
    if not bound_name and not bound_ip:
        return None
    ifaces = list_local_ipv4_interfaces(check_static=False)
    if bound_ip:
        for item in ifaces:
            if item.get("ip") == bound_ip:
                return {**item, "active": True}
    if bound_name:
        low = bound_name.lower()
        for item in ifaces:
            if (item.get("iface") or "").lower() == low:
                return {**item, "active": True}
    if bound_ip and is_usable_ip(bound_ip):
        return {
            "ip": bound_ip,
            "mask": "255.255.255.0",
            "iface": bound_name or bound_ip,
            "desc": "",
            "is_lan": True,
            "is_vpn": False,
            "is_virtual": False,
            "is_static": False,
            "active": False,
        }
    return None


def get_bound_bind_ip() -> str:
    info = get_bound_adapter_info()
    if info and info.get("active") and is_usable_ip(info.get("ip")):
        return info["ip"]
    return ""


def ip_in_bound_subnet(remote_ip: str) -> bool:
    info = get_bound_adapter_info()
    if not info:
        return True
    if not info.get("active"):
        return False
    try:
        net = ipaddress.IPv4Network(f"{info['ip']}/{info.get('mask') or '255.255.255.0'}", strict=False)
        return ipaddress.IPv4Address(remote_ip) in net
    except ValueError:
        return False


def get_local_ip() -> str:
    bound_ip = get_bound_bind_ip()
    if bound_ip:
        return bound_ip
    try:
        pref = configreader.get_preferred_ip()
    except Exception:
        pref = ""
    if pref and is_usable_ip(pref):
        active = _all_local_ipv4_set()
        if not active or pref in active:
            return pref
    for target in (("<broadcast>", 0), ("10.255.255.255", 1),
                   ("192.168.255.255", 1), ("8.8.8.8", 80)):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.connect(target)
            ip = s.getsockname()[0]
            if is_usable_ip(ip):
                return ip
        except OSError:
            _log_handled("[SHARED] get_local_ip | Local address probe failed", throttle=True)
        finally:
            s.close()
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if is_usable_ip(ip):
            return ip
    except OSError:
        _log_handled("[SHARED] get_local_ip | Host lookup failed", throttle=True)
    return "127.0.0.1"


def get_netmask(local_ip: str, default: str = "255.255.255.0") -> str:
    try:
        for a in _win_list_ipv4_adapters():
            if a.get("ip") == local_ip and a.get("mask"):
                return a["mask"]
    except Exception as _exc:
        userdata.log_ignored("get_netmask", _exc)
    try:
        import psutil
        for addrs in psutil.net_if_addrs().values():
            for a in addrs:
                if a.family == socket.AF_INET and a.address == local_ip and a.netmask:
                    return a.netmask
    except ImportError:
        _log_handled("[SHARED] get_netmask | Using default netmask", "DEBUG")
    except Exception as _exc:
        userdata.log_ignored("get_netmask", _exc)
    return default


def get_broadcast_addr(local_ip: str, netmask: str = "255.255.255.0") -> str:
    try:
        ip_int = struct.unpack("!I", socket.inet_aton(local_ip))[0]
        mask_int = struct.unpack("!I", socket.inet_aton(netmask))[0]
        broadcast_int = ip_int | (~mask_int & 0xFFFFFFFF)
        return socket.inet_ntoa(struct.pack("!I", broadcast_int))
    except OSError:
        return "255.255.255.255"


_VPN_IFACE_KEYWORDS = ("vpn", "tailscale", "zerotier", "wireguard", "hamachi")


def get_local_ipv4_networks() -> list:
    bound = get_bound_adapter_info()
    if bound is not None:
        if bound.get("active") and is_usable_ip(bound.get("ip")):
            mask = bound.get("mask") or "255.255.255.0"
            return [(bound["ip"], mask, get_broadcast_addr(bound["ip"], mask))]
        return []
    nets = []
    seen = set()
    win_adapters = _win_list_ipv4_adapters()
    if win_adapters:
        for a in win_adapters:
            low = f"{a['iface']} {a['desc']}".lower()
            if any(kw in low for kw in _VPN_IFACE_KEYWORDS):
                continue
            ip = a["ip"]
            if not is_usable_ip(ip):
                continue
            addr = _ipv4(ip)
            if (addr is None or not addr.is_private or addr.is_loopback
                    or addr.is_link_local or addr in VPN_CGNAT_NET):
                continue
            mask = a["mask"] or "255.255.255.0"
            key = (ip, mask)
            if key not in seen:
                seen.add(key)
                nets.append((ip, mask, get_broadcast_addr(ip, mask)))
    else:
        try:
            import psutil
            for iface, addrs in psutil.net_if_addrs().items():
                low = iface.lower()
                if any(kw in low for kw in _VPN_IFACE_KEYWORDS):
                    continue
                for a in addrs:
                    if a.family != socket.AF_INET or not is_usable_ip(a.address):
                        continue
                    addr = _ipv4(a.address)
                    if (addr is None or not addr.is_private or addr.is_loopback
                            or addr.is_link_local or addr in VPN_CGNAT_NET):
                        continue
                    mask = a.netmask or "255.255.255.0"
                    bcast = get_broadcast_addr(a.address, mask)
                    key = (a.address, mask)
                    if key not in seen:
                        seen.add(key)
                        nets.append((a.address, mask, bcast))
        except ImportError:
            _log_handled("[SHARED] get_local_ipv4_networks | Using fallback network list", "DEBUG")
        except Exception as _exc:
            userdata.log_ignored("get_local_ipv4_networks", _exc)
    if not nets:
        ip = get_local_ip()
        if is_usable_ip(ip):
            mask = get_netmask(ip)
            nets.append((ip, mask, get_broadcast_addr(ip, mask)))
    return nets


VPN_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")


def _ipv4(ip):
    try:
        addr = ipaddress.ip_address(str(ip).strip())
    except ValueError:
        return None
    return addr if addr.version == 4 else None


def _lan_network(local_ip, netmask):
    try:
        net = ipaddress.ip_network(f"{str(local_ip).strip()}/{str(netmask).strip()}", strict=False)
    except ValueError:
        return None
    return net if net.version == 4 else None


def is_lan_ip(peer_ip, local_ip, netmask) -> bool:
    addr, lan = _ipv4(peer_ip), _lan_network(local_ip, netmask)
    return addr is not None and lan is not None and addr in lan and addr not in VPN_CGNAT_NET


def is_any_local_lan_ip(peer_ip: str) -> bool:
    for ip, mask, _bcast in get_local_ipv4_networks():
        if is_lan_ip(peer_ip, ip, mask):
            return True
    return False


def is_vpn_ip(peer_ip: str, local_ip: str, netmask: str) -> bool:
    addr = _ipv4(peer_ip)
    if addr is None:
        return False
    if addr in VPN_CGNAT_NET:
        return True
    if addr.is_loopback or addr.is_unspecified or addr.is_link_local:
        return False
    lan = _lan_network(local_ip, netmask)
    return lan is not None and addr not in lan


def _apply_epk_response(blob: bytes, target_ip: str, peer_id=None) -> bool:
    if not blob or blob[:4] != EPK_RESP_MAGIC:
        return False
    bundle = verify_epk_bundle(blob[4:])
    if bundle is None:
        return False
    if peer_id is not None and bundle["id"] != peer_id:
        return False
    try:
        ch = get_channel()
        reg = getattr(ch, "_registry", None)
        apply_fn = getattr(reg, "apply_epk_bundle", None)
        if apply_fn is None:
            return False
        return bool(apply_fn(
            bundle, target_ip,
            require_signed=require_signed_discovery(),
            allow_roaming=allow_ip_roaming(),
            ignore_key_change=ignore_key_change(),
        ))
    except Exception:
        return False


def try_read_epk_response(sock: socket.socket, target_ip: str, peer_id=None, timeout: float = 1.5) -> bool:
    try:
        sock.settimeout(timeout)
        hdr = _recv_exact(sock, 4)
        n = int.from_bytes(hdr, "big")
        if n <= 4 or n > 16384:
            return False
        resp = _recv_exact(sock, n)
        return _apply_epk_response(resp, target_ip, peer_id=peer_id)
    except (OSError, ConnectionError, ValueError):
        return False


def exchange_epk_tcp(target_ip: str, peer_id=None, timeout: float = 3.0) -> bool:
    if force_disable_ephemeral_key():
        return False
    try:
        ch = get_channel()
        epk_b64 = ch.ephemeral.current_public_b64()
        if not epk_b64:
            return False
        body = EPK_REQ_MAGIC + make_epk_bundle(ch._my_id, epk_b64)
    except Exception:
        return False
    frame = len(body).to_bytes(4, "big") + body
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        bind_ip = get_bound_bind_ip()
        if bind_ip:
            try:
                sock.bind((bind_ip, 0))
            except OSError:
                pass
        sock.connect((target_ip, MESSAGE_PORT))
        sock.sendall(frame)
        return try_read_epk_response(sock, target_ip, peer_id=peer_id, timeout=timeout)
    except OSError:
        return False
    finally:
        sock.close()


def _seal_payload(raw_json: bytes, target_ip: str, peer_id=None) -> bytes:
    if peer_id is not None:
        return get_channel().seal_for_peer(peer_id, target_ip, raw_json)
    return get_channel().seal_for_ip(target_ip, raw_json)


_NO_EPK_PROBE_TYPES = frozenset({"ping", "pong", "typing", "message_ack", "group_check", "group_ack"})


def _should_probe_epk_before_send(peer_id, port: int, payload: dict) -> bool:
    if peer_id is None or port != MESSAGE_PORT or force_disable_ephemeral_key():
        return False
    if payload.get("type") in _NO_EPK_PROBE_TYPES:
        return False
    try:
        reg = getattr(get_channel(), "_registry", None)
        if reg is None:
            return False
        get_status = getattr(reg, "get_epk_status", None)
        can_probe = getattr(reg, "can_probe_epk", None)
        if get_status is None or can_probe is None:
            return False
        return get_status(peer_id) == "epk" and can_probe(peer_id)
    except Exception:
        return False


def _send_framed_tcp(target_ip: str, port: int, payload: dict, timeout: float = 5.0, peer_id=None) -> bool:
    raw_json = json.dumps(payload).encode("utf-8")
    if _should_probe_epk_before_send(peer_id, port, payload):
        if not exchange_epk_tcp(target_ip, peer_id=peer_id, timeout=min(timeout, 2.5)):
            try:
                mark_failed = getattr(getattr(get_channel(), "_registry", None), "mark_epk_probe_failed", None)
                if mark_failed is not None:
                    mark_failed(peer_id)
            except Exception:
                _log_handled("[SHARED] _send_framed_tcp | Could not record failed key probe")
    try:
        data = _seal_payload(raw_json, target_ip, peer_id=peer_id)
    except Exception as e:
        userdata.log(f"[WARN] Packet encryption failed, not sent to {target_ip}: {type(e).__name__}: {e}")
        return False

    for attempt in range(2):
        length_prefix = len(data).to_bytes(4, "big")
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        needs_retry = False
        try:
            sock.settimeout(timeout)
            bind_ip = get_bound_bind_ip()
            if bind_ip:
                try:
                    sock.bind((bind_ip, 0))
                except OSError:
                    pass
            sock.connect((target_ip, port))
            sock.sendall(length_prefix)
            sock.sendall(data)
            try:
                sock.shutdown(socket.SHUT_WR)
            except OSError:
                _log_handled("[SHARED] _send_framed_tcp | Socket write shutdown failed")
            if attempt == 0 and data[:4] == cipher.FS_MAGIC:
                if try_read_epk_response(sock, target_ip, peer_id=peer_id, timeout=min(timeout, 1.5)):
                    needs_retry = True
        except OSError:
            return False
        finally:
            sock.close()
        if needs_retry:
            exchange_epk_tcp(target_ip, peer_id=peer_id, timeout=min(timeout, 2.0))
            try:
                data = _seal_payload(raw_json, target_ip, peer_id=peer_id)
            except Exception as e:
                userdata.log(f"[WARN] Packet re-seal failed for {target_ip}: {type(e).__name__}: {e}")
                return False
            continue
        return True
    return False


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    chunks = []
    remaining = n
    while remaining > 0:
        chunk = sock.recv(min(remaining, 65536))
        if not chunk:
            raise ConnectionError("Connection closed before all data was received.")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def run_async(target, *args, **kwargs) -> threading.Thread:
    thread = threading.Thread(target=target, args=args, kwargs=kwargs, daemon=True)
    thread.start()
    return thread


def prepare_listen_socket(sock: socket.socket):
    if os.name != "nt":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)


def check_ports_available() -> list:
    errors = []
    checks = [
        ("Discovery", DISCOVERY_PORT, socket.SOCK_DGRAM),
        ("Message", MESSAGE_PORT, socket.SOCK_STREAM),
        ("File Transfer", FILE_PORT, socket.SOCK_STREAM),
    ]
    for label, port, sock_type in checks:
        test_sock = socket.socket(socket.AF_INET, sock_type)
        prepare_listen_socket(test_sock)
        try:
            test_sock.bind(("", port))
        except OSError as e:
            errors.append(f"The {label} port ({port}) cannot be used: {e}")
        finally:
            test_sock.close()
    return errors


def ip_reply_presence_enabled() -> bool:
    value = getattr(configreader, "ip_reply_presence", None)
    if value is None:
        try:
            value = configreader.config.getboolean("network", "ip_reply_presence", fallback=False)
        except Exception:
            value = False
    return bool(value)


def my_pp_version() -> str:
    try:
        st = os.stat(configreader.my_pp_path)
        return f"{st.st_size:x}-{int(st.st_mtime):x}"
    except (OSError, TypeError, ValueError):
        return ""


_identity_lock = threading.Lock()
_identity = None
_identity_error = ""


def _load_identity():
    global _identity, _identity_error
    with _identity_lock:
        if _identity is not None:
            return _identity
        _identity = (None, "")
        if Ed25519PrivateKey is None:
            _identity_error = "the 'cryptography' package is not installed."
            return _identity
        stored = (getattr(configreader, "ed25519_private_key", "") or "").strip()
        if not stored:
            _identity_error = "the identity key is missing from secrets.dat."
            return _identity
        try:
            raw = base64.b64decode(stored, validate=True)
            if len(raw) != 32:
                raise ValueError(f"panjang {len(raw)} byte, seharusnya 32")
            private = Ed25519PrivateKey.from_private_bytes(raw)
            public_raw = private.public_key().public_bytes(
                serialization.Encoding.Raw, serialization.PublicFormat.Raw)
            _identity = (private, base64.b64encode(public_raw).decode("ascii"))
        except Exception as e:
            _identity_error = f"the identity key in secrets.dat is invalid: {e}"
        return _identity


def identity_available() -> bool:
    return _load_identity()[0] is not None


def identity_error() -> str:
    _load_identity()
    return _identity_error


def my_public_key_b64() -> str:
    return _load_identity()[1]


def require_signed_discovery() -> bool:
    try:
        return configreader.config.getboolean("security", "require_signed_discovery", fallback=True)
    except Exception:
        return True


def allow_ip_roaming() -> bool:
    return configreader.get_allow_ip_roaming()


def udp_broadcast_enabled() -> bool:
    return configreader.get_udp_broadcast_enabled()


def force_disable_ephemeral_key() -> bool:
    try:
        return bool(configreader.get_force_disable_ephemeral_key())
    except Exception:
        return False


def forward_secrecy_strict() -> bool:
    if force_disable_ephemeral_key():
        return False
    try:
        return configreader.get_forward_secrecy_enabled()
    except Exception:
        return True


def allow_broadcast_discovery() -> bool:
    try:
        return configreader.get_allow_broadcast_discovery()
    except Exception:
        return True


def ignore_key_change() -> bool:
    try:
        return configreader.get_ignore_key_change()
    except Exception:
        return False


def id_change_mode() -> str:
    try:
        mode = configreader.get_id_change_mode()
        return mode if mode in ("notify", "ask", "verify") else "ask"
    except Exception:
        return "ask"


def canonical_discovery(fields: dict) -> bytes:
    body = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return DISCOVERY_SIG_DOMAIN + body.encode("ascii")


def sign_discovery(fields: dict) -> str:
    private = _load_identity()[0]
    if private is None:
        raise RuntimeError("Ed25519 identity is not available")
    return base64.b64encode(private.sign(canonical_discovery(fields))).decode("ascii")


def decode_public_key(pk_b64):
    if not isinstance(pk_b64, str) or len(pk_b64) != 44:
        return None
    try:
        raw = base64.b64decode(pk_b64, validate=True)
    except ValueError:
        return None
    if len(raw) != 32 or base64.b64encode(raw).decode("ascii") != pk_b64:
        return None
    return raw


def verify_discovery(fields: dict, sig_b64, pk_b64) -> bool:
    if Ed25519PublicKey is None:
        return False
    raw = decode_public_key(pk_b64)
    if raw is None or not isinstance(sig_b64, str):
        return False
    try:
        sig = base64.b64decode(sig_b64, validate=True)
        if len(sig) != 64:
            return False
        Ed25519PublicKey.from_public_bytes(raw).verify(sig, canonical_discovery(fields))
        return True
    except Exception:
        return False


def _canonical_epk(fields: dict) -> bytes:
    body = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return EPK_SIG_DOMAIN + body.encode("ascii")


def make_epk_bundle(my_id: str, epk_b64: str) -> bytes:
    private = _load_identity()[0]
    if private is None:
        raise RuntimeError("Ed25519 identity is not available")
    fields = {
        "type": "epk_bundle",
        "id": my_id,
        "pk": my_public_key_b64(),
        "xpk": my_x25519_public_b64(),
        "epk": epk_b64,
        "ts": int(time.time()),
    }
    fields["sig"] = base64.b64encode(private.sign(_canonical_epk(fields))).decode("ascii")
    return json.dumps(fields, separators=(",", ":")).encode("utf-8")


def verify_epk_bundle(raw: bytes):
    if Ed25519PublicKey is None or not isinstance(raw, (bytes, bytearray)) or len(raw) > 8192:
        return None
    try:
        pkt = json.loads(raw.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(pkt, dict) or pkt.get("type") != "epk_bundle":
        return None
    peer_id = pkt.get("id")
    pk_b64 = pkt.get("pk")
    xpk_b64 = pkt.get("xpk")
    epk_b64 = pkt.get("epk")
    sig_b64 = pkt.get("sig")
    ts = pkt.get("ts")
    if not isinstance(peer_id, str) or not peer_id or len(peer_id) > 64:
        return None
    if not isinstance(ts, int) or isinstance(ts, bool) or abs(time.time() - ts) > EPK_MAX_SKEW:
        return None
    if not all(decode_public_key(k) is not None for k in (pk_b64, xpk_b64, epk_b64)):
        return None
    if not isinstance(sig_b64, str):
        return None
    unsigned = {k: v for k, v in pkt.items() if k != "sig"}
    try:
        pk_raw = decode_public_key(pk_b64)
        sig = base64.b64decode(sig_b64, validate=True)
        if len(sig) != 64:
            return None
        Ed25519PublicKey.from_public_bytes(pk_raw).verify(sig, _canonical_epk(unsigned))
    except Exception:
        return None
    return pkt


def key_fingerprint(pk_b64) -> str:
    raw = decode_public_key(pk_b64)
    if raw is None:
        return "?"
    digest = hashlib.sha256(raw).hexdigest().upper()[:32]
    return " ".join(digest[i:i + 4] for i in range(0, 32, 4))


INVITE_SCHEME = "ginkgo://"
INVITE_FP_SOURCE = "invite-token"
_FP32_RE = re.compile(r"[0-9a-fA-F]{32}")


def make_invite_token(ip: str, peer_id: str, fp_hex: str) -> str:
    return f"{INVITE_SCHEME}{ip}|{peer_id}|{fp_hex}"


def parse_invite_token(text):
    if not isinstance(text, str):
        return None
    t = text.strip()
    if len(t) > 256 or not t.lower().startswith(INVITE_SCHEME):
        return None
    parts = [p.strip() for p in t[len(INVITE_SCHEME):].split("|")]
    if len(parts) != 3:
        return None
    ip, peer_id, fp = parts
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if (addr.version != 4 or addr.is_unspecified or addr.is_loopback or addr.is_multicast
            or ip == "255.255.255.255"):
        return None
    if not peer_id or len(peer_id) > 64 or not peer_id.isprintable() or any(c.isspace() for c in peer_id):
        return None
    if not _FP32_RE.fullmatch(fp):
        return None
    return {"ip": str(addr), "id": peer_id, "fp": fp.lower()}


def parse_fingerprint(text) -> str:
    if not isinstance(text, str):
        return ""
    t = text.strip()
    if not t or len(t) > 256:
        return ""
    token = parse_invite_token(t)
    if token is not None:
        return token["fp"]
    if len(t) == 44 and decode_public_key(t) is not None:
        return fingerprint_hex(t)
    compact = re.sub(r"[\s:\-]", "", t)
    return compact.lower() if _FP32_RE.fullmatch(compact) else ""


def fingerprint_hex(pk_b64) -> str:
    raw = decode_public_key(pk_b64)
    if raw is None:
        return ""
    return hashlib.sha256(raw).hexdigest()[:32]
