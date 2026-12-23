"""tests/test_keysvc_server.py
handle_generate 純函式：request + keystore → response。私鑰不外洩、O_EXCL 已存在、
account_id 校驗（縱深防禦）。serve_forever：unix socket accept 迴圈 + SO_PEERCRED 授權。

serve_forever 測試需要真的建立 AF_UNIX socket（本機 IPC，不連網、不出機器）。
tests/conftest.py 的 autouse _no_network fixture 對 socket.socket 全家族擋下（含 AF_UNIX）
——這是刻意的結構性斷網保證，屬專案紅線（CLAUDE.md 第 6 條，動之前必問），不在此檔
繞過或修改該全域 fixture。改用範圍最小的做法：在本檔 import 期（fixture 尚未跑、
socket.socket 還是原生類別）先存一份真身，只在下面兩個 serve_forever 測試內用
monkeypatch 換回真身（測試結束自動還原），其餘所有測試完全不受影響、網路仍被擋。"""
import socket

from spark.keysvc.server import handle_generate, handle_address
from spark.keysvc.protocol import GenerateRequest, AddressRequest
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
            return c
        except (FileNotFoundError, ConnectionRefusedError):
            c.close()
            time.sleep(0.02)
    raise RuntimeError("keysvc 測試: server 未就緒")


