"""v1.35 브라우저 확장 브리지 테스트.

실제 크롬 없이, 확장 흉내를 내는 WebSocket 클라이언트로
페어링 토큰·origin 검사, 명령 왕복, 탭 소유, 프로필 모호성 거부를 검증한다.
DOM 동작 자체(스냅샷/클릭/입력)는 PC 실기에서 확장 설치 후 확인한다.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import threading
import time
import unittest

from browser_bridge import BrowserBridge
from fs_readonly import FSError
from security import ALL_VERBS, GRADE_APPROVE, GRADE_AUTO

TOKEN = "test-pairing-token-0123456789"


def _client_frame(payload: bytes) -> bytes:
    mask = os.urandom(4)
    header = bytearray([0x81])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length <= 0xFFFF:
        header.append(0x80 | 126)
        header += struct.pack(">H", length)
    else:
        header.append(0x80 | 127)
        header += struct.pack(">Q", length)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return bytes(header) + mask + masked


class FakeExtension:
    """확장 흉내: hello 후 명령을 받으면 정해진 응답을 돌려준다."""

    def __init__(self, port: int, profile: str, token: str = TOKEN,
                 origin: str = "chrome-extension://fakeextensionid",
                 extension_version: str = "1.35.0"):
        self.profile = profile
        self.received: list[dict] = []
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        request = (
            "GET /bridge?token=%s HTTP/1.1\r\n"
            "Host: 127.0.0.1:%d\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\n"
            "Origin: %s\r\n\r\n" % (token, port, key, origin))
        self.sock.sendall(request.encode())
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            response += chunk
        self.handshake = response.decode("iso-8859-1", "replace")
        self._buffer = response.split(b"\r\n\r\n", 1)[1] \
            if b"\r\n\r\n" in response else b""
        self._thread = None
        if "101" in self.handshake.split("\r\n")[0]:
            self._thread = threading.Thread(target=self._loop, daemon=True)
            self._thread.start()
            self.send({"type": "hello", "profile_label": profile,
                       "extension_version": extension_version})

    def send(self, payload: dict) -> None:
        self.sock.sendall(_client_frame(
            json.dumps(payload).encode("utf-8")))

    def _recv_exact(self, count: int) -> bytes:
        while len(self._buffer) < count:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("closed")
            self._buffer += chunk
        out, self._buffer = self._buffer[:count], self._buffer[count:]
        return out

    def _loop(self) -> None:
        try:
            while True:
                first, second = self._recv_exact(2)
                length = second & 0x7F
                if length == 126:
                    length = struct.unpack(">H", self._recv_exact(2))[0]
                elif length == 127:
                    length = struct.unpack(">Q", self._recv_exact(8))[0]
                payload = self._recv_exact(length) if length else b""
                if (first & 0x0F) != 0x1:
                    continue
                message = json.loads(payload.decode("utf-8"))
                if message.get("type") != "command":
                    continue
                self.received.append(message)
                self.send({"type": "result", "id": message["id"],
                           "ok": True,
                           "data": self._respond(message)})
        except (ConnectionError, OSError, ValueError):
            pass

    def _respond(self, message: dict) -> dict:
        command, args = message["command"], message.get("args") or {}
        if command == "browser_tabs":
            return {"tabs": [{"tab_id": 11, "title": "예시",
                              "url": "https://example.com/",
                              "active": True, "window_id": 1}],
                    "count": 1}
        if command == "browser_select_tab":
            return {"tab_id": args.get("tab_id") or 11,
                    "title": "예시", "url": "https://example.com/"}
        if command == "browser_new_tab":
            return {"tab_id": 22, "title": "", "url": args.get("url")}
        if command == "browser_snapshot":
            return {"title": "예시", "url": "https://example.com/",
                    "elements": [{"ref": "b1", "tag": "button",
                                  "role": "button", "name": "시작"}],
                    "total_elements": 1, "returned": 1,
                    "truncated": False, "tab_id": args.get("tab_id") or 11}
        if command == "browser_click":
            return {"clicked": "시작", "tab_id": args.get("tab_id") or 11}
        if command == "browser_type":
            return {"typed_into": "입력칸", "verified": True,
                    "value_after": args.get("input_text"),
                    "tab_id": args.get("tab_id") or 11}
        return {"tab_id": args.get("tab_id") or 11,
                "url": args.get("url") or "https://example.com/"}

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class BrowserBridgeTest(unittest.TestCase):
    def setUp(self):
        self.bridge = BrowserBridge(port=0, token=TOKEN, call_timeout=5)
        self.assertTrue(self.bridge.start())
        self.port = self.bridge.port
        self.extensions: list[FakeExtension] = []

    def tearDown(self):
        for ext in self.extensions:
            ext.close()
        self.bridge.stop()

    def connect(self, profile="yo", **kwargs) -> FakeExtension:
        ext = FakeExtension(self.port, profile, **kwargs)
        self.extensions.append(ext)
        deadline = time.time() + 3
        while time.time() < deadline:
            labels = [p["profile"]
                      for p in self.bridge.connected_profiles()]
            if profile in labels:
                return ext
            time.sleep(0.02)
        self.fail("확장이 연결되지 않음: %s" % ext.handshake[:200])

    def test_verbs_registered_with_grades(self):
        for name in ("browser_status", "browser_tabs", "browser_snapshot",
                     "browser_read", "browser_wait_for",
                     "browser_release_tab"):
            self.assertEqual(ALL_VERBS[name].grade, GRADE_AUTO, name)
        for name in ("browser_navigate", "browser_new_tab",
                     "browser_select_tab", "browser_close_tab",
                     "browser_click", "browser_type", "browser_scroll"):
            self.assertEqual(ALL_VERBS[name].grade, GRADE_APPROVE, name)

    def test_no_extension_is_not_connected_error(self):
        status = self.bridge.execute("browser_status", {}, "@jarvis")
        self.assertFalse(status["connected"])
        with self.assertRaises(FSError) as ctx:
            self.bridge.execute("browser_snapshot", {}, "@jarvis")
        self.assertEqual(ctx.exception.code, "BROWSER_NOT_CONNECTED")

    def test_wrong_token_and_web_origin_rejected(self):
        bad_token = FakeExtension(self.port, "yo", token="wrong-token")
        self.extensions.append(bad_token)
        self.assertIn("403", bad_token.handshake.split("\r\n")[0])
        web = FakeExtension(self.port, "yo",
                            origin="https://evil.example.com")
        self.extensions.append(web)
        self.assertIn("403", web.handshake.split("\r\n")[0])
        self.assertEqual(self.bridge.connected_profiles(), [])

    def test_snapshot_click_roundtrip_and_tab_binding(self):
        ext = self.connect("yo")
        selected = self.bridge.execute(
            "browser_select_tab", {"tab_id": 11}, "@jarvis")
        self.assertEqual(selected["bound_tab"],
                         {"profile": "yo", "tab_id": 11})
        snap = self.bridge.execute("browser_snapshot", {}, "@jarvis")
        self.assertEqual(snap["elements"][0]["ref"], "b1")
        # 고정 탭이 자동으로 붙어 확장에 전달됐는지
        self.assertEqual(ext.received[-1]["args"]["tab_id"], 11)
        clicked = self.bridge.execute(
            "browser_click", {"ref": "b1"}, "@jarvis")
        self.assertEqual(clicked["clicked"], "시작")

    def test_other_agent_tab_is_owned(self):
        self.connect("yo")
        self.bridge.execute("browser_select_tab", {"tab_id": 11}, "@jarvis")
        with self.assertRaises(FSError) as ctx:
            self.bridge.execute(
                "browser_click", {"tab_id": 11, "ref": "b1"}, "@mochi")
        self.assertEqual(ctx.exception.code, "BROWSER_TAB_OWNED")
        # v1.36: 읽기도 남의 소유 탭에서는 거부
        with self.assertRaises(FSError) as ctx:
            self.bridge.execute(
                "browser_snapshot", {"tab_id": 11}, "@mochi")
        self.assertEqual(ctx.exception.code, "BROWSER_TAB_OWNED")
        with self.assertRaises(FSError) as ctx:
            self.bridge.execute(
                "browser_select_tab", {"tab_id": 11}, "@mochi")
        self.assertEqual(ctx.exception.code, "BROWSER_TAB_OWNED")
        # 해제하면 조작 가능
        self.bridge.execute("browser_release_tab", {}, "@jarvis")
        clicked = self.bridge.execute(
            "browser_click", {"tab_id": 11, "ref": "b1"}, "@mochi")
        self.assertEqual(clicked["clicked"], "시작")

    def test_two_profiles_require_profile_arg(self):
        self.connect("yo")
        self.connect("2")
        with self.assertRaises(FSError) as ctx:
            self.bridge.execute("browser_tabs", {}, "@jarvis")
        self.assertEqual(ctx.exception.code, "BROWSER_PROFILE_AMBIGUOUS")
        tabs = self.bridge.execute(
            "browser_tabs", {"profile": "2"}, "@jarvis")
        self.assertEqual(tabs["profile"], "2")

    def test_navigate_scheme_and_target_validation(self):
        self.connect("yo")
        with self.assertRaises(FSError) as ctx:
            self.bridge.execute(
                "browser_navigate", {"url": "file:///etc/passwd"}, "@jarvis")
        self.assertEqual(ctx.exception.code, "BROWSER_NAVIGATION_DENIED")
        with self.assertRaises(FSError) as ctx:
            self.bridge.execute(
                "browser_click",
                {"ref": "b1", "selector": "#go"}, "@jarvis")
        self.assertEqual(ctx.exception.code, "UNKNOWN_COMMAND")
        with self.assertRaises(FSError) as ctx:
            self.bridge.execute("browser_click", {"ref": "x9"}, "@jarvis")
        self.assertEqual(ctx.exception.code, "UNKNOWN_COMMAND")

    def test_browser_type_target_and_input_separated(self):
        # v1.34 실기 버그: {ref, text}가 대상 중복으로 거부됐다.
        ext = self.connect("yo")
        self.bridge.execute("browser_select_tab", {"tab_id": 11}, "@jarvis")
        cases = [
            ({"ref": "b8", "text": "hello"}, "b8", None, "hello"),
            ({"ref": "b8", "input_text": "hello"}, "b8", None, "hello"),
            ({"selector": "#q", "text": "hello"}, None, None, "hello"),
            ({"selector": "#q", "input_text": "hello"}, None, None, "hello"),
            ({"target_text": "Search", "role": "textbox",
              "input_text": "hello"}, None, "Search", "hello"),
            ({"text": "Search", "role": "textbox",
              "input_text": "hello"}, None, "Search", "hello"),
            ({"ref": "b8", "text": ""}, "b8", None, ""),
            ({"ref": "b8", "input_text": ""}, "b8", None, ""),
        ]
        for args, ref, target_text, value in cases:
            data = self.bridge.execute("browser_type", args, "@jarvis")
            self.assertEqual(data["value_after"], value, args)
            sent = ext.received[-1]["args"]
            self.assertEqual(sent.get("ref"), ref, args)
            self.assertEqual(sent.get("target_text"), target_text, args)
            self.assertEqual(sent.get("input_text"), value, args)
        # 충돌·누락은 거부
        for args in ({"ref": "b8", "selector": "#q", "input_text": "x"},
                     {"ref": "b8", "text": "a", "input_text": "b"},
                     {"target_text": "Search"},
                     {"ref": "b8"}):
            with self.assertRaises(FSError) as ctx:
                self.bridge.execute("browser_type", args, "@jarvis")
            self.assertEqual(ctx.exception.code, "UNKNOWN_COMMAND", args)

    def test_browser_type_target_text_needs_new_extension(self):
        # 구확장 1.34는 대상 이름/입력값을 구분 못 해 target_text 입력 거부.
        # ref 입력은 구확장에서도 허용된다.
        self.connect("yo", extension_version="1.34.0")
        self.bridge.execute("browser_select_tab", {"tab_id": 11}, "@jarvis")
        data = self.bridge.execute(
            "browser_type", {"ref": "b8", "text": "hello"}, "@jarvis")
        self.assertEqual(data["value_after"], "hello")
        with self.assertRaises(FSError) as ctx:
            self.bridge.execute(
                "browser_type",
                {"target_text": "Search", "input_text": "hello"},
                "@jarvis")
        self.assertEqual(ctx.exception.code, "UNKNOWN_COMMAND")

    def test_extension_version_comes_from_manifest(self):
        # v1.35 실기 버그: manifest는 1.35.0인데 background.js가
        # EXT_VERSION="1.34.0"을 하드코딩해 브리지에 옛 버전을 보고했고,
        # target_text 게이트가 새 확장까지 거부했다.
        here = os.path.dirname(os.path.abspath(__file__))
        ext_dir = os.path.join(here, "chrome_extension")
        with open(os.path.join(ext_dir, "manifest.json"),
                  encoding="utf-8") as fh:
            manifest = json.load(fh)
        with open(os.path.join(ext_dir, "background.js"),
                  encoding="utf-8") as fh:
            background = fh.read()
        self.assertIn("chrome.runtime.getManifest().version", background)
        self.assertNotIn('EXT_VERSION = "%s"' % manifest["version"],
                         background)
        self.assertNotRegex(background, r'EXT_VERSION\s*=\s*"\d')


if __name__ == "__main__":
    unittest.main()
