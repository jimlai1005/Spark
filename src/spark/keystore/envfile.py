"""src/spark/keystore/envfile.py
檔案後端 keystore：引擎專用。只讀 agent key；get_main_signer 一律拒絕
（非託管不變量結構化——引擎進程物理上不持有主錢包鑰匙）。"""
import os
import stat
from pathlib import Path
from eth_account import Account
from spark.filet.followers import validate_account_id
from spark.keystore.base import KeyStore


class EnvFileKeyStore(KeyStore):
    """agent key 存 <root>/<account_id>/agent.key（純 hex、權限 600）。
    get_agent_signer 讀檔前硬檢查權限。get_main_signer 一律 raise。
    私鑰不進 log/repr/例外（例外只提路徑）。

    預備金鑰（plan 2026-12-24 T3）：續簽時先生成、等客戶簽完才生效的新代理，存
    <root>/<account_id>/agent.next.key（權限規則與 agent.key 相同）。轉正＝預備檔取代正式檔，
    全程 agent.key 永遠存在（D9）。"""

    def __init__(self, root: str | Path):
        self._root = Path(root)

    def _agent_path(self, account_id: str) -> Path:
        return self._root / account_id / "agent.key"

    def _staged_path(self, account_id: str) -> Path:
        return self._root / account_id / "agent.next.key"

    def get_main_signer(self, account_id: str):
        raise PermissionError(
            "engine keystore holds no main keys (non-custodial invariant); "
            "main-key signing belongs to the onboarding backend only")

    def get_agent_signer(self, account_id: str):
        validate_account_id(account_id)  # 縱深防禦：建路徑前先鎖字元集（M2 Task 10）
        path = self._agent_path(account_id)
        if not path.exists():
            raise KeyError(f"no agent key for account {account_id} at {path}")
        self._check_perms(path)
        return Account.from_key(path.read_text().strip())

    @staticmethod
    def _check_perms(path: Path) -> None:
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise PermissionError(
                f"agent key {path} has unsafe permissions {oct(mode)}; expected 0o600")

    def _write_new_key(self, account_id: str, path_of, private_key: str) -> None:
        d = self._root / account_id
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        path = path_of(account_id)
        # `os.open` 自己失敗（含 FileExistsError）時什麼都不刪：那個檔不是本次建的。
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            try:
                os.write(fd, private_key.strip().encode())
            finally:
                os.close(fd)
        except BaseException:
            # S-3：O_EXCL 保證這個檔是本次剛建出來的；寫入中途失敗（磁碟滿、I/O 錯誤）
            # 若留著空檔，之後 stage／續簽一律 EEXIST 或讀出空金鑰而 502，要人工刪檔。
            # 刪檔失敗不蓋掉原本的例外。
            try:
                os.unlink(path)
            except OSError:
                pass
            raise
        os.chmod(path, 0o600)

    def import_agent_key(self, account_id: str, private_key: str) -> None:
        """寫入 agent key（供 onboarding 後端，Phase C 用）。父目錄 700、檔案 600。
        O_EXCL：存在即 FileExistsError，絕不覆寫（結構性保證，非 TOCTOU）。"""
        validate_account_id(account_id)  # 縱深防禦：建路徑前先鎖字元集（M2 Task 10）
        self._write_new_key(account_id, self._agent_path, private_key)

    # ── 預備金鑰／轉正（plan 2026-12-24 T3）──────────────────────────────

    def stage_agent_key(self, account_id: str, private_key: str) -> None:
        """寫入預備金鑰 agent.next.key。O_EXCL：已存在即 FileExistsError，絕不覆寫。"""
        validate_account_id(account_id)
        self._write_new_key(account_id, self._staged_path, private_key)

    def get_staged_agent_signer(self, account_id: str):
        """預備金鑰的 signer；無檔回 None；權限不安全 raise PermissionError（同 agent.key）。"""
        validate_account_id(account_id)
        path = self._staged_path(account_id)
        if not path.exists():
            return None
        self._check_perms(path)
        return Account.from_key(path.read_text().strip())

    def touch_staged(self, account_id: str) -> None:
        """把預備檔 mtime 設為現在（讓引擎進入快速輪詢視窗）。無預備檔 raise KeyError。"""
        validate_account_id(account_id)
        path = self._staged_path(account_id)
        try:
            os.utime(path)
        except FileNotFoundError:
            raise KeyError(f"no staged agent key for account {account_id} at {path}") from None

    def promote_staged(self, account_id: str, now_s: float) -> None:
        """轉正：預備檔→正式檔。順序是規格的一部分（D9）：先把舊 agent.key 硬連結成
        agent.key.retired-<epoch>，再 os.replace(預備檔, agent.key)——全程 agent.key 存在。
        任何一步失敗都往外拋，且此時 agent.key 仍是舊檔。無預備檔 raise KeyError；
        預備檔權限不安全 raise PermissionError（轉正前先查，避免把不安全的檔變成正式檔）。"""
        validate_account_id(account_id)
        staged = self._staged_path(account_id)
        if not staged.exists():
            raise KeyError(f"no staged agent key for account {account_id} at {staged}")
        self._check_perms(staged)
        active = self._agent_path(account_id)
        if active.exists():
            retired = active.with_name(f"agent.key.retired-{int(now_s)}")
            try:
                os.link(active, retired)
            except FileExistsError:
                # 同一秒內重試：只在它就是同一個 inode（上次已連好）時視為已完成
                if not os.path.samefile(active, retired):
                    raise
        os.replace(staged, active)

    def key_files_signature(self, account_id: str) -> tuple:
        """((ino, mtime_ns)|None, (ino, mtime_ns)|None)：依序為 agent.key、agent.next.key。
        引擎用它偵測金鑰檔變動（D10）。只 stat，不讀內容。"""
        validate_account_id(account_id)

        def sig(path: Path):
            try:
                st = path.stat()
            except FileNotFoundError:
                return None
            return (st.st_ino, st.st_mtime_ns)

        return (sig(self._agent_path(account_id)), sig(self._staged_path(account_id)))

    def staged_mtime_s(self, account_id: str) -> float | None:
        validate_account_id(account_id)
        try:
            return self._staged_path(account_id).stat().st_mtime
        except FileNotFoundError:
            return None
