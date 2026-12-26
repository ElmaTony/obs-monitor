from __future__ import annotations

import hmac
import ipaddress
import json
import socket
import sys
import threading
import time
from concurrent.futures import CancelledError, TimeoutError as FutureTimeout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from obs_controller import OBSResultUnknownError
from pairing import PairingIdentity, PairingRevokedError
from version import VERSION

PAIRING_COOKIE = "obs_monitor_pairing"
PAIRING_MAX_AGE = 365 * 24 * 60 * 60


class RemoteStoppedError(RuntimeError):
    pass


class _RemoteHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = sys.platform != "win32"
    block_on_close = False
    request_queue_size = 16

    def __init__(self, server_address, RequestHandlerClass):
        self._concurrency_slots = threading.BoundedSemaphore(32)
        super().__init__(server_address, RequestHandlerClass)

    def process_request(self, request, client_address):
        if not self._concurrency_slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._concurrency_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._concurrency_slots.release()

    def handle_error(self, request, client_address):
        pass


def _has_valid_explicit_port(netloc: str) -> bool:
    if netloc.startswith("["):
        end = netloc.find("]")
        if end < 0:
            return False
        rest = netloc[end + 1 :]
        if not rest:
            return True
        if not rest.startswith(":"):
            return False
        port_text = rest[1:]
    elif ":" in netloc:
        _, port_text = netloc.rsplit(":", 1)
    else:
        return True
    return bool(port_text) and port_text.isascii() and port_text.isdigit() and not port_text.startswith("0")


def _same_origin(origin, host_header):
    if not origin or not host_header:
        return False
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() or c in "?#" for c in origin):
        return False
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() or c in "?#" for c in host_header):
        return False
    try:
        parsed_origin = urlsplit(origin)
        parsed_host = urlsplit("http://" + host_header)
        if not _has_valid_explicit_port(parsed_origin.netloc) or not _has_valid_explicit_port(parsed_host.netloc):
            return False
        raw_origin_port = parsed_origin.port
        raw_host_port = parsed_host.port
        origin_port = 80 if raw_origin_port is None else raw_origin_port
        host_port = 80 if raw_host_port is None else raw_host_port
    except ValueError:
        return False
    if not (1 <= origin_port <= 65535 and 1 <= host_port <= 65535):
        return False
    if (parsed_origin.scheme.casefold() != "http" or parsed_origin.path != ""
            or parsed_origin.query or parsed_origin.fragment
            or parsed_origin.username is not None or parsed_origin.password is not None):
        return False
    if (parsed_host.path or parsed_host.query or parsed_host.fragment
            or parsed_host.username is not None or parsed_host.password is not None):
        return False
    if not parsed_origin.hostname or not parsed_host.hostname:
        return False
    if parsed_origin.hostname.casefold() != parsed_host.hostname.casefold():
        return False
    return origin_port == host_port


def _public_state(state):
    if not isinstance(state, dict) or "last_file" not in state:
        return state
    return {key: value for key, value in state.items() if key != "last_file"}


# VPN benchmark addresses (198.18/15) and RFC 1122 "this network" (0/8) are not reachable from a phone's Wi-Fi.
_BENCHMARK_NETWORK = ipaddress.ip_network("198.18.0.0/15")
_THIS_NETWORK = ipaddress.ip_network("0.0.0.0/8")
_RFC1918_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)


def _is_rfc1918(parsed):
    return any(parsed in network for network in _RFC1918_NETWORKS)


def _parse_usable_lan_ipv4(ip):
    try:
        parsed = ipaddress.IPv4Address(ip)
    except ValueError:
        return None
    if (parsed.is_loopback or parsed.is_link_local or parsed.is_unspecified
            or parsed.is_multicast or parsed.is_reserved or parsed in _BENCHMARK_NETWORK
            or parsed in _THIS_NETWORK):
        return None
    return parsed


