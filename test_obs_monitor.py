import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import MagicMock, patch

import obs_controller as core
import settings
from remote_server import RemoteServer


class FakeSocket:
    def __init__(self, result=True):
        self.sent = []
        self.handshake = 0
        self.result = result
        self.closed = False

    def send(self, value):
        self.sent.append(json.loads(value))

    def recv(self):
        self.handshake += 1
        if self.handshake == 1:
            return json.dumps({"op": 0, "d": {"rpcVersion": 1, "obsWebSocketVersion": "5.6.0", "authentication": {"salt": "salt", "challenge": "challenge"}}})
        if self.handshake == 2:
            return json.dumps({"op": 2, "d": {"negotiatedRpcVersion": 1}})
        request = self.sent[-1]["d"]
        return json.dumps({"op": 7, "d": {"requestId": request["requestId"], "requestStatus": {"result": self.result, "code": 100 if self.result else 500, "comment": "recording unavailable"}, "responseData": {"outputActive": True, "outputPaused": False, "outputBytes": 3456, "outputDuration": 1000}}})

    def close(self):
        self.closed = True


class ProtocolTests(unittest.TestCase):
    def test_format_size_promotes_unit_when_rounding_reaches_1024(self):
        self.assertEqual(core.format_size(1023), "1023 B")
        self.assertEqual(core.format_size(1024), "1.00 KB")
        self.assertEqual(core.format_size(1024 * 1024 - 5), "1.00 MB")
        self.assertEqual(core.format_size(1024**3 - 5120), "1.00 GB")

    def test_close_frame_4009_reports_authentication_failure(self):
        import struct
        import websocket
        from websockets.sync.server import serve

        def handler(connection):
            connection.send(json.dumps({"op": 0, "d": {"rpcVersion": 1, "obsWebSocketVersion": "5.6.0", "authentication": {"salt": "s", "challenge": "c"}}}))
            connection.recv()
            connection.close(code=4009, reason="Authentication failed.")

        server = serve(handler, "127.0.0.1", 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            client = core.OBSWebSocketClient("127.0.0.1", server.socket.getsockname()[1], "wrong-password")
            with self.assertRaisesRegex(core.OBSRequestError, "密码"):
                client.connect()
        finally:
            server.shutdown()
            worker.join(timeout=2)

    def test_frame_interval_uses_fractional_video_rate(self):
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "")
        with patch.object(client, "request", return_value={"fpsNumerator": 30000, "fpsDenominator": 1001}):
            self.assertAlmostEqual(client.get_frame_interval(), 1001 / 30000)

    def test_invalid_frame_rate_is_not_used_for_confirmation(self):
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "")
        for rate in (0, -1, True, None, 29.97):
            with self.subTest(rate=rate), patch.object(client, "request", return_value={"fpsNumerator": rate, "fpsDenominator": 1}):
                with self.assertRaisesRegex(ValueError, "帧率"):
                    client.get_frame_interval()

    def test_missing_or_invalid_byte_counter_never_becomes_zero(self):
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "")
        valid = {"outputActive": True, "outputPaused": False, "outputBytes": 0, "outputDuration": 1000}
        for value in (None, -1, 1.5, True, "12345"):
            with self.subTest(value=value), patch.object(client, "request", return_value={**valid, "outputBytes": value}):
                with self.assertRaisesRegex(ValueError, "outputBytes"):
                    client.get_record_status()
        with patch.object(client, "request", return_value={key: value for key, value in valid.items() if key != "outputBytes"}):
            with self.assertRaises(ValueError):
                client.get_record_status()

    def test_actual_zero_byte_counter_is_valid(self):
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "")
        data = {"outputActive": True, "outputPaused": False, "outputBytes": 0, "outputDuration": 0}
        with patch.object(client, "request", return_value=data):
            self.assertEqual(client.get_record_status()["outputBytes"], 0)

    def test_real_protocol_request_status_and_hello_version(self):
        socket = FakeSocket()
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "secret", socket_factory=lambda *a, **k: socket)
        self.assertEqual(client.connect()["obsWebSocketVersion"], "5.6.0")
        self.assertEqual(client.get_record_status()["outputBytes"], 3456)
        self.assertEqual(socket.sent[1]["d"]["requestType"], "GetRecordStatus")
        self.assertEqual(socket.sent[0]["d"]["authentication"], core.OBSWebSocketClient.build_authentication("secret", "salt", "challenge"))

    def test_obs_failure_is_not_success(self):
        socket = FakeSocket(result=False)
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "secret", socket_factory=lambda *a, **k: socket)
        client.connect()
        with self.assertRaisesRegex(core.OBSRequestError, "unavailable"):
            client.request("StartRecord")

    def test_null_response_data_returns_empty_dict_and_rejects_invalid_video_settings(self):
        socket = FakeSocket()
        original_recv = socket.recv
        def recv_null():
            if socket.handshake >= 2:
                request = socket.sent[-1]["d"]
                return json.dumps({"op": 7, "d": {"requestId": request["requestId"], "requestStatus": {"result": True, "code": 100}, "responseData": None}})
            return original_recv()
        socket.recv = recv_null
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "secret", socket_factory=lambda *a, **k: socket)
        client.connect()
        self.assertEqual(client.request("StopRecord"), {})
        with self.assertRaisesRegex(ValueError, "帧率"):
            client.get_frame_interval()

    def test_actual_websocket_server_all_four_commands(self):
        from websockets.sync.server import serve
        received = []

        def handler(connection):
            connection.send(json.dumps({"op": 0, "d": {"rpcVersion": 1, "obsWebSocketVersion": "5.6.0"}}))
            json.loads(connection.recv())
            connection.send(json.dumps({"op": 2, "d": {"negotiatedRpcVersion": 1}}))
            for raw in connection:
                request = json.loads(raw)["d"]
                received.append(request["requestType"])
                connection.send(json.dumps({"op": 7, "d": {"requestId": request["requestId"], "requestStatus": {"result": True, "code": 100}, "responseData": {"outputBytes": 100000}}}))

        server = serve(handler, "127.0.0.1", 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            client = core.OBSWebSocketClient("127.0.0.1", server.socket.getsockname()[1], "")
            client.connect()
            for request in ("GetRecordStatus", "StartRecord", "PauseRecord", "ResumeRecord", "StopRecord"):
                client.request(request)
            client.close()
        finally:
            server.shutdown()
            worker.join(timeout=2)
        self.assertEqual(received, ["GetRecordStatus", "StartRecord", "PauseRecord", "ResumeRecord", "StopRecord"])

    def test_empty_and_malformed_websocket_frames_raise_connection_error(self):
        for payload in ("", b"", "not-json", "null", "[]"):
            with self.subTest(payload=payload):
                sock = MagicMock()
                sock.recv.return_value = payload
                client = core.OBSWebSocketClient("127.0.0.1", 4455, "", socket_factory=lambda *a, **k: sock)
                with self.assertRaises(ConnectionError):
                    client.connect()
                client.ws = sock
                with self.assertRaises(ConnectionError):
                    client.request("GetRecordStatus")

    def test_request_tightens_socket_timeout_across_event_frames(self):
        timeouts = []
        class EventThenReplySocket:
            def __init__(self):
                self.sent = []
                self.calls = 0
            def settimeout(self, value):
                timeouts.append(value)
            def send(self, value):
                self.sent.append(json.loads(value))
            def recv(self):
                self.calls += 1
                if self.calls == 1:
                    return json.dumps({"op": 5, "d": {"eventType": "RecordStateChanged"}})
                request_id = self.sent[-1]["d"]["requestId"]
                return json.dumps({"op": 7, "d": {"requestId": request_id, "requestStatus": {"result": True, "code": 100}, "responseData": {"ok": True}}})
        clock = iter([10.0, 10.0, 11.2, 11.2])
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "", timeout=2.5)
        client.ws = EventThenReplySocket()
        with patch.object(core.time, "monotonic", side_effect=lambda: next(clock)):
            self.assertEqual(client.request("GetVersion"), {"ok": True})
        self.assertEqual(len(timeouts), 3)
        self.assertAlmostEqual(timeouts[0], 2.5)
        self.assertAlmostEqual(timeouts[1], 1.3)
        self.assertAlmostEqual(timeouts[2], 2.5)

    def test_close_after_4009_close_frame_releases_underlying_socket(self):
        from websockets.sync.server import serve

        def handler(connection):
            connection.send(json.dumps({"op": 0, "d": {"rpcVersion": 1, "authentication": {"salt": "s", "challenge": "c"}}}))
            connection.recv()
            connection.close(code=4009, reason="Authentication failed.")

        server = serve(handler, "127.0.0.1", 0)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        created = []
        original_factory = core.websocket.create_connection

        def capture_factory(*args, **kwargs):
            ws = original_factory(*args, **kwargs)
            created.append(ws)
            return ws

        try:
            client = core.OBSWebSocketClient("127.0.0.1", server.socket.getsockname()[1], "wrong", socket_factory=capture_factory)
            with self.assertRaisesRegex(core.OBSRequestError, "密码"):
                client.connect()
            self.assertIsNone(client.ws)
            self.assertEqual(len(created), 1)
            self.assertIsNone(created[0].sock)
        finally:
            server.shutdown()
            worker.join(timeout=2)

    def test_websocket_exceptions_are_translated_to_standard_errors(self):
        import websocket
        cases = (
            (websocket.WebSocketTimeoutException("timed out"), TimeoutError, "超时"),
            (websocket.WebSocketConnectionClosedException("closed"), ConnectionError, "断开"),
            (websocket.WebSocketBadStatusException("404", 404), ConnectionError, "OBS WebSocket"),
            (websocket.WebSocketAddressException("gaierror"), ConnectionError, "解析"),
        )
        for exc, expected_type, pattern in cases:
            with self.subTest(exc=type(exc).__name__):
                sock = MagicMock()
                sock.recv.side_effect = exc
                client = core.OBSWebSocketClient("127.0.0.1", 4455, "", socket_factory=lambda *a, **k: sock)
                with self.assertRaisesRegex(expected_type, pattern):
                    client.connect()
                sock.recv.side_effect = None
                client.ws = sock
                sock.send.side_effect = exc
                with self.assertRaisesRegex(expected_type, pattern):
                    client.request("GetRecordStatus")

    def test_invalid_utf8_frame_raises_connection_error_not_request_error(self):
        import websocket
        fake_ws = MagicMock(spec=websocket.WebSocket)
        fake_ws.readlock = threading.Lock()
        fake_ws.recv_data.return_value = (websocket.ABNF.OPCODE_TEXT, b"\xff\xfe")
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "")
        client.ws = fake_ws
        with self.assertRaisesRegex(ConnectionError, "无法解析"):
            client.request("GetRecordStatus")

    def test_handshake_rejects_non_string_auth_fields(self):
        for bad_auth in ({"salt": 123, "challenge": "c"}, {"salt": "", "challenge": "c"}):
            with self.subTest(bad_auth=bad_auth):
                sock = MagicMock()
                sock.recv.return_value = json.dumps({"op": 0, "d": {"rpcVersion": 1, "authentication": bad_auth}})
                client = core.OBSWebSocketClient("127.0.0.1", 4455, "secret", socket_factory=lambda *a, **k: sock)
                with self.assertRaisesRegex(RuntimeError, "认证握手数据无效"):
                    client.connect()

    def test_default_socket_factory_bypasses_env_proxy(self):
        sock = FakeSocket()
        with patch.object(core.websocket, "create_connection", return_value=sock) as create_conn:
            client = core.OBSWebSocketClient("127.0.0.1", 4455, "secret")
            client.connect()
        self.assertEqual(create_conn.call_args.kwargs["http_no_proxy"], ["*"])

    def test_close_during_pending_connect_releases_socket_and_raises(self):
        entered = threading.Event()
        release = threading.Event()
        created_socket = MagicMock()
        def slow_factory(*args, **kwargs):
            entered.set()
            release.wait(2)
            return created_socket
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "", socket_factory=slow_factory)
        errors = []
        def do_connect():
            try:
                client.connect()
            except Exception as exc:
                errors.append(exc)
        worker = threading.Thread(target=do_connect)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            client.close()
            release.set()
            worker.join(2)
        finally:
            release.set()
        self.assertEqual(len(errors), 1)
        self.assertIsInstance(errors[0], ConnectionError)
        created_socket.close.assert_called_once()
        self.assertIsNone(client.ws)

    def test_cross_thread_close_during_request_raises_connection_error_not_attribute_error(self):
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "")
        fake_ws = MagicMock()
        def close_on_send(payload):
            client.close()
        fake_ws.send.side_effect = close_on_send
        fake_ws.recv.return_value = ""
        client.ws = fake_ws
        with self.assertRaises(ConnectionError):
            client.request("GetRecordStatus")
        fake_ws.settimeout.assert_called()

    def test_runtime_close_frame_4009_raises_connection_error_while_handshake_raises_auth_error(self):
        import struct
        import websocket
        fake_ws = MagicMock(spec=websocket.WebSocket)
        fake_ws.readlock = threading.Lock()
        fake_ws.recv_data.return_value = (websocket.ABNF.OPCODE_CLOSE, struct.pack("!H", 4009))
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "secret")
        client.ws = fake_ws
        with self.assertRaises(ConnectionError):
            client.request("GetRecordStatus")
        fake_ws.recv_data.side_effect = [
            (websocket.ABNF.OPCODE_TEXT, json.dumps({"op": 0, "d": {"rpcVersion": 1, "authentication": {"salt": "s", "challenge": "c"}}})),
            (websocket.ABNF.OPCODE_CLOSE, struct.pack("!H", 4009)),
        ]
        handshake_client = core.OBSWebSocketClient("127.0.0.1", 4455, "wrong", socket_factory=lambda *a, **k: fake_ws)
        with self.assertRaisesRegex(core.OBSRequestError, "认证失败"):
            handshake_client.connect()

    def test_handshake_close_codes_4008_and_4002_raise_clear_request_error(self):
        import struct
        import websocket
        for code, pattern in ((4008, "协议版本不兼容"), (4002, "错误码 4002")):
            with self.subTest(code=code):
                fake_ws = MagicMock(spec=websocket.WebSocket)
                fake_ws.readlock = threading.Lock()
                fake_ws.recv_data.side_effect = [
                    (websocket.ABNF.OPCODE_TEXT, json.dumps({"op": 0, "d": {"rpcVersion": 1}})),
                    (websocket.ABNF.OPCODE_CLOSE, struct.pack("!H", code)),
                ]
                client = core.OBSWebSocketClient("127.0.0.1", 4455, "", socket_factory=lambda *a, **k: fake_ws)
                with self.assertRaisesRegex(core.OBSRequestError, pattern):
                    client.connect()

    def test_empty_authentication_object_is_rejected_during_handshake(self):
        class EmptyAuthSocket:
            def send(self, value):
                pass
            def recv(self):
                return json.dumps({"op": 0, "d": {"rpcVersion": 1, "authentication": {}}})
            def close(self):
                pass
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "", socket_factory=lambda *a, **k: EmptyAuthSocket())
        with self.assertRaisesRegex(RuntimeError, "认证握手数据无效"):
            client.connect()

    def test_raw_socket_timeout_and_oserror_during_recv_and_send_are_localized(self):
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "")
        fake_ws = MagicMock()
        fake_ws.recv.side_effect = TimeoutError("timed out")
        client.ws = fake_ws
        with self.assertRaisesRegex(TimeoutError, "OBS 响应超时"):
            client._recv_json()
        fake_ws.recv.side_effect = OSError("WinError 10054")
        with self.assertRaisesRegex(ConnectionError, "OBS 连接已断开"):
            client._recv_json()
        fake_ws.send.side_effect = TimeoutError("send timed out")
        with self.assertRaisesRegex(TimeoutError, "OBS 响应超时"):
            client.request("GetRecordStatus")
        fake_ws.send.side_effect = OSError("broken pipe")
        with self.assertRaisesRegex(ConnectionError, "OBS 连接已断开"):
            client.request("GetRecordStatus")

    def test_connect_translates_raw_timeout_and_oserror(self):
        client = core.OBSWebSocketClient(
            "127.0.0.1", 4455, "",
            socket_factory=MagicMock(side_effect=TimeoutError("connect timeout")),
        )
        with self.assertRaisesRegex(TimeoutError, "OBS 响应超时"):
            client.connect()
        client = core.OBSWebSocketClient(
            "127.0.0.1", 4455, "",
            socket_factory=MagicMock(side_effect=ConnectionRefusedError("refused")),
        )
        with self.assertRaisesRegex(ConnectionError, "无法连接 OBS"):
            client.connect()


class FakeOBS:
    def __init__(self):
        self.active = False
        self.paused = False
        self.bytes = 0
        self.requests = []
        self.fail = False

    def connect(self):
        return {}

    def get_frame_interval(self):
        return 1 / 30

    def get_record_status(self):
        return {"outputActive": self.active, "outputPaused": self.paused, "outputBytes": self.bytes, "outputDuration": 1000 if self.active else 0}

    def request(self, action):
        self.requests.append(action)
        if self.fail:
            raise core.OBSRequestError("OBS refused")
        if action == "StartRecord":
            self.active = True
        elif action == "StopRecord":
            self.active, self.paused = False, False
        elif action == "PauseRecord":
            self.paused = True
        elif action == "ResumeRecord":
            self.paused = False
        return {"outputPath": "D:/recording.mkv"}

    def close(self):
        pass


