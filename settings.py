from __future__ import annotations

import ipaddress
import json
import math
import os
from pathlib import Path
import re
import tempfile
import threading
from dataclasses import asdict, dataclass, field

from platform_support import APP_DIR, WindowsCredentialStore, detect_obs_websocket_settings

CONFIG_PATH = APP_DIR / "config.json"
ACTIONS = {"start": "开始录制", "stop": "结束录制", "pause": "暂停录制", "resume": "继续录制"}
LOCAL_OBS_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
_THIS_NETWORK = ipaddress.IPv4Network("0.0.0.0/8")
_INVISIBLE_EDGE_CHARS = " \t\r\n\v\f\u00a0\u200b\u200c\u200d\u200e\u200f\u2060\u3000\ufeff"
_save_lock = threading.Lock()


def _parse_port(raw_value):
    if isinstance(raw_value, bool):
        return None
    if isinstance(raw_value, int):
        value = raw_value
    elif isinstance(raw_value, float):
        if not (math.isfinite(raw_value) and raw_value.is_integer()):
            return None
        value = int(raw_value)
    elif isinstance(raw_value, str):
        text_value = raw_value.strip()
        if not re.fullmatch(r"[0-9]+", text_value):
            return None
        value = int(text_value)
    else:
        return None
    return value if 1 <= value <= 65535 else None


def _unwrap_ip(parsed):
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        return parsed.ipv4_mapped
    return parsed


def is_local_obs_host(host: str) -> bool:
    candidate = host.strip()
    if candidate.startswith("[") and candidate.endswith("]"):
        candidate = candidate[1:-1]
    if candidate.casefold().rstrip(".") == "localhost":
        return True
    try:
        return _unwrap_ip(ipaddress.ip_address(candidate)).is_loopback
    except ValueError:
        return False


def validate_obs_host(raw_host):
    address = raw_host.strip(_INVISIBLE_EDGE_CHARS) or "127.0.0.1"
    if "：" in address:
        raise ValueError("OBS 地址请只填写 IP 或主机名，端口请在下方单独填写")
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() or c in "/?#@\\%\"'<>*|" for c in address):
        raise ValueError("OBS 地址请只填写 IP 或主机名")
    if not address.strip("."):
        raise ValueError("OBS 地址请只填写 IP 或主机名")
    candidate = address[1:-1] if address.startswith("[") and address.endswith("]") else address
    if "[" in address or "]" in address or ":" in address:
        if "[" in candidate or "]" in candidate:
            raise ValueError("OBS 地址请只填写 IP 或主机名，端口请在下方单独填写")
        try:
            parsed = ipaddress.IPv6Address(candidate)
        except ValueError as exc:
            raise ValueError("OBS 地址请只填写 IP 或主机名，端口请在下方单独填写") from exc
    else:
        try:
            parsed = ipaddress.ip_address(candidate)
        except ValueError:
            parsed = None
    if parsed is not None:
        unwrapped = _unwrap_ip(parsed)
        if unwrapped.is_unspecified:
            raise ValueError("0.0.0.0 / :: 是监听地址，连接本机 OBS 请填写 127.0.0.1")
        if isinstance(unwrapped, ipaddress.IPv4Address) and unwrapped in _THIS_NETWORK:
            raise ValueError("0.0.0.0/8 不是有效的目标地址，连接本机 OBS 请填写 127.0.0.1")
        if unwrapped.is_multicast:
            raise ValueError("OBS 地址不能使用组播地址，请填写单播 IP 或主机名")
        if unwrapped == ipaddress.IPv4Address("255.255.255.255"):
            raise ValueError("OBS 地址不能使用广播地址，请填写单播 IP 或主机名")
    else:
        if address.startswith(".") or ".." in address:
            raise ValueError("OBS 地址请只填写 IP 或主机名")
        host_no_dot = address[:-1] if address.endswith(".") else address
        labels = host_no_dot.split(".")
        if not labels or any(not label for label in labels):
            raise ValueError("OBS 地址请只填写 IP 或主机名")
        if labels[-1].isascii() and labels[-1].isdigit():
            raise ValueError("OBS 地址请填写有效的 IP 或主机名")
        try:
            ascii_labels = [label.encode("idna").decode("ascii") for label in labels]
        except UnicodeError as exc:
            raise ValueError("OBS 地址请只填写 IP 或主机名") from exc
        if len(".".join(ascii_labels)) > 253:
            raise ValueError("OBS 地址请只填写 IP 或主机名")
        for ascii_label in ascii_labels:
            if (not (1 <= len(ascii_label) <= 63)
                    or ascii_label.startswith("-")
                    or ascii_label.endswith("-")
                    or not all(c.isascii() and (c.isalnum() or c == "-") for c in ascii_label)):
                raise ValueError("OBS 地址请只填写 IP 或主机名")
    return address


