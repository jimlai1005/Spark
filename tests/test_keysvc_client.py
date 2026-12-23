"""tests/test_keysvc_client.py
KeysvcClient：public API 用來呼叫 key-service 的 client，只有 generate 一個 method。

serve_forever 測試需要真的建立 AF_UNIX socket（本機 IPC，不連網、不出機器）。
tests/conftest.py 的 autouse _no_network fixture 對 socket.socket 全家族擋下（含 AF_UNIX）
——這是刻意的結構性斷網保證，屬專案紅線（CLAUDE.md 第 6 條，動之前必問），不在此檔
繞過或修改該全域 fixture。改用範圍最小的做法（沿用 test_keysvc_server.py 的既有模式）：
在本檔 import 期（fixture 尚未跑、socket.socket 還是原生類別）先存一份真身，只在下面
的測試內用 monkeypatch 換回真身（測試結束自動還原），其餘所有測試完全不受影響、網路仍被擋。"""
import socket
import threading
import uuid
from pathlib import Path

import pytest

from spark.keysvc.client import KeysvcClient, KeysvcError
from spark.keysvc.server import serve_forever
from spark.keystore.envfile import EnvFileKeyStore

_REAL_SOCKET_CTOR = socket.socket  # 捕捉於 import 期，早於 autouse fixture 的 patch


def _connect_when_ready(sock_path):
    """重試 connect 直到 server 就緒。bind()（建檔）與 listen()（可接受）之間有窗口，
    僅靠 sock_path.exists() 判就緒會有 TOCTOU race（connect 落在窗口內→ConnectionRefusedError）。
    每次用新的 AF_UNIX socket（失敗的 AF_UNIX socket 不宜重連）；用 import 期存下的真 socket
    建構子，繞過 autouse 斷網 fixture（見檔頭說明），不動 conftest。"""
    import time
    for _ in range(100):
        c = _REAL_SOCKET_CTOR(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            c.connect(str(sock_path))
            c.close()
            return
        except (FileNotFoundError, ConnectionRefusedError):
            c.close()
            time.sleep(0.02)
    raise RuntimeError("keysvc 測試: server 未就緒")


def _start_server(sock_path, ks, authorize=lambda s: True):
    stop = threading.Event()
    t = threading.Thread(target=serve_forever,
                         args=(str(sock_path), ks, authorize, stop), daemon=True)
    t.start()
    _connect_when_ready(sock_path)  # 重試 connect 確認就緒，避開 bind/listen 之間的 race
    return t, stop


def test_client_generate_returns_address(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_CTOR)  # 見檔頭說明：僅本測試放行 AF_UNIX
    sock_path = Path(f"/tmp/spark-keysvc-cli-test-{uuid.uuid4().hex[:8]}.sock")
    ks = EnvFileKeyStore(tmp_path / "keys")
    t, stop = _start_server(sock_path, ks)
    try:
        client = KeysvcClient(str(sock_path))
        address = client.generate("alice")
    finally:
        stop.set()
        t.join(timeout=2)
        sock_path.unlink(missing_ok=True)
    assert address == ks.get_agent_signer("alice").address


def test_client_generate_already_exists_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_CTOR)  # 見檔頭說明：僅本測試放行 AF_UNIX
    sock_path = Path(f"/tmp/spark-keysvc-cli-test-{uuid.uuid4().hex[:8]}.sock")
    ks = EnvFileKeyStore(tmp_path / "keys")
    t, stop = _start_server(sock_path, ks)
    try:
        client = KeysvcClient(str(sock_path))
        client.generate("alice")
        with pytest.raises(RuntimeError):
            client.generate("alice")  # O_EXCL 已存在 → server ok=False → client raise
    finally:
        stop.set()
        t.join(timeout=2)
        sock_path.unlink(missing_ok=True)


def test_client_address_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_CTOR)
    sock_path = Path(f"/tmp/spark-keysvc-cli-test-{uuid.uuid4().hex[:8]}.sock")
    ks = EnvFileKeyStore(tmp_path / "keys")
    t, stop = _start_server(sock_path, ks)
    try:
        client = KeysvcClient(str(sock_path))
        addr = client.generate("alice")
        assert client.address("alice") == addr
    finally:
        stop.set()
        t.join(timeout=2)
        sock_path.unlink(missing_ok=True)


def test_client_address_missing_raises_with_code(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_CTOR)
    sock_path = Path(f"/tmp/spark-keysvc-cli-test-{uuid.uuid4().hex[:8]}.sock")
    ks = EnvFileKeyStore(tmp_path / "keys")
    t, stop = _start_server(sock_path, ks)
    try:
        with pytest.raises(KeysvcError) as ei:
            KeysvcClient(str(sock_path)).address("ghost")
        assert ei.value.code == "missing"
    finally:
        stop.set()
        t.join(timeout=2)
        sock_path.unlink(missing_ok=True)