def lan_addresses():
    addresses = []
    preferred = None
    rfc1918_172 = _RFC1918_NETWORKS[1]
    for target in ("192.0.2.1", "192.168.1.1", "10.0.0.1", "172.16.0.1"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.connect((target, 80))
                candidate = probe.getsockname()[0]
                parsed = _parse_usable_lan_ipv4(candidate)
        except (OSError, ValueError):
            continue
        if parsed is None:
            continue
        addresses.append(candidate)
        if _is_rfc1918(parsed):
            preferred = candidate
            break
    try:
        addresses.extend(socket.gethostbyname_ex(socket.gethostname())[2])
    except OSError:
        pass
    if not any(_parse_usable_lan_ipv4(ip) is not None for ip in addresses):
        try:
            infos = socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
            addresses.extend(info[4][0] for info in infos if info[4])
        except OSError:
            pass
    valid = []
    for ip in dict.fromkeys(addresses):
        parsed = _parse_usable_lan_ipv4(ip)
        if parsed is None:
            continue
        valid.append((ip, parsed))

    def sort_key(item):
        ip, parsed = item
        is_lan = _is_rfc1918(parsed)
        sub_rank = 0 if ip.startswith("192.168.") else 1 if ip.startswith("10.") else 2 if parsed in rfc1918_172 else 3
        return (not is_lan, ip != preferred, sub_rank)

    return [ip for ip, _ in sorted(valid, key=sort_key)]


class RemoteServer:
    def __init__(self, controller, host="0.0.0.0", port=8765, identity=None):
        self.controller, self.host, self.port = controller, host, port
        self.identity = identity or PairingIdentity()
        self.server = None
        self.thread = None
        self._accepting = threading.Event()
        self._dispatch_lock = threading.RLock()

    @property
    def token(self):
        return self.identity.token

    def reset_pairing(self):
        return self.identity.rotate()

    def dispatch(self, token, operation):
        with self._dispatch_lock:
            if not self._accepting.is_set():
                raise RemoteStoppedError("手机遥控已关闭，操作未执行")
            return self.identity.run_if_current(token, operation)

    def url(self, address=None):
        address = address or next(iter(lan_addresses()), "127.0.0.1")
        host = f"[{address}]" if ":" in address and not address.startswith("[") else address
        return f"http://{host}:{self.port}/#token={self.token}"

    def start(self):
        if self.server:
            return
        owner = self
        page = (Path(__file__).parent / "mobile.html").read_bytes().replace(b"__APP_VERSION__", VERSION.encode("ascii"))

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                self.connection.settimeout(10)

            def log_message(self, *args):
                pass  # Never log tokens, connection settings, or request payloads.

            def send_error(self, code, message=None, explain=None):
                text_map = {
                    400: "请求格式无效",
                    405: "不支持的请求方法",
                    414: "请求地址过长",
                    431: "请求头过大",
                    501: "不支持的请求方法",
                }
                status = code if isinstance(code, int) and 400 <= code <= 599 else 400
                self.send_payload(
                    status,
                    {"ok": False, "message": text_map.get(status, "请求无法处理")},
                    head_only=(getattr(self, "command", None) == "HEAD"),
                )

            def send_payload(self, status, payload, content_type="application/json; charset=utf-8", forget=False, head_only=False):
                data = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", content_type)
                    if status != 204:
                        self.send_header("Content-Length", str(len(data)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
                    self.send_header("Connection", "close")
                    if forget:
                        self.send_header("Set-Cookie", f"{PAIRING_COOKIE}=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict")
                    elif (200 <= status < 300 and owner._accepting.is_set()
                          and getattr(self, "_renew_pairing", False)
                          and hmac.compare_digest(self._pairing_token, owner.token)):
                        self.send_header("Set-Cookie", f"{PAIRING_COOKIE}={self._pairing_token}; Path=/; Max-Age={PAIRING_MAX_AGE}; HttpOnly; SameSite=Strict")
                    self.end_headers()
                    if not head_only and status != 204:
                        self.wfile.write(data)
                except OSError:
                    pass  # A phone may cancel a superseded poll or leave the page.
                finally:
                    self.close_connection = True

            def authenticated(self, head_only=False):
                if not owner._accepting.is_set():
                    self.send_payload(503, {"ok": False, "message": "手机遥控已关闭"}, head_only=head_only)
                    return False
                sec_sites = self.headers.get_all("Sec-Fetch-Site") or ()
                if any(value.strip().casefold() not in ("same-origin", "none") for value in sec_sites):
                    self.send_payload(403, {"ok": False, "message": "请求来源无效"}, head_only=head_only)
                    return False
                hosts = self.headers.get_all("Host") or ()
                if len(hosts) > 1:
                    self.send_payload(403, {"ok": False, "message": "请求来源无效"}, head_only=head_only)
                    return False
                origins = self.headers.get_all("Origin") or ()
                if origins and (len(origins) != 1 or len(hosts) != 1 or not _same_origin(origins[0], hosts[0])):
                    self.send_payload(403, {"ok": False, "message": "请求来源无效"}, head_only=head_only)
                    return False
                token_headers = self.headers.get_all("X-OBS-Token") or ()
                if len(token_headers) > 1:
                    self.send_payload(400, {"ok": False, "message": "请求格式无效"}, head_only=head_only)
                    return False
                provided = token_headers[0] if token_headers else ""
                pairing_cookies = []
                for header_value in self.headers.get_all("Cookie") or ():
                    for part in header_value.split(";"):
                        name, sep, raw_value = part.partition("=")
                        if sep and name.strip() == PAIRING_COOKIE:
                            pairing_cookies.append(raw_value.strip())
                token_at_auth = owner.token
                expected = token_at_auth.encode("ascii")
                header_match = bool(provided) and hmac.compare_digest(provided.encode("utf-8"), expected)
                cookie_match = any(
                    bool(value) and '"' not in value and hmac.compare_digest(value.encode("utf-8"), expected)
                    for value in pairing_cookies
                )
                if not (header_match or cookie_match):
                    self.send_payload(
                        401,
                        {"ok": False, "message": "此浏览器尚未配对，或电脑已重置配对。请粘贴电脑中的完整控制链接，或扫码连接。"},
                        forget=bool(pairing_cookies),
                        head_only=head_only,
                    )
                    return False
                self._pairing_token = token_at_auth
                self._used_header_token = header_match
                self._used_cookie = cookie_match
                self._renew_pairing = not cookie_match or len(pairing_cookies) > 1
                return True

            def do_GET(self):
                path = urlsplit(self.path).path
                if path == "/":
                    self.send_payload(200, page, "text/html; charset=utf-8")
                elif path == "/api/status":
                    if self.authenticated():
                        self.send_payload(200, _public_state(owner.controller.snapshot()))
                elif path == "/favicon.ico":
                    self.send_payload(204, b"", "image/x-icon")
                else:
                    self.send_payload(404, {"ok": False, "message": "页面不存在"})

            def do_HEAD(self):
                path = urlsplit(self.path).path
                if path == "/":
                    self.send_payload(200, page, "text/html; charset=utf-8", head_only=True)
                elif path == "/api/status":
                    if self.authenticated(head_only=True):
                        self.send_payload(200, _public_state(owner.controller.snapshot()), head_only=True)
                elif path == "/favicon.ico":
                    self.send_payload(204, b"", "image/x-icon", head_only=True)
                else:
                    self.send_payload(404, {"ok": False, "message": "页面不存在"}, head_only=True)

            def do_POST(self):
                if not self.authenticated():
                    return
                if self.headers.get("Transfer-Encoding") is not None:
                    self.send_payload(400, {"ok": False, "message": "请求格式无效"})
                    return
                ctypes = self.headers.get_all("Content-Type") or ()
                if len(ctypes) > 1:
                    self.send_payload(400, {"ok": False, "message": "请求格式无效"})
                    return
                raw_ctype = ctypes[0] if ctypes else ""
                ctype = raw_ctype.split(";", 1)[0].strip().casefold()
                if (ctype and ctype != "application/json") or (not ctype and not getattr(self, "_used_header_token", False)):
                    self.send_payload(400, {"ok": False, "message": "请求格式无效"})
                    return
                try:
                    raw_lengths = self.headers.get_all("Content-Length") or ()
                    if len(raw_lengths) != 1:
                        raise ValueError("请求长度无效")
                    raw_length = raw_lengths[0].strip()
                    if not (raw_length.isascii() and raw_length.isdigit()):
                        raise ValueError("请求长度无效")
                    length = int(raw_length)
                    if not 0 < length <= 4096:
                        raise ValueError("请求长度无效")
                    read_deadline = time.monotonic() + 10.0
                    read_chunk = getattr(self.rfile, "read1", self.rfile.read)
                    chunks = []
                    remaining_bytes = length
                    try:
                        while remaining_bytes > 0:
                            left = read_deadline - time.monotonic()
                            if left <= 0:
                                raise TimeoutError("读取请求体超时")
                            self.connection.settimeout(max(0.05, left))
                            chunk = read_chunk(remaining_bytes)
                            if not chunk:
                                break
                            chunks.append(chunk)
                            remaining_bytes -= len(chunk)
                    finally:
                        try:
                            self.connection.settimeout(10)
                        except OSError:
                            pass
                    body = b"".join(chunks)
                    if len(body) != length:
                        raise ValueError("请求内容不完整")
                    data = json.loads(body)
                    if not isinstance(data, dict):
                        raise ValueError("请求格式无效")
                except (ValueError, TypeError, RecursionError):
                    self.send_payload(400, {"ok": False, "message": "请求格式无效"})
                    return
                except OSError:
                    self.send_payload(408, {"ok": False, "message": "接收请求超时或连接已断开，操作未执行"})
                    return
                # Reading a slow request body can overlap a desktop pairing reset.
                # Do not let an already revoked credential change recording/settings.
                if not owner._accepting.is_set():
                    self.send_payload(503, {"ok": False, "message": "手机遥控已关闭，操作未执行"})
                    return
                if not hmac.compare_digest(self._pairing_token, owner.token):
                    self.send_payload(
                        401,
                        {"ok": False, "message": "配对已重置，请使用电脑中的新链接重新连接"},
                        forget=bool(getattr(self, "_used_cookie", False)),
                    )
                    return
                path = urlsplit(self.path).path
                if path == "/api/control":
                    if data.get("action") not in ("start", "stop", "pause", "resume"):
                        self.send_payload(400, {"ok": False, "message": "操作无效"})
                        return
                    accepted, future = self.dispatch_operation(lambda: owner.controller.submit(data["action"]))
                    if not accepted:
                        return

                    def send_control_result(done_future):
                        try:
                            payload = done_future.result(timeout=0)
                        except CancelledError:
                            self.send_payload(
                                409,
                                {
                                    "ok": False,
                                    "message": "操作已取消，请稍后重试",
                                    "state": _public_state(owner.controller.snapshot()),
                                },
                            )
                        except OBSResultUnknownError as real_exc:
                            self.send_payload(
                                502,
                                {
                                    "ok": False,
                                    "uncertain": True,
                                    "message": str(real_exc) or "连接中断，操作结果未知；请查看 OBS 状态后再操作",
                                },
                            )
                        except Exception as real_exc:
                            self.send_payload(
                                409,
                                {
                                    "ok": False,
                                    "message": str(real_exc) or "操作失败",
                                    "state": _public_state(owner.controller.snapshot()),
                                },
                            )
                        else:
                            if isinstance(payload, dict) and "state" in payload:
                                payload = {**payload, "state": _public_state(payload["state"])}
                            self.send_payload(200, payload)

                    started = time.monotonic()
                    timeout_budget = owner.controller.control_timeout
                    while True:
                        timeout_budget = max(timeout_budget, owner.controller.control_timeout)
                        try:
                            remaining = timeout_budget - (time.monotonic() - started)
                            result = future.result(timeout=max(0, min(0.25, remaining)))
                        except FutureTimeout:
                            if future.done():
                                send_control_result(future)
                                break
                            if not owner._accepting.is_set():
                                future.cancel()
                                self.send_payload(503, {"ok": False, "message": "手机遥控已关闭，请在电脑端确认操作状态"})
                                break
                            if not hmac.compare_digest(self._pairing_token, owner.token):
                                future.cancel()
                                self.send_payload(
                                    401,
                                    {"ok": False, "message": "配对已重置，请使用电脑中的新链接重新连接"},
                                    forget=bool(getattr(self, "_used_cookie", False)),
                                )
                                break
                            # The controller refreshes the frame rate after dispatch.
                            # Keep the timeout budget monotonic so settling completion
                            # never shrinks the remaining wait mid-flight.
                            timeout_budget = max(timeout_budget, owner.controller.control_timeout)
                            if time.monotonic() - started < timeout_budget:
                                continue
                            cancelled = future.cancel()
                            if not cancelled and future.done():
                                send_control_result(future)
                                break
                            message = "操作已取消，请稍后重试" if cancelled else "操作结果尚未确认，请查看 OBS 当前状态后再操作"
                            self.send_payload(504, {"ok": False, "message": message})
                            break
                        except CancelledError:
                            self.send_payload(
                                409,
                                {
                                    "ok": False,
                                    "message": "操作已取消，请稍后重试",
                                    "state": _public_state(owner.controller.snapshot()),
                                },
                            )
                            break
                        except OBSResultUnknownError as exc:
                            self.send_payload(
                                502,
                                {
                                    "ok": False,
                                    "uncertain": True,
                                    "message": str(exc) or "连接中断，操作结果未知；请查看 OBS 状态后再操作",
                                },
                            )
                            break
                        except Exception as exc:
                            self.send_payload(
                                409,
                                {
                                    "ok": False,
                                    "message": str(exc) or "操作失败",
                                    "state": _public_state(owner.controller.snapshot()),
                                },
                            )
                            break
                        else:
                            if isinstance(result, dict) and "state" in result:
                                result = {**result, "state": _public_state(result["state"])}
                            self.send_payload(200, result)
                            break
                elif path == "/api/sound":
                    if not isinstance(data.get("enabled"), bool):
                        self.send_payload(400, {"ok": False, "message": "提示音开关格式无效"})
                        return
                    try:
                        accepted, _ = self.dispatch_operation(lambda: owner.controller.set_sound_enabled(data["enabled"]))
                        if not accepted:
                            return
                        self.send_payload(200, {"ok": True, "state": _public_state(owner.controller.snapshot())})
                    except OSError:
                        self.send_payload(500, {"ok": False, "message": "提示音设置保存失败，请在电脑检查"})
                elif path == "/api/unpair":
                    accepted, _ = self.dispatch_operation(lambda: None)
                    if not accepted:
                        return
                    self.send_payload(200, {"ok": True}, forget=True)
                else:
                    self.send_payload(404, {"ok": False, "message": "接口不存在"})

            def dispatch_operation(self, operation):
                try:
                    return True, owner.dispatch(self._pairing_token, operation)
                except PairingRevokedError as exc:
                    self.send_payload(
                        401,
                        {"ok": False, "message": str(exc)},
                        forget=bool(getattr(self, "_used_cookie", False)),
                    )
                except RemoteStoppedError as exc:
                    self.send_payload(503, {"ok": False, "message": str(exc)})
                return False, None

        self.server = _RemoteHTTPServer((self.host, self.port), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True, name="phone-remote")
        self._accepting.set()
        self.thread.start()

    def stop(self):
        with self._dispatch_lock:
            self._accepting.clear()
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        if self.thread:
            self.thread.join(timeout=2)
            self.thread = None