class ControllerTests(unittest.TestCase):
    def test_boundary_flip_control_timeout_covers_full_settling_window_and_recovers_after_idle(self):
        clock = [0.0]
        observed_busy_timeouts = []
        self.fake.active = True
        self.fake.get_frame_interval = lambda: 6.0  # _settle=18s, _drain=384s
        self.controller._client = self.fake
        original_status = self.fake.get_record_status

        def status():
            if self.fake.requests and clock[0] < 384.0:
                return {"outputActive": True, "outputPaused": False, "outputBytes": 1000, "outputDuration": 1000}
            return original_status()

        def advance(seconds):
            observed_busy_timeouts.append(self.controller.control_timeout)
            clock[0] += seconds
            return False

        self.fake.get_record_status = status
        future = Future()
        with patch.object(core.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(self.controller._stop, "wait", side_effect=advance):
            self.controller._execute("stop", future, 0.0)
        self.assertTrue(future.result()["ok"])
        # During busy transition, timeout must exceed flip_deadline + 2 * _settle_seconds (384 + 36 = 420s).
        self.assertTrue(all(t >= 420.0 for t in observed_busy_timeouts))
        self.assertLess(self.controller.control_timeout, 40.0)

    def test_raising_threshold_or_disabling_alert_resets_alerted_state(self):
        self.controller._observe({"outputActive": True, "outputBytes": 200 * 1024**2, "outputDuration": 2000})
        self.assertTrue(self.controller.snapshot()["alerted"])
        raised = settings.AppConfig(threshold_gb=1.0, alert_enabled=True)
        with patch.object(raised, "save"):
            self.controller.apply_connection_config(raised)
        self.assertFalse(self.controller.snapshot()["alerted"])
        self.controller._observe({"outputActive": True, "outputBytes": 1100 * 1024**2, "outputDuration": 4000})
        self.assertTrue(self.controller.snapshot()["alerted"])
        self.assertEqual(len([k for k, _ in self.events if k == "size_alert"]), 2)
        disabled = settings.AppConfig(threshold_gb=1.0, alert_enabled=False)
        with patch.object(disabled, "save"):
            self.controller.apply_connection_config(disabled)
        self.assertFalse(self.controller.snapshot()["alerted"])

    def test_external_stop_during_pause_confirmation_emits_stop_and_fails_promptly(self):
        clock = [0.0]
        self.fake.active = True
        self.fake.paused = False
        self.fake.get_frame_interval = lambda: 2.0  # base_deadline would wait > 10s
        self.controller._client = self.fake
        self.fake.request = lambda name: self.fake.requests.append(name) or {}

        def external_stop():
            return {"outputActive": False, "outputPaused": False, "outputBytes": 5000, "outputDuration": 3000}

        self.fake.get_record_status = lambda: {"outputActive": True, "outputPaused": False, "outputBytes": 4000, "outputDuration": 2000}
        # Switch status to stopped right after PauseRecord request is issued.
        original_request = self.fake.request
        def request_then_stop(name):
            res = original_request(name)
            self.fake.get_record_status = external_stop
            return res
        self.fake.request = request_then_stop
        future = Future()
        with patch.object(core.time, "monotonic", side_effect=lambda: clock[0]):
            self.controller._execute("pause", future, 0.0)
        with self.assertRaisesRegex(core.OBSRequestError, "已结束"):
            future.result()
        self.assertEqual([p for k, p in self.events if k == "action"], ["stop"])
        self.assertEqual(clock[0], 0.0)

    def test_apply_connection_config_blocks_concurrent_commands_while_saving(self):
        entered, release = threading.Event(), threading.Event()
        self.connected()
        candidate = settings.AppConfig(obs_port=4567)

        def slow_save(save_password=True):
            entered.set()
            release.wait(2)

        with patch.object(candidate, "save", side_effect=slow_save):
            worker = threading.Thread(target=lambda: self.controller.apply_connection_config(candidate))
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                pending = self.controller.submit("start")
                time.sleep(0.05)
                self.assertEqual(self.fake.requests, [])
            finally:
                release.set()
                worker.join(2)
        with self.assertRaises(ConnectionError):
            pending.result(timeout=1)

    def test_observe_never_invokes_callback_while_holding_controller_lock(self):
        lock_free = []

        def check_lock(kind, payload):
            acquired = []
            probe = threading.Thread(target=lambda: (
                acquired.append(self.controller._lock.acquire(blocking=False)),
                acquired[0] and self.controller._lock.release(),
            ))
            probe.start()
            probe.join(1)
            lock_free.append((kind, acquired[0]))

        self.controller.on_event = check_lock
        self.controller._client = self.fake
        future = Future()
        self.controller._execute("start", future, time.monotonic())
        future.result(timeout=2)
        self.assertTrue(lock_free)
        self.assertTrue(all(free for _, free in lock_free))

    def test_snapshot_caches_formatted_text_when_counters_unchanged(self):
        self.controller._observe({"outputActive": True, "outputBytes": 123456, "outputDuration": 5000})
        with patch.object(core, "format_size", wraps=core.format_size) as fmt_size, \
             patch.object(core, "format_duration", wraps=core.format_duration) as fmt_dur:
            first = self.controller.snapshot()
            second = self.controller.snapshot()
        self.assertEqual(fmt_size.call_count, 1)
        self.assertEqual(fmt_dur.call_count, 1)
        self.assertEqual(first["size_text"], second["size_text"])
        self.assertEqual(first["duration_text"], second["duration_text"])

    def test_closing_while_confirmation_arrives_cannot_restore_connected_state(self):
        self.controller._client = self.fake
        original = self.fake.get_record_status
        count = [0]
        def closing_confirmation():
            count[0] += 1
            data = original()
            if count[0] == 2:
                self.controller.stop()
            return data
        self.fake.get_record_status = closing_confirmation
        future = Future()
        self.controller._execute('start', future, time.monotonic())
        with self.assertRaises(core.OBSRequestError):
            future.result()
        self.assertFalse(self.controller.snapshot()['connected'])
        self.assertFalse(any(kind == 'action' for kind, _ in self.events))

    def test_obs_connection_cannot_change_during_an_unconfirmed_control(self):
        self.controller._update(busy=True)
        candidate = settings.AppConfig(obs_port=4567)
        with patch.object(candidate, 'save') as save:
            with self.assertRaisesRegex(ValueError, '操作'):
                self.controller.apply_connection_config(candidate)
        save.assert_not_called()
        self.assertIs(self.controller.config, self.config)

    def test_switching_obs_during_preflight_cannot_restore_or_control_old_obs(self):
        self.controller._client = self.fake
        candidate = settings.AppConfig(obs_host='192.0.2.2')
        def switching_status():
            with patch.object(candidate, 'save'):
                self.controller.apply_connection_config(candidate)
            return {'outputActive': True, 'outputBytes': 9999, 'outputDuration': 1000}
        self.fake.get_record_status = switching_status
        future = Future()
        self.controller._execute('pause', future, time.monotonic())
        with self.assertRaises(core.OBSRequestError):
            future.result()
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(self.controller.snapshot()['bytes'], 0)
        self.assertFalse(self.controller.snapshot()['connected'])

    def test_cancelled_pending_commands_can_be_drained_on_reconnect(self):
        self.controller._observe({'outputActive': True})
        first = self.controller.submit('pause')
        second = self.controller.submit('stop')
        self.assertTrue(first.cancel())
        self.controller.reconnect()
        self.assertTrue(first.cancelled())
        with self.assertRaises(ConnectionError):
            second.result(timeout=1)
        self.assertTrue(self.controller._commands.empty())

    def test_switching_obs_clears_old_data_and_rejects_queued_commands(self):
        self.controller._observe({'outputActive': True, 'outputBytes': 200 * 1024**2,
                                  'outputDuration': 10000})
        pending = self.controller.submit('pause')
        candidate = settings.AppConfig(obs_host='192.0.2.2')
        with patch.object(candidate, 'save'):
            self.controller.apply_connection_config(candidate)
        state = self.controller.snapshot()
        self.assertFalse(state['connected'])
        self.assertEqual(state['bytes'], 0)
        self.assertFalse(state['alerted'])
        self.assertTrue(pending.done())
        with self.assertRaises(ConnectionError):
            pending.result()
        self.assertFalse(any(state['allowed'].values()))

    def test_closing_during_preflight_does_not_send_a_recording_command(self):
        self.controller._client = self.fake
        def closing_status():
            self.controller.stop()
            return {'outputActive': False}
        self.fake.get_record_status = closing_status
        future = Future()
        self.controller._execute('start', future, time.monotonic())
        self.assertTrue(future.done())
        self.assertEqual(self.fake.requests, [])
        with self.assertRaises(core.OBSRequestError):
            future.result()

    def test_stopped_controller_rejects_commands_even_with_a_last_connected_sample(self):
        self.controller._observe({'outputActive': True, 'outputBytes': 1234})
        self.controller.stop()
        future = self.controller.submit('stop')
        self.assertTrue(future.done())
        with self.assertRaises(ConnectionError):
            future.result()
        self.assertTrue(self.controller._commands.empty())

    def test_frame_rate_changed_without_reconnect_is_used_by_next_command(self):
        self.connected()
        self.fake.get_frame_interval = lambda: 1 / 5
        started = time.monotonic()
        self.controller.submit('start').result(timeout=2)
        self.assertGreaterEqual(time.monotonic() - started, 0.6)

    def test_slow_frame_rate_can_finish_its_stability_window(self):
        clock = [0.0]
        self.controller._client = self.fake
        self.fake.get_frame_interval = lambda: 2.0
        self.controller._settle_seconds = 6.0
        def advance(seconds):
            clock[0] += seconds
            return False
        future = Future()
        with patch.object(core.time, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(self.controller._stop, 'wait', side_effect=advance):
            self.controller._execute('start', future, 0)
        self.assertTrue(future.result()['ok'])
        self.assertGreaterEqual(clock[0], 6)

    def test_fractional_fps_stop_waits_for_encoder_drain_without_replaying(self):
        clock = [0.0]
        draining = [False]
        self.fake.active, self.fake.paused = True, True
        self.fake.get_frame_interval = lambda: 6.0
        self.controller._client = self.fake
        original_status = self.fake.get_record_status
        def status():
            if draining[0]:
                self.fake.active = clock[0] < 106
                self.fake.bytes = int(min(clock[0], 106) * 100)
            return original_status()
        def request(name):
            self.fake.requests.append(name)
            draining[0], self.fake.paused = True, False
            return {"outputPath": "D:/recording.mkv"}
        def advance(seconds):
            clock[0] += seconds
            return False
        self.fake.get_record_status, self.fake.request = status, request
        future = Future()
        with patch.object(core.time, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(self.controller._stop, 'wait', side_effect=advance):
            self.controller._execute('stop', future, 0)
        self.assertTrue(future.result()['ok'])
        self.assertLess(future.result()['state']['control_timeout_ms'], 40000)
        self.assertFalse(future.result()['state']['busy'])
        self.assertGreaterEqual(clock[0], 124)
        self.assertLess(clock[0], 125)
        self.assertEqual(self.fake.requests, ['StopRecord'])
        self.assertEqual([p for k, p in self.events if k == 'action'], ['stop'])
        self.assertFalse(self.controller.snapshot()['busy'])

    def test_preflight_failure_before_sending_command_reports_not_executed(self):
        self.controller._client = self.fake
        self.fake.get_frame_interval = MagicMock(side_effect=ConnectionError("socket closed"))
        observed_busy = []
        future = Future()
        future.add_done_callback(lambda _: observed_busy.append(self.controller.snapshot()['busy']))
        with self.assertRaises(ConnectionError):
            self.controller._execute('start', future, time.monotonic())
        with self.assertRaisesRegex(ConnectionError, '操作未执行'):
            future.result()
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(observed_busy, [False])

    def test_failed_command_clears_busy_before_resolving_future(self):
        self.controller._client = self.fake
        self.fake.active = True
        observed_busy = []
        future = Future()
        future.add_done_callback(lambda _: observed_busy.append(self.controller.snapshot()['busy']))
        self.controller._execute('start', future, time.monotonic())
        with self.assertRaises(core.OBSRequestError):
            future.result()
        self.assertEqual(observed_busy, [False])

    def test_null_stop_response_data_still_confirms_stop_without_error(self):
        self.fake.active = True
        original = self.fake.request
        def stop_without_payload(name):
            original(name)
            return None
        self.fake.request = stop_without_payload
        self.connected()
        result = self.controller.submit("stop").result(timeout=2)
        self.assertTrue(result["ok"])
        self.assertFalse(result["state"]["active"])

    def test_unfinished_encoder_drain_has_a_finite_deadline_and_no_success_sound(self):
        clock = [0.0]
        self.fake.active = True
        self.fake.get_frame_interval = lambda: 6.0
        self.fake.request = lambda name: self.fake.requests.append(name) or {}
        self.controller._client = self.fake
        def advance(seconds):
            clock[0] += seconds
            self.fake.bytes += 1  # Ongoing output cannot extend the wait forever.
            return False
        future = Future()
        with patch.object(core.time, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(self.controller._stop, 'wait', side_effect=advance):
            self.controller._execute('stop', future, 0)
        with self.assertRaisesRegex(core.OBSRequestError, '尚未完成收尾'):
            future.result()
        self.assertLess(clock[0], 403)
        self.assertFalse(any(k == 'action' for k, _ in self.events))
        self.assertFalse(self.controller.snapshot()['busy'])
        self.assertLess(self.controller.control_timeout, 40)
        self.assertEqual(self.fake.requests, ['StopRecord'])

    def test_normal_fps_stop_confirms_promptly_and_clears_its_wait_budget(self):
        clock = [0.0]
        budgets = []
        self.fake.active = True
        self.fake.get_frame_interval = lambda: 1 / 60
        self.controller._client = self.fake
        def advance(seconds):
            budgets.append(self.controller.control_timeout)
            clock[0] += seconds
            return False
        future = Future()
        with patch.object(core.time, 'monotonic', side_effect=lambda: clock[0]), \
             patch.object(self.controller._stop, 'wait', side_effect=advance):
            self.controller._execute('stop', future, 0)
        self.assertTrue(future.result()['ok'])
        self.assertLess(clock[0], 0.4)
        self.assertTrue(all(budget < 15 for budget in budgets))
        self.assertLess(self.controller.control_timeout, 15)

    def test_rapid_controls_wait_for_encoder_pause_timestamps_to_clear(self):
        original = self.fake.request
        resumed_at = [None]
        def encoder_guard(request):
            if request == "PauseRecord" and resumed_at[0] is not None and time.monotonic() - resumed_at[0] < 0.15:
                return {}  # OBS acknowledges the request but cannot pause yet.
            response = original(request)
            if request == "ResumeRecord":
                resumed_at[0] = time.monotonic()
            return response
        self.fake.request = encoder_guard
        self.connected()
        for action in ["start"] + [action for _ in range(12) for action in ("pause", "resume")] + ["stop"]:
            self.assertTrue(self.controller.submit(action).result(timeout=2)["ok"])
        self.assertEqual(len([kind for kind, _ in self.events if kind == "action"]), 26)

    def test_low_fps_output_extends_transition_settling_window(self):
        self.fake.get_frame_interval = lambda: 1 / 5
        self.connected()
        started = time.monotonic()
        self.controller.submit("start").result(timeout=2)
        self.assertGreaterEqual(time.monotonic() - started, 0.6)

    def test_transient_target_state_does_not_report_success(self):
        self.controller.confirmation_timeout = 0.4
        self.controller._client = self.fake
        self.fake.request = lambda request: {}
        statuses = iter([False, True, False])
        self.fake.get_record_status = lambda: {"outputActive": next(statuses, False)}
        future = Future()
        self.controller._execute("start", future, time.monotonic())
        with self.assertRaisesRegex(core.OBSRequestError, "状态未改变"):
            future.result()
        self.assertFalse(any(kind == "action" for kind, _ in self.events))

    def test_concurrent_snapshots_have_unique_increasing_revisions(self):
        from concurrent.futures import ThreadPoolExecutor
        self.controller._observe({"outputActive": True, "outputBytes": 1234})
        with ThreadPoolExecutor(max_workers=8) as pool:
            revisions = list(pool.map(lambda _: self.controller.snapshot()["revision"], range(200)))
        self.assertEqual(len(set(revisions)), 200)
        self.assertGreater(self.controller.snapshot()["revision"], max(revisions))

    def test_pause_clock_adjustment_is_not_a_new_recording(self):
        self.controller._observe({"outputActive": True, "outputBytes": 200*1024**2, "outputDuration": 10000})
        self.controller._observe({"outputActive": True, "outputPaused": True, "outputBytes": 201*1024**2, "outputDuration": 9998})
        self.assertEqual([value for kind,value in self.events if kind == "action"], ["pause"])
        self.assertEqual(len([kind for kind,_ in self.events if kind == "size_alert"]), 1)

    def test_byte_counter_reset_without_time_reset_does_not_repeat_session_alert(self):
        self.controller._observe({"outputActive": True, "outputBytes": 300*1024**2, "outputDuration": 10000})
        self.controller._observe({"outputActive": True, "outputBytes": 200*1024**2, "outputDuration": 11000})
        self.assertEqual([kind for kind,_ in self.events if kind == "action"], [])
        self.assertEqual(len([kind for kind,_ in self.events if kind == "size_alert"]), 1)

    def test_connection_settings_keep_live_phone_sound_changes(self):
        candidate = settings.AppConfig(obs_port=4567, sound_enabled=True)
        with patch.object(self.config, "save"):
            self.controller.set_sound_enabled(False)
        with patch.object(candidate, "save") as save:
            self.controller.apply_connection_config(candidate)
            save.assert_called_once_with(save_password=True)
        self.assertFalse(self.controller.config.sound_enabled)
        self.assertEqual(self.controller.config.obs_port, 4567)

    def test_connection_settings_failure_preserves_current_config(self):
        candidate = settings.AppConfig(obs_port=4567)
        with patch.object(candidate, "save", side_effect=OSError("disk unavailable")):
            with self.assertRaises(OSError):
                self.controller.apply_connection_config(candidate)
        self.assertIs(self.controller.config, self.config)

    def test_realtime_size_ignores_zero_kb_placeholder_and_filesystem_metadata(self):
        with tempfile.TemporaryDirectory() as tmp:
            placeholder = Path(tmp) / "still_recording.mkv"
            placeholder.write_bytes(b"")
            self.assertEqual(placeholder.stat().st_size, 0)
            with patch.object(Path, "stat", side_effect=AssertionError("Filesystem metadata must not be used for live OBS size")):
                for value in (1048576, 2097152, 3145728):
                    self.controller._observe({"outputActive": True, "outputBytes": value, "outputDuration": value // 1000})
                    self.assertEqual(self.controller.snapshot()["bytes"], value)
                    self.assertEqual(self.controller.snapshot()["size_exact_text"], f"{value:,} 字节")
            self.assertEqual(placeholder.stat().st_size, 0)

    def test_exact_size_text_preserves_bytes_hidden_by_unit_rounding(self):
        self.controller._observe({"outputActive": True, "outputBytes": 1048576})
        first = self.controller.snapshot()
        self.controller._observe({"outputActive": True, "outputBytes": 1048577})
        second = self.controller.snapshot()
        self.assertEqual(first["size_text"], second["size_text"])
        self.assertNotEqual(first["size_exact_text"], second["size_exact_text"])

    def test_exact_size_text_never_rounds_large_integer(self):
        value = 2**53 + 1
        self.controller._observe({"outputActive": True, "outputBytes": value})
        self.assertEqual(self.controller.snapshot()["size_exact_text"], "9,007,199,254,740,993 字节")

    def test_stale_sample_is_retained_and_controls_are_disabled(self):
        self.controller._observe({"outputActive": True, "outputBytes": 123456})
        self.controller._sampled_at = time.monotonic() - 3.2
        stale = self.controller.snapshot()
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["bytes"], 123456)
        self.assertFalse(any(stale["allowed"].values()))
        self.controller._observe({"outputActive": True, "outputBytes": 123457})
        self.assertFalse(self.controller.snapshot()["stale"])

    def setUp(self):
        self.events = []
        self.config = settings.AppConfig(threshold_gb=0.1)
        self.fake = FakeOBS()
        self.controller = core.OBSController(self.config, lambda k, p: self.events.append((k, p)), client_factory=lambda *a: self.fake, interval=0.01)

    def tearDown(self):
        self.controller.stop()

    def connected(self):
        self.controller.start()
        until = time.monotonic() + 2
        while not self.controller.snapshot()["connected"] and time.monotonic() < until:
            time.sleep(0.01)
        self.assertTrue(self.controller.snapshot()["connected"])

    def test_full_control_cycle_and_one_sound_event_each(self):
        self.connected()
        for action in ("start", "pause", "resume", "stop"):
            self.assertTrue(self.controller.submit(action).result(timeout=2)["ok"])
        self.assertEqual(self.fake.requests, ["StartRecord", "PauseRecord", "ResumeRecord", "StopRecord"])
        self.assertEqual([p for k, p in self.events if k == "action"], ["start", "pause", "resume", "stop"])
        self.assertEqual(self.controller.snapshot()["last_file"], "D:/recording.mkv")

    def test_failed_operation_does_not_emit_sound(self):
        self.connected()
        self.fake.fail = True
        with self.assertRaises(core.OBSRequestError):
            self.controller.submit("start").result(timeout=2)
        self.assertFalse(any(k == "action" for k, _ in self.events))

    def test_acknowledged_request_without_state_change_is_not_success(self):
        self.controller.confirmation_timeout = 0.05
        self.fake.request = lambda request: {}
        self.connected()
        with self.assertRaisesRegex(core.OBSRequestError, "状态未改变"):
            self.controller.submit("start").result(timeout=2)
        self.assertFalse(any(kind == "action" for kind, _ in self.events))

    def test_duplicate_start_is_rejected_without_second_request(self):
        self.connected()
        self.controller.submit("start").result(timeout=2)
        with self.assertRaises(core.OBSRequestError):
            self.controller.submit("start").result(timeout=2)
        self.assertEqual(self.fake.requests, ["StartRecord"])

    def test_disconnected_operation_is_not_queued_for_later(self):
        with self.assertRaises(ConnectionError):
            self.controller.submit("start").result()
        self.assertEqual(self.controller._commands.qsize(), 0)

    def test_size_alert_survives_reconnect_and_resets_for_new_recording(self):
        monitor = self.controller
        active = {"outputActive": True, "outputBytes": 200 * 1024**2, "outputDuration": 2000}
        monitor._observe(active)
        monitor._update(connected=False)
        monitor._observe({**active, "outputBytes": 210 * 1024**2, "outputDuration": 2200})
        self.assertEqual(len([k for k, _ in self.events if k == "size_alert"]), 1)
        monitor._observe({"outputActive": False})
        monitor._observe(active)
        self.assertEqual(len([k for k, _ in self.events if k == "size_alert"]), 2)

    def test_finish_preserves_final_size_until_next_recording(self):
        self.controller._observe({"outputActive": True, "outputBytes": 5000, "outputDuration": 10000})
        self.controller._observe({"outputActive": False})
        self.controller._observe({"outputActive": False})
        self.assertEqual(self.controller.snapshot()["bytes"], 5000)
        self.assertEqual(self.controller.snapshot()["duration_text"], "00:00:10")
        self.controller._observe({"outputActive": True, "outputBytes": 0, "outputDuration": 0})
        self.assertEqual(self.controller.snapshot()["bytes"], 0)

    def test_delayed_obs_state_does_not_play_acknowledged_sound_twice(self):
        self.controller._client = self.fake
        self.fake.request = lambda request: {}
        statuses = iter([{"outputActive": False}, {"outputActive": False}, {"outputActive": False}, {"outputActive": True}])
        self.fake.get_record_status = lambda: next(statuses, {"outputActive": True})
        future = Future()
        self.controller._execute("start", future, time.monotonic())
        self.assertTrue(future.result()["state"]["active"])
        self.assertEqual([value for kind, value in self.events if kind == "action"], ["start"])

    def test_expired_command_never_reaches_obs(self):
        self.controller._client = self.fake
        future = Future()
        self.controller._execute("start", future, time.monotonic() - 10)
        with self.assertRaises(core.OBSRequestError):
            future.result()
        self.assertEqual(self.fake.requests, [])

    def test_connection_loss_does_not_report_success_or_replay_command(self):
        self.connected()
        def lose_connection(request):
            self.fake.requests.append(request)
            raise ConnectionError("connection lost before acknowledgement")
        self.fake.request = lose_connection
        with self.assertRaisesRegex(ConnectionError, "结果未知"):
            self.controller.submit("start").result(timeout=2)
        self.assertFalse(any(kind == "action" for kind, _ in self.events))
        self.assertEqual(self.fake.requests, ["StartRecord"])

    def test_cancelled_command_does_not_reach_obs(self):
        self.controller._client = self.fake
        future = Future()
        future.cancel()
        self.controller._execute("start", future, time.monotonic())
        self.assertEqual(self.fake.requests, [])

    def test_sound_setting_rolls_back_on_save_failure(self):
        with patch.object(self.config, "save", side_effect=OSError("disk unavailable")):
            with self.assertRaises(OSError):
                self.controller.set_sound_enabled(False)
        self.assertTrue(self.config.sound_enabled)

    def test_fractional_fps_pause_waits_beyond_default_confirmation_timeout(self):
        clock = [0.0]
        self.fake.active = True
        self.fake.paused = False
        self.fake.get_frame_interval = lambda: 6.0
        original_status = self.fake.get_record_status

        def delayed_pause_status():
            if "PauseRecord" in self.fake.requests and clock[0] < 5.5:
                return {"outputActive": True, "outputPaused": False, "outputBytes": 1000, "outputDuration": 1000}
            return original_status()

        self.fake.get_record_status = delayed_pause_status
        self.controller._client = self.fake

        def advance(seconds):
            clock[0] += seconds
            return False

        future = Future()
        with patch.object(core.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(self.controller._stop, "wait", side_effect=advance):
            self.controller._execute("pause", future, 0.0)
        self.assertTrue(future.result()["ok"])
        self.assertGreaterEqual(clock[0], 23.5)

    def test_preflight_json_decode_error_reports_connection_error_not_request_error(self):
        self.controller._client = self.fake
        self.fake.get_record_status = MagicMock(side_effect=json.JSONDecodeError("Expecting value", "", 0))
        future = Future()
        with self.assertRaises(json.JSONDecodeError):
            self.controller._execute("start", future, time.monotonic())
        with self.assertRaisesRegex(ConnectionError, "连接中断"):
            future.result()

    def test_apply_connection_config_closes_stale_client_immediately(self):
        stale_client = MagicMock()
        self.controller._client = stale_client
        candidate = settings.AppConfig(obs_host="192.168.1.99", obs_port=4455)
        with patch.object(candidate, "save"):
            self.controller.apply_connection_config(candidate)
        stale_client.close.assert_called_once()

    def test_reconnect_and_config_change_clear_last_error_for_repeated_failure(self):
        bad = MagicMock()
        bad.connect.side_effect = ConnectionError("refused")
        self.controller._last_error = "无法连接 OBS：refused"
        self.controller.reconnect()
        self.assertEqual(self.controller._last_error, "")
        self.controller._last_error = "无法连接 OBS：refused"
        candidate = settings.AppConfig(obs_port=4456)
        with patch.object(candidate, "save"):
            self.controller.apply_connection_config(candidate)
        self.assertEqual(self.controller._last_error, "")

    def test_boundary_flip_completes_settling_window(self):
        clock = [0.0]
        self.controller.confirmation_timeout = 1.0
        self.controller._client = self.fake
        self.fake.get_frame_interval = lambda: 0.1  # settle = 0.3s, base_deadline = 1.3s
        original_status = self.fake.get_record_status
        def delayed_flip():
            self.fake.active = clock[0] >= 1.25
            return original_status()
        def advance(seconds):
            clock[0] += seconds
            return False
        self.fake.request = lambda name: self.fake.requests.append(name) or {}
        self.fake.get_record_status = delayed_flip
        future = Future()
        with patch.object(core.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(self.controller._stop, "wait", side_effect=advance):
            self.controller._execute("start", future, 0.0)
        self.assertTrue(future.result()["ok"])
        self.assertGreaterEqual(clock[0], 1.5)

    def test_extreme_low_fps_budget_is_capped(self):
        clock = [0.0]
        self.fake.active = True
        self.controller._client = self.fake
        self.fake.get_frame_interval = lambda: 60.0
        def advance(seconds):
            clock[0] += seconds
            return False
        future = Future()
        with patch.object(core.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(self.controller._stop, "wait", side_effect=advance):
            self.controller._execute("stop", future, 0.0)
        self.assertTrue(future.result()["ok"])
        self.assertLessEqual(self.controller._settle_seconds, 30.0)
        self.assertLessEqual(self.controller.control_timeout, 640.0)

    def test_slow_config_save_does_not_block_snapshot_or_expose_uncommitted_value(self):
        entered, release = threading.Event(), threading.Event()
        def slow_save():
            entered.set()
            release.wait(2)
        with patch.object(self.config, "save", side_effect=slow_save):
            worker = threading.Thread(target=lambda: self.controller.set_sound_enabled(False))
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                snap = self.controller.snapshot()
                self.assertTrue(snap["sound_enabled"])
            finally:
                release.set()
                worker.join(2)
        self.assertFalse(self.controller.snapshot()["sound_enabled"])

    def test_inactive_status_ignores_stale_paused_flag(self):
        self.controller._observe({"outputActive": False, "outputPaused": True, "outputBytes": 0, "outputDuration": 0})
        snap = self.controller.snapshot()
        self.assertFalse(snap["paused"])
        self.assertEqual(snap["state_text"], "准备就绪")

    def test_saving_unchanged_config_while_disconnected_wakes_reconnect(self):
        self.controller._last_error = "无法连接 OBS：refused"
        candidate = settings.AppConfig(threshold_gb=5.0)
        with patch.object(candidate, "save"):
            self.controller.apply_connection_config(candidate)
        self.assertEqual(self.controller._last_error, "")
        self.assertTrue(self.controller._reconnect.is_set())
        self.assertTrue(self.controller._wake.is_set())

    def test_intentional_reconnect_does_not_emit_disconnect_error_or_overwrite_message(self):
        connecting = threading.Event()
        release = threading.Event()
        calls = 0
        class BlockingClient:
            def connect(self):
                nonlocal calls
                calls += 1
                if calls == 1:
                    connecting.set()
                    release.wait(2)
                    raise ConnectionError("OBS 连接已断开")
                raise ConnectionError("connection refused")
            def close(self):
                release.set()
        events = []
        controller = core.OBSController(self.config, on_event=lambda k, v: events.append((k, v)), client_factory=lambda *a: BlockingClient(), interval=0.05)
        controller.start()
        try:
            self.assertTrue(connecting.wait(1))
            controller.reconnect()
            deadline = time.monotonic() + 2
            while calls < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            snap = controller.snapshot()
            self.assertFalse(any(k == "error" and "OBS 连接已断开" in v for k, v in events))
            self.assertNotIn("OBS 连接已断开", snap["message"])
        finally:
            release.set()
            controller.stop()

    def test_execute_rejects_command_during_reconfiguring(self):
        self.controller._client = self.fake
        self.controller._reconfiguring = True
        future = Future()
        self.controller._execute("start", future, time.monotonic())
        with self.assertRaisesRegex(core.OBSRequestError, "正在更新"):
            future.result()
        self.assertEqual(self.fake.requests, [])

    def test_reconnect_after_stop_does_not_overwrite_stopped_state(self):
        self.controller.stop()
        self.controller.reconnect()
        snap = self.controller.snapshot()
        self.assertEqual(snap["message"], "软件已关闭")
        self.assertFalse(self.controller._reconnect.is_set())

    def test_auth_failure_surfaces_reason_in_status_message(self):
        seen_error = threading.Event()
        bad_client = MagicMock()
        bad_client.connect.side_effect = core.OBSRequestError("OBS 认证失败，请检查密码")
        def on_event(kind, payload):
            if kind == "error" and "认证失败" in str(payload):
                seen_error.set()
        controller = core.OBSController(self.config, on_event=on_event, client_factory=lambda *a: bad_client, interval=0.05)
        controller.start()
        try:
            self.assertTrue(seen_error.wait(2))
            self.assertIn("OBS 认证失败，请检查密码", controller.snapshot()["message"])
        finally:
            controller.stop()

    def test_submit_during_reconfiguring_rejects_with_connection_error(self):
        self.connected()
        with self.controller._lock:
            self.controller._reconfiguring = True
        future = self.controller.submit("start")
        with self.assertRaisesRegex(ConnectionError, "正在更新"):
            future.result(timeout=1)

    def test_apply_connection_config_after_stop_does_not_overwrite_stopped_state(self):
        self.controller.stop()
        candidate = settings.AppConfig(obs_port=4567)
        with patch.object(candidate, "save"):
            self.controller.apply_connection_config(candidate)
        snap = self.controller.snapshot()
        self.assertEqual(snap["message"], "软件已关闭")
        self.assertFalse(self.controller._reconnect.is_set())

    def test_new_session_clears_previous_last_file(self):
        self.controller._update(last_file="D:/old.mkv")
        self.controller._observe({"outputActive": False, "outputBytes": 5000, "outputDuration": 2000})
        self.assertEqual(self.controller.snapshot()["last_file"], "D:/old.mkv")
        self.controller._observe({"outputActive": True, "outputBytes": 100, "outputDuration": 100})
        self.assertEqual(self.controller.snapshot()["last_file"], "")

    def test_external_restart_during_stop_settle_completes_early_and_emits_start(self):
        clock = [0.0]
        self.fake.active = True
        self.fake.get_frame_interval = lambda: 2.0  # settle = 6s
        self.controller._client = self.fake
        statuses = iter([
            {"outputActive": True, "outputPaused": False, "outputBytes": 1000, "outputDuration": 1000},
            {"outputActive": False, "outputPaused": False, "outputBytes": 1200, "outputDuration": 1200},
            {"outputActive": True, "outputPaused": False, "outputBytes": 50, "outputDuration": 50},
        ])
        self.fake.get_record_status = lambda: next(statuses)
        self.fake.request = lambda name: self.fake.requests.append(name) or {"outputPath": "D:/out.mkv"}
        def advance(seconds):
            clock[0] += seconds
            return False
        future = Future()
        with patch.object(core.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(self.controller._stop, "wait", side_effect=advance):
            self.controller._execute("stop", future, 0.0)
        self.assertTrue(future.result()["ok"])
        self.assertEqual([p for k, p in self.events if k == "action"], ["stop", "start"])
        self.assertLess(clock[0], 1.0)

    def test_external_pause_during_start_settle_is_deferred_until_start_completes(self):
        clock = [0.0]
        self.fake.active = False
        self.controller._client = self.fake
        statuses = iter([
            {"outputActive": False, "outputPaused": False, "outputBytes": 0, "outputDuration": 0},
            {"outputActive": True, "outputPaused": False, "outputBytes": 200, "outputDuration": 100},
            {"outputActive": True, "outputPaused": True, "outputBytes": 400, "outputDuration": 200},
            {"outputActive": True, "outputPaused": True, "outputBytes": 400, "outputDuration": 200},
        ])
        self.fake.get_record_status = lambda: next(statuses, {"outputActive": True, "outputPaused": True, "outputBytes": 400, "outputDuration": 200})
        self.fake.request = lambda name: self.fake.requests.append(name) or {}
        def advance(seconds):
            clock[0] += seconds
            return False
        future = Future()
        with patch.object(core.time, "monotonic", side_effect=lambda: clock[0]), \
             patch.object(self.controller._stop, "wait", side_effect=advance):
            self.controller._execute("start", future, 0.0)
        self.assertTrue(future.result()["ok"])
        self.assertEqual([p for k, p in self.events if k == "action"], ["start", "pause"])

    def test_future_settles_before_callbacks_and_auth_backoff_resets_on_reconnect(self):
        done_at_callback = []
        future_ok = Future()
        self.controller.on_event = lambda k, p: done_at_callback.append((k, future_ok.done()))
        self.controller._client = self.fake
        self.controller._execute("start", future_ok, time.monotonic())
        self.assertEqual(done_at_callback, [("action", True)])

        done_at_error = []
        future_err = Future()
        self.controller.on_event = lambda k, p: done_at_error.append((k, future_err.done()))
        self.controller._execute("start", future_err, time.monotonic())
        self.assertEqual(done_at_error, [("error", True)])

        waits = []
        bad_client = MagicMock()
        bad_client.connect.side_effect = core.OBSRequestError("OBS 认证失败，请检查密码")
        ctrl = core.OBSController(self.config, client_factory=lambda *a: bad_client, interval=0.05)
        def fake_wait(timeout):
            waits.append(timeout)
            if len(waits) == 2:
                ctrl.reconnect()
            elif len(waits) >= 3:
                ctrl._stop.set()
            return True
        with patch.object(ctrl._wake, "wait", side_effect=fake_wait):
            ctrl._run()
        self.assertEqual(waits, [4.0, 8.0, 4.0])


class SettingsTests(unittest.TestCase):
    def test_empty_appdata_falls_back_to_home_directory(self):
        import importlib.util
        import os
        spec = importlib.util.spec_from_file_location("_platform_support_sandbox", Path(__file__).parent / "platform_support.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, {"APPDATA": ""}, clear=False):
            spec.loader.exec_module(module)
        self.assertEqual(module.APP_DIR, Path.home() / "OBSAudioMonitor")
        self.assertTrue(module.APP_DIR.is_absolute())

    def test_load_avoids_self_connection_when_obs_and_remote_ports_match(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp) / "config.json"), \
             patch.object(settings, "detect_obs_websocket_settings", return_value=("127.0.0.1", 8765, "")), \
             patch.object(settings, "WindowsCredentialStore") as store:
            store.return_value.read.return_value = ""
            settings.CONFIG_PATH.write_text(json.dumps({"obs_host": "127.0.0.1", "obs_port": 8765, "remote_port": 8765, "remote_enabled": True}), encoding="utf-8")
            loaded = settings.AppConfig.load()
            self.assertNotEqual(loaded.obs_port, loaded.remote_port)
            self.assertEqual(loaded.remote_port, 8766)

    def test_validate_obs_host_rejects_percent_zone_id(self):
        with self.assertRaises(ValueError):
            settings.validate_obs_host("fe80::1%12")

    def test_lan_addresses_falls_back_to_private_probes_and_getaddrinfo_when_hosts_is_loopback(self):
        from remote_server import lan_addresses
        def fake_connect(addr):
            if addr[0] == "192.0.2.1":
                raise OSError("no internet")
        sock = MagicMock()
        sock.__enter__.return_value.connect.side_effect = fake_connect
        sock.__enter__.return_value.getsockname.return_value = ("192.168.50.10", 12345)
        with patch("remote_server.socket.socket", return_value=sock), \
             patch("remote_server.socket.gethostbyname_ex", return_value=("pc", [], ["127.0.0.1"])):
            self.assertEqual(lan_addresses(), ["192.168.50.10"])
        offline_sock = MagicMock()
        offline_sock.__enter__.return_value.connect.side_effect = OSError("unreachable")
        with patch("remote_server.socket.socket", return_value=offline_sock), \
             patch("remote_server.socket.gethostbyname_ex", return_value=("pc", [], ["127.0.0.1"])), \
             patch("remote_server.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("192.168.50.11", 0))]):
            self.assertEqual(lan_addresses(), ["192.168.50.11"])

    def test_title_bar_theme_caches_attributes_and_skips_unsupported_colors(self):
        import platform_support
        calls = []
        def fake_setter(hwnd, attr, ptr, size):
            calls.append((hwnd, attr))
            return 0x80070057 if attr in (35, 36) else 0
        with patch.object(platform_support, "_dwm_setter", return_value=fake_setter), \
             patch.object(platform_support, "_TITLE_BAR_CACHE", {}), \
             patch.object(platform_support, "_UNSUPPORTED_DWM_ATTRS", set()):
            platform_support.set_title_bar_theme(101, True, "#161514", "#f3efe8")
            platform_support.set_title_bar_theme(101, True, "#100f0e", "#ffffff")
        self.assertEqual(calls, [(101, 20), (101, 35), (101, 36)])

    def test_default_route_is_preferred_over_virtual_adapter_addresses(self):
        from remote_server import lan_addresses
        with patch('remote_server.socket.socket') as sock, \
             patch('remote_server.socket.gethostbyname_ex', return_value=('pc', [], ['192.168.56.1', '10.0.0.20'])):
            sock.return_value.__enter__.return_value.getsockname.return_value = ('10.0.0.20', 12345)
            self.assertEqual(lan_addresses()[0], '10.0.0.20')

    def test_first_run_help_flag_is_persisted_and_legacy_config_defaults_to_unseen(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, 'CONFIG_PATH', Path(tmp)/'config.json'), \
             patch.object(settings, 'detect_obs_websocket_settings', return_value=('127.0.0.1',4455,'')), \
             patch.object(settings, 'WindowsCredentialStore') as store:
            store.return_value.read.return_value = ''
            self.assertFalse(settings.AppConfig.load().help_seen)
            settings.CONFIG_PATH.write_text('{"theme":"dark"}')
            config = settings.AppConfig.load()
            self.assertFalse(config.help_seen)
            config.help_seen = True; config.save()
            self.assertTrue(settings.AppConfig.load().help_seen)

    def test_nonfinite_detected_obs_port_does_not_crash_startup(self):
        import platform_support
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'obs-studio' / 'plugin_config' / 'obs-websocket' / 'config.json'
            path.parent.mkdir(parents=True)
            path.write_text('{"server_port": 1e309}', encoding='utf-8')
            with patch.dict(platform_support.os.environ, {'APPDATA': temporary}):
                self.assertEqual(platform_support.detect_obs_websocket_settings()[1], 4455)

    def test_json_replace_failure_restores_previous_password_and_json(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp)/"config.json"), patch.object(settings, "WindowsCredentialStore") as store:
            previous = '{"obs_port":4455}'
            settings.CONFIG_PATH.write_text(previous)
            store.return_value.read.return_value = "old-test-password"
            with patch.object(Path, "replace", side_effect=OSError("replace failed")):
                with self.assertRaises(OSError):
                    settings.AppConfig(obs_password="new-test-password").save(save_password=True)
            self.assertEqual([call.args[0] for call in store.return_value.write.call_args_list], ["new-test-password", "old-test-password"])
            self.assertEqual(settings.CONFIG_PATH.read_text(), previous)
            self.assertFalse(settings.CONFIG_PATH.with_suffix('.tmp').exists())

    def test_json_prepare_failure_does_not_touch_password(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp)/"config.json"), patch.object(settings, "WindowsCredentialStore") as store:
            with patch.object(Path, "write_text", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    settings.AppConfig(obs_password="new-test-password").save(save_password=True)
            store.return_value.write.assert_not_called()

    def test_save_restore_and_no_password_in_json(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp) / "config.json"), patch.object(settings, "detect_obs_websocket_settings", return_value=("127.0.0.1", 4455, "")), patch.object(settings, "WindowsCredentialStore") as store:
            store.return_value.read.return_value = "secret"
            config = settings.AppConfig(obs_password="secret", sound_enabled=False, threshold_gb=5.5, remote_port=8888, theme="dark")
            config.sound_actions["pause"] = False
            config.save()
            raw = settings.CONFIG_PATH.read_text()
            self.assertNotIn("secret", raw)
            loaded = settings.AppConfig.load()
            self.assertFalse(loaded.sound_enabled)
            self.assertFalse(loaded.sound_actions["pause"])
            self.assertEqual(loaded.remote_port, 8888)
            self.assertEqual(loaded.threshold_gb, 5.5)
            self.assertEqual(loaded.theme, "dark")

    def test_legacy_hotkeys_are_preserved_and_normalized(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp) / "config.json"):
            settings.CONFIG_PATH.write_text(json.dumps({"start": "Ctrl+F9", "pause_hotkey": "Ctrl+F10"}))
            settings.AppConfig().save()
            saved = json.loads(settings.CONFIG_PATH.read_text())
            self.assertEqual(saved["start_hotkey"], "Ctrl+F9")
            self.assertEqual(saved["pause_hotkey"], "Ctrl+F10")

    def test_malformed_config_uses_defaults(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp) / "config.json"), patch.object(settings, "detect_obs_websocket_settings", return_value=("127.0.0.1", 4455, "")), patch.object(settings, "WindowsCredentialStore") as store:
            store.return_value.read.return_value = ""
            settings.CONFIG_PATH.write_text("[]")
            self.assertEqual(settings.AppConfig.load().remote_port, 8765)

    def test_phone_address_uses_lan_instead_of_vpn(self):
        from remote_server import lan_addresses
        with patch("remote_server.socket.socket") as sock, patch("remote_server.socket.gethostbyname_ex", return_value=("pc", [], ["198.18.0.1", "192.168.1.2"])):
            sock.return_value.__enter__.return_value.getsockname.return_value = ("198.18.0.1", 12345)
            self.assertEqual(lan_addresses(), ["192.168.1.2"])

    def test_lan_addresses_filters_unspecified_multicast_and_invalid_entries(self):
        from remote_server import lan_addresses
        with patch("remote_server.socket.socket") as sock, \
             patch("remote_server.socket.gethostbyname_ex", return_value=("pc", [], ["0.0.0.0", "224.0.0.1", "not-an-ip", "192.168.1.10"])):
            sock.return_value.__enter__.return_value.getsockname.return_value = ("0.0.0.0", 12345)
            self.assertEqual(lan_addresses(), ["192.168.1.10"])

    def test_boolean_values_in_config_are_not_coerced_to_ports_or_threshold(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp) / "config.json"), \
             patch.object(settings, "detect_obs_websocket_settings", return_value=("127.0.0.1", 4455, "")), \
             patch.object(settings, "WindowsCredentialStore") as store:
            store.return_value.read.return_value = ""
            settings.CONFIG_PATH.write_text(json.dumps({"obs_port": True, "remote_port": False, "threshold_gb": True}))
            loaded = settings.AppConfig.load()
            self.assertEqual(loaded.obs_port, 4455)
            self.assertEqual(loaded.remote_port, 8765)
            self.assertEqual(loaded.threshold_gb, 2.0)

    def test_detect_obs_websocket_rejects_boolean_out_of_range_and_empty_appdata(self):
        import platform_support
        with patch.dict(platform_support.os.environ, {"APPDATA": ""}):
            self.assertEqual(platform_support.detect_obs_websocket_settings(), ("127.0.0.1", 4455, ""))
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "obs-studio" / "plugin_config" / "obs-websocket" / "config.json"
            path.parent.mkdir(parents=True)
            for bad_port in (True, False, 0, -5, 99999):
                with self.subTest(bad_port=bad_port):
                    path.write_text(json.dumps({"server_enabled": True, "server_port": bad_port}), encoding="utf-8")
                    with patch.dict(platform_support.os.environ, {"APPDATA": temporary}):
                        self.assertEqual(platform_support.detect_obs_websocket_settings()[1], 4455)

    def test_remote_obs_host_with_empty_credential_does_not_inherit_local_password(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp) / "config.json"), \
             patch.object(settings, "detect_obs_websocket_settings", return_value=("127.0.0.1", 4455, "local-secret")), \
             patch.object(settings, "WindowsCredentialStore") as store:
            store.return_value.read.return_value = ""
            settings.CONFIG_PATH.write_text(json.dumps({"obs_host": "192.168.1.50"}), encoding="utf-8")
            self.assertEqual(settings.AppConfig.load().obs_password, "")
            settings.CONFIG_PATH.write_text(json.dumps({"obs_host": "127.0.0.1"}), encoding="utf-8")
            self.assertEqual(settings.AppConfig.load().obs_password, "local-secret")

    def test_detect_obs_websocket_clears_password_when_auth_disabled(self):
        import platform_support
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "obs-studio" / "plugin_config" / "obs-websocket" / "config.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({
                "server_enabled": True, "server_port": 4456,
                "auth_required": False, "server_password": "stale-password",
            }), encoding="utf-8")
            with patch.dict(platform_support.os.environ, {"APPDATA": temporary}):
                self.assertEqual(platform_support.detect_obs_websocket_settings(), ("127.0.0.1", 4456, ""))

    def test_corrupted_credential_allows_password_overwrite_and_leaves_no_temp_file(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp) / "config.json"), \
             patch.object(settings, "WindowsCredentialStore") as store:
            store.return_value.read.side_effect = ValueError("corrupted")
            settings.AppConfig(obs_password="new-password").save(save_password=True)
            store.return_value.write.assert_called_once_with("new-password")
            self.assertEqual([p.name for p in Path(tmp).iterdir()], ["config.json"])
            store.return_value.write.reset_mock()
            with patch.object(Path, "replace", side_effect=OSError("replace failed")):
                with self.assertRaises(OSError):
                    settings.AppConfig(obs_password="another-password").save(save_password=True)
            store.return_value.delete.assert_called_once()

    def test_credential_read_oserror_fails_before_creating_temp_file(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp) / "config.json"), \
             patch.object(settings, "WindowsCredentialStore") as store:
            store.return_value.read.side_effect = OSError("access denied")
            with self.assertRaises(OSError):
                settings.AppConfig(obs_password="secret").save(save_password=True)
            self.assertEqual(list(Path(tmp).iterdir()), [])

    def test_credential_store_validates_length_and_invalid_utf16(self):
        import ctypes
        import platform_support
        store = platform_support.WindowsCredentialStore()
        with self.assertRaises(ValueError):
            store.write("a" * 1500)
        bad_bytes = b"\xff\xd8"
        buf = (ctypes.c_byte * len(bad_bytes)).from_buffer_copy(bad_bytes)
        cred = platform_support._CREDENTIALW()
        cred.CredentialBlobSize = len(bad_bytes)
        cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte))
        def fake_read(target, cred_type, flags, ptr_out):
            ptr_out._obj.contents = cred
            return 1
        fake_advapi = MagicMock()
        fake_advapi.CredReadW.side_effect = fake_read
        store._advapi32 = fake_advapi
        with self.assertRaises(ValueError):
            store.read()
        cred.CredentialBlobSize = 0
        cred.CredentialBlob = None
        self.assertEqual(store.read(), "")

    def test_disabled_new_obs_websocket_config_does_not_fall_back_to_legacy(self):
        import platform_support
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "obs-studio" / "plugin_config"
            (root / "obs-websocket").mkdir(parents=True)
            (root / "obs-websocket" / "config.json").write_text(json.dumps({"server_enabled": False, "server_port": 4457, "server_password": "new"}), encoding="utf-8")
            (root / "obs-websocket.json").write_text(json.dumps({"enabled": True, "port": 4458, "password": "legacy"}), encoding="utf-8")
            with patch.dict(platform_support.os.environ, {"APPDATA": temporary}):
                self.assertEqual(platform_support.detect_obs_websocket_settings(), ("127.0.0.1", 4455, ""))

    def test_load_ignores_invalid_obs_host_in_config_json(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp) / "config.json"), \
             patch.object(settings, "detect_obs_websocket_settings", return_value=("127.0.0.1", 4455, "")), \
             patch.object(settings, "WindowsCredentialStore") as store:
            store.return_value.read.return_value = ""
            settings.CONFIG_PATH.write_text(json.dumps({"obs_host": "127.0.0.1:9999"}), encoding="utf-8")
            self.assertEqual(settings.AppConfig.load().obs_host, "127.0.0.1")

    def test_lan_addresses_prefers_172_private_over_cgnat_and_falls_back_to_getaddrinfo(self):
        from remote_server import lan_addresses
        with patch("remote_server.socket.socket") as sock, \
             patch("remote_server.socket.gethostbyname_ex", return_value=("pc", [], ["100.64.0.5", "172.16.10.2"])):
            sock.return_value.__enter__.return_value.getsockname.return_value = ("100.64.0.5", 12345)
            self.assertEqual(lan_addresses(), ["172.16.10.2", "100.64.0.5"])
        with patch("remote_server.socket.socket") as sock, \
             patch("remote_server.socket.gethostbyname_ex", side_effect=OSError("legacy failed")), \
             patch("remote_server.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("192.168.1.33", 0))]):
            sock.return_value.__enter__.side_effect = OSError()
            self.assertEqual(lan_addresses(), ["192.168.1.33"])

    def test_validate_obs_host_rejects_unspecified_multicast_and_dots(self):
        for bad in ("0.0.0.0", "::", "[::]", "224.0.0.1", "ff02::1", ".", ".."):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    settings.validate_obs_host(bad)
        for local in ("127.0.0.1", "127.0.0.2", "localhost", "localhost.", "::1", "[::1]", "[0:0:0:0:0:0:0:1]"):
            with self.subTest(local=local):
                self.assertTrue(settings.is_local_obs_host(local))
        self.assertFalse(settings.is_local_obs_host("192.168.1.50"))

    def test_whitespace_appdata_and_non_string_obs_password_fall_back_safely(self):
        import importlib.util
        import os
        spec = importlib.util.spec_from_file_location("_platform_support_ws", Path(__file__).parent / "platform_support.py")
        module = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, {"APPDATA": "   "}, clear=False):
            spec.loader.exec_module(module)
            self.assertEqual(module.APP_DIR, Path.home() / "OBSAudioMonitor")
            self.assertEqual(module.detect_obs_websocket_settings(), ("127.0.0.1", 4455, ""))
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "obs-studio" / "plugin_config" / "obs-websocket" / "config.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({"server_enabled": "invalid", "server_password": True}), encoding="utf-8")
            with patch.dict(os.environ, {"APPDATA": temporary}, clear=False):
                self.assertEqual(module.detect_obs_websocket_settings(), ("127.0.0.1", 4455, ""))

    def test_lan_addresses_skips_clash_tun_probe_and_prefers_real_lan_adapter(self):
        from remote_server import lan_addresses
        def fake_connect(addr):
            target_ip = addr[0]
            sock.__enter__.return_value.getsockname.return_value = ("198.18.0.1", 12345) if target_ip == "192.0.2.1" else ("192.168.50.88", 12345)
        sock = MagicMock()
        sock.__enter__.return_value.connect.side_effect = fake_connect
        with patch("remote_server.socket.socket", return_value=sock), \
             patch("remote_server.socket.gethostbyname_ex", return_value=("pc", [], ["192.168.56.1", "192.168.50.88"])):
            self.assertEqual(lan_addresses(), ["192.168.50.88", "192.168.56.1"])

    def test_load_rounds_threshold_gb_to_single_decimal(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp) / "config.json"), \
             patch.object(settings, "detect_obs_websocket_settings", return_value=("127.0.0.1", 4455, "")), \
             patch.object(settings, "WindowsCredentialStore") as store:
            store.return_value.read.return_value = ""
            settings.CONFIG_PATH.write_text(json.dumps({"threshold_gb": 2.34}), encoding="utf-8")
            self.assertEqual(settings.AppConfig.load().threshold_gb, 2.3)

    def test_is_local_obs_host_and_validate_handle_mapped_ipv6_broadcast_and_bad_labels(self):
        self.assertTrue(settings.is_local_obs_host("::ffff:127.0.0.1"))
        self.assertTrue(settings.is_local_obs_host("[::ffff:127.0.0.1]"))
        self.assertEqual(settings.validate_obs_host("localhost."), "localhost.")
        for bad in ("::ffff:0.0.0.0", "::ffff:224.0.0.1", "255.255.255.255", "::ffff:255.255.255.255", ".bad", "bad..host", "host\x7f", "bad<host"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    settings.validate_obs_host(bad)

    def test_lan_addresses_falls_back_to_getaddrinfo_when_hosts_only_has_link_local_or_benchmark(self):
        from remote_server import lan_addresses
        for unusable in ("169.254.1.2", "198.18.0.1"):
            with self.subTest(unusable=unusable):
                with patch("remote_server.socket.socket") as sock, \
                     patch("remote_server.socket.gethostbyname_ex", return_value=("pc", [], [unusable])), \
                     patch("remote_server.socket.getaddrinfo", return_value=[(2, 1, 6, "", ("192.168.50.11", 0))]):
                    sock.return_value.__enter__.side_effect = OSError()
                    self.assertEqual(lan_addresses(), ["192.168.50.11"])

    def test_title_bar_theme_force_and_clear_cache_handle_reused_hwnd(self):
        import platform_support
        calls = []
        def fake_setter(hwnd, attr, data, size):
            calls.append((hwnd, attr))
            return 0
        with patch.object(platform_support, "_dwm_setter", return_value=fake_setter), \
             patch.object(platform_support, "_TITLE_BAR_CACHE", {}), \
             patch.object(platform_support, "_UNSUPPORTED_DWM_ATTRS", set()):
            platform_support.set_title_bar_theme(202, True, "#161514", "#f3efe8")
            platform_support.set_title_bar_theme(202, True, "#161514", "#f3efe8", force=True)
            self.assertEqual(len(calls), 6)
            platform_support.clear_title_bar_cache(202)
            platform_support.set_title_bar_theme(202, True, "#161514", "#f3efe8")
            self.assertEqual(len(calls), 9)

    def test_validate_obs_host_rejects_malformed_ipv4_fullwidth_colon_and_bad_labels(self):
        for bad in ("192.168.1.999", "192.168.1.1.", "12345", "127.0.0.1：4455", "-bad.local", "bad-.local", "obs;id", "a" * 64 + ".local"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    settings.validate_obs_host(bad)
        for good in ("obs-pc.local", "localhost.", "my-host", "192.168.1.20"):
            with self.subTest(good=good):
                self.assertEqual(settings.validate_obs_host(good), good)

    def test_local_host_on_different_port_does_not_inherit_detected_default_password(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp) / "config.json"), \
             patch.object(settings, "detect_obs_websocket_settings", return_value=("127.0.0.1", 4455, "local-secret")), \
             patch.object(settings, "WindowsCredentialStore") as store:
            store.return_value.read.return_value = ""
            settings.CONFIG_PATH.write_text(json.dumps({"obs_host": "127.0.0.1", "obs_port": 4456}), encoding="utf-8")
            loaded = settings.AppConfig.load()
            self.assertEqual(loaded.obs_port, 4456)
            self.assertEqual(loaded.obs_password, "")

    def test_lan_addresses_prefers_true_rfc1918_over_non_rfc1918_private_ranges(self):
        from remote_server import lan_addresses
        sock = MagicMock()
        sock.__enter__.return_value.connect.side_effect = OSError("no route")
        with patch("remote_server.socket.socket", return_value=sock), \
             patch("remote_server.socket.gethostbyname_ex", return_value=("pc", [], ["192.0.2.10", "192.168.50.8"])):
            self.assertEqual(lan_addresses(), ["192.168.50.8", "192.0.2.10"])

    def test_title_bar_theme_falls_back_to_attribute_19_on_win10_1903(self):
        import platform_support
        calls = []
        def fake_setter(hwnd, attr, data, size):
            calls.append((hwnd, attr))
            if attr == 20:
                return 0x80070057
            return 0
        with patch.object(platform_support, "_dwm_setter", return_value=fake_setter), \
             patch.object(platform_support, "_TITLE_BAR_CACHE", {}), \
             patch.object(platform_support, "_UNSUPPORTED_DWM_ATTRS", set()):
            platform_support.set_title_bar_theme(303, True, "#161514", "#f3efe8")
            platform_support.set_title_bar_theme(303, True, "#161514", "#f3efe8")
        self.assertEqual(calls, [(303, 20), (303, 19), (303, 35), (303, 36)])

    def test_validate_obs_host_rejects_rfc1122_this_network_0_8(self):
        for bad in ("0.1.2.3", "::ffff:0.1.2.3"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                settings.validate_obs_host(bad)

    def test_load_avoids_self_connection_even_when_config_json_missing_or_invalid(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp) / "config.json"), \
             patch.object(settings, "detect_obs_websocket_settings", return_value=("127.0.0.1", 8765, "")), \
             patch.object(settings, "WindowsCredentialStore") as store:
            store.return_value.read.return_value = ""
            loaded_missing = settings.AppConfig.load()
            self.assertEqual(loaded_missing.remote_port, 8766)
            settings.CONFIG_PATH.write_text("{broken json", encoding="utf-8")
            loaded_broken = settings.AppConfig.load()
            self.assertEqual(loaded_broken.remote_port, 8766)

    def test_load_and_detect_reject_fractional_float_ports_and_non_bool_enabled(self):
        import os
        import platform_support
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp) / "config.json"), \
             patch.object(settings, "detect_obs_websocket_settings", return_value=("127.0.0.1", 4455, "")), \
             patch.object(settings, "WindowsCredentialStore") as store:
            store.return_value.read.return_value = ""
            settings.CONFIG_PATH.write_text(json.dumps({"obs_port": 4455.9, "remote_port": "8765.5"}), encoding="utf-8")
            loaded = settings.AppConfig.load()
            self.assertEqual(loaded.obs_port, 4455)
            self.assertEqual(loaded.remote_port, 8765)
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"APPDATA": tmp}, clear=False):
            cfg_dir = Path(tmp) / "obs-studio" / "plugin_config" / "obs-websocket"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            (cfg_dir / "config.json").write_text(json.dumps({"server_enabled": "false", "enabled": False, "server_port": 4456.8}), encoding="utf-8")
            self.assertEqual(platform_support.detect_obs_websocket_settings(), ("127.0.0.1", 4455, ""))
            (cfg_dir / "config.json").write_text(json.dumps({"server_enabled": "false", "server_port": 4456.8}), encoding="utf-8")
            self.assertEqual(platform_support.detect_obs_websocket_settings(), ("127.0.0.1", 4455, ""))

    def test_load_rejects_out_of_range_threshold_before_rounding(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(settings, "CONFIG_PATH", Path(tmp) / "config.json"), \
             patch.object(settings, "detect_obs_websocket_settings", return_value=("127.0.0.1", 4455, "")), \
             patch.object(settings, "WindowsCredentialStore") as store:
            store.return_value.read.return_value = ""
            for bad_value in (0.05, 0.09, 102400.04):
                with self.subTest(bad_value=bad_value):
                    settings.CONFIG_PATH.write_text(json.dumps({"threshold_gb": bad_value}), encoding="utf-8")
                    self.assertEqual(settings.AppConfig.load().threshold_gb, 2.0)

    def test_validate_obs_host_strips_edge_invisible_characters_but_keeps_inner_checks(self):
        self.assertEqual(settings.validate_obs_host("\u200b192.168.1.50\ufeff"), "192.168.1.50")
        self.assertEqual(settings.validate_obs_host("\u00a0localhost\u2060"), "localhost")
        for bad in ("192.168.\u200b1.50", "bad\u00a0host"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                settings.validate_obs_host(bad)


class DesktopTests(unittest.TestCase):
    def test_occupied_remote_port_does_not_block_saving_obs_settings(self):
        self.app.remote = None
        candidate = settings.AppConfig(obs_port=4456, remote_enabled=True, remote_port=8765)
        with patch.object(self.app, "_create_remote", side_effect=OSError("port in use")), \
             patch.object(settings.AppConfig, "save"):
            self.app.apply_settings(candidate)
        self.assertEqual(self.app.config.obs_port, 4456)
        self.assertIsNone(self.app.remote)

    def test_disabling_remote_logs_stopped_message(self):
        self.start_phone()
        self.app.clear_activity_log()
        candidate = settings.AppConfig(remote_enabled=False, remote_port=self.config.remote_port)
        with patch.object(settings.AppConfig, "save"):
            self.app.apply_settings(candidate)
        self.assertTrue(any("手机遥控已关闭" in entry[2] for entry in self.app.activity_entries))

    def test_activity_item_sets_display_text_and_qr_cache_reuses_pixmap(self):
        item = self.app._make_activity_item("12:00:00", "info", "测试记录")
        self.assertEqual(item.text(), "12:00:00  测试记录")
        self._fake_phone_service()
        self.app._known_addresses = ["192.0.2.10"]
        self.app._sync_remote_ui(discover=False)
        with patch("desktop_ui.qrcode.QRCode") as qr_cls:
            self.app._refresh_qr()
        qr_cls.assert_not_called()

    def _fake_phone_service(self):
        self.app.remote = MagicMock()
        self.app.remote.url.side_effect = lambda address: f'http://{address}:8765/#token=test'

    def test_network_discovery_runs_off_the_gui_thread(self):
        self._fake_phone_service()
        observed = []
        ui_thread = threading.get_ident()
        def discover():
            observed.append(threading.get_ident())
            return ['192.0.2.10']
        with patch('desktop_ui.lan_addresses', side_effect=discover):
            self.app._sync_remote_ui()
            deadline = time.monotonic()+2
            while self.app._address_probe_running and time.monotonic()<deadline:
                self.qt.processEvents(); time.sleep(0.005)
        self.assertEqual(len(observed), 1)
        self.assertNotEqual(observed[0], ui_thread)
        self.assertEqual(self.app.address_combo.currentData(), '192.0.2.10')
        self.assertTrue(self.app.copy_button.isEnabled())

    def test_network_change_refreshes_link_and_preserves_a_valid_manual_selection(self):
        self._fake_phone_service()
        self.app._on_addresses_ready(['192.0.2.10','192.0.2.20'])
        self.app.address_combo.setCurrentIndex(1)
        self.app.address_combo.activated.emit(1)
        self.app._on_addresses_ready(['192.0.2.30','192.0.2.20'])
        self.assertEqual(self.app.address_combo.currentData(), '192.0.2.20')
        self.app._on_addresses_ready(['192.0.2.30'])
        self.app.copy_link()
        self.assertIn('192.0.2.30', self.qt.clipboard().text())

    def test_changed_default_route_updates_the_automatic_qr_address(self):
        self._fake_phone_service()
        self.app._on_addresses_ready(['192.0.2.10','192.0.2.20'])
        self.assertEqual(self.app.address_combo.currentData(), '192.0.2.10')
        self.app._on_addresses_ready(['192.0.2.20','192.0.2.10'])
        self.assertEqual(self.app.address_combo.currentData(), '192.0.2.20')

    def test_no_network_does_not_offer_a_loopback_phone_link(self):
        self._fake_phone_service()
        self.app._sync_remote_ui(discover=False)
        self.assertFalse(self.app.copy_button.isEnabled())
        self.assertTrue(self.app.open_button.isEnabled())
        self.app._on_addresses_ready(['192.0.2.10'])
        self.assertTrue(self.app.copy_button.isEnabled())
        self.app._on_addresses_ready([])
        self.assertFalse(self.app.copy_button.isEnabled())
        self.assertIsNone(self.app.address_combo.currentData())

    def test_late_network_discovery_cannot_update_a_closed_window(self):
        self.app.close()
        with patch.object(self.app, '_sync_remote_ui') as update:
            self.app._on_addresses_ready(['192.0.2.10'])
        update.assert_not_called()
        self.assertFalse(self.app.network_timer.isActive())

    def test_reselecting_current_theme_keeps_transition_and_avoids_another_save(self):
        self.app.show(); self.qt.processEvents()
        with patch('desktop_ui.animations_enabled', return_value=True), patch.object(self.config, 'save') as save:
            self.app.apply_theme('dark')
            animation = self.app._theme_animation
            self.app.theme_buttons['dark'].click()
            self.assertIs(self.app._theme_animation, animation)
            self.assertTrue(self.app.theme_buttons['dark'].isChecked())
            self.assertEqual(save.call_count, 1)

    def test_main_window_close_also_closes_owned_dialogs(self):
        from PySide6.QtWidgets import QDialog
        self.app.show(); self.app.open_settings(); self.app.show_help()
        self.qt.processEvents()
        self.app.close(); self.qt.processEvents()
        self.assertTrue(self.app.closed)
        self.assertFalse(any(dialog.isVisible() for dialog in self.app.findChildren(QDialog)))

    def test_closing_settings_during_theme_transition_releases_layers(self):
        self.app.show(); self.app.open_settings(); self.qt.processEvents()
        with patch('desktop_ui.animations_enabled', return_value=True), patch.object(self.config, 'save'):
            self.app.apply_theme('dark')
        self.app.settings_window.reject(); self.qt.processEvents()
        self.assertIsNone(self.app.settings_window)
        self.assertIsNone(self.app._theme_animation)
        self.assertEqual(self.app._theme_overlays, [])

    def test_closed_settings_dialogs_are_released(self):
        from PySide6.QtCore import QCoreApplication, QEvent
        from PySide6.QtWidgets import QDialog
        self.app.show(); self.qt.processEvents()
        for _ in range(8):
            self.app.open_settings()
            self.app.settings_window.reject()
            self.qt.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertIsNone(self.app.settings_window)
        self.assertEqual(self.app.findChildren(QDialog), [])

    def test_first_run_help_opens_once_keeps_refreshing_and_can_be_opened_manually(self):
        self.app.show(); self.qt.processEvents()
        with patch.object(self.config, 'save') as save:
            self.app.show_first_run_help()
            dialog = self.app.help_window
            self.assertTrue(dialog.isVisible())
            self.assertTrue(self.config.help_seen)
            self.app.show_first_run_help()
            self.app.show_help()
            self.assertIs(self.app.help_window, dialog)
            self.assertEqual(save.call_count, 1)
        self.app.controller._observe({'outputActive':True,'outputBytes':123456})
        self.app._tick()
        self.assertEqual(self.app.size_exact_label.text(), '123,456 字节')
        dialog.accept()
        self.app.show_first_run_help()
        self.assertFalse(dialog.isVisible())
        self.app.show_help()
        self.assertIs(self.app.help_window, dialog)
        self.assertTrue(self.app.help_window.isVisible())
        self.app.help_window.accept()

    def test_reopened_app_does_not_show_first_run_help(self):
        self.config.help_seen = True
        self.app.show(); self.qt.processEvents()
        self.app.show_first_run_help()
        self.assertIsNone(self.app.help_window)

    def test_first_run_help_save_failure_is_retryable_and_does_not_close_help(self):
        self.app.show(); self.qt.processEvents()
        with patch.object(self.config, 'save', side_effect=OSError('disk full')):
            self.app.show_first_run_help()
        self.assertFalse(self.config.help_seen)
        self.assertTrue(self.app.help_window.isVisible())
        with patch.object(self.config, 'save'):
            self.app.show_first_run_help()
        self.assertTrue(self.config.help_seen)
        self.app.help_window.accept()

    def test_saving_connection_settings_preserves_first_run_help_state(self):
        self.config.help_seen = True
        candidate = settings.AppConfig()
        candidate.remote_enabled = False
        with patch.object(settings.AppConfig, 'save'):
            self.app.apply_settings(candidate)
        self.assertTrue(self.app.config.help_seen)

    def test_first_run_callback_after_close_does_not_open_dialog(self):
        self.app.close()
        with patch.object(self.config, 'save') as save:
            self.app.show_first_run_help()
        self.assertIsNone(self.app.help_window)
        save.assert_not_called()

    def test_number_fields_click_type_and_respect_limits(self):
        from desktop_ui import NumberField
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        self.app.open_settings(); self.qt.processEvents()
        fields = self.app.settings_window.findChildren(NumberField)
        self.assertEqual(len(fields), 3)
        for field in fields:
            spin = field.spin
            self.assertGreater(spin.lineEdit().width(), spin.width() // 2)
            original = spin.value()
            QTest.mouseClick(field.plus, Qt.MouseButton.LeftButton)
            self.assertEqual(spin.value(), original + spin.singleStep())
            QTest.mouseClick(field.minus, Qt.MouseButton.LeftButton)
            self.assertEqual(spin.value(), original)
            spin.setValue(spin.maximum())
            self.assertFalse(field.plus.isEnabled())
            spin.setValue(spin.minimum())
            self.assertFalse(field.minus.isEnabled())
        port = fields[0].spin
        port.setFocus(); port.selectAll()
        QTest.keyClicks(port, '6000')
        QTest.keyClick(port, Qt.Key.Key_Up)
        self.assertEqual(port.value(), 6001)

    def test_theme_transition_blends_and_repeated_switches_keep_live_state(self):
        from desktop_ui import PALETTES
        from PySide6.QtCore import Qt
        self.app.show(); self.qt.processEvents()
        self.app.controller._observe({'outputActive':True, 'outputBytes':12345})
        with patch('desktop_ui.animations_enabled', return_value=True), patch.object(self.config, 'save'):
            self.app.apply_theme('dark')
            self.assertIsNotNone(self.app._theme_animation)
            self.app._theme_animation.setCurrentTime(120)
            pixel = self.app.centralWidget().grab().toImage().pixelColor(0, 0)
            self.assertNotIn(pixel.name(), (PALETTES['light']['bg'], PALETTES['dark']['bg']))
            self.assertTrue(all(layer.testAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
                                for layer in self.app._theme_overlays))
            self.app.controller._observe({'outputActive':True, 'outputPaused':True, 'outputBytes':54321})
            self.app._tick()
            self.app.apply_theme('light')
            self.app._theme_animation.setCurrentTime(240)
        self.assertIsNone(self.app._theme_animation)
        self.assertEqual(self.app._theme_overlays, [])
        self.assertEqual(self.app._title_colors['bg'], PALETTES['light']['bg'])
        self.assertTrue(self.app.theme_buttons['light'].isChecked())
        self.assertEqual(self.app.size_exact_label.text(), '54,321 字节')
        self.assertTrue(self.app.action_buttons['resume'].isEnabled())

    def test_failed_theme_save_during_transition_preserves_current_transition(self):
        self.app.show(); self.qt.processEvents()
        with patch('desktop_ui.animations_enabled', return_value=True), patch.object(self.config, 'save'):
            self.app.apply_theme('dark')
        animation = self.app._theme_animation
        with patch.object(self.config, 'save', side_effect=OSError('disk full')):
            self.app.apply_theme('light')
        self.assertIs(self.app._theme_animation, animation)
        self.assertEqual(self.config.theme, 'dark')
        self.assertTrue(self.app.theme_buttons['dark'].isChecked())
        animation.setCurrentTime(animation.duration())
        self.assertIsNone(self.app._theme_animation)

    def test_reduced_motion_and_resize_leave_no_transition_layer(self):
        from PySide6.QtCore import QSize
        from PySide6.QtGui import QResizeEvent
        self.app.show(); self.qt.processEvents()
        with patch('desktop_ui.animations_enabled', return_value=False), patch.object(self.config, 'save'):
            self.app.apply_theme('dark')
        self.assertIsNone(self.app._theme_animation)
        with patch('desktop_ui.animations_enabled', return_value=True), patch.object(self.config, 'save'):
            self.app.apply_theme('light')
        self.assertIsNotNone(self.app._theme_animation)
        self.qt.sendEvent(self.app, QResizeEvent(QSize(800, 540), self.app.size()))
        self.qt.processEvents()
        self.assertIsNone(self.app._theme_animation)
        self.assertEqual(self.app._theme_overlays, [])

    def test_main_window_uses_fixed_compact_size_and_clamps_for_small_screens(self):
        from PySide6.QtCore import QRect, Qt
        from desktop_ui import WINDOW_HEIGHT, WINDOW_WIDTH
        self.assertEqual(self.app.minimumSize(), self.app.maximumSize())
        self.assertFalse(bool(self.app.windowFlags() & Qt.WindowType.WindowMaximizeButtonHint))
        self.app._apply_fixed_window_size(QRect(0, 0, 1920, 1040))
        self.assertEqual((self.app.width(), self.app.height()), (WINDOW_WIDTH, WINDOW_HEIGHT))
        self.app._apply_fixed_window_size(QRect(0, 0, 800, 540))
        self.assertEqual((self.app.width(), self.app.height()), (768, 508))
        self.assertEqual(self.app.minimumSize(), self.app.maximumSize())

    def test_activity_feed_records_newest_first_syncs_dialog_and_clears_cleanly(self):
        from PySide6.QtCore import QCoreApplication, QEvent
        from PySide6.QtWidgets import QDialog
        from desktop_ui import ActivityDelegate
        self.app.show(); self.qt.processEvents()
        self.app._log('第一条操作', level='accent')
        self.app._log('第二条错误', level='red')
        self.assertEqual(self.app.activity_list.item(0).data(ActivityDelegate.ROLE_MESSAGE), '第二条错误')
        self.assertEqual(self.app.activity_list.item(0).data(ActivityDelegate.ROLE_LEVEL), 'red')
        self.app.open_activity_log(); self.qt.processEvents()
        self.assertIsNotNone(self.app.activity_window)
        self.assertTrue(self.app.activity_window.isVisible())
        self.app._log('实时同步记录', level='amber')
        self.assertEqual(self.app._activity_dialog_list.item(0).data(ActivityDelegate.ROLE_MESSAGE), '实时同步记录')
        self.app.clear_activity_log()
        self.assertEqual(self.app.activity_list.count(), 0)
        self.assertEqual(self.app._activity_dialog_list.count(), 0)
        self.assertTrue(self.app.activity_empty_label.isVisible())
        self.assertTrue(self.app._activity_dialog_empty.isVisible())
        self.assertFalse(self.app._activity_dialog_copy.isEnabled())
        self.assertFalse(self.app._activity_dialog_clear.isEnabled())
        self.app.activity_window.reject(); self.qt.processEvents()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        self.assertIsNone(self.app.activity_window)
        self.assertEqual(self.app.findChildren(QDialog), [])

    def test_disabled_size_alert_keeps_progress_at_zero_and_muted_sound_dims_actions(self):
        self.app.show(); self.qt.processEvents()
        self.config.alert_enabled = False
        self.config.sound_enabled = False
        self.app.controller._observe({"outputActive": True, "outputBytes": 10 * 1024**3})
        self.app._tick()
        self.assertEqual(self.app.progress.value(), 0)
        self.assertTrue(self.app.sound_muted_label.isVisible())
        self.assertTrue(all(item._dimmed for item in self.app.sound_vars.values()))

    def test_switch_entire_visible_surface_accepts_clicks(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        self.app.show(); self.qt.processEvents()
        with patch.object(self.config, 'save'):
            QTest.mouseClick(self.app.sound_switch, Qt.MouseButton.LeftButton, pos=QPoint(34, 12))
        self.assertFalse(self.app.sound_switch.isChecked())
        self.assertFalse(self.config.sound_enabled)

    def test_failed_theme_save_restores_the_selected_theme_button(self):
        for theme in ('dark', 'light'):
            with self.subTest(theme=theme), patch.object(self.config, 'save', side_effect=OSError('disk full')):
                self.app.theme_buttons[theme].click()
            self.assertTrue(self.app.theme_buttons['light'].isChecked())
            self.assertFalse(self.app.theme_buttons['dark'].isChecked())
            self.assertEqual(self.config.theme, 'light')

    def remote_settings(self, port):
        from PySide6.QtWidgets import QPushButton, QSpinBox
        self.app.open_settings()
        dialog = self.app.settings_window
        dialog.findChildren(QSpinBox)[1].setValue(port)
        return next(button for button in dialog.findChildren(QPushButton)
                    if button.text() == '保存并应用')

    def start_phone(self):
        from pairing import PairingIdentity
        self.app.pairing_identity = PairingIdentity()
        self.app.remote = RemoteServer(self.app.controller, host='127.0.0.1', port=0,
                                       identity=self.app.pairing_identity)
        self.app.remote.start()
        self.config.remote_port = self.app.remote.port
        return self.app.remote

    def test_occupied_new_phone_port_preserves_working_server_and_settings(self):
        import socket
        old = self.start_phone()
        with socket.socket() as occupied:
            occupied.bind(('0.0.0.0', 0)); occupied.listen()
            save_button = self.remote_settings(occupied.getsockname()[1])
            with patch.object(settings.AppConfig, 'save'), patch('desktop_ui.QMessageBox.warning'):
                save_button.click()
        self.assertIs(self.app.remote, old)
        self.assertEqual(self.app.config.remote_port, old.port)
        with urllib.request.urlopen(f'http://127.0.0.1:{old.port}/', timeout=2) as response:
            self.assertEqual(response.status, 200)

    def test_failed_save_after_preparing_new_port_releases_it_and_keeps_old_server(self):
        import socket
        old = self.start_phone()
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0)); new_port = reserve.getsockname()[1]
        save_button = self.remote_settings(new_port)
        with patch.object(settings.AppConfig, 'save', side_effect=OSError('disk full')), \
             patch('desktop_ui.QMessageBox.warning'):
            save_button.click()
        self.assertIs(self.app.remote, old)
        with socket.socket() as available:
            available.bind(('0.0.0.0', new_port))

    def test_phone_port_change_preserves_pairing_and_closes_old_listener(self):
        import socket
        old = self.start_phone()
        token = old.token
        with socket.socket() as reserve:
            reserve.bind(('127.0.0.1', 0)); new_port = reserve.getsockname()[1]
        save_button = self.remote_settings(new_port)
        with patch.object(settings.AppConfig, 'save'):
            save_button.click()
        self.assertIsNot(self.app.remote, old)
        self.assertEqual(self.app.remote.token, token)
        with socket.socket() as connection:
            self.assertNotEqual(connection.connect_ex(('127.0.0.1', old.port)), 0)
        request = urllib.request.Request(f'http://127.0.0.1:{new_port}/api/status',
                                         headers={'X-OBS-Token': token})
        with urllib.request.urlopen(request, timeout=2) as response:
            self.assertIn('revision', json.load(response))

    def test_sound_save_failure_restores_visible_switch(self):
        with patch.object(self.config, "save", side_effect=OSError("save failed")):
            self.app.sound_switch.setChecked(False)
        self.assertTrue(self.config.sound_enabled)
        self.assertTrue(self.app.sound_switch.isChecked())
        self.app._tick()
        self.assertTrue(self.app.sound_switch.isChecked())

    def test_initial_no_sample_does_not_label_stale_as_previous_data(self):
        self.app._tick()
        self.assertEqual(self.app.size_exact_label.text(), "尚未收到 OBS 数据")
        self.app.controller._observe({"outputActive": True, "outputBytes": 12345})
        self.app.controller._sampled_at = time.monotonic() - 4.0
        self.app._tick()
        self.assertEqual(self.app.size_exact_label.text(), "12,345 字节 · 上次数据")

    def test_settings_rejects_host_with_port_or_carriage_return(self):
        from PySide6.QtWidgets import QLineEdit, QPushButton
        for invalid in ("127.0.0.1:4455", "127.0\r.0.1"):
            with self.subTest(invalid=invalid):
                self.app.open_settings()
                dialog = self.app.settings_window
                dialog.findChildren(QLineEdit)[0].setText(invalid)
                save_button = next(b for b in dialog.findChildren(QPushButton) if b.text() == "保存并应用")
                with patch("desktop_ui.QMessageBox.warning") as warn, patch.object(settings.AppConfig, "save") as save:
                    save_button.click()
                warn.assert_called_once()
                save.assert_not_called()
                dialog.reject()
        self.app.open_settings()
        dialog = self.app.settings_window
        dialog.findChildren(QLineEdit)[0].setText("::1")
        save_button = next(b for b in dialog.findChildren(QPushButton) if b.text() == "保存并应用")
        with patch("desktop_ui.QMessageBox.warning") as warn, \
             patch.object(settings.AppConfig, "save") as save, \
             patch.object(self.app, "_create_remote", return_value=MagicMock(port=8765)):
            save_button.click()
        warn.assert_not_called()
        save.assert_called_once()
        self.assertEqual(self.app.config.obs_host, "::1")

    def test_sound_action_ui_saves_through_shared_controller(self):
        with patch.object(self.config, "save") as save:
            self.app.sound_vars["pause"].click()
            save.assert_called_once()
        self.assertFalse(self.controller_config_sound("pause"))

    def controller_config_sound(self, action):
        return self.app.controller.config.sound_actions[action]

    def setUp(self):
        from PySide6.QtWidgets import QApplication
        from desktop_ui import MonitorApp
        self.qt = QApplication.instance() or QApplication([])
        self.qt.setStyle("Fusion")
        self.config = settings.AppConfig()
        self.player = MagicMock()
        self.app = MonitorApp(config=self.config, start_services=False, player=self.player)

    def tearDown(self):
        self.app.close()

    def test_ui_initializes_and_disconnected_controls_disabled(self):
        self.app._tick()
        self.assertTrue(all(not b.isEnabled() for b in self.app.action_buttons.values()))

    def test_desktop_controls_follow_recording_and_pause_state(self):
        self.app.controller._observe({"outputActive": True, "outputPaused": False})
        self.app._tick()
        self.assertTrue(self.app.action_buttons["pause"].isEnabled())
        self.assertFalse(self.app.action_buttons["resume"].isEnabled())
        self.app.controller._observe({"outputActive": True, "outputPaused": True})
        self.app._tick()
        self.assertFalse(self.app.action_buttons["pause"].isEnabled())
        self.assertTrue(self.app.action_buttons["resume"].isEnabled())

    def test_all_four_sounds_can_be_muted(self):
        self.config.sound_enabled = False
        for action in core.REQUESTS:
            self.app._on_event("action", action)
        self.app._tick()
        self.player.play.assert_not_called()

    def test_individual_sound_toggle(self):
        self.config.sound_actions["pause"] = False
        for action in ("start", "stop", "pause", "resume"):
            self.app._on_event("action", action)
        self.app._tick()
        self.assertEqual([call.args[0] for call in self.player.play.call_args_list], ["start", "stop", "resume"])

    def test_light_dark_theme_switch_preserves_recording_state(self):
        self.app.controller._observe({"outputActive": True, "outputBytes": 123456})
        before = self.app.controller.snapshot()
        with patch.object(self.config, "save") as save:
            self.app.apply_theme("dark")
            self.assertTrue(self.app.theme_buttons["dark"].isChecked())
            self.assertEqual(self.config.theme, "dark")
            self.app.apply_theme("light")
            self.assertTrue(self.app.theme_buttons["light"].isChecked())
            self.assertEqual(save.call_count, 2)
        after = self.app.controller.snapshot()
        self.assertEqual({k: before[k] for k in ("active", "paused", "bytes", "duration_ms")},
                         {k: after[k] for k in ("active", "paused", "bytes", "duration_ms")})

    def test_exact_byte_count_is_displayed_on_desktop(self):
        self.app.controller._observe({"outputActive": True, "outputBytes": 123456789})
        self.app._tick()
        self.assertEqual(self.app.size_exact_label.text(), "123,456,789 字节")

    def test_desktop_request_error_logs_once_without_duplicate_entry(self):
        self.app.clear_activity_log()
        future = Future()
        future.set_exception(core.OBSRequestError("当前编码器不支持暂停"))
        with patch.object(self.app.controller, "submit", return_value=future):
            self.app._on_event("error", "当前编码器不支持暂停")
            self.app.perform("pause")
            self.app._tick()
        self.assertEqual(len(self.app.activity_entries), 1)
        self.assertEqual(self.app.activity_entries[0][2], "当前编码器不支持暂停")

    def test_settings_rejects_bracketed_ipv6_with_port_and_accepts_plain_ipv6(self):
        import desktop_ui
        for bad in ("[::1]:4455", "[::1", "::1]", "127.0.0.1:4455", "bad\x00host"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    desktop_ui._validate_obs_host(bad)
        self.assertEqual(desktop_ui._validate_obs_host("::1"), "::1")
        self.assertEqual(desktop_ui._validate_obs_host("[::1]"), "[::1]")

    def test_disabled_remote_disables_address_selector_and_shows_closed_state(self):
        self.app.remote = None
        self.app._known_addresses = ["192.0.2.10"]
        self.app._sync_remote_ui(discover=False)
        self.assertFalse(self.app.address_combo.isEnabled())
        self.assertEqual(self.app.address_combo.currentText(), "手机遥控已关闭")
        self.assertIsNone(self.app.address_combo.currentData())

    def test_repeated_copy_link_resets_feedback_timer(self):
        self._fake_phone_service()
        self.app._known_addresses = ["192.0.2.10"]
        self.app._sync_remote_ui(discover=False)
        self.app.copy_link()
        self.assertEqual(self.app.copy_button.text(), "已复制")
        self.assertTrue(self.app._copy_link_timer.isActive())
        self.app.copy_link()
        self.assertEqual(self.app.copy_button.text(), "已复制")
        self.app._copy_link_timer.timeout.emit()
        self.assertEqual(self.app.copy_button.text(), "复制链接")

    def test_large_threshold_gb_preserves_decimal_digit(self):
        self.config.threshold_gb = 100000.5
        self.app._tick()
        self.assertEqual(self.app.threshold_label.text(), "提醒于 100000.5 GB · 每次一次")

    def test_reset_pairing_works_when_remote_is_disabled(self):
        from PySide6.QtWidgets import QMessageBox, QPushButton
        self.app.remote = None
        self.app.open_settings()
        reset_btn = next(b for b in self.app.settings_window.findChildren(QPushButton) if b.text() == "重置所有手机配对")
        self.assertTrue(reset_btn.isEnabled())
        fake_identity = MagicMock()
        with patch("desktop_ui.PairingIdentity.persistent", return_value=fake_identity), \
             patch("desktop_ui.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            reset_btn.click()
        fake_identity.rotate.assert_called_once()

    def test_non_dialog_popup_show_does_not_sync_title_bars(self):
        from PySide6.QtCore import QEvent
        from PySide6.QtWidgets import QWidget
        popup = QWidget(self.app)
        with patch.object(self.app, "_sync_title_bars") as sync:
            self.app.eventFilter(popup, QEvent(QEvent.Type.Show))
        sync.assert_not_called()

    def test_activity_dialog_resize_finishes_theme_transition(self):
        from PySide6.QtCore import QSize
        from PySide6.QtGui import QResizeEvent
        self.app.show()
        self.app.open_activity_log()
        self.qt.processEvents()
        with patch("desktop_ui.animations_enabled", return_value=True), patch.object(self.config, "save"):
            self.app.apply_theme("dark")
        self.assertIsNotNone(self.app._theme_animation)
        self.qt.sendEvent(self.app.activity_window, QResizeEvent(QSize(560, 440), self.app.activity_window.size()))
        self.qt.processEvents()
        self.assertIsNone(self.app._theme_animation)
        self.assertEqual(self.app._theme_overlays, [])

    def test_enter_key_in_settings_saves_instead_of_resetting_pairing(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QLineEdit
        self.app.open_settings()
        dialog = self.app.settings_window
        dialog.show()
        self.qt.processEvents()
        host_edit = dialog.findChildren(QLineEdit)[0]
        host_edit.setFocus()
        self.qt.processEvents()
        with patch.object(self.app, "reset_phone_pairing") as reset_mock, \
             patch.object(self.app, "apply_settings", return_value=self.config) as save_mock:
            QTest.keyClick(host_edit, Qt.Key.Key_Return)
            self.qt.processEvents()
        reset_mock.assert_not_called()
        save_mock.assert_called_once()

    def test_password_field_toggles_visibility_without_breaking_widget_counts(self):
        from desktop_ui import NumberField, PasswordField
        from PySide6.QtWidgets import QLineEdit
        self.app.open_settings()
        dialog = self.app.settings_window
        self.assertEqual(len(dialog.findChildren(NumberField)), 3)
        user_edits = [e for e in dialog.findChildren(QLineEdit) if e.objectName() != "qt_spinbox_lineedit"]
        self.assertEqual(len(user_edits), 2)
        self.assertIs(dialog.findChildren(QLineEdit)[0], user_edits[0])
        pw_field = dialog.findChild(PasswordField)
        self.assertIsNotNone(pw_field)
        self.assertIs(pw_field.edit, user_edits[1])
        self.assertEqual(pw_field.edit.echoMode(), QLineEdit.EchoMode.Password)
        pw_field.toggle.click()
        self.assertEqual(pw_field.edit.echoMode(), QLineEdit.EchoMode.Normal)
        self.assertEqual(pw_field.toggle.text(), "隐藏")
        pw_field.toggle.click()
        self.assertEqual(pw_field.edit.echoMode(), QLineEdit.EchoMode.Password)
        self.assertEqual(pw_field.toggle.text(), "显示")

    def test_reconnect_button_visibility_and_action(self):
        self.app._tick()
        self.assertFalse(self.app.reconnect_button.isHidden())
        with patch.object(self.app.controller, "reconnect") as reconnect_mock:
            self.app.reconnect_button.click()
        reconnect_mock.assert_called_once()
        self.app.controller._observe({"outputActive": False, "outputBytes": 0})
        self.app._tick()
        self.assertTrue(self.app.reconnect_button.isHidden())

    def test_refresh_qr_renders_integer_hidpi_pixmap_and_caches_by_dpr(self):
        self._fake_phone_service()
        self.app._known_addresses = ["192.0.2.10"]
        self.app._sync_remote_ui(discover=False)
        key, cached = self.app._qr_cache
        self.assertGreaterEqual(key[3], 2)
        self.assertGreaterEqual(cached.devicePixelRatio(), 2.0)
        self.assertEqual(cached.deviceIndependentSize().toSize().width(), 104)
        self.assertEqual(cached.deviceIndependentSize().toSize().height(), 104)
        pixmap = self.app.qr_label.pixmap()
        self.assertFalse(pixmap.isNull())
        self.assertEqual(pixmap.deviceIndependentSize().toSize().width(), 104)
        self.assertEqual(pixmap.deviceIndependentSize().toSize().height(), 104)
        with patch.object(self.app, "devicePixelRatioF", return_value=3.0):
            self.app._refresh_qr()
        key3, cached3 = self.app._qr_cache
        self.assertEqual(key3[3], 3)
        self.assertEqual(cached3.devicePixelRatio(), 3.0)
        self.assertEqual(cached3.size().width(), 312)

    def test_preview_lazily_recovers_audio_player_after_startup_failure(self):
        fake_player = MagicMock()
        self.app.player = None
        self.app._player_injected = False
        with patch("desktop_ui.AudioPlayer", return_value=fake_player) as factory:
            self.app._preview("start")
        factory.assert_called_once()
        fake_player.play.assert_called_once_with("start")

    def test_initial_disconnected_limit_label_and_stale_progress_color(self):
        self.app._tick()
        self.assertEqual(self.app.limit_label.text(), "尚未收到 OBS 数据 · 等待连接 OBS")
        self.assertIn(self.app.palette_values["disabled"], self.app.progress.styleSheet())
        self.app.controller._observe({"outputActive": True, "outputBytes": 5 * 1024**3})
        self.app._tick()
        self.assertIn(self.app.palette_values["red"], self.app.progress.styleSheet())
        self.app.controller._sampled_at = time.monotonic() - 10
        self.app._tick()
        self.assertEqual(self.app.limit_label.text(), "数据已过期，等待重新连接 OBS")
        self.assertIn(self.app.palette_values["disabled"], self.app.progress.styleSheet())
        self.assertNotIn(self.app.palette_values["red"], self.app.progress.styleSheet())

    def test_settings_commits_typed_threshold_and_allows_remote_same_port(self):
        from PySide6.QtWidgets import QDoubleSpinBox, QLineEdit, QMessageBox, QPushButton
        self.app.open_settings()
        dialog = self.app.settings_window
        host_edit = [e for e in dialog.findChildren(QLineEdit) if e.objectName() != "qt_spinbox_lineedit"][0]
        threshold_spin = dialog.findChild(QDoubleSpinBox)
        save_btn = next(b for b in dialog.findChildren(QPushButton) if b.text() == "保存并应用")
        host_edit.setText("192.168.1.88")
        self.app.settings_window.findChildren(QLineEdit)[1].setText("8765")
        threshold_spin.lineEdit().setText("3.6 GB")
        saved = []
        with patch.object(self.app, "apply_settings", side_effect=lambda c: saved.append(c) or self.config), \
             patch.object(QMessageBox, "warning") as warn:
            save_btn.click()
        warn.assert_not_called()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].obs_host, "192.168.1.88")
        self.assertEqual(saved[0].threshold_gb, 3.6)

        self.app.open_settings()
        dialog2 = self.app.settings_window
        host_edit2 = [e for e in dialog2.findChildren(QLineEdit) if e.objectName() != "qt_spinbox_lineedit"][0]
        save_btn2 = next(b for b in dialog2.findChildren(QPushButton) if b.text() == "保存并应用")
        host_edit2.setText("127.0.0.1")
        dialog2.findChildren(QLineEdit)[1].setText("8765")
        with patch.object(self.app, "apply_settings") as apply_mock, \
             patch.object(QMessageBox, "warning") as warn2:
            save_btn2.click()
        warn2.assert_called_once()
        apply_mock.assert_not_called()

    def test_reconnect_obs_ignores_click_while_controller_is_busy(self):
        with self.app.controller._lock:
            self.app.controller._state["busy"] = True
        with patch.object(self.app.controller, "reconnect") as reconnect_mock:
            self.app.reconnect_obs()
        reconnect_mock.assert_not_called()

    def test_reset_phone_pairing_clears_copied_link_feedback(self):
        from PySide6.QtWidgets import QMessageBox
        self._fake_phone_service()
        self.app._known_addresses = ["192.0.2.10"]
        self.app._sync_remote_ui(discover=False)
        self.app.copy_link()
        self.assertEqual(self.app.copy_button.text(), "已复制")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            self.app.reset_phone_pairing()
        self.assertEqual(self.app.copy_button.text(), "复制链接")
        self.assertFalse(self.app._copy_link_timer.isActive())

    def test_activity_delegate_wraps_long_unbroken_token_in_multiline_mode(self):
        from desktop_ui import ActivityDelegate
        from PySide6.QtWidgets import QStyleOptionViewItem
        delegate = ActivityDelegate(self.app, multiline=True)
        item = self.app._make_activity_item("12:00:00", "info", "A" * 160)
        self.app.activity_list.addItem(item)
        index = self.app.activity_list.model().index(0, 0)
        option = QStyleOptionViewItem()
        option.rect = self.app.activity_list.rect().adjusted(0, 0, -100, 0)
        option.rect.setWidth(300)
        hint = delegate.sizeHint(option, index)
        self.assertGreater(hint.height(), 40)

    def test_perform_skips_duplicate_or_disallowed_action_when_stale_ui_clicked(self):
        self.app.controller._observe({"outputActive": True, "outputBytes": 100})
        with patch.object(self.app.controller, "submit") as submit_mock:
            self.app.perform("start")
            submit_mock.assert_not_called()
            self.assertFalse(self.app._busy)
            with self.app.controller._lock:
                self.app.controller._state["busy"] = True
            self.app.perform("pause")
            submit_mock.assert_not_called()
            self.assertFalse(self.app._busy)

    def test_network_address_and_port_change_reset_copied_link_feedback(self):
        self._fake_phone_service()
        self.app.remote.port = 8765
        self.app._known_addresses = ["192.0.2.10", "192.0.2.20"]
        self.app._sync_remote_ui(discover=False)
        self.app.copy_link()
        self.assertEqual(self.app.copy_button.text(), "已复制")
        self.app._select_network_address(1)
        self.assertEqual(self.app.copy_button.text(), "复制链接")
        self.app.copy_link()
        self.assertEqual(self.app.copy_button.text(), "已复制")
        self.app.remote.port = 8766
        self.app._sync_remote_ui(discover=False)
        self.assertEqual(self.app.copy_button.text(), "复制链接")

    def test_create_remote_formats_port_in_use_and_access_denied_errors(self):
        in_use = OSError("bind failed")
        in_use.winerror = 10048
        denied = OSError("access denied")
        denied.winerror = 10013
        with patch("desktop_ui.PairingIdentity.persistent", return_value=MagicMock()), \
             patch("desktop_ui.RemoteServer.start", side_effect=in_use):
            with self.assertRaisesRegex(OSError, "已被其他程序占用"):
                self.app._create_remote(8765)
        with patch("desktop_ui.PairingIdentity.persistent", return_value=MagicMock()), \
             patch("desktop_ui.RemoteServer.start", side_effect=denied):
            with self.assertRaisesRegex(OSError, "权限不足或被系统保留"):
                self.app._create_remote(8765)

    def test_settings_toggles_update_number_field_enabled_state(self):
        from desktop_ui import ChoiceCheck, NumberField
        self.app.open_settings()
        dialog = self.app.settings_window
        fields = dialog.findChildren(NumberField)
        checks = dialog.findChildren(ChoiceCheck)
        remote_check = next(c for c in checks if "手机" in c.text())
        alert_check = next(c for c in checks if "阈值" in c.text())
        self.assertTrue(fields[1].isEnabled())
        self.assertTrue(fields[2].isEnabled())
        remote_check.setChecked(False)
        alert_check.setChecked(False)
        self.assertFalse(fields[1].isEnabled())
        self.assertFalse(fields[2].isEnabled())
        remote_check.setChecked(True)
        alert_check.setChecked(True)
        self.assertTrue(fields[1].isEnabled())
        self.assertTrue(fields[2].isEnabled())

    def test_activity_dialog_preserves_scroll_position_and_supports_ctrl_c_copy(self):
        for idx in range(30):
            self.app._log(f"条目 {idx}")
        self.app.open_activity_log()
        dialog = self.app.activity_window
        dialog.show()
        self.qt.processEvents()
        full_list = self.app._activity_dialog_list
        sb = full_list.verticalScrollBar()
        self.assertGreater(sb.maximum(), 0)
        sb.setValue(40)
        before_value = sb.value()
        self.app._log("新到达记录")
        self.assertGreater(sb.value(), before_value)
        full_list.setCurrentRow(0)
        self.app._copy_selected_activity(full_list)
        self.assertIn("新到达记录", self.qt.clipboard().text())

    def test_select_network_address_updates_last_remote_endpoint_and_keeps_copy_feedback(self):
        self._fake_phone_service()
        self.app.remote.port = 8765
        self.app._known_addresses = ["192.0.2.10", "192.0.2.20"]
        self.app._sync_remote_ui(discover=False)
        self.app.address_combo.setCurrentIndex(1)
        self.app._select_network_address(1)
        self.app.copy_link()
        self.assertEqual(self.app.copy_button.text(), "已复制")
        self.app._sync_remote_ui(discover=False)
        self.assertEqual(self.app.copy_button.text(), "已复制")

    def test_apply_settings_rejects_obs_change_while_busy_before_binding_remote(self):
        with self.app.controller._lock:
            self.app.controller._state["busy"] = True
        candidate = settings.AppConfig(obs_port=4567, remote_port=8766)
        with patch.object(self.app, "_create_remote") as create_remote:
            with self.assertRaisesRegex(ValueError, "等待操作完成"):
                self.app.apply_settings(candidate)
        create_remote.assert_not_called()

    def test_open_settings_preserves_help_seen_and_ticks_after_apply(self):
        from PySide6.QtWidgets import QPushButton
        self.config.help_seen = True
        self.app.open_settings()
        dialog = self.app.settings_window
        save_button = next(b for b in dialog.findChildren(QPushButton) if b.text() == "保存并应用")
        with patch.object(settings.AppConfig, "save"), patch.object(self.app, "_create_remote", return_value=None):
            save_button.click()
        self.assertTrue(self.app.config.help_seen)
        candidate = settings.AppConfig(threshold_gb=12.5, alert_enabled=True, remote_enabled=False)
        with patch.object(settings.AppConfig, "save"):
            self.app.apply_settings(candidate)
        self.assertIn("12.5 GB", self.app.threshold_label.text())

    def test_activity_dialog_viewport_resize_and_log_after_close_safety(self):
        self.app._log("一条日志")
        self.app.open_activity_log()
        dialog = self.app.activity_window
        dialog.show()
        self.qt.processEvents()
        with patch.object(dialog, "_reflow") as reflow:
            dialog.resize(620, 460)
            self.qt.processEvents()
        self.assertTrue(reflow.called)
        before = len(self.app.activity_entries)
        self.app.close()
        self.app._log("关闭后的日志")
        self.assertEqual(len(self.app.activity_entries), before)

    def test_help_window_is_non_modal_and_reusable(self):
        from PySide6.QtCore import Qt
        self.app.show()
        self.qt.processEvents()
        self.app.show_help()
        dialog = self.app.help_window
        self.assertIsNotNone(dialog)
        self.assertTrue(dialog.isVisible())
        self.assertEqual(dialog.windowModality(), Qt.WindowModality.NonModal)
        self.assertFalse(dialog.isModal())
        dialog.accept()
        self.app.show_help()
        self.assertIs(self.app.help_window, dialog)
        self.assertTrue(dialog.isVisible())
        dialog.accept()

    def test_settings_rejects_out_of_range_or_empty_numeric_inputs_without_silent_save(self):
        from PySide6.QtWidgets import QDoubleSpinBox, QMessageBox, QPushButton, QSpinBox
        from desktop_ui import ChoiceCheck
        self.app.open_settings()
        dialog = self.app.settings_window
        spins = dialog.findChildren(QSpinBox)
        obs_port_spin, remote_port_spin = spins[0], spins[1]
        threshold_spin = dialog.findChild(QDoubleSpinBox)
        save_btn = next(b for b in dialog.findChildren(QPushButton) if b.text() == "保存并应用")
        checks = dialog.findChildren(ChoiceCheck)
        remote_check = next(c for c in checks if "手机" in c.text())
        for target, bad_text in (
            (obs_port_spin, ""),
            (obs_port_spin, "0"),
            (obs_port_spin, "99999"),
            (remote_port_spin, "99999"),
            (threshold_spin, "0"),
            (threshold_spin, "999999"),
            (threshold_spin, "3.65 GB"),
        ):
            with self.subTest(target=target.accessibleName(), bad_text=bad_text):
                obs_port_spin.setValue(4455)
                remote_port_spin.setValue(8765)
                threshold_spin.setValue(2.0)
                target.lineEdit().setText(bad_text)
                with patch.object(self.app, "apply_settings") as apply_mock, \
                     patch.object(QMessageBox, "warning") as warn:
                    save_btn.click()
                warn.assert_called_once()
                apply_mock.assert_not_called()

        remote_port_spin.lineEdit().setText("99999")
        remote_check.setChecked(False)
        threshold_spin.lineEdit().setText("3.6GB")
        saved = []
        with patch.object(self.app, "apply_settings", side_effect=lambda c: saved.append(c) or self.config), \
             patch.object(QMessageBox, "warning") as warn:
            save_btn.click()
        warn.assert_not_called()
        self.assertEqual(len(saved), 1)
        self.assertFalse(saved[0].remote_enabled)
        self.assertEqual(saved[0].threshold_gb, 3.6)

    def test_number_field_returns_focus_to_spin_when_stepper_hits_limit_and_disables_text_style(self):
        from desktop_ui import NumberField
        self.app.open_settings()
        dialog = self.app.settings_window
        dialog.show()
        self.qt.processEvents()
        field = dialog.findChildren(NumberField)[0]
        spin = field.spin
        spin.setValue(spin.minimum() + 1)
        field.minus.setFocus()
        self.qt.processEvents()
        field.minus.click()
        self.qt.processEvents()
        self.assertEqual(spin.value(), spin.minimum())
        self.assertFalse(field.minus.isEnabled())
        self.assertTrue(spin.hasFocus())
        self.assertIn("QSpinBox:disabled", self.app.styleSheet())

    def test_address_combo_index_change_updates_manual_selection_and_resets_copy_feedback(self):
        self._fake_phone_service()
        self.app.remote.port = 8765
        self.app._on_addresses_ready(["192.0.2.10", "192.0.2.20"])
        self.app.copy_link()
        self.assertEqual(self.app.copy_button.text(), "已复制")
        self.app.address_combo.activated.emit(0)
        self.assertEqual(self.app.copy_button.text(), "已复制")
        self.app.address_combo.setCurrentIndex(1)
        self.assertTrue(self.app._address_manually_selected)
        self.assertEqual(self.app.copy_button.text(), "复制链接")
        self.app._on_addresses_ready(["192.0.2.30", "192.0.2.20"])
        self.assertEqual(self.app.address_combo.currentData(), "192.0.2.20")

    def test_network_probe_empty_result_switches_from_discovering_to_no_lan_and_open_remote_handles_error(self):
        self._fake_phone_service()
        self.app._sync_remote_ui(discover=False)
        self.assertEqual(self.app.mobile_status.text(), "等待网络")
        self.assertEqual(self.app.address_combo.currentText(), "等待局域网地址…")
        self.app._on_addresses_ready([])
        self.assertEqual(self.app.mobile_status.text(), "无局域网")
        self.assertEqual(self.app.address_combo.currentText(), "未检测到局域网地址")
        self.assertIn("未检测到局域网", self.app.qr_label.text())
        with patch("desktop_ui.webbrowser.open", return_value=False):
            self.app.open_remote()
        self.assertTrue(any("未能自动打开系统浏览器" in entry[2] for entry in self.app.activity_entries))
        self.app.remote = None
        self.app._sync_remote_ui("手机遥控启动失败：端口被占用", discover=False)
        self.assertEqual(self.app.mobile_status.text(), "启动失败")
        self.assertIn("端口被占用", self.app.qr_label.toolTip())

    def test_reconnect_cooldown_prevents_rapid_clicks_and_shows_connecting_badge(self):
        with self.app.controller._lock:
            self.app.controller._state["message"] = "未连接 OBS · 请打开 OBS 并检查 WebSocket 设置"
        self.app._tick()
        self.assertEqual(self.app.connection_label.text(), "●  OBS 未连接")
        with patch.object(self.app.controller, "reconnect") as reconnect_mock:
            self.app.reconnect_button.click()
            self.assertFalse(self.app.reconnect_button.isEnabled())
            self.assertEqual(self.app.reconnect_button.text(), "重连中…")
            self.assertEqual(self.app.connection_label.text(), "●  正在连接")
            self.app.reconnect_obs()
        reconnect_mock.assert_called_once()
        self.app._clear_reconnect_cooldown()
        self.assertTrue(self.app.reconnect_button.isEnabled())
        self.assertEqual(self.app.reconnect_button.text(), "重连")

    def test_main_activity_list_preserves_scroll_position_and_new_log_resets_dialog_copy_state(self):
        self.app.show()
        for idx in range(30):
            self.app._log(f"历史记录 {idx}")
        self.qt.processEvents()
        sb = self.app.activity_list.verticalScrollBar()
        self.assertGreater(sb.maximum(), 0)
        sb.setValue(40)
        before_value = sb.value()
        self.app.open_activity_log()
        self.qt.processEvents()
        self.app._activity_dialog_copy.click()
        self.assertEqual(self.app._activity_dialog_copy.text(), "已复制")
        self.app._log("新增日志项")
        self.assertGreater(sb.value(), before_value)
        self.assertEqual(self.app._activity_dialog_copy.text(), "复制全部")
        self.assertFalse(self.app._activity_dialog_copy_timer.isActive())

    def test_disabled_remote_or_alert_preserves_previous_values_without_clamping_dirty_input(self):
        from PySide6.QtWidgets import QDoubleSpinBox, QMessageBox, QPushButton, QSpinBox
        from desktop_ui import ChoiceCheck
        self.config.remote_port = 8765
        self.config.threshold_gb = 2.5
        self.app.open_settings()
        dialog = self.app.settings_window
        remote_port_spin = dialog.findChildren(QSpinBox)[1]
        threshold_spin = dialog.findChild(QDoubleSpinBox)
        checks = dialog.findChildren(ChoiceCheck)
        remote_check = next(c for c in checks if "手机" in c.text())
        alert_check = next(c for c in checks if "阈值" in c.text())
        save_btn = next(b for b in dialog.findChildren(QPushButton) if b.text() == "保存并应用")
        remote_port_spin.lineEdit().setText("99999")
        threshold_spin.lineEdit().setText("999999")
        remote_check.setChecked(False)
        alert_check.setChecked(False)
        saved = []
        with patch.object(self.app, "apply_settings", side_effect=lambda c: saved.append(c) or self.config), \
             patch.object(QMessageBox, "warning") as warn:
            save_btn.click()
        warn.assert_not_called()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].remote_port, 8765)
        self.assertEqual(saved[0].threshold_gb, 2.5)

    def test_settings_host_and_port_conflict_focus_offending_fields_and_fullwidth_space(self):
        from PySide6.QtWidgets import QDoubleSpinBox, QLineEdit, QMessageBox, QPushButton, QSpinBox
        self.app.open_settings()
        dialog = self.app.settings_window
        dialog.show()
        self.qt.processEvents()
        host_edit = [e for e in dialog.findChildren(QLineEdit) if e.objectName() != "qt_spinbox_lineedit"][0]
        remote_port_spin = dialog.findChildren(QSpinBox)[1]
        threshold_spin = dialog.findChild(QDoubleSpinBox)
        save_btn = next(b for b in dialog.findChildren(QPushButton) if b.text() == "保存并应用")
        host_edit.setText("127.0.0.1:4455")
        with patch.object(QMessageBox, "warning") as warn:
            save_btn.click()
        warn.assert_called_once()
        self.assertTrue(host_edit.hasFocus())
        host_edit.setText("127.0.0.1")
        remote_port_spin.setValue(4455)
        with patch.object(QMessageBox, "warning") as warn2:
            save_btn.click()
        warn2.assert_called_once()
        self.assertTrue(remote_port_spin.hasFocus())
        remote_port_spin.setValue(8765)
        threshold_spin.lineEdit().setText("3.6\u3000GB")
        saved = []
        with patch.object(self.app, "apply_settings", side_effect=lambda c: saved.append(c) or self.config), \
             patch.object(QMessageBox, "warning") as warn3:
            save_btn.click()
        warn3.assert_not_called()
        self.assertEqual(saved[0].threshold_gb, 3.6)

    def test_perform_marks_pending_action_and_clears_after_result(self):
        self.app.controller._observe({"outputActive": True, "outputBytes": 100})
        self.app._tick()
        pending = Future()
        with patch.object(self.app.controller, "submit", return_value=pending):
            self.app.perform("pause")
        self.assertEqual(self.app.action_buttons["pause"].property("pending"), "true")
        self.assertEqual(self.app.action_buttons["stop"].property("pending"), "false")
        self.assertIn("暂停录制", self.app.command_label.text())
        pending.set_result({"ok": True})
        self.app._tick()
        self.assertEqual(self.app.action_buttons["pause"].property("pending"), "false")
        self.assertEqual(self.app.command_label.text(), "OBS 确认后生效")

    def test_copy_link_feedback_state_and_footer_distinguishes_no_lan(self):
        self.app.controller._observe({"outputActive": False, "outputBytes": 0})
        self.app._tick()
        self.assertIn("未开启", self.app.status_bar.text())
        self._fake_phone_service()
        self.app._tick()
        self.assertIn("正在发现局域网", self.app.status_bar.text())
        self.app._on_addresses_ready([])
        self.app._tick()
        self.assertIn("未检测到可用局域网", self.app.status_bar.text())
        self.app._on_addresses_ready(["192.0.2.10"])
        self.app._tick()
        self.assertIn("状态同步", self.app.status_bar.text())
        self.app.copy_link()
        self.assertTrue(self.app._copy_confirmed)
        self.app._reset_copy_link_feedback()
        self.assertFalse(self.app._copy_confirmed)
        self.assertEqual(self.app.copy_button.text(), "复制链接")

    def test_activity_dialog_shows_and_reflows_when_first_entry_arrives_while_open(self):
        self.app.clear_activity_log()
        self.app.open_activity_log()
        dialog = self.app.activity_window
        dialog.show()
        self.qt.processEvents()
        self.assertTrue(self.app._activity_dialog_list.isHidden())
        self.app._log("A" * 120, level="accent")
        self.qt.processEvents()
        self.assertFalse(self.app._activity_dialog_list.isHidden())
        self.assertEqual(self.app._activity_dialog_list.count(), 1)
        self.assertEqual(self.app._activity_dialog_count.text(), "共 1 条记录")

    def test_select_network_address_ignores_placeholder_and_footer_shows_remote_error(self):
        self._fake_phone_service()
        self.app._known_addresses = []
        self.app._sync_remote_ui(discover=False)
        self.app._select_network_address(0)
        self.assertFalse(self.app._address_manually_selected)
        self.app.remote = None
        self.app._remote_error = "手机遥控启动失败：端口被占用"
        self.app.controller._observe({"outputActive": False, "outputBytes": 0})
        self.app._tick()
        self.assertIn("启动失败", self.app.status_bar.text())

    def test_settings_accepts_unitless_threshold_and_padded_port_without_weakening_validation(self):
        from PySide6.QtWidgets import QDoubleSpinBox, QMessageBox, QPushButton, QSpinBox
        self.app.open_settings()
        dialog = self.app.settings_window
        obs_port_spin = dialog.findChildren(QSpinBox)[0]
        threshold_spin = dialog.findChild(QDoubleSpinBox)
        save_btn = next(b for b in dialog.findChildren(QPushButton) if b.text() == "保存并应用")
        obs_port_spin.lineEdit().setText("\u200b 4466 \u3000")
        threshold_spin.lineEdit().setText(" 3.5 ")
        saved = []
        with patch.object(self.app, "apply_settings", side_effect=lambda c: saved.append(c) or self.config), \
             patch.object(QMessageBox, "warning") as warn:
            save_btn.click()
        warn.assert_not_called()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].obs_port, 4466)
        self.assertEqual(saved[0].threshold_gb, 3.5)

    def test_dialogs_inherit_ambient_state_and_noise_tile_caches_pixmap(self):
        from PySide6.QtGui import QPixmap
        from desktop_ui import SegmentedThemeBar, _noise_tile
        self.app._ambient_timer.stop()
        self.app.show()
        self.app.controller._observe({"outputActive": True, "outputBytes": 100})
        self.app._ambient_phase = 1.25
        self.app._tick()
        self.app.open_settings()
        self.app.open_activity_log()
        self.qt.processEvents()
        self.assertEqual(self.app.settings_window.backdrop._state_mode, "live")
        self.assertAlmostEqual(self.app.settings_window.backdrop._phase, 1.25, places=2)
        self.assertEqual(self.app.activity_window.backdrop._state_mode, "live")
        self.assertGreaterEqual(SegmentedThemeBar.SLOT_WIDTH, 62)
        self.assertIsInstance(_noise_tile(3), QPixmap)
        self.assertIs(_noise_tile(3), _noise_tile(3))
        for idx in range(4):
            self.app._log(f"测试活动 {idx}")
        self.qt.processEvents()
        self.assertEqual(self.app.activity_list.verticalScrollBar().maximum(), 0)

    def test_glass_backdrop_and_segmented_controls_sync_theme(self):
        from desktop_ui import GlassCard, PALETTES
        self.app.show()
        self.qt.processEvents()
        cards = self.app.findChildren(GlassCard)
        self.assertGreaterEqual(len(cards), 5)
        with patch.object(self.config, "save"):
            self.app.apply_theme("dark")
        self.assertEqual(self.app.palette_values, PALETTES["dark"])
        self.assertIsNotNone(self.app.workspace.blurred_pixmap())
        self.assertFalse(self.app.workspace.blurred_pixmap().isNull())

    def test_vector_icon_engine_renders_disabled_mode_without_dimming_and_app_icon_has_sizes(self):
        from PySide6.QtCore import QSize
        from PySide6.QtGui import QIcon
        from desktop_ui import app_icon, icon
        ic = icon("settings", "#463f39", 15)
        normal = ic.pixmap(QSize(15, 15), QIcon.Mode.Normal, QIcon.State.Off).toImage()
        disabled = ic.pixmap(QSize(15, 15), QIcon.Mode.Disabled, QIcon.State.Off).toImage()
        self.assertEqual(normal.size(), disabled.size())
        self.assertEqual(normal.constBits().tobytes(), disabled.constBits().tobytes())
        self.assertTrue(any(normal.pixelColor(x, y).alpha() > 0 for y in range(normal.height()) for x in range(normal.width())))
        brand = app_icon()
        sizes = {(s.width(), s.height()) for s in brand.availableSizes()}
        for expected in ((16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128)):
            self.assertIn(expected, sizes)

    def test_qr_widget_switches_between_qr_light_well_and_dark_empty_well(self):
        from PySide6.QtGui import QPixmap
        from desktop_ui import PALETTES, QRCodeWidget
        self.app.show()
        self.assertIsInstance(self.app.qr_label, QRCodeWidget)
        with patch.object(self.config, "save"):
            self.app.apply_theme("dark")
        self.app.remote = None
        self.app._sync_remote_ui("手机遥控已关闭", discover=False)
        self.qt.processEvents()
        empty_pixel = self.app.qr_label.grab().toImage().pixelColor(6, 6)
        self.assertLess(empty_pixel.red(), 60)
        self.assertLess(empty_pixel.green(), 60)
        self.assertLess(empty_pixel.blue(), 60)
        self._fake_phone_service()
        self.app._known_addresses = ["192.0.2.10"]
        self.app._sync_remote_ui(discover=False)
        self.qt.processEvents()
        qr_pixel = self.app.qr_label.grab().toImage().pixelColor(2, 58)
        self.assertEqual(qr_pixel.name(), PALETTES["dark"]["qr_bg"])
        self.assertIsInstance(self.app.qr_label.pixmap(), QPixmap)
        self.assertFalse(self.app.qr_label.pixmap().isNull())

    def test_help_dialog_is_glass_dialog_synced_with_ambient_and_theme(self):
        from PySide6.QtCore import Qt
        from desktop_ui import GlassDialog
        self.app.show()
        self.app.controller._observe({"outputActive": True, "outputPaused": True, "outputBytes": 100})
        self.app._ambient_phase = 0.75
        self.app._tick()
        self.app.show_help()
        dialog = self.app.help_window
        self.assertIsInstance(dialog, GlassDialog)
        self.assertEqual(dialog.windowModality(), Qt.WindowModality.NonModal)
        self.assertEqual(dialog.backdrop._state_mode, "paused")
        self.assertAlmostEqual(dialog.backdrop._phase, 0.75, places=2)
        with patch.object(dialog, "refresh_backdrop") as refreshed, patch.object(self.config, "save"):
            self.app.apply_theme("dark")
        refreshed.assert_called()
        dialog.accept()
        self.app.show_help()
        self.assertIs(self.app.help_window, dialog)
        dialog.accept()

    def test_scroll_glare_pointer_focus_and_keypad_enter_interactions(self):
        from PySide6.QtCore import QEvent, QPointF, Qt
        from PySide6.QtGui import QKeySequence, QMouseEvent, QShortcut
        from PySide6.QtWidgets import QScrollArea
        from desktop_ui import NumberField, PasswordField
        self.app.show()
        self.qt.processEvents()
        move = QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(24, 20),
            QPointF(24, 20),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        self.qt.sendEvent(self.app.brand_mark, move)
        self.assertIsNotNone(self.app.workspace.pointer_pos())
        self.qt.sendEvent(self.app, QEvent(QEvent.Type.WindowDeactivate))
        self.assertIsNone(self.app.workspace.pointer_pos())

        shortcuts = [sc.key() for sc in self.app.activity_list.findChildren(QShortcut)]
        self.assertIn(QKeySequence(Qt.Key.Key_Return), shortcuts)
        self.assertIn(QKeySequence(Qt.Key.Key_Enter), shortcuts)

        self.app.open_settings()
        dialog = self.app.settings_window
        dialog.show()
        self.qt.processEvents()
        scroll = dialog.findChild(QScrollArea)
        self.assertIsNotNone(scroll)
        with patch.object(dialog.backdrop, "update") as bg_update:
            scroll.verticalScrollBar().valueChanged.emit(12)
        self.assertTrue(bg_update.called)

        num_field = dialog.findChildren(NumberField)[0]
        num_field.spin.setFocus()
        self.qt.processEvents()
        self.assertTrue(num_field.property("focused"))
        num_field.plus.setFocus()
        self.qt.processEvents()
        self.assertTrue(num_field.property("focused"))

        pw_field = dialog.findChild(PasswordField)
        pw_field.toggle.click()
        self.qt.processEvents()
        self.assertTrue(pw_field.edit.hasFocus())
        self.assertTrue(pw_field.property("focused"))
        dialog.reject()

    def test_brand_icon_top_is_not_washed_out_on_light_background(self):
        from PySide6.QtCore import QSize
        from desktop_ui import app_icon
        self.app.show()
        self.qt.processEvents()
        img = self.app.brand_mark.grab().toImage()
        top_c = img.pixelColor(img.width() // 2, 5)
        bot_c = img.pixelColor(img.width() // 2, img.height() - 6)
        self.assertGreater(top_c.red() - top_c.blue(), 100)
        self.assertLess(abs(top_c.red() - bot_c.red()), 65)
        self.assertLess(abs(top_c.green() - bot_c.green()), 65)
        brand = app_icon()
        sizes = {(s.width(), s.height()) for s in brand.availableSizes()}
        self.assertIn((256, 256), sizes)
        ic_img = brand.pixmap(QSize(64, 64)).toImage()
        ic_top = ic_img.pixelColor(32, 8)
        self.assertGreater(ic_top.red() - ic_top.blue(), 100)

    def test_settings_form_alignment_and_minimized_dialogs_restore(self):
        from PySide6.QtCore import Qt
        from PySide6.QtWidgets import QFormLayout, QLabel, QMessageBox, QPushButton, QLineEdit
        self.app.show()
        self.app.open_settings()
        dlg = self.app.settings_window
        dlg.show()
        self.qt.processEvents()
        widths = []
        for form in dlg.findChildren(QFormLayout):
            for r in range(form.rowCount()):
                lbl = form.itemAt(r, QFormLayout.ItemRole.LabelRole).widget()
                self.assertIsInstance(lbl, QLabel)
                widths.append(lbl.width())
        self.assertEqual(len(widths), 5)
        self.assertEqual(len(set(widths)), 1)

        host_edit = [e for e in dlg.findChildren(QLineEdit) if e.objectName() != "qt_spinbox_lineedit"][0]
        save_btn = next(b for b in dlg.findChildren(QPushButton) if b.text() == "保存并应用")
        host_edit.setText("bad::host::1")
        with patch.object(QMessageBox, "warning") as warn:
            save_btn.click()
        warn.assert_called_once()
        self.assertTrue(host_edit.hasFocus())

        for opener, getter in (
            (self.app.open_settings, lambda: self.app.settings_window),
            (self.app.open_activity_log, lambda: self.app.activity_window),
            (self.app.show_help, lambda: self.app.help_window),
        ):
            opener()
            win = getter()
            win.setWindowState(Qt.WindowState.WindowMinimized)
            opener()
            self.assertFalse(win.isMinimized())
            win.close()

    def test_single_adapter_click_does_not_pin_manual_selection(self):
        self._fake_phone_service()
        self.app.remote.port = 8765
        self.app._on_addresses_ready(["192.0.2.10"])
        self.app.address_combo.activated.emit(0)
        self.assertFalse(self.app._address_manually_selected)
        self.app._on_addresses_ready(["192.0.2.20", "192.0.2.10"])
        self.assertEqual(self.app.address_combo.currentData(), "192.0.2.20")

    def test_ws_recv_json_skips_ping_and_pong_control_frames(self):
        import websocket
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "")
        fake_ws = MagicMock(spec=websocket.WebSocket)
        fake_ws.readlock = threading.Lock()
        fake_ws.recv_data.side_effect = [
            (websocket.ABNF.OPCODE_PING, b"ping"),
            (websocket.ABNF.OPCODE_PONG, b"pong"),
            (websocket.ABNF.OPCODE_TEXT, b'{"op":0,"d":{}}'),
        ]
        client.ws = fake_ws
        msg = client._recv_json()
        self.assertEqual(msg, {"op": 0, "d": {}})
        self.assertEqual(fake_ws.recv_data.call_count, 3)

    def test_zero_byte_restart_resets_session_and_reconfig_clears_drain_budget(self):
        events = []
        controller = core.OBSController(settings.AppConfig(), on_event=lambda k, p: events.append((k, p)))
        controller._observe({"outputActive": True, "outputBytes": 0, "outputDuration": 500})
        controller._observe({"outputActive": True, "outputBytes": 0, "outputDuration": 100})
        self.assertIn(("action", "start"), events)

        controller._settle_seconds = 12.0
        controller._drain_seconds = 180.0
        new_cfg = settings.AppConfig(obs_host="192.0.2.99", obs_port=4466)
        with patch.object(settings.AppConfig, "save"):
            controller.apply_connection_config(new_cfg)
        self.assertEqual(controller._settle_seconds, 0.2)
        self.assertEqual(controller._drain_seconds, 0.0)

        events.clear()
        with patch.object(settings.AppConfig, "save") as save_mock:
            controller.set_sound_enabled(controller.config.sound_enabled)
        save_mock.assert_not_called()
        self.assertEqual(events, [])

    def test_settings_numeric_inputs_preserve_invalid_text_across_focus_loss_and_focus_errors(self):
        from PySide6.QtWidgets import QDoubleSpinBox, QLineEdit, QMessageBox, QPushButton, QSpinBox
        from desktop_ui import NumberField
        self.app.open_settings()
        dlg = self.app.settings_window
        dlg.show()
        self.qt.processEvents()
        host_edit = [e for e in dlg.findChildren(QLineEdit) if e.objectName() != "qt_spinbox_lineedit"][0]
        obs_port_spin, remote_port_spin = dlg.findChildren(QSpinBox)[:2]
        threshold_spin = dlg.findChild(QDoubleSpinBox)
        threshold_field = next(f for f in dlg.findChildren(NumberField) if f.spin is threshold_spin)
        password_edit = next(e for e in dlg.findChildren(QLineEdit) if e.echoMode() == QLineEdit.EchoMode.Password)
        save_btn = next(b for b in dlg.findChildren(QPushButton) if b.text() == "保存并应用")

        for target, bad_text in (
            (obs_port_spin, ""),
            (obs_port_spin, "0"),
            (obs_port_spin, "99999"),
            (threshold_spin, "3.65 GB"),
        ):
            with self.subTest(target=target.accessibleName(), bad_text=bad_text):
                obs_port_spin.setValue(4455)
                remote_port_spin.setValue(8765)
                threshold_spin.setValue(2.0)
                target.setFocus()
                self.qt.processEvents()
                target.lineEdit().setText(bad_text)
                save_btn.setFocus()
                self.qt.processEvents()
                self.assertEqual(target.lineEdit().text(), bad_text)
                with patch.object(self.app, "apply_settings") as apply_mock, \
                     patch.object(QMessageBox, "warning") as warn:
                    save_btn.click()
                warn.assert_called_once()
                apply_mock.assert_not_called()

        threshold_spin.setFocus()
        self.qt.processEvents()
        threshold_spin.lineEdit().setText(" 3.5 ")
        save_btn.setFocus()
        self.qt.processEvents()
        self.assertEqual(threshold_spin.lineEdit().text(), "3.5 GB")
        threshold_field.plus.click()
        self.qt.processEvents()
        self.assertAlmostEqual(threshold_spin.value(), 4.5, places=1)

        obs_port_spin.setValue(4455)
        remote_port_spin.setValue(8765)
        host_edit.setText("\u3000127.0.0.1\u3000")
        with patch.object(self.app, "apply_settings", side_effect=OSError("手机网页端口 8765 已被其他程序占用")) as _, \
             patch.object(QMessageBox, "warning") as warn:
            save_btn.click()
        warn.assert_called_once()
        self.assertTrue(remote_port_spin.hasFocus())

        with patch.object(self.app, "apply_settings", side_effect=ValueError("连接凭据过长，无法保存到 Windows 凭据管理器")), \
             patch.object(QMessageBox, "warning") as warn:
            save_btn.click()
        warn.assert_called_once()
        self.assertTrue(password_edit.hasFocus())

        saved = []
        with patch.object(self.app, "apply_settings", side_effect=lambda c: saved.append(c) or self.config), \
             patch.object(QMessageBox, "warning") as warn:
            save_btn.click()
        warn.assert_not_called()
        self.assertEqual(saved[0].obs_host, "127.0.0.1")
        self.assertAlmostEqual(saved[0].threshold_gb, 4.5, places=1)
        dlg.reject()

    def test_toggle_switch_blocked_rollback_stops_running_animation(self):
        from PySide6.QtTest import QTest
        from desktop_ui import ToggleSwitch
        switch = ToggleSwitch()
        switch.show()
        self.qt.processEvents()
        with patch("desktop_ui.animations_enabled", return_value=True):
            switch.setChecked(True)
            self.assertIsNotNone(switch._animation)
            switch.blockSignals(True)
            switch.setChecked(False)
            switch.blockSignals(False)
            self.assertIsNone(switch._animation)
            QTest.qWait(260)
        self.assertFalse(switch.isChecked())
        self.assertEqual(switch._knob_pos, 0.0)
        switch.close()

    def test_glass_card_hover_move_updates_glare_and_help_dialog_has_fixed_size(self):
        from PySide6.QtCore import QEvent, QPointF
        from PySide6.QtGui import QHoverEvent
        from desktop_ui import GlassCard
        self.app.show()
        self.qt.processEvents()
        self.app.workspace.set_pointer_pos(None)
        glass_card = self.app.findChild(GlassCard)
        self.assertIsNotNone(glass_card)
        hover = QHoverEvent(QEvent.Type.HoverMove, QPointF(36, 28), QPointF(36, 28), QPointF(20, 20))
        self.qt.sendEvent(glass_card, hover)
        self.assertIsNotNone(self.app.workspace.pointer_pos())

        self.app.show_help()
        help_dlg = self.app.help_window
        self.qt.processEvents()
        self.assertEqual(help_dlg.minimumWidth(), 448)
        self.assertEqual(help_dlg.maximumWidth(), 448)
        self.assertEqual(help_dlg.minimumHeight(), help_dlg.maximumHeight())
        help_dlg.accept()

    def test_execute_preflight_value_error_reports_once_each_time(self):
        events = []
        controller = core.OBSController(settings.AppConfig(), on_event=lambda k, p: events.append((k, p)))
        fake_client = MagicMock()
        fake_client.get_record_status.side_effect = ValueError("OBS 未返回有效的 outputBytes，无法确认实时录制数据")
        controller._client = fake_client
        for _ in range(2):
            events.clear()
            future = Future()
            with self.assertRaises(ValueError):
                controller._execute("start", future, time.monotonic())
            with self.assertRaises(core.OBSRequestError):
                future.result()
            self.assertEqual(
                events,
                [("error", "OBS 未返回有效的 outputBytes，无法确认实时录制数据")],
            )

    def test_request_sent_disconnect_raises_result_unknown_marks_disconnected_and_returns_502_uncertain(self):
        controller = core.OBSController(settings.AppConfig())
        fake_client = MagicMock()
        fake_client.get_record_status.return_value = {
            "outputActive": True,
            "outputPaused": False,
            "outputBytes": 100,
            "outputDuration": 500,
        }
        fake_client.get_frame_interval.return_value = 1 / 60
        fake_client.request.side_effect = ConnectionError("dropped")
        controller._client = fake_client
        future = Future()
        with self.assertRaises(ConnectionError):
            controller._execute("pause", future, time.monotonic())
        with self.assertRaises(core.OBSResultUnknownError):
            future.result()
        snap = controller.snapshot()
        self.assertFalse(snap["connected"])
        self.assertFalse(snap["busy"])
        self.assertEqual(snap["pending_action"], "")

        unknown_future = Future()
        unknown_future.set_exception(core.OBSResultUnknownError("连接中断，操作结果未知"))
        server = RemoteServer(controller, host="127.0.0.1", port=0)
        server.start()
        try:
            with patch.object(controller, "submit", return_value=unknown_future):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{server.port}/api/control",
                    data=b'{"action":"pause"}',
                    headers={"Content-Type": "application/json", "X-OBS-Token": server.token},
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(req, timeout=3)
            self.assertEqual(ctx.exception.code, 502)
            body = json.loads(ctx.exception.read().decode("utf-8"))
            self.assertFalse(body["ok"])
            self.assertTrue(body["uncertain"])
            self.assertIn("未知", body["message"])
        finally:
            server.stop()

    def test_retry_backoff_clears_stale_wake_signal_before_waiting(self):
        bad_client = MagicMock()
        bad_client.connect.side_effect = core.OBSRequestError("OBS 认证失败，请检查密码")
        ctrl = core.OBSController(settings.AppConfig(), client_factory=lambda *a: bad_client, interval=0.05)
        wake_states = []

        def fake_wait(timeout):
            wake_states.append((ctrl._wake.is_set(), timeout))
            if len(wake_states) >= 2:
                ctrl._stop.set()
            return False

        ctrl._wake.set()
        with patch.object(ctrl._wake, "wait", side_effect=fake_wait):
            ctrl._run()
        self.assertEqual(wake_states, [(False, 4.0), (False, 8.0)])

    def test_recv_json_rejects_excessive_consecutive_control_frames(self):
        import websocket
        client = core.OBSWebSocketClient("127.0.0.1", 4455, "")
        fake_ws = MagicMock(spec=websocket.WebSocket)
        fake_ws.readlock = threading.Lock()
        fake_ws.recv_data.return_value = (websocket.ABNF.OPCODE_PING, b"ping")
        client.ws = fake_ws
        with self.assertRaisesRegex(ConnectionError, "控制帧异常"):
            client._recv_json()
        self.assertEqual(fake_ws.recv_data.call_count, 33)

    def test_controller_exposes_pending_action_and_desktop_highlights_remote_action(self):
        self.app.controller._observe({"outputActive": True, "outputPaused": False, "outputBytes": 200})
        with self.app.controller._lock:
            self.app.controller._state["busy"] = True
            self.app.controller._state["pending_action"] = "pause"
        self.app._tick()
        self.assertEqual(self.app.action_buttons["pause"].property("pending"), "true")
        self.assertEqual(self.app.action_buttons["stop"].property("pending"), "false")
        self.assertIn("手机正在确认暂停录制", self.app.command_label.text())
        with self.app.controller._lock:
            self.app.controller._state["busy"] = False
            self.app.controller._state["pending_action"] = ""
        self.app._tick()
        self.assertEqual(self.app.action_buttons["pause"].property("pending"), "false")
        self.assertEqual(self.app.command_label.text(), "OBS 确认后生效")

    def test_desktop_rendering_optimizations_and_pointer_reentry(self):
        from PySide6.QtCore import QEvent, QPoint
        from desktop_ui import GlassCard
        self.app.show()
        self.qt.processEvents()

        # Progress bar skips repaint when colors are unchanged.
        self.app.progress.set_visual_colors("#266fa1", (104, 88, 72, 32), (255, 255, 255, 130))
        with patch.object(self.app.progress, "update") as prog_update:
            self.app.progress.set_visual_colors("#266fa1", (104, 88, 72, 32), (255, 255, 255, 130))
        prog_update.assert_not_called()

        # Backdrop pointer updates only nearby cards and leaveEvent resets cache for reentry.
        cards = self.app.findChildren(GlassCard)
        self.assertGreaterEqual(len(cards), 5)
        with patch.object(self.app.workspace, "_point_affects_card", return_value=False) as affects:
            self.app.workspace.set_pointer_pos(QPoint(5, 5))
        self.assertTrue(affects.called)
        self.app._last_pointer_points[self.app.workspace] = QPoint(5, 5)
        self.qt.sendEvent(self.app, QEvent(QEvent.Type.Leave))
        self.assertNotIn(self.app.workspace, self.app._last_pointer_points)
        self.assertIsNone(self.app.workspace.pointer_pos())

        # GlassDialog releases offscreen pixmaps on hide.
        self.app.show_help()
        help_dlg = self.app.help_window
        self.qt.processEvents()
        _ = help_dlg.backdrop.blurred_pixmap()
        self.assertIsNotNone(help_dlg.backdrop._raw_pixmap)
        help_dlg.hide()
        self.qt.processEvents()
        self.assertIsNone(help_dlg.backdrop._raw_pixmap)
        self.assertIsNone(help_dlg.backdrop._blur_pixmap)

        # Inactive windows skip ambient phase drift updates.
        initial_phase = self.app._ambient_phase
        with patch("desktop_ui.animations_enabled", return_value=True), \
             patch.object(self.app, "isActiveWindow", return_value=False):
            self.app._step_ambient()
        self.assertEqual(self.app._ambient_phase, initial_phase)

    def test_validated_spinboxes_force_c_locale_and_dialogs_use_current_screen(self):
        from PySide6.QtCore import QLocale, QRect
        from PySide6.QtWidgets import QDoubleSpinBox, QMessageBox, QPushButton, QSpinBox
        previous_locale = QLocale()
        QLocale.setDefault(QLocale("de_DE"))
        try:
            self.app.open_settings()
            dlg = self.app.settings_window
            dlg.show()
            self.qt.processEvents()
            obs_port_spin = dlg.findChildren(QSpinBox)[0]
            threshold_spin = dlg.findChild(QDoubleSpinBox)
            self.assertEqual(obs_port_spin.locale().language(), QLocale.Language.C)
            self.assertEqual(threshold_spin.locale().language(), QLocale.Language.C)
            threshold_spin.setValue(3.5)
            self.assertIn("3.5", threshold_spin.lineEdit().text())
            self.assertNotIn(",", threshold_spin.lineEdit().text())
            save_btn = next(b for b in dlg.findChildren(QPushButton) if b.text() == "保存并应用")
            saved = []
            with patch.object(self.app, "apply_settings", side_effect=lambda c: saved.append(c) or self.config), \
                 patch.object(QMessageBox, "warning") as warn:
                save_btn.click()
            warn.assert_not_called()
            self.assertAlmostEqual(saved[0].threshold_gb, 3.5, places=1)
        finally:
            QLocale.setDefault(previous_locale)

        # Closing main window while warning is open must not crash refocus logic.
        self.app.open_settings()
        dlg2 = self.app.settings_window
        save_btn2 = next(b for b in dlg2.findChildren(QPushButton) if b.text() == "保存并应用")
        dlg2.findChildren(QSpinBox)[0].lineEdit().setText("0")
        with patch.object(QMessageBox, "warning", side_effect=lambda *a: self.app.close()):
            save_btn2.click()

        fake_screen = MagicMock()
        fake_screen.availableGeometry.return_value = QRect(0, 0, 1280, 720)
        with patch.object(self.app, "screen", return_value=fake_screen):
            self.assertEqual(self.app._current_screen_geometry(), QRect(0, 0, 1280, 720))

    def test_settings_spinboxes_enter_validates_invalid_and_normalizes_valid_without_mutating_errors(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QDoubleSpinBox, QMessageBox, QPushButton, QSpinBox
        self.app.show()
        self.app.open_settings()
        dlg = self.app.settings_window
        dlg.show()
        self.qt.processEvents()
        obs_port = dlg.findChildren(QSpinBox)[0]
        threshold = dlg.findChild(QDoubleSpinBox)
        save_btn = next(b for b in dlg.findChildren(QPushButton) if b.text() == "保存并应用")

        for target, bad_text, key in (
            (obs_port, "99999", Qt.Key.Key_Return),
            (obs_port, "0", Qt.Key.Key_Enter),
            (obs_port, "", Qt.Key.Key_Return),
            (threshold, "3.65", Qt.Key.Key_Return),
            (threshold, "2.55", None),
        ):
            with self.subTest(target=target.accessibleName(), bad_text=bad_text, key=key):
                obs_port.setValue(4455)
                threshold.setValue(2.0)
                target.setFocus()
                self.qt.processEvents()
                target.lineEdit().setText(bad_text)
                saved = []
                with patch.object(self.app, "apply_settings", side_effect=lambda c: saved.append(c) or self.config), \
                     patch.object(QMessageBox, "warning") as warn:
                    if key is None:
                        save_btn.click()
                    else:
                        QTest.keyClick(target, key)
                    self.qt.processEvents()
                warn.assert_called_once()
                self.assertEqual(saved, [])
                self.assertEqual(target.lineEdit().text(), bad_text)
                self.assertIs(self.app.settings_window, dlg)

        # Compact unit and invisible-padded valid inputs save properly via Enter / Return.
        obs_port.setFocus()
        obs_port.lineEdit().setText("\u200b4466\u3000")
        threshold.setFocus()
        threshold.lineEdit().setText("3.6GB")
        saved = []
        with patch.object(self.app, "apply_settings", side_effect=lambda c: saved.append(c) or self.config), \
             patch.object(QMessageBox, "warning") as warn:
            QTest.keyClick(threshold, Qt.Key.Key_Return)
            self.qt.processEvents()
        warn.assert_not_called()
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].obs_port, 4466)
        self.assertAlmostEqual(saved[0].threshold_gb, 3.6, places=1)

    def test_number_field_updates_steppers_on_unitless_or_compact_text_input(self):
        from PySide6.QtWidgets import QDoubleSpinBox
        from desktop_ui import NumberField
        self.app.open_settings()
        dlg = self.app.settings_window
        dlg.show()
        self.qt.processEvents()
        threshold = dlg.findChild(QDoubleSpinBox)
        tf = next(f for f in dlg.findChildren(NumberField) if f.spin is threshold)
        threshold.setValue(0.1)
        self.qt.processEvents()
        self.assertFalse(tf.minus.isEnabled())
        threshold.lineEdit().setText("3.6GB")
        self.qt.processEvents()
        self.assertTrue(tf.minus.isEnabled())
        tf.minus.click()
        self.qt.processEvents()
        self.assertAlmostEqual(threshold.value(), 2.6, places=1)
        threshold.lineEdit().setText("0.1GB")
        self.qt.processEvents()
        self.assertFalse(tf.minus.isEnabled())
        dlg.reject()

    def test_apply_theme_preserves_remote_pending_action_icon_and_minimized_muted_badge(self):
        from PySide6.QtCore import QEvent, QPointF, QSize, Qt
        from PySide6.QtGui import QIcon, QMouseEvent
        from desktop_ui import PALETTES, icon
        self.app.controller._observe({"outputActive": True, "outputPaused": False, "outputBytes": 100})
        with self.app.controller._lock:
            self.app.controller._state["busy"] = True
            self.app.controller._state["pending_action"] = "pause"
        self.app._tick()
        with patch.object(self.app.controller, "set_theme"):
            self.app.apply_theme("dark")
        dark_p = PALETTES["dark"]
        actual = self.app.action_buttons["pause"].icon().pixmap(QSize(15, 15), QIcon.Mode.Disabled, QIcon.State.Off).toImage()
        expected = icon("pause", dark_p["amber"], 15).pixmap(QSize(15, 15), QIcon.Mode.Disabled, QIcon.State.Off).toImage()
        self.assertEqual(actual.constBits().tobytes(), expected.constBits().tobytes())

        # Sound muted label updates correctly via isHidden even while main window is hidden.
        self.app.hide()
        self.app.config.sound_enabled = False
        self.app._tick()
        self.assertFalse(self.app.sound_muted_label.isHidden())
        self.app.config.sound_enabled = True
        self.app._tick()
        self.assertTrue(self.app.sound_muted_label.isHidden())

        # Event filter maps pointer coordinates cleanly even when watched is top-level QMainWindow.
        self.app.show()
        self.qt.processEvents()
        move = QMouseEvent(
            QEvent.Type.MouseMove,
            QPointF(40, 30),
            QPointF(40, 30),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
        )
        self.qt.sendEvent(self.app, move)
        self.assertIsNotNone(self.app.workspace.pointer_pos())

    def test_reopening_remote_resets_probed_and_closed_window_skips_pairing_reset(self):
        from PySide6.QtWidgets import QMessageBox
        self.app._known_addresses = []
        self.app._address_probed = True
        self.app.config.remote_enabled = False
        candidate = settings.AppConfig(remote_enabled=True, remote_port=8765)
        fake_remote = MagicMock()
        fake_remote.port = 8765
        with patch.object(self.app, "_create_remote", return_value=fake_remote), \
             patch.object(settings.AppConfig, "save"), \
             patch.object(self.app, "_request_address_refresh"):
            self.app.apply_settings(candidate)
        self.assertFalse(self.app._address_probed)
        self.assertEqual(self.app.mobile_status.text(), "等待网络")

        def close_and_confirm(*args, **kwargs):
            self.app.close()
            return QMessageBox.StandardButton.Yes

        with patch.object(QMessageBox, "question", side_effect=close_and_confirm):
            self.app.reset_phone_pairing()
        fake_remote.reset_pairing.assert_not_called()

    def test_preflight_disconnect_marks_disconnected_before_resolving_future(self):
        controller = core.OBSController(settings.AppConfig())
        controller._observe({"outputActive": True, "outputPaused": False, "outputBytes": 100, "outputDuration": 500})
        fake_client = MagicMock()
        fake_client.get_record_status.side_effect = ConnectionError("dropped")
        controller._client = fake_client
        observed_connected = []
        future = Future()
        future.add_done_callback(lambda _: observed_connected.append(controller.snapshot()["connected"]))
        with self.assertRaises(ConnectionError):
            controller._execute("pause", future, time.monotonic())
        with self.assertRaisesRegex(ConnectionError, "操作未执行"):
            future.result()
        self.assertEqual(observed_connected, [False])

    def test_password_field_keyboard_space_keeps_focus_without_mutating_password(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QLineEdit
        from desktop_ui import PasswordField
        self.app.show()
        self.app.open_settings()
        dlg = self.app.settings_window
        dlg.show()
        self.qt.processEvents()
        pw_field = dlg.findChild(PasswordField)
        pw_field.edit.setText("secret")
        pw_field.toggle.setFocus(Qt.FocusReason.TabFocusReason)
        self.qt.processEvents()
        self.assertTrue(pw_field.toggle.hasFocus())
        QTest.keyClick(pw_field.toggle, Qt.Key.Key_Space)
        self.qt.processEvents()
        self.assertEqual(pw_field.edit.echoMode(), QLineEdit.EchoMode.Normal)
        self.assertTrue(pw_field.toggle.hasFocus())
        self.assertEqual(pw_field.edit.text(), "secret")
        QTest.keyClick(pw_field.toggle, Qt.Key.Key_Space)
        self.qt.processEvents()
        self.assertEqual(pw_field.edit.echoMode(), QLineEdit.EchoMode.Password)
        self.assertTrue(pw_field.toggle.hasFocus())
        self.assertEqual(pw_field.edit.text(), "secret")
        # Direct/mouse click when toggle is not keyboard-focused still moves focus to password input.
        pw_field.edit.setFocus()
        self.qt.processEvents()
        pw_field.toggle.click()
        self.qt.processEvents()
        self.assertTrue(pw_field.edit.hasFocus())
        dlg.reject()

    def test_validated_spinboxes_unify_has_acceptable_input_with_normalized_validation(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QDoubleSpinBox, QMessageBox, QPushButton, QSpinBox
        self.app.show()
        self.app.open_settings()
        dlg = self.app.settings_window
        dlg.show()
        self.qt.processEvents()
        obs_port = dlg.findChildren(QSpinBox)[0]
        threshold = dlg.findChild(QDoubleSpinBox)
        save_btn = next(b for b in dlg.findChildren(QPushButton) if b.text() == "保存并应用")

        for target, bad_text in (
            (obs_port, "+4455"),
            (threshold, "1e2"),
            (threshold, "+2.5"),
            (threshold, "2."),
            (threshold, ".5"),
        ):
            with self.subTest(bad_text=bad_text):
                obs_port.setValue(4455)
                threshold.setValue(2.0)
                target.setFocus()
                target.lineEdit().setText(bad_text)
                self.qt.processEvents()
                actual_bad = target.lineEdit().text()
                self.assertFalse(target.hasAcceptableInput())
                saved = []
                with patch.object(self.app, "apply_settings", side_effect=lambda c: saved.append(c) or self.config), \
                     patch.object(QMessageBox, "warning") as warn:
                    save_btn.click()
                    self.qt.processEvents()
                warn.assert_called_once()
                self.assertEqual(saved, [])
                self.assertEqual(target.lineEdit().text(), actual_bad)
                with patch.object(self.app, "apply_settings", side_effect=lambda c: saved.append(c) or self.config), \
                     patch.object(QMessageBox, "warning") as warn:
                    QTest.keyClick(target, Qt.Key.Key_Return)
                    self.qt.processEvents()
                warn.assert_called_once()
                self.assertEqual(saved, [])
                self.assertEqual(target.lineEdit().text(), actual_bad)
        dlg.reject()

    def test_controller_submit_rejects_concurrent_command_while_busy_and_409_returns_state(self):
        controller = core.OBSController(settings.AppConfig())
        controller._observe({"outputActive": True, "outputPaused": False, "outputBytes": 512, "outputDuration": 1200})
        controller._update(busy=True, pending_action="pause", last_file="C:/secret/rec.mkv")
        rejected = controller.submit("stop")
        with self.assertRaisesRegex(core.OBSRequestError, "正在确认上一次录制操作"):
            rejected.result()

        server = RemoteServer(controller, host="127.0.0.1", port=0)
        server.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{server.port}/api/control",
                data=b'{"action":"stop"}',
                headers={"Content-Type": "application/json", "X-OBS-Token": server.token},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(req, timeout=3)
            self.assertEqual(ctx.exception.code, 409)
            body = json.loads(ctx.exception.read().decode("utf-8"))
            self.assertFalse(body["ok"])
            self.assertIn("state", body)
            self.assertTrue(body["state"]["busy"])
            self.assertEqual(body["state"]["pending_action"], "pause")
            self.assertNotIn("last_file", body["state"])
        finally:
            server.stop()

    def test_disabling_remote_clears_stale_addresses_ignores_late_probe_and_local_busy_blocks_settings(self):
        from PySide6.QtCore import QPoint
        from desktop_ui import build_stylesheet
        self._fake_phone_service()
        self.app._known_addresses = ["192.0.2.10"]
        self.app._address_probed = True
        self.app._address_manually_selected = True
        disable_cfg = settings.AppConfig(remote_enabled=False, remote_port=8765)
        with patch.object(settings.AppConfig, "save"):
            self.app.apply_settings(disable_cfg)
        self.assertIsNone(self.app.remote)
        self.assertEqual(self.app._known_addresses, [])
        self.assertFalse(self.app._address_probed)
        self.assertFalse(self.app._address_manually_selected)
        # Late probe result arriving while remote is disabled must not pollute cached LAN addresses.
        self.app._address_probe_running = True
        self.app._on_addresses_ready(["192.0.2.99"])
        self.assertFalse(self.app._address_probe_running)
        self.assertEqual(self.app._known_addresses, [])
        self.assertFalse(self.app._address_probed)

        # Local pending command (_busy=True before controller thread enters busy) must still block OBS config edits.
        self.app._busy = True
        with self.assertRaisesRegex(ValueError, "等待操作完成"):
            self.app.apply_settings(settings.AppConfig(obs_port=4567, remote_enabled=False))
        self.app._busy = False

        # Hiding/deactivating reusable help dialog clears pointer cache; focus rules exist for all button kinds.
        from PySide6.QtCore import QEvent
        self.app.show()
        self.app.show_help()
        self.qt.processEvents()
        self.app.help_window.backdrop.set_pointer_pos(QPoint(12, 12))
        self.app._last_pointer_points[self.app.help_window.backdrop] = QPoint(12, 12)
        self.qt.sendEvent(self.app.help_window, QEvent(QEvent.Type.WindowDeactivate))
        self.assertIsNone(self.app.help_window.backdrop.pointer_pos())
        self.assertNotIn(self.app.help_window.backdrop, self.app._last_pointer_points)
        self.app._last_pointer_points[self.app.help_window.backdrop] = QPoint(16, 16)
        self.app.help_window.hide()
        self.qt.processEvents()
        self.assertNotIn(self.app.help_window.backdrop, self.app._last_pointer_points)
        qss = build_stylesheet("light")
        for selector in (
            "QPushButton[kind='quiet']:focus",
            "QPushButton[kind='inline']:focus",
            "QPushButton[kind='outline']:focus",
            "QPushButton[kind='dangerOutline']:focus",
            "QPushButton[kind='theme']:focus",
            "QPushButton[kind='secondary']:focus",
            "QToolButton:focus",
        ):
            self.assertIn(selector, qss)

    def test_controller_rejects_concurrent_submit_during_preflight_window(self):
        entered = threading.Event()
        release = threading.Event()
        controller = core.OBSController(settings.AppConfig())
        controller._observe({"outputActive": True, "outputPaused": False, "outputBytes": 2048, "outputDuration": 1500})

        class SlowPreflightClient:
            def get_record_status(self):
                entered.set()
                release.wait(2)
                return {"outputActive": True, "outputPaused": True, "outputBytes": 2048, "outputDuration": 1500}

            def get_frame_interval(self):
                return 1 / 60

            def request(self, req_type, req_data=None):
                return {}

            def close(self):
                pass

        controller._client = SlowPreflightClient()
        first = Future()
        worker = threading.Thread(target=controller._execute, args=("pause", first, time.monotonic()))
        worker.start()
        try:
            self.assertTrue(entered.wait(2))
            self.assertFalse(controller.snapshot()["busy"])
            second = controller.submit("stop")
            with self.assertRaisesRegex(core.OBSRequestError, "正在确认上一次录制操作"):
                second.result()
            self.assertTrue(controller._commands.empty())
        finally:
            release.set()
            worker.join(2)
        with self.assertRaisesRegex(core.OBSRequestError, "当前状态不能暂停录制"):
            first.result()
        self.assertFalse(controller._executing)

    def test_number_field_stepper_handles_out_of_range_and_invalid_text_cleanly(self):
        from PySide6.QtWidgets import QDoubleSpinBox, QSpinBox
        from desktop_ui import NumberField
        self.app.open_settings()
        dlg = self.app.settings_window
        dlg.show()
        self.qt.processEvents()
        obs_port = dlg.findChildren(QSpinBox)[0]
        threshold = dlg.findChild(QDoubleSpinBox)
        port_field = next(f for f in dlg.findChildren(NumberField) if f.spin is obs_port)
        threshold_field = next(f for f in dlg.findChildren(NumberField) if f.spin is threshold)

        obs_port.setValue(4455)
        obs_port.lineEdit().setText("99999")
        self.qt.processEvents()
        self.assertFalse(port_field.plus.isEnabled())
        self.assertTrue(port_field.minus.isEnabled())
        port_field.minus.click()
        self.qt.processEvents()
        self.assertEqual(obs_port.value(), 65535)
        self.assertEqual(obs_port.lineEdit().text(), "65535")

        obs_port.lineEdit().setText("0")
        self.qt.processEvents()
        self.assertFalse(port_field.minus.isEnabled())
        self.assertTrue(port_field.plus.isEnabled())
        port_field.plus.click()
        self.qt.processEvents()
        self.assertEqual(obs_port.value(), 1)

        obs_port.setValue(4455)
        obs_port.lineEdit().setText("abc")
        self.qt.processEvents()
        port_field.plus.click()
        self.qt.processEvents()
        self.assertEqual(obs_port.value(), 4456)

        threshold.setValue(2.0)
        threshold.lineEdit().setText("999999")
        self.qt.processEvents()
        self.assertFalse(threshold_field.plus.isEnabled())
        self.assertTrue(threshold_field.minus.isEnabled())
        threshold_field.minus.click()
        self.qt.processEvents()
        self.assertAlmostEqual(threshold.value(), 102400.0, places=1)

        threshold.lineEdit().setText("0")
        self.qt.processEvents()
        self.assertFalse(threshold_field.minus.isEnabled())
        threshold_field.plus.click()
        self.qt.processEvents()
        self.assertAlmostEqual(threshold.value(), 0.1, places=1)
        dlg.reject()

    def test_multi_adapter_reclick_does_not_pin_manual_and_stale_probe_generation_is_ignored(self):
        self._fake_phone_service()
        self.app.remote.port = 8765
        self.app._on_addresses_ready(["192.0.2.10", "192.0.2.20"])
        self.assertFalse(self.app._address_manually_selected)
        # Re-clicking the currently auto-selected index 0 must not lock manual selection.
        self.app.address_combo.activated.emit(0)
        self.assertFalse(self.app._address_manually_selected)
        # Network failover switches automatically to the new preferred address.
        self.app._on_addresses_ready(["192.0.2.30", "192.0.2.10"])
        self.assertEqual(self.app.address_combo.currentData(), "192.0.2.30")

        # Stale probe generation from before remote restart is ignored cleanly.
        stale_gen = self.app._address_probe_generation
        self.app._address_probe_generation += 1
        self.app._address_probe_running = True
        self.app._on_addresses_ready((stale_gen, ["192.0.2.99"]))
        self.assertEqual(self.app._known_addresses, ["192.0.2.30", "192.0.2.10"])
        self.assertTrue(self.app._address_probe_running)

        # Remote failure switches mobile status style and QR error state.
        self.app.remote = None
        self.app._sync_remote_ui("手机遥控启动失败：手机网页端口 8765 已被其他程序占用，请更换端口后重试", discover=False)
        self.assertTrue(self.app.qr_label._error_state)
        self.assertIn(self.app.palette_values["red"], self.app.mobile_status.styleSheet())

    def test_help_dialog_scrolls_on_compact_screens_and_settings_shows_pairing_reset_feedback(self):
        from PySide6.QtCore import QRect
        from PySide6.QtWidgets import QLineEdit, QMessageBox, QPushButton, QScrollArea
        self.app.show()
        self.qt.processEvents()
        with patch.object(self.app, "_current_screen_geometry", return_value=QRect(0, 0, 800, 380)):
            self.app.show_help()
        help_dlg = self.app.help_window
        self.assertIsNotNone(help_dlg)
        self.assertLessEqual(help_dlg.height(), 332)
        scroll = help_dlg.findChild(QScrollArea)
        self.assertIsNotNone(scroll)
        ok_btn = next(b for b in help_dlg.findChildren(QPushButton) if b.text() == "知道了")
        self.assertTrue(ok_btn.isVisible())
        self.assertLessEqual(ok_btn.geometry().bottom(), help_dlg.height())
        help_dlg.accept()

        self.app.open_settings()
        dlg = self.app.settings_window
        dlg.show()
        self.qt.processEvents()
        host_edit = dlg.findChildren(QLineEdit)[0]
        self.assertIn("127.0.0.1", host_edit.placeholderText())
        reset_btn = next(b for b in dlg.findChildren(QPushButton) if b.text() == "重置所有手机配对")
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
             patch.object(self.app, "pairing_identity", MagicMock()):
            reset_btn.click()
            self.qt.processEvents()
        self.assertIn("已重置", reset_btn.text())
        dlg.reject()

        # Bottom-scrolled main activity list updates layout before preserving scroll offset.
        for index in range(12):
            self.app._log(f"历史记录 {index}")
        sb = self.app.activity_list.verticalScrollBar()
        self.app.activity_list.doItemsLayout()
        sb.setValue(sb.maximum())
        old_val = sb.value()
        old_max = sb.maximum()
        self.app._log("最新到达记录")
        self.assertGreater(sb.maximum(), old_max)
        self.assertGreater(sb.value(), old_val)

    def test_dark_theme_obsidian_palette_and_controls_render_cleanly(self):
        from PySide6.QtGui import QColor
        from desktop_ui import PALETTES, build_stylesheet
        self.app.show()
        self.qt.processEvents()
        with patch.object(self.config, "save"), patch("desktop_ui.animations_enabled", return_value=True):
            self.app.apply_theme("dark")
            anim = self.app.theme_bar._animation
            self.assertIsNotNone(anim)
            # Re-clicking the active dark button during transition must not kill slider animation.
            self.app.apply_theme("dark")
            self.assertIs(self.app.theme_bar._animation, anim)
            self.app._finish_theme_transition()
            self.app.theme_bar.stop_animation()
        self.qt.processEvents()
        p = PALETTES["dark"]
        self.assertEqual(p["bg"], "#0c0d10")
        self.assertEqual(p["qr_bg"], "#f7f8fa")
        self.assertGreaterEqual(p["glass_fill"][3], 200)
        qss = build_stylesheet("dark")
        self.assertIn("#e8623a", qss)
        # Render controls in dark mode without error and confirm crisp steel-blue switch & checkbox fills.
        self.app.sound_switch.setChecked(True)
        self.qt.processEvents()
        sw_img = self.app.sound_switch.grab().toImage()
        track_px = sw_img.pixelColor(10, 12)
        self.assertGreater(track_px.blue(), 140)
        self.assertGreater(track_px.blue(), track_px.red() + 60)
        check_img = self.app.sound_vars["start"].grab().toImage()
        self.assertFalse(check_img.isNull())


class AudioTests(unittest.TestCase):
    def test_damaged_cached_tone_is_regenerated(self):
        import wave
        from platform_support import AudioPlayer
        with tempfile.TemporaryDirectory() as temporary, patch('platform_support.SOUND_DIR', Path(temporary)):
            path = Path(temporary)/'start.wav'
            path.write_bytes(b'incomplete wave')
            AudioPlayer()
            with wave.open(str(path), 'rb') as tone:
                self.assertGreater(tone.getnframes(), 0)

    def test_failed_tone_generation_preserves_the_previous_file(self):
        import wave
        from platform_support import AudioPlayer
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary)/'start.wav'
            AudioPlayer._write_tone(path, AudioPlayer.SOUND_RECIPES['start'])
            before = path.read_bytes()
            with patch.object(wave.Wave_write, 'writeframes', side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    AudioPlayer._write_tone(path, AudioPlayer.SOUND_RECIPES['start'])
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual([p.name for p in Path(temporary).iterdir()], ['start.wav'])

    def test_play_regenerates_deleted_tone_file(self):
        from platform_support import AudioPlayer
        with tempfile.TemporaryDirectory() as temporary, patch('platform_support.SOUND_DIR', Path(temporary)), \
             patch('platform_support.winsound.PlaySound') as play_sound:
            player = AudioPlayer()
            tone_path = Path(temporary) / 'start.wav'
            tone_path.unlink()
            self.assertFalse(tone_path.exists())
            player.play('start')
            self.assertTrue(tone_path.exists())
            play_sound.assert_called_once()

    def test_play_regenerates_corrupted_tone_file(self):
        import wave
        from platform_support import AudioPlayer
        with tempfile.TemporaryDirectory() as temporary, patch('platform_support.SOUND_DIR', Path(temporary)), \
             patch('platform_support.winsound.PlaySound') as play_sound:
            player = AudioPlayer()
            tone_path = Path(temporary) / 'start.wav'
            tone_path.write_bytes(b'corrupted')
            player.play('start')
            with wave.open(str(tone_path), 'rb') as tone:
                self.assertGreater(tone.getnframes(), 0)
            play_sound.assert_called_once()

    def test_all_four_operation_tones_are_distinct_valid_pcm(self):
        import hashlib
        import wave
        from platform_support import AudioPlayer
        hashes = set()
        with tempfile.TemporaryDirectory() as tmp:
            for action in ("start", "stop", "pause", "resume"):
                path = Path(tmp) / (action + ".wav")
                AudioPlayer._write_tone(path, AudioPlayer.SOUND_RECIPES[action])
                with wave.open(str(path), "rb") as sound:
                    self.assertEqual(sound.getnchannels(), 1)
                    self.assertEqual(sound.getsampwidth(), 2)
                    self.assertEqual(sound.getframerate(), 44100)
                    frames = sound.readframes(sound.getnframes())
                    self.assertTrue(any(frames))
                hashes.add(hashlib.sha256(path.read_bytes()).digest())
        self.assertEqual(len(hashes), 4)

    def test_audio_player_caches_verified_stat_and_ignores_temp_cleanup_error(self):
        from platform_support import AudioPlayer
        with tempfile.TemporaryDirectory() as temporary, patch("platform_support.SOUND_DIR", Path(temporary)), \
             patch("platform_support.winsound.PlaySound"):
            player = AudioPlayer()
            with patch.object(AudioPlayer, "_valid_tone", return_value=True) as valid_tone:
                player.play("start")
                player.play("start")
            valid_tone.assert_not_called()
            with patch.object(Path, "unlink", side_effect=OSError("locked")):
                AudioPlayer._write_tone(Path(temporary) / "start.wav", AudioPlayer.SOUND_RECIPES["start"])

    def test_valid_tone_rejects_zero_audio_parameters(self):
        from platform_support import AudioPlayer
        fake_wave = MagicMock()
        fake_wave.getnframes.return_value = 100
        fake_wave.getnchannels.return_value = 0
        fake_wave.getsampwidth.return_value = 2
        fake_wave.getframerate.return_value = 44100
        cm = MagicMock()
        cm.__enter__.return_value = fake_wave
        with patch("platform_support.wave.open", return_value=cm):
            self.assertFalse(AudioPlayer._valid_tone(Path("dummy.wav")))
        fake_wave.getnchannels.return_value = 1
        fake_wave.getframerate.return_value = 0
        with patch("platform_support.wave.open", return_value=cm):
            self.assertFalse(AudioPlayer._valid_tone(Path("dummy.wav")))

    def test_write_tone_retries_replace_after_stopping_playback_on_permission_error(self):
        from platform_support import AudioPlayer
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "start.wav"
            calls = []
            original_replace = Path.replace
            def flaky_replace(self_path, target):
                calls.append(self_path)
                if len(calls) == 1:
                    raise PermissionError("file in use by winsound")
                return original_replace(self_path, target)
            with patch.object(Path, "replace", autospec=True, side_effect=flaky_replace), \
                 patch("platform_support.winsound.PlaySound") as play_sound:
                AudioPlayer._write_tone(path, AudioPlayer.SOUND_RECIPES["start"])
            self.assertEqual(len(calls), 2)
            play_sound.assert_called_once_with(None, 0)
            self.assertTrue(path.is_file())


class RemoteTests(unittest.TestCase):
    def test_head_requests_return_headers_with_empty_body(self):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=2)
        try:
            conn.request("HEAD", "/")
            resp = conn.getresponse()
            body = resp.read()
            self.assertEqual(resp.status, 200)
            self.assertGreater(int(resp.getheader("Content-Length")), 0)
            self.assertEqual(body, b"")
        finally:
            conn.close()

    def test_incomplete_post_body_cannot_control_recording(self):
        import socket
        body = b'{"action":"start"}'
        with socket.create_connection(('127.0.0.1', self.server.port), timeout=2) as client:
            headers = (f'POST /api/control HTTP/1.1\r\nHost: localhost\r\nX-OBS-Token: {self.server.token}\r\n'
                       f'Content-Length: {len(body)+10}\r\n\r\n').encode('ascii')
            client.sendall(headers + body)
            client.shutdown(socket.SHUT_WR)
            self.assertIn(b'400', client.recv(4096).split(b'\r\n')[0])
        self.assertEqual(self.fake.requests, [])

    def test_confirmation_timeout_tracks_a_changed_frame_rate_budget(self):
        from unittest.mock import PropertyMock
        future = Future()
        future.set_running_or_notify_cancel()
        calls = []
        def budget():
            calls.append(True)
            return 0.03 if len(calls) == 1 else 0.5
        timer = threading.Timer(0.12, lambda: future.set_result({'ok':True,'state':self.controller.snapshot()}))
        timer.start()
        try:
            with patch.object(type(self.controller), 'control_timeout', new_callable=PropertyMock, side_effect=budget), \
                 patch.object(self.controller, 'submit', return_value=future):
                with self.request('/api/control', {'action':'start'}) as response:
                    self.assertTrue(json.load(response)['ok'])
        finally:
            timer.join()

    def test_control_race_between_timeout_and_completion_returns_success(self):
        class RacingFuture:
            def __init__(self, state):
                self._done = False
                self._state = state
            def done(self):
                return self._done
            def result(self, timeout=None):
                if not self._done:
                    self._done = True
                    raise TimeoutError()
                return {'ok': True, 'message': '开始录制成功', 'state': self._state}
        racing = RacingFuture(self.controller.snapshot())
        with patch.object(self.controller, 'submit', return_value=racing):
            with self.request('/api/control', {'action': 'start'}) as response:
                payload = json.load(response)
                self.assertTrue(payload['ok'])
                self.assertEqual(payload['message'], '开始录制成功')

    def test_control_future_timeout_exception_returns_409_with_message(self):
        future = Future()
        future.set_exception(TimeoutError('OBS 响应超时'))
        with patch.object(self.controller, 'submit', return_value=future):
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.request('/api/control', {'action': 'start'})
            self.assertEqual(error.exception.code, 409)
            self.assertEqual(json.loads(error.exception.read().decode())['message'], 'OBS 响应超时')

    def test_cancelled_phone_connection_does_not_raise_handler_error(self):
        from http.client import RemoteDisconnected
        from http.server import BaseHTTPRequestHandler
        with patch.object(self.server.server, "handle_error") as handle_error:
            with patch.object(BaseHTTPRequestHandler, "end_headers", side_effect=ConnectionResetError("phone cancelled request")):
                with self.assertRaises(RemoteDisconnected):
                    self.request("/api/status")
            with self.request("/api/status") as response:
                self.assertTrue(json.load(response)["connected"])
            handle_error.assert_not_called()

    def setUp(self):
        self.fake = FakeOBS()
        self.config = settings.AppConfig()
        self.controller = core.OBSController(self.config, client_factory=lambda *a: self.fake, interval=0.01)
        self.controller.start()
        until = time.monotonic() + 2
        while not self.controller.snapshot()["connected"] and time.monotonic() < until:
            time.sleep(0.01)
        self.server = RemoteServer(self.controller, host="127.0.0.1", port=0)
        self.server.start()
        self.base = f"http://127.0.0.1:{self.server.port}"

    def tearDown(self):
        self.server.stop()
        self.controller.stop()

    def request(self, path, data=None, token=True, origin=None):
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-OBS-Token"] = self.server.token
        if origin:
            headers["Origin"] = origin
        request = urllib.request.Request(self.base + path, data=json.dumps(data).encode() if data is not None else None, headers=headers)
        return urllib.request.urlopen(request, timeout=3)

    def test_mobile_page_is_local_and_serves_without_cdn(self):
        with self.request("/", token=False) as response:
            html = response.read().decode()
            self.assertIn('data-action="resume"', html)
            self.assertNotIn('src="http', html)
            self.assertIn("no-store", response.headers["Cache-Control"])

    def test_status_requires_pairing_token(self):
        with self.assertRaises(urllib.error.HTTPError) as context:
            self.request("/api/status", token=False)
        self.assertEqual(context.exception.code, 401)

    def test_status_has_size_and_no_obs_credentials(self):
        with self.request("/api/status") as response:
            state = json.load(response)
            self.assertTrue(state["connected"])
            self.assertIn("size_text", state)
            self.assertNotIn("obs_password", state)

    def test_phone_can_start_pause_resume_stop(self):
        for action in ("start", "pause", "resume", "stop"):
            with self.request("/api/control", {"action": action}) as response:
                result = json.load(response)
                self.assertTrue(result["ok"])
        self.assertEqual(self.fake.requests, ["StartRecord", "PauseRecord", "ResumeRecord", "StopRecord"])

    def test_cross_origin_control_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as context:
            self.request("/api/control", {"action": "start"}, origin="http://unrelated.example")
        self.assertEqual(context.exception.code, 403)
        self.assertEqual(self.fake.requests, [])

    def test_phone_sound_toggle_is_shared_and_persisted(self):
        with patch.object(self.config, "save") as save:
            with self.request("/api/sound", {"enabled": False}) as response:
                result = json.load(response)
            self.assertFalse(result["state"]["sound_enabled"])
            self.assertFalse(self.controller.config.sound_enabled)
            save.assert_called_once()

    def test_invalid_action_does_not_reach_obs(self):
        with self.assertRaises(urllib.error.HTTPError) as context:
            self.request("/api/control", {"action": "DeleteEverything"})
        self.assertEqual(context.exception.code, 400)
        self.assertEqual(self.fake.requests, [])

    def test_malformed_payload_is_rejected_without_control(self):
        with self.assertRaises(urllib.error.HTTPError) as context:
            self.request("/api/control", ["start"])
        self.assertEqual(context.exception.code, 400)
        self.assertEqual(self.fake.requests, [])

    def test_sound_setting_requires_boolean(self):
        with self.assertRaises(urllib.error.HTTPError) as context:
            self.request("/api/sound", {"enabled": "false"})
        self.assertEqual(context.exception.code, 400)
        self.assertTrue(self.config.sound_enabled)

    def test_server_shutdown_closes_listener(self):
        port = self.server.port
        self.server.stop()
        import socket
        with socket.socket() as connection:
            connection.settimeout(1)
            self.assertNotEqual(connection.connect_ex(("127.0.0.1", port)), 0)

    def test_case_insensitive_same_origin_is_allowed(self):
        req = urllib.request.Request(
            f"{self.base}/api/status",
            headers={
                "Host": f"LOCALHOST:{self.server.port}",
                "Origin": f"http://localhost:{self.server.port}",
                "X-OBS-Token": self.server.token,
            },
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=2) as response:
            self.assertEqual(response.status, 200)

    def test_stopping_remote_unblocks_waiting_control_request_with_503(self):
        pending = Future()
        started = threading.Event()
        def slow_submit(action):
            started.set()
            return pending
        results = []
        def call_control():
            try:
                self.request("/api/control", {"action": "pause"})
            except urllib.error.HTTPError as exc:
                results.append(exc.code)
        with patch.object(self.controller, "submit", side_effect=slow_submit):
            worker = threading.Thread(target=call_control)
            worker.start()
            self.assertTrue(started.wait(2))
            self.server.stop()
            worker.join(timeout=3)
        self.assertEqual(results, [503])

    def test_same_origin_accepts_default_port_80_equivalence(self):
        for origin, host in (("http://192.168.1.10", "192.168.1.10:80"), ("http://192.168.1.10:80", "192.168.1.10")):
            with self.subTest(origin=origin, host=host):
                req = urllib.request.Request(
                    f"{self.base}/api/status",
                    headers={"Host": host, "Origin": origin, "X-OBS-Token": self.server.token},
                )
                with urllib.request.urlopen(req, timeout=2) as response:
                    self.assertEqual(response.status, 200)

    def test_non_json_content_type_post_is_rejected(self):
        with self.request("/api/status") as response:
            cookie = response.headers["Set-Cookie"].split(";", 1)[0]
        req = urllib.request.Request(
            f"{self.base}/api/control",
            data=b'{"action":"start"}',
            headers={"Cookie": cookie, "Content-Type": "text/plain"},
        )
        with self.assertRaises(urllib.error.HTTPError) as context:
            urllib.request.urlopen(req, timeout=2)
        self.assertEqual(context.exception.code, 400)
        self.assertEqual(self.fake.requests, [])

    def test_api_responses_omit_last_file_path(self):
        self.fake.active = True
        with self.request("/api/status") as response:
            self.assertNotIn("last_file", json.load(response))
        with self.request("/api/control", {"action": "stop"}) as response:
            self.assertNotIn("last_file", json.load(response)["state"])
        self.assertEqual(self.controller.snapshot()["last_file"], "D:/recording.mkv")
        with patch.object(self.config, "save"):
            with self.request("/api/sound", {"enabled": False}) as response:
                self.assertNotIn("last_file", json.load(response)["state"])

    def test_malformed_origin_port_returns_403_without_crashing(self):
        import http.client
        for bad_origin in ("http://127.0.0.1:abc", "http://127.0.0.1:99999", "http://127.0.0.1:0"):
            with self.subTest(bad_origin=bad_origin):
                conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=2)
                try:
                    conn.request("GET", "/api/status", headers={"Origin": bad_origin, "X-OBS-Token": self.server.token})
                    resp = conn.getresponse()
                    resp.read()
                    self.assertEqual(resp.status, 403)
                finally:
                    conn.close()

    def test_sec_fetch_site_blocks_cross_port_same_site_requests(self):
        for site, expected in (("cross-site", 403), ("same-site", 403), ("same-origin", 200), ("none", 200)):
            with self.subTest(site=site):
                req = urllib.request.Request(
                    f"{self.base}/api/status",
                    headers={"Sec-Fetch-Site": site, "X-OBS-Token": self.server.token},
                )
                if expected == 200:
                    with urllib.request.urlopen(req, timeout=2) as response:
                        self.assertEqual(response.status, 200)
                else:
                    with self.assertRaises(urllib.error.HTTPError) as ctx:
                        urllib.request.urlopen(req, timeout=2)
                    self.assertEqual(ctx.exception.code, 403)

    def test_multiple_and_sibling_cookies_authenticate_and_renew_cleanly(self):
        req = urllib.request.Request(
            f"{self.base}/api/status",
            headers={"Cookie": f"other:val=1; obs_monitor_pairing=stale; obs_monitor_pairing={self.server.token}"},
        )
        with urllib.request.urlopen(req, timeout=2) as response:
            self.assertEqual(response.status, 200)
            self.assertIn(self.server.token, response.headers.get("Set-Cookie", ""))

    def test_transfer_encoding_post_is_rejected(self):
        import socket
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=2) as client:
            payload = (
                f"POST /api/control HTTP/1.1\r\nHost: localhost\r\n"
                f"X-OBS-Token: {self.server.token}\r\nContent-Type: application/json\r\n"
                f"Transfer-Encoding: chunked\r\n\r\n12\r\n{{\"action\":\"start\"}}\r\n0\r\n\r\n"
            ).encode("ascii")
            client.sendall(payload)
            self.assertIn(b"400", client.recv(4096).split(b"\r\n")[0])
        self.assertEqual(self.fake.requests, [])

    def test_remote_server_stop_does_not_hang_on_idle_client_connection(self):
        import socket
        with socket.create_connection(("127.0.0.1", self.server.port), timeout=2) as idle:
            idle.sendall(b"GET /api/status HTTP/1.1\r\n")
            started = time.monotonic()
            self.server.stop()
            elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.0)

    def test_remote_url_brackets_ipv6_and_204_omits_content_length(self):
        import http.client
        self.assertIn("http://[::1]:", self.server.url("::1"))
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=2)
        try:
            conn.request("GET", "/favicon.ico")
            resp = conn.getresponse()
            resp.read()
            self.assertEqual(resp.status, 204)
            self.assertIsNone(resp.getheader("Content-Length"))
        finally:
            conn.close()

    def test_remote_post_rejects_duplicate_or_non_digit_content_length(self):
        import socket
        body = b'{"action":"start"}'
        cases = (
            f"Content-Length: {len(body)}\r\nContent-Length: {len(body)}\r\n",
            f"Content-Length: +{len(body)}\r\n",
            "Content-Length: 1_8\r\n",
        )
        for length_headers in cases:
            with self.subTest(length_headers=length_headers):
                with socket.create_connection(("127.0.0.1", self.server.port), timeout=2) as client:
                    payload = (
                        f"POST /api/control HTTP/1.1\r\nHost: localhost\r\n"
                        f"X-OBS-Token: {self.server.token}\r\nContent-Type: application/json\r\n"
                        + length_headers + "\r\n"
                    ).encode("ascii") + body
                    client.sendall(payload)
                    self.assertIn(b"400", client.recv(4096).split(b"\r\n")[0])
        self.assertEqual(self.fake.requests, [])

    def test_authenticated_rejects_empty_origin_duplicate_headers_and_invalid_sec_fetch_site(self):
        import socket
        cases = (
            f"GET /api/status HTTP/1.1\r\nHost: localhost\r\nOrigin: \r\nX-OBS-Token: {self.server.token}\r\n\r\n",
            f"GET /api/status HTTP/1.1\r\nHost: localhost\r\nHost: localhost\r\nOrigin: http://localhost\r\nX-OBS-Token: {self.server.token}\r\n\r\n",
            f"GET /api/status HTTP/1.1\r\nHost: localhost\r\nOrigin: http://localhost\r\nOrigin: http://localhost\r\nX-OBS-Token: {self.server.token}\r\n\r\n",
            f"GET /api/status HTTP/1.1\r\nHost: localhost\r\nSec-Fetch-Site: same-origin\r\nSec-Fetch-Site: cross-site\r\nX-OBS-Token: {self.server.token}\r\n\r\n",
            f"GET /api/status HTTP/1.1\r\nHost: localhost\r\nOrigin: http://localhost?q=1\r\nX-OBS-Token: {self.server.token}\r\n\r\n",
        )
        for raw_request in cases:
            with self.subTest(raw_request=raw_request):
                with socket.create_connection(("127.0.0.1", self.server.port), timeout=2) as client:
                    client.sendall(raw_request.encode("ascii"))
                    self.assertIn(b"403", client.recv(4096).split(b"\r\n")[0])

    def test_post_restores_socket_timeout_after_slow_body_read(self):
        import socket
        body = b'{"action":"start"}'
        recorded_timeouts = []
        handler_type = self.server.server.RequestHandlerClass
        original_setup = handler_type.setup

        class TimeoutSpySocket:
            def __init__(self, inner):
                self._inner = inner
            def settimeout(self, value):
                recorded_timeouts.append(value)
                return self._inner.settimeout(value)
            def __getattr__(self, name):
                return getattr(self._inner, name)

        def tracked_setup(handler):
            original_setup(handler)
            handler.connection = TimeoutSpySocket(handler.connection)

        with patch.object(handler_type, "setup", tracked_setup):
            with socket.create_connection(("127.0.0.1", self.server.port), timeout=2) as client:
                headers = (
                    f"POST /api/control HTTP/1.1\r\nHost: localhost\r\n"
                    f"X-OBS-Token: {self.server.token}\r\nContent-Type: application/json\r\n"
                    f"Content-Length: {len(body)}\r\n\r\n"
                ).encode("ascii")
                client.sendall(headers + body[:2])
                time.sleep(0.06)
                client.sendall(body[2:6])
                time.sleep(0.06)
                client.sendall(body[6:])
                self.assertIn(b"200", client.recv(4096).split(b"\r\n")[0])
        self.assertTrue(any(t < 10 for t in recorded_timeouts))
        self.assertEqual(recorded_timeouts[-1], 10)

    def test_same_origin_rejects_empty_or_leading_zero_ports(self):
        from remote_server import _same_origin
        for origin, host in (
            ("http://192.168.1.5:", "192.168.1.5"),
            ("http://[::1]:", "[::1]"),
            ("http://192.168.1.5:080", "192.168.1.5"),
            ("http://192.168.1.5", "192.168.1.5:"),
            ("http://192.168.1.5:80", "192.168.1.5:080"),
        ):
            with self.subTest(origin=origin, host=host):
                self.assertFalse(_same_origin(origin, host))

    def test_lan_addresses_filters_rfc1122_this_network(self):
        from remote_server import lan_addresses
        sock = MagicMock()
        sock.__enter__.return_value.connect.side_effect = OSError("no route")
        with patch("remote_server.socket.socket", return_value=sock), \
             patch("remote_server.socket.gethostbyname_ex", return_value=("pc", [], ["0.1.2.3", "192.168.10.5"])):
            self.assertEqual(lan_addresses(), ["192.168.10.5"])

    def test_duplicate_x_obs_token_or_content_type_headers_return_400(self):
        import socket
        cases = (
            f"GET /api/status HTTP/1.1\r\nHost: localhost\r\nX-OBS-Token: {self.server.token}\r\nX-OBS-Token: {self.server.token}\r\n\r\n",
            f"POST /api/control HTTP/1.1\r\nHost: localhost\r\nX-OBS-Token: {self.server.token}\r\nContent-Type: application/json\r\nContent-Type: text/plain\r\nContent-Length: 18\r\n\r\n{{\"action\":\"start\"}}",
        )
        for raw_request in cases:
            with self.subTest(raw_request=raw_request):
                with socket.create_connection(("127.0.0.1", self.server.port), timeout=2) as client:
                    client.sendall(raw_request.encode("ascii"))
                    self.assertIn(b"400", client.recv(4096).split(b"\r\n")[0])
        self.assertEqual(self.fake.requests, [])


    def test_unsupported_http_method_returns_json_with_security_headers(self):
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=2)
        try:
            conn.request("PUT", "/api/status", body=b"{}")
            resp = conn.getresponse()
            payload = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(resp.status, 501)
            self.assertFalse(payload["ok"])
            self.assertEqual(resp.getheader("Cache-Control"), "no-store")
            self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
            self.assertEqual(resp.getheader("Connection"), "close")
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