def test_client_empty_response_raises_connection_error(monkeypatch):
    """opus 必修 1：server 在 accept 後、sendall 前崩潰（例如 close 掉連線而不回任何
    位元組）→ client 的 readline() 得到 b"" → 這必須被收斂成 ConnectionError（transient、
    OSError 子類），而不是 decode_response(b"") 直接爆的 json.JSONDecodeError（ValueError
    子類，app 層 except KeysvcError/except OSError 都接不住，會被誤判成不可重試的
    通用 500）。用一個假 server：accept 後立刻關閉連線、不寫任何東西。"""
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_CTOR)
    sock_path = Path(f"/tmp/spark-keysvc-cli-test-{uuid.uuid4().hex[:8]}.sock")
    srv = _REAL_SOCKET_CTOR(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(1)
    stop = threading.Event()

    def _accept_and_close():
        try:
            srv.settimeout(2.0)
            conn, _ = srv.accept()
            conn.close()  # 崩潰模擬：連線關閉，client 端 readline() 得到 b""
        except OSError:
            pass
        finally:
            stop.set()

    t = threading.Thread(target=_accept_and_close, daemon=True)
    t.start()
    try:
        client = KeysvcClient(str(sock_path))
        with pytest.raises(ConnectionError):
            client.generate("alice")
        assert stop.wait(timeout=2)
    finally:
        srv.close()
        t.join(timeout=2)
        sock_path.unlink(missing_ok=True)


def test_client_socket_timeout_is_timeout_error(monkeypatch):
    """opus 必修 2：keysvc wedge（accept 後不回應）必須在有限時間內失敗成 TimeoutError，
    而不是無限期阻塞（否則 API worker 被卡死、反覆 onboard 可耗盡 threadpool，形成 DoS）。
    把模組層 _TIMEOUT_S 調小，避免測試真的等 10 秒。"""
    import spark.keysvc.client as client_mod
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_CTOR)
    monkeypatch.setattr(client_mod, "_TIMEOUT_S", 0.2)
    sock_path = Path(f"/tmp/spark-keysvc-cli-test-{uuid.uuid4().hex[:8]}.sock")
    srv = _REAL_SOCKET_CTOR(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(sock_path))
    srv.listen(1)

    def _accept_and_hang():
        try:
            srv.settimeout(2.0)
            conn, _ = srv.accept()
            # 刻意不回應、不關閉：模擬 keysvc wedge（死鎖/停頓）
            import time
            time.sleep(1.0)
            conn.close()
        except OSError:
            pass

    t = threading.Thread(target=_accept_and_hang, daemon=True)
    t.start()
    try:
        client = KeysvcClient(str(sock_path))
        with pytest.raises(TimeoutError):
            client.generate("alice")
    finally:
        srv.close()
        t.join(timeout=2)
        sock_path.unlink(missing_ok=True)


def test_client_generate_exists_code(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_CTOR)
    sock_path = Path(f"/tmp/spark-keysvc-cli-test-{uuid.uuid4().hex[:8]}.sock")
    ks = EnvFileKeyStore(tmp_path / "keys")
    t, stop = _start_server(sock_path, ks)
    try:
        client = KeysvcClient(str(sock_path))
        client.generate("alice")
        with pytest.raises(KeysvcError) as ei:
            client.generate("alice")
        assert ei.value.code == "exists"
    finally:
        stop.set()
        t.join(timeout=2)
        sock_path.unlink(missing_ok=True)


# ── plan 2026-12-24 T3：stage／staged_address／promote ─────────────────────────

def test_client_stage_staged_address_promote_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_CTOR)
    sock_path = Path(f"/tmp/spark-keysvc-cli-test-{uuid.uuid4().hex[:8]}.sock")
    ks = EnvFileKeyStore(tmp_path / "keys")
    t, stop = _start_server(sock_path, ks)
    try:
        client = KeysvcClient(str(sock_path))
        old = client.generate("alice")
        assert client.staged_address("alice") is None          # missing → None
        staged = client.stage("alice")
        assert staged != old
        assert client.stage("alice") == staged                  # 冪等
        assert client.staged_address("alice") == staged
        assert client.address("alice") == old                   # 轉正前正式位址不變
        assert client.promote("alice") == staged
        assert client.address("alice") == staged
        assert client.staged_address("alice") is None
    finally:
        stop.set()
        t.join(timeout=2)
        sock_path.unlink(missing_ok=True)


def test_client_promote_without_staged_raises_missing(tmp_path, monkeypatch):
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_CTOR)
    sock_path = Path(f"/tmp/spark-keysvc-cli-test-{uuid.uuid4().hex[:8]}.sock")
    ks = EnvFileKeyStore(tmp_path / "keys")
    t, stop = _start_server(sock_path, ks)
    try:
        client = KeysvcClient(str(sock_path))
        client.generate("alice")
        with pytest.raises(KeysvcError) as ei:
            client.promote("alice")
        assert ei.value.code == "missing"
    finally:
        stop.set()
        t.join(timeout=2)
        sock_path.unlink(missing_ok=True)


def test_client_staged_address_other_errors_still_raise(tmp_path, monkeypatch):
    """只有 missing 回 None；invalid（壞 account_id）等其餘錯誤照樣拋 KeysvcError。"""
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_CTOR)
    sock_path = Path(f"/tmp/spark-keysvc-cli-test-{uuid.uuid4().hex[:8]}.sock")
    ks = EnvFileKeyStore(tmp_path / "keys")
    t, stop = _start_server(sock_path, ks)
    try:
        with pytest.raises(KeysvcError) as ei:
            KeysvcClient(str(sock_path)).staged_address("../evil")
        assert ei.value.code == "invalid"
    finally:
        stop.set()
        t.join(timeout=2)
        sock_path.unlink(missing_ok=True)