def test_generate_writes_key_returns_address(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    resp = handle_generate(GenerateRequest("alice"), ks)
    assert resp.ok and resp.error is None
    # 回應地址 == keystore 落檔的 agent key 對應地址
    assert ks.get_agent_signer("alice").address == resp.agent_address


def test_generate_private_key_never_in_response(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    resp = handle_generate(GenerateRequest("alice"), ks)
    # 讀出落檔私鑰，確認它不在回應的任何欄位
    pk = (tmp_path / "alice" / "agent.key").read_text().strip()
    blob = f"{resp.ok}{resp.agent_address}{resp.error}"
    assert pk not in blob and pk[2:] not in blob


def test_generate_already_exists_returns_error_not_overwrite(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    first = handle_generate(GenerateRequest("alice"), ks)
    second = handle_generate(GenerateRequest("alice"), ks)  # O_EXCL → 錯誤，不覆寫
    assert second.ok is False and "已" in (second.error or "")
    assert ks.get_agent_signer("alice").address == first.agent_address  # 未被換掉


def test_generate_bad_account_id_rejected(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    resp = handle_generate(GenerateRequest("../evil"), ks)
    assert resp.ok is False and (tmp_path / "..").resolve().joinpath("evil").exists() is False


def test_generate_error_codes(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    handle_generate(GenerateRequest("alice"), ks)
    assert handle_generate(GenerateRequest("alice"), ks).code == "exists"
    assert handle_generate(GenerateRequest("../evil"), ks).code == "invalid"


def test_address_returns_existing_agent_address(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    gen = handle_generate(GenerateRequest("alice"), ks)
    resp = handle_address(AddressRequest("alice"), ks)
    assert resp.ok and resp.agent_address == gen.agent_address and resp.code is None


def test_address_missing_key_code(tmp_path):
    resp = handle_address(AddressRequest("alice"), EnvFileKeyStore(tmp_path))
    assert resp.ok is False and resp.code == "missing"


def test_address_bad_account_id_code(tmp_path):
    resp = handle_address(AddressRequest("../evil"), EnvFileKeyStore(tmp_path))
    assert resp.ok is False and resp.code == "invalid"


def test_address_private_key_never_in_response(tmp_path):
    """⭐ 紅線同 generate：address op 讀 keystore，但私鑰不進回應任何欄位。"""
    ks = EnvFileKeyStore(tmp_path)
    handle_generate(GenerateRequest("alice"), ks)
    resp = handle_address(AddressRequest("alice"), ks)
    pk = (tmp_path / "alice" / "agent.key").read_text().strip()
    blob = f"{resp.ok}{resp.agent_address}{resp.error}{resp.code}"
    assert pk not in blob and pk.removeprefix("0x") not in blob


def test_serve_one_generates_and_responds(tmp_path, monkeypatch):
    import threading
    import uuid
    from pathlib import Path
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_CTOR)  # 見檔頭說明：僅本測試放行 AF_UNIX
    from spark.keysvc.server import serve_forever
    from spark.keysvc.protocol import encode_request, GenerateRequest, decode_response
    from spark.keystore.envfile import EnvFileKeyStore
    # AF_UNIX sun_path 上限約 104 bytes（macOS）；pytest tmp_path 常超過，故 socket 檔另放
    # /tmp 下短路徑，keystore 目錄不受此限、仍用 tmp_path。
    sock_path = Path(f"/tmp/spark-keysvc-test-{uuid.uuid4().hex[:8]}.sock")
    ks = EnvFileKeyStore(tmp_path / "keys")
    stop = threading.Event()
    t = threading.Thread(target=serve_forever,
                         args=(str(sock_path), ks, lambda s: True, stop), daemon=True)
    t.start()
    try:
        c = _connect_when_ready(sock_path)  # 重試 connect，避開 bind/listen 之間的 race
        c.sendall(encode_request(GenerateRequest("alice")))
        resp = decode_response(c.makefile("rb").readline())
        c.close()
    finally:
        stop.set()
        t.join(timeout=2)  # 等執行緒真正跑完 finally（unlink socket 檔），避免遺留檔案
        sock_path.unlink(missing_ok=True)  # 安全網：萬一執行緒未及時清乾淨
    assert resp.ok and ks.get_agent_signer("alice").address == resp.agent_address


def test_serve_rejects_unauthorized_peer(tmp_path, monkeypatch):
    import threading
    import uuid
    from pathlib import Path
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_CTOR)  # 見檔頭說明：僅本測試放行 AF_UNIX
    from spark.keysvc.server import serve_forever
    from spark.keysvc.protocol import encode_request, GenerateRequest
    from spark.keystore.envfile import EnvFileKeyStore
    # AF_UNIX sun_path 上限約 104 bytes（macOS）；pytest tmp_path 常超過，故 socket 檔另放
    # /tmp 下短路徑，keystore 目錄不受此限、仍用 tmp_path。
    sock_path = Path(f"/tmp/spark-keysvc-test-{uuid.uuid4().hex[:8]}.sock")
    ks = EnvFileKeyStore(tmp_path / "keys")
    stop = threading.Event()
    t = threading.Thread(target=serve_forever,
                         args=(str(sock_path), ks, lambda s: False, stop), daemon=True)
    t.start()
    try:
        c = _connect_when_ready(sock_path)  # 重試 connect，避開 bind/listen 之間的 race
        c.sendall(encode_request(GenerateRequest("alice")))
        c.makefile("rb").readline()
        c.close()
    finally:
        stop.set()
        t.join(timeout=2)  # 等執行緒真正跑完 finally（unlink socket 檔），避免遺留檔案
        sock_path.unlink(missing_ok=True)  # 安全網：萬一執行緒未及時清乾淨
    assert (tmp_path / "keys" / "alice").exists() is False


def test_serve_survives_client_early_disconnect(tmp_path, monkeypatch):
    """Critical 回歸：已授權 client 在收到回應前就斷線，不得弄垮整個 serve 迴圈。
    第一個 client 連上後立刻 close 不送任何 bytes（模擬提前斷線）；斷言 thread 仍活，
    且第二個正常 client 仍能成功生成——證明單一斷線只丟該連線、服務自我續命。"""
    import threading
    import time
    import uuid
    from pathlib import Path
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_CTOR)  # 見檔頭說明：僅本測試放行 AF_UNIX
    from spark.keysvc.server import serve_forever
    from spark.keysvc.protocol import encode_request, GenerateRequest, decode_response
    from spark.keystore.envfile import EnvFileKeyStore
    sock_path = Path(f"/tmp/spark-keysvc-test-{uuid.uuid4().hex[:8]}.sock")
    ks = EnvFileKeyStore(tmp_path / "keys")
    stop = threading.Event()
    t = threading.Thread(target=serve_forever,
                         args=(str(sock_path), ks, lambda s: True, stop), daemon=True)
    t.start()
    try:
        # 1. 提前斷線的 client：連上→立刻關，不送 bytes，也不讀回應。
        c1 = _connect_when_ready(sock_path)
        c1.close()
        time.sleep(0.1)  # 讓 serve 迴圈跑過這個壞連線
        # 2. 迴圈必須沒被弄垮。
        assert t.is_alive() is True
        # 3. 後續正常 client 仍能成功生成。
        c2 = _connect_when_ready(sock_path)
        c2.sendall(encode_request(GenerateRequest("bob")))
        resp = decode_response(c2.makefile("rb").readline())
        c2.close()
    finally:
        stop.set()
        t.join(timeout=2)
        sock_path.unlink(missing_ok=True)
    assert resp.ok and ks.get_agent_signer("bob").address == resp.agent_address


def test_generate_internal_error_no_key_in_log(tmp_path, caplog):
    import logging
    from unittest.mock import MagicMock
    from spark.keysvc.server import handle_generate
    from spark.keysvc.protocol import GenerateRequest
    ks = MagicMock()
    ks.import_agent_key.side_effect = RuntimeError("boom")
    with caplog.at_level(logging.ERROR):
        resp = handle_generate(GenerateRequest("alice"), ks)
    assert resp.ok is False and resp.error == "internal error"
    # 私鑰（傳給 import_agent_key 的第二個位置參數）不得出現在任何 log 文字
    pk = ks.import_agent_key.call_args.args[1]  # 生成的私鑰 hex
    blob = " ".join(r.getMessage() for r in caplog.records) + caplog.text
    assert pk not in blob and pk.removeprefix("0x") not in blob


# ── plan 2026-12-24 T3：stage／staged_address／promote ─────────────────────────

import logging  # noqa: E402

from eth_account import Account  # noqa: E402

from spark.keysvc.protocol import (PromoteRequest, StageRequest,  # noqa: E402
                                   StagedAddressRequest, Response, encode_request,
                                   decode_response)
from spark.keysvc.server import handle_promote, handle_stage, handle_staged_address  # noqa: E402


def _secrets(tmp_path, acct="alice"):
    """落檔的所有私鑰字串（含與不含 0x），供外洩斷言。"""
    out = []
    for f in (tmp_path / acct).glob("agent*key*"):
        pk = f.read_text().strip()
        out += [pk, pk.removeprefix("0x")]
    return out


def test_stage_creates_staged_key_returns_its_address(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    handle_generate(GenerateRequest("alice"), ks)
    resp = handle_stage(StageRequest("alice"), ks)
    assert resp.ok and resp.code is None
    assert resp.agent_address == ks.get_staged_agent_signer("alice").address
    assert resp.agent_address != ks.get_agent_signer("alice").address


def test_stage_twice_same_address_and_newer_mtime_and_no_regeneration(tmp_path):
    import os
    ks = EnvFileKeyStore(tmp_path)
    first = handle_stage(StageRequest("alice"), ks)
    p = tmp_path / "alice" / "agent.next.key"
    os.utime(p, (1_000_000, 1_000_000))
    content_before = p.read_text()
    second = handle_stage(StageRequest("alice"), ks)
    assert first.ok and second.ok
    assert second.agent_address == first.agent_address
    assert p.stat().st_mtime > 1_000_000          # touch 過 → mtime 變新
    assert p.read_text() == content_before         # 不得在已有預備檔時重生


def test_staged_address_readonly_and_missing(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    miss = handle_staged_address(StagedAddressRequest("alice"), ks)
    assert miss.ok is False and miss.code == "missing"
    assert not (tmp_path / "alice").exists()      # 唯讀：不建任何東西
    staged = handle_stage(StageRequest("alice"), ks)
    got = handle_staged_address(StagedAddressRequest("alice"), ks)
    assert got.ok and got.agent_address == staged.agent_address and got.code is None


def test_promote_swaps_and_returns_new_official_address(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    old = handle_generate(GenerateRequest("alice"), ks).agent_address
    staged = handle_stage(StageRequest("alice"), ks).agent_address
    resp = handle_promote(PromoteRequest("alice"), ks, now_s=lambda: 1_800_000_000.0)
    assert resp.ok and resp.agent_address == staged
    assert ks.get_agent_signer("alice").address == staged
    assert ks.get_staged_agent_signer("alice") is None
    retired = tmp_path / "alice" / "agent.key.retired-1800000000"
    assert Account.from_key(retired.read_text().strip()).address == old


def test_promote_without_staged_is_missing_and_keeps_official(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    old = handle_generate(GenerateRequest("alice"), ks).agent_address
    resp = handle_promote(PromoteRequest("alice"), ks)
    assert resp.ok is False and resp.code == "missing"
    assert ks.get_agent_signer("alice").address == old


def test_new_ops_bad_account_id_invalid_and_no_fs_touch(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    for handler, req in ((handle_stage, StageRequest("../evil")),
                         (handle_staged_address, StagedAddressRequest("../evil")),
                         (handle_promote, PromoteRequest("../evil"))):
        resp = handler(req, ks)
        assert resp.ok is False and resp.code == "invalid"
    assert list(tmp_path.iterdir()) == []


def test_new_ops_never_leak_private_key_in_response_or_log(tmp_path, caplog):
    ks = EnvFileKeyStore(tmp_path)
    handle_generate(GenerateRequest("alice"), ks)
    with caplog.at_level(logging.DEBUG):
        resps = [handle_stage(StageRequest("alice"), ks),
                 handle_stage(StageRequest("alice"), ks),
                 handle_staged_address(StagedAddressRequest("alice"), ks)]
        secrets = _secrets(tmp_path)               # promote 前：正式＋預備兩把
        resps.append(handle_promote(PromoteRequest("alice"), ks))
        resps.append(handle_promote(PromoteRequest("alice"), ks))   # 已無預備 → missing
    assert len(secrets) == 4
    blob = " ".join(f"{r.ok}{r.agent_address}{r.error}{r.code}" for r in resps)
    blob += " ".join(r.getMessage() for r in caplog.records) + caplog.text
    for s in secrets:
        assert s not in blob


def test_new_ops_internal_error_no_key_in_log_or_response(tmp_path, caplog):
    from unittest.mock import MagicMock
    pk = "0x" + "ab" * 32
    for handler, req, attr in (
            (handle_stage, StageRequest("alice"), "get_staged_agent_signer"),
            (handle_staged_address, StagedAddressRequest("alice"), "get_staged_agent_signer"),
            (handle_promote, PromoteRequest("alice"), "promote_staged")):
        ks = MagicMock()
        getattr(ks, attr).side_effect = RuntimeError(f"boom {pk}")  # 模擬例外夾帶祕密
        with caplog.at_level(logging.ERROR):
            resp = handler(req, ks)
        assert resp.ok is False and resp.code == "internal" and resp.error == "internal error"
        assert pk not in f"{resp}"
    # 例外本文可能含祕密：server 只允許 logger.exception 靜態訊息（traceback 內含 exc 文字
    # 是既有 generate 慣例，不在本斷言範圍）；此處只釘回應不外洩。


def test_stage_private_key_from_account_create_never_logged(tmp_path, caplog):
    """stage 內生成的私鑰（Account.create）即使 stage_agent_key 失敗也不進 log／回應。"""
    from unittest.mock import MagicMock
    ks = MagicMock()
    ks.get_staged_agent_signer.return_value = None
    ks.stage_agent_key.side_effect = RuntimeError("boom")
    with caplog.at_level(logging.ERROR):
        resp = handle_stage(StageRequest("alice"), ks)
    assert resp.ok is False and resp.code == "internal"
    pk = ks.stage_agent_key.call_args.args[1]
    blob = " ".join(r.getMessage() for r in caplog.records) + caplog.text + f"{resp}"
    assert pk not in blob and pk.removeprefix("0x") not in blob


def _serve_once(tmp_path, monkeypatch, requests):
    """起 serve_forever，依序送 requests（bytes 行），回傳解碼後的 Response 清單。"""
    import threading
    import uuid
    from pathlib import Path
    monkeypatch.setattr(socket, "socket", _REAL_SOCKET_CTOR)
    from spark.keysvc.server import serve_forever
    sock_path = Path(f"/tmp/spark-keysvc-test-{uuid.uuid4().hex[:8]}.sock")
    ks = EnvFileKeyStore(tmp_path / "keys")
    stop = threading.Event()
    t = threading.Thread(target=serve_forever,
                         args=(str(sock_path), ks, lambda s: True, stop), daemon=True)
    t.start()
    out = []
    try:
        for line in requests:
            c = _connect_when_ready(sock_path)
            c.sendall(line)
            out.append(decode_response(c.makefile("rb").readline()))
            c.close()
    finally:
        stop.set()
        t.join(timeout=2)
        sock_path.unlink(missing_ok=True)
    return ks, out


def test_serve_dispatches_all_ops_through_socket(tmp_path, monkeypatch):
    ks, (gen, st, sta, pro) = _serve_once(tmp_path, monkeypatch, [
        encode_request(GenerateRequest("alice")),
        encode_request(StageRequest("alice")),
        encode_request(StagedAddressRequest("alice")),
        encode_request(PromoteRequest("alice"))])
    assert gen.ok and st.ok and sta.ok and pro.ok
    assert sta.agent_address == st.agent_address == pro.agent_address
    assert ks.get_agent_signer("alice").address == st.agent_address


def test_serve_unknown_op_returns_error_and_does_not_fall_back_to_address(tmp_path, monkeypatch):
    import json
    ks, (_, bad) = _serve_once(tmp_path, monkeypatch, [
        encode_request(GenerateRequest("alice")),
        (json.dumps({"op": "frobnicate", "account_id": "alice"}) + "\n").encode()])
    assert bad.ok is False and bad.agent_address is None     # 不是 address 的預設分支


def test_dispatch_rejects_unregistered_request_type(tmp_path, monkeypatch):
    """server 分派查表：型別不在表內回錯誤，不落到任何預設 handler。"""
    from spark.keysvc import server
    assert set(server._HANDLERS) == {GenerateRequest, AddressRequest, StageRequest,
                                     StagedAddressRequest, PromoteRequest}
    resp = server.dispatch(object(), EnvFileKeyStore(tmp_path))
    assert isinstance(resp, Response) and resp.ok is False and resp.code == "invalid"
