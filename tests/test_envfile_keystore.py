"""tests/test_envfile_keystore.py"""
import os
import stat

import pytest
from eth_account import Account

from spark.keystore.envfile import EnvFileKeyStore

_PK = "0x4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318"
_ADDR = Account.from_key(_PK).address


def test_import_and_read_agent_roundtrip(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    ks.import_agent_key("acct1", _PK)
    assert ks.get_agent_signer("acct1").address == _ADDR


def test_imported_key_file_is_600(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    ks.import_agent_key("acct1", _PK)
    assert stat.S_IMODE((tmp_path / "acct1" / "agent.key").stat().st_mode) == 0o600


def test_get_main_signer_always_refuses(tmp_path):
    with pytest.raises(PermissionError):
        EnvFileKeyStore(tmp_path).get_main_signer("acct1")


def test_unsafe_permissions_refused(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    ks.import_agent_key("acct1", _PK)
    os.chmod(tmp_path / "acct1" / "agent.key", 0o644)
    with pytest.raises(PermissionError):
        ks.get_agent_signer("acct1")


def test_missing_key_raises_keyerror(tmp_path):
    with pytest.raises(KeyError):
        EnvFileKeyStore(tmp_path).get_agent_signer("nope")


def test_private_key_never_in_exception(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    ks.import_agent_key("acct1", _PK)
    os.chmod(tmp_path / "acct1" / "agent.key", 0o644)
    try:
        ks.get_agent_signer("acct1")
    except PermissionError as e:
        assert _PK not in str(e) and _PK[2:] not in str(e)


# ── M2 Task 10：account_id 路徑安全縱深防禦 ──────────────────────────────

def test_get_agent_signer_rejects_unsafe_account_id_no_filesystem_touch(tmp_path):
    """繞過 registry 直接呼叫（縱深防禦）：不合法 account_id → ValueError（非
    KeyError），且不得觸及檔案系統（root 內不應多出任何東西）。"""
    ks = EnvFileKeyStore(tmp_path)
    with pytest.raises(ValueError):
        ks.get_agent_signer("../evil")
    assert list(tmp_path.iterdir()) == []


def test_import_agent_key_rejects_unsafe_account_id_no_filesystem_touch(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    with pytest.raises(ValueError):
        ks.import_agent_key("../evil", _PK)
    assert list(tmp_path.iterdir()) == []


def test_import_agent_key_refuses_overwrite(tmp_path):
    """O_EXCL：既有金鑰存在時再 import 同一 account → FileExistsError（絕不覆寫）。"""
    ks = EnvFileKeyStore(tmp_path)
    ks.import_agent_key("acct1", _PK)
    other = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
    with pytest.raises(FileExistsError):
        ks.import_agent_key("acct1", other)
    # 既有金鑰未被截斷：仍是第一把
    assert ks.get_agent_signer("acct1").address == _ADDR


# ── plan 2026-12-24 T3：預備金鑰／轉正 ────────────────────────────────────────

_PK2 = "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
_ADDR2 = Account.from_key(_PK2).address


def test_stage_agent_key_perms_and_signer(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    ks.stage_agent_key("acct1", _PK2)
    p = tmp_path / "acct1" / "agent.next.key"
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "acct1").stat().st_mode) == 0o700
    assert ks.get_staged_agent_signer("acct1").address == _ADDR2


def test_stage_agent_key_refuses_overwrite(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    ks.stage_agent_key("acct1", _PK2)
    with pytest.raises(FileExistsError):
        ks.stage_agent_key("acct1", _PK)
    assert ks.get_staged_agent_signer("acct1").address == _ADDR2


def test_get_staged_signer_none_when_absent(tmp_path):
    assert EnvFileKeyStore(tmp_path).get_staged_agent_signer("acct1") is None


def test_get_staged_signer_unsafe_permissions_refused(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    ks.stage_agent_key("acct1", _PK2)
    os.chmod(tmp_path / "acct1" / "agent.next.key", 0o644)
    with pytest.raises(PermissionError) as ei:
        ks.get_staged_agent_signer("acct1")
    assert _PK2 not in str(ei.value) and _PK2[2:] not in str(ei.value)


def test_staged_methods_reject_unsafe_account_id_no_filesystem_touch(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    for call in (lambda: ks.stage_agent_key("../evil", _PK2),
                 lambda: ks.get_staged_agent_signer("../evil"),
                 lambda: ks.touch_staged("../evil"),
                 lambda: ks.promote_staged("../evil", 1.0),
                 lambda: ks.key_files_signature("../evil"),
                 lambda: ks.staged_mtime_s("../evil")):
        with pytest.raises(ValueError):
            call()
    assert list(tmp_path.iterdir()) == []


def test_touch_staged_updates_mtime_and_missing_raises(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    with pytest.raises(KeyError):
        ks.touch_staged("acct1")
    ks.stage_agent_key("acct1", _PK2)
    p = tmp_path / "acct1" / "agent.next.key"
    os.utime(p, (1_000_000, 1_000_000))
    ks.touch_staged("acct1")
    assert p.stat().st_mtime > 1_000_000
    assert ks.staged_mtime_s("acct1") == p.stat().st_mtime


def test_staged_mtime_none_when_absent(tmp_path):
    assert EnvFileKeyStore(tmp_path).staged_mtime_s("acct1") is None


def test_key_files_signature_tracks_both_files(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    assert ks.key_files_signature("acct1") == (None, None)
    ks.import_agent_key("acct1", _PK)
    sig1 = ks.key_files_signature("acct1")
    assert sig1[0] is not None and sig1[1] is None
    ks.stage_agent_key("acct1", _PK2)
    sig2 = ks.key_files_signature("acct1")
    assert sig2[0] == sig1[0] and sig2[1] is not None
    os.utime(tmp_path / "acct1" / "agent.next.key", (5_000_000, 5_000_000))
    assert ks.key_files_signature("acct1") != sig2          # mtime 變 → 簽名變
    ks.promote_staged("acct1", 1_800_000_000.0)
    sig3 = ks.key_files_signature("acct1")
    assert sig3[0] != sig1[0] and sig3[1] is None           # 正式檔換了 inode、預備檔消失


def test_promote_staged_swaps_and_retires_old_key(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    ks.import_agent_key("acct1", _PK)
    ks.stage_agent_key("acct1", _PK2)
    ks.promote_staged("acct1", 1_800_000_000.9)
    d = tmp_path / "acct1"
    assert ks.get_agent_signer("acct1").address == _ADDR2
    assert ks.get_staged_agent_signer("acct1") is None
    assert not (d / "agent.next.key").exists()
    retired = d / "agent.key.retired-1800000000"
    assert retired.exists()
    assert stat.S_IMODE(retired.stat().st_mode) == 0o600
    assert Account.from_key(retired.read_text().strip()).address == _ADDR
    assert stat.S_IMODE((d / "agent.key").stat().st_mode) == 0o600


def test_promote_staged_without_existing_agent_key(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    ks.stage_agent_key("acct1", _PK2)
    ks.promote_staged("acct1", 1_800_000_000.0)
    assert ks.get_agent_signer("acct1").address == _ADDR2
    assert not list((tmp_path / "acct1").glob("agent.key.retired-*"))


def test_promote_staged_missing_raises_keyerror(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    ks.import_agent_key("acct1", _PK)
    with pytest.raises(KeyError):
        ks.promote_staged("acct1", 1.0)
    assert ks.get_agent_signer("acct1").address == _ADDR     # 正式檔未動


def test_promote_staged_replace_failure_keeps_old_agent_key(tmp_path, monkeypatch):
    """D9：os.replace 失敗時 agent.key 仍是舊金鑰（任何時刻 agent.key 都存在）。"""
    ks = EnvFileKeyStore(tmp_path)
    ks.import_agent_key("acct1", _PK)
    ks.stage_agent_key("acct1", _PK2)

    def boom(*a, **k):
        raise OSError("replace failed")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        ks.promote_staged("acct1", 1_800_000_000.0)
    monkeypatch.undo()
    assert ks.get_agent_signer("acct1").address == _ADDR
    assert ks.get_staged_agent_signer("acct1").address == _ADDR2   # 預備檔仍在，可重試
    ks.promote_staged("acct1", 1_800_000_001.0)                     # 重試成功
    assert ks.get_agent_signer("acct1").address == _ADDR2


def test_promote_staged_link_failure_leaves_everything_untouched(tmp_path, monkeypatch):
    ks = EnvFileKeyStore(tmp_path)
    ks.import_agent_key("acct1", _PK)
    ks.stage_agent_key("acct1", _PK2)
    seen = []
    real_replace = os.replace

    def spy_replace(*a, **k):
        seen.append(a)
        return real_replace(*a, **k)

    def bad_link(*a, **k):
        raise OSError("link failed")

    monkeypatch.setattr(os, "link", bad_link)
    monkeypatch.setattr(os, "replace", spy_replace)
    with pytest.raises(OSError):
        ks.promote_staged("acct1", 1_800_000_000.0)
    assert seen == []                                        # link 失敗 → 不得進行 replace
    assert ks.get_agent_signer("acct1").address == _ADDR
    assert ks.get_staged_agent_signer("acct1").address == _ADDR2


def test_promote_staged_unsafe_staged_permissions_refused_before_any_change(tmp_path):
    ks = EnvFileKeyStore(tmp_path)
    ks.import_agent_key("acct1", _PK)
    ks.stage_agent_key("acct1", _PK2)
    os.chmod(tmp_path / "acct1" / "agent.next.key", 0o644)
    with pytest.raises(PermissionError):
        ks.promote_staged("acct1", 1_800_000_000.0)
    assert ks.get_agent_signer("acct1").address == _ADDR
    assert not list((tmp_path / "acct1").glob("agent.key.retired-*"))


def test_agent_key_exists_at_every_step_of_promote(tmp_path, monkeypatch):
    """每一個檔案系統呼叫之前，agent.key 都存在（D9：任何時刻 agent.key 都存在）。"""
    ks = EnvFileKeyStore(tmp_path)
    ks.import_agent_key("acct1", _PK)
    ks.stage_agent_key("acct1", _PK2)
    agent_key = tmp_path / "acct1" / "agent.key"
    checks = []
    real_link, real_replace = os.link, os.replace

    def spy_link(*a, **k):
        checks.append(("link", agent_key.exists()))
        return real_link(*a, **k)

    def spy_replace(*a, **k):
        checks.append(("replace", agent_key.exists()))
        r = real_replace(*a, **k)
        checks.append(("after_replace", agent_key.exists()))
        return r

    monkeypatch.setattr(os, "link", spy_link)
    monkeypatch.setattr(os, "replace", spy_replace)
    ks.promote_staged("acct1", 1_800_000_000.0)
    assert checks == [("link", True), ("replace", True), ("after_replace", True)]


# ── plan 2026-12-24 T10-fix2 G6（S-3）：寫入失敗不留空檔 ─────────────────────

def _failing_write(monkeypatch):
    def boom(fd, data):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(os, "write", boom)


def test_stage_write_failure_removes_empty_file_and_allows_retry(tmp_path, monkeypatch):
    ks = EnvFileKeyStore(tmp_path)
    with monkeypatch.context() as m:
        _failing_write(m)
        with pytest.raises(OSError):
            ks.stage_agent_key("acct1", _PK2)
    assert not (tmp_path / "acct1" / "agent.next.key").exists()
    ks.stage_agent_key("acct1", _PK2)                      # 之後可以成功
    assert ks.get_staged_agent_signer("acct1").address == _ADDR2


def test_import_write_failure_removes_empty_file(tmp_path, monkeypatch):
    ks = EnvFileKeyStore(tmp_path)
    with monkeypatch.context() as m:
        _failing_write(m)
        with pytest.raises(OSError):
            ks.import_agent_key("acct1", _PK)
    assert not (tmp_path / "acct1" / "agent.key").exists()
    ks.import_agent_key("acct1", _PK)
    assert ks.get_agent_signer("acct1").address == _ADDR


def test_stage_failed_open_deletes_nothing(tmp_path, monkeypatch):
    """`os.open` 自己失敗（檔案已存在）時，不得刪掉那個「不是本次建的」既有檔。"""
    ks = EnvFileKeyStore(tmp_path)
    ks.stage_agent_key("acct1", _PK2)
    with pytest.raises(FileExistsError):
        ks.stage_agent_key("acct1", _PK)
    assert (tmp_path / "acct1" / "agent.next.key").exists()
    assert ks.get_staged_agent_signer("acct1").address == _ADDR2


def test_stage_write_failure_exception_has_no_key_material(tmp_path, monkeypatch):
    ks = EnvFileKeyStore(tmp_path)
    with monkeypatch.context() as m:
        _failing_write(m)
        with pytest.raises(OSError) as ei:
            ks.stage_agent_key("acct1", _PK2)
    assert _PK2[2:] not in str(ei.value) and _PK2 not in repr(ei.value)