@dataclass
class AppConfig:
    obs_host: str = "127.0.0.1"
    obs_port: int = 4455
    obs_password: str = field(default="", repr=False)
    remote_enabled: bool = True
    remote_port: int = 8765
    sound_enabled: bool = True
    sound_actions: dict = field(default_factory=lambda: dict.fromkeys(ACTIONS, True))
    alert_enabled: bool = True
    threshold_gb: float = 2.0
    theme: str = "light"
    help_seen: bool = False

    @classmethod
    def load(cls):
        host, port, detected_password = detect_obs_websocket_settings()
        try:
            stored_password = WindowsCredentialStore().read()
        except (OSError, ValueError):
            stored_password = ""
        result = cls(obs_host=host, obs_port=port, obs_password=stored_password or detected_password)
        raw = None
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict):
            if raw.get("theme") in ("light", "dark"):
                result.theme = raw["theme"]
            if isinstance(raw.get("obs_host"), str):
                try:
                    result.obs_host = validate_obs_host(raw["obs_host"])
                except ValueError:
                    result.obs_host = host
            for key in ("obs_port", "remote_port"):
                value = _parse_port(raw.get(key, getattr(result, key)))
                if value is not None:
                    setattr(result, key, value)
            if not stored_password and (not is_local_obs_host(result.obs_host) or result.obs_port != port):
                result.obs_password = ""
            for key in ("remote_enabled", "sound_enabled", "alert_enabled", "help_seen"):
                if isinstance(raw.get(key), bool):
                    setattr(result, key, raw[key])
            if isinstance(raw.get("sound_actions"), dict):
                for key in ACTIONS:
                    if isinstance(raw["sound_actions"].get(key), bool):
                        result.sound_actions[key] = raw["sound_actions"][key]
            raw_threshold = raw.get("threshold_gb", result.threshold_gb)
            if not isinstance(raw_threshold, bool):
                try:
                    threshold = float(raw_threshold)
                    if math.isfinite(threshold) and 0.1 <= threshold <= 102400:
                        rounded = round(threshold, 1)
                        if 0.1 <= rounded <= 102400:
                            result.threshold_gb = rounded
                except (TypeError, ValueError, OverflowError):
                    pass
        if result.remote_enabled and result.obs_port == result.remote_port and is_local_obs_host(result.obs_host):
            result.remote_port = 8765 if result.remote_port != 8765 else 8766
        return result

    def save(self, save_password=False):
        # Keep OBS credentials out of JSON, logs, URLs and mobile API responses.
        with _save_lock:
            payload = asdict(self)
            payload.pop("obs_password")
            try:
                previous = json.loads(CONFIG_PATH.read_text(encoding="utf-8-sig"))
                if isinstance(previous, dict):
                    # Preserve and normalize legacy hotkey preferences on migration.
                    for action in ACTIONS:
                        value = previous.get(action + "_hotkey", previous.get(action))
                        if isinstance(value, str):
                            payload[action + "_hotkey"] = value
            except (OSError, ValueError):
                pass
            CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            credential_store = WindowsCredentialStore() if save_password else None
            previous_password = None
            previous_password_valid = False
            if credential_store:
                try:
                    previous_password = credential_store.read()
                    previous_password_valid = True
                except ValueError:
                    previous_password = ""
            handle, filename = tempfile.mkstemp(prefix=".config-", suffix=".tmp", dir=CONFIG_PATH.parent)
            os.close(handle)
            temporary = Path(filename)
            credential_written = False
            try:
                # Prepare JSON before changing a credential. If the final replace
                # fails, restore the previous credential and preserve the old JSON.
                temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
                if credential_store:
                    credential_store.write(self.obs_password)
                    credential_written = True
                temporary.replace(CONFIG_PATH)
            except Exception:
                if credential_written:
                    try:
                        if previous_password_valid:
                            credential_store.write(previous_password)
                        else:
                            credential_store.delete()
                    except OSError as rollback_error:
                        raise OSError("配置保存失败，OBS 密码也未能恢复，请在连接设置中重新填写密码") from rollback_error
                raise
            finally:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass
