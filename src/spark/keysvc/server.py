"""src/spark/keysvc/server.py
key-service 的核心處理。generate：生成 agent keypair、寫入 keystore、只回地址。
stage／staged_address／promote：預備金鑰與轉正（plan 2026-12-24 T3），同樣只回地址。
私鑰絕不進回應/log。serve_forever：unix socket accept 迴圈，連線先過 SO_PEERCRED 授權。"""
import logging
import os
import socket
import time
from collections.abc import Callable
from pathlib import Path

from eth_account import Account

from spark.filet.followers import validate_account_id
from spark.keystore.envfile import EnvFileKeyStore
from spark.keysvc.protocol import (AddressRequest, GenerateRequest, PromoteRequest,
                                   Response, StageRequest, StagedAddressRequest,
                                   decode_request, encode_response)

logger = logging.getLogger(__name__)


def handle_generate(req: GenerateRequest, ks: EnvFileKeyStore) -> Response:
    """生成 agent keypair → 寫 keystore（O_EXCL）→ 回地址。任何失敗回 Response(ok=False)，
    私鑰絕不進回應/log/例外訊息。"""
    try:
        acct = Account.create()  # os.urandom 亂數；私鑰只存在此區域變數
        ks.import_agent_key(req.account_id, acct.key.hex())  # O_EXCL：存在即 FileExistsError
    except FileExistsError:
        return Response(ok=False, error=f"account {req.account_id} 已有 agent key，不重生",
                        code="exists")
    except ValueError as e:  # validate_account_id 等——e 不含私鑰
        return Response(ok=False, error=str(e), code="invalid")
    except Exception:  # noqa: BLE001 — 不外洩細節（可能含路徑，不含私鑰）
        logger.exception("keysvc generate 失敗 account=%s", req.account_id)  # 不 log 私鑰
        return Response(ok=False, error="internal error", code="internal")
    return Response(ok=True, agent_address=acct.address)


def handle_address(req: AddressRequest, ks: EnvFileKeyStore) -> Response:
    """唯讀：回既有 agent 的地址（desync 自癒用，設計定案 12）。
    私鑰只在 signer 區域變數——不進回應、不進 log（紅線同 generate）。"""
    try:
        validate_account_id(req.account_id)
        signer = ks.get_agent_signer(req.account_id)
    except ValueError as e:
        return Response(ok=False, error=str(e), code="invalid")
    except KeyError:
        # EnvFileKeyStore.get_agent_signer 對缺檔 raise KeyError（非 FileNotFoundError）。
        return Response(ok=False, error=f"account {req.account_id} 無 agent key",
                        code="missing")
    except Exception:  # noqa: BLE001 — 不外洩細節（可能含路徑，不含私鑰）
        logger.exception("keysvc address 失敗 account=%s", req.account_id)
        return Response(ok=False, error="internal error", code="internal")
    return Response(ok=True, agent_address=signer.address)


def handle_stage(req: StageRequest, ks: EnvFileKeyStore) -> Response:
    """備好預備金鑰：無預備檔 → 生成並寫入（O_EXCL）；已有 → 只 touch（絕不重生）。
    只回預備位址；私鑰只存在區域變數，不進回應/log/例外訊息。"""
    try:
        validate_account_id(req.account_id)
        if ks.get_staged_agent_signer(req.account_id) is not None:
            ks.touch_staged(req.account_id)  # 已有預備檔：只更新 mtime，絕不重生
        if ks.get_staged_agent_signer(req.account_id) is None:
            acct = Account.create()  # os.urandom 亂數；私鑰只存在此區域變數
            try:
                ks.stage_agent_key(req.account_id, acct.key.hex())
            except FileExistsError:
                # 併發：別人剛建好——放棄自己這把，改用既有的（不覆寫）
                ks.touch_staged(req.account_id)
        signer = ks.get_staged_agent_signer(req.account_id)
        if signer is None:
            raise RuntimeError("staged key vanished after stage")
    except ValueError as e:  # validate_account_id 等——e 不含私鑰
        return Response(ok=False, error=str(e), code="invalid")
    except Exception:  # noqa: BLE001 — 不外洩細節（可能含路徑，不含私鑰）
        logger.exception("keysvc stage 失敗 account=%s", req.account_id)
        return Response(ok=False, error="internal error", code="internal")
    return Response(ok=True, agent_address=signer.address)


def handle_staged_address(req: StagedAddressRequest, ks: EnvFileKeyStore) -> Response:
    """唯讀：回預備金鑰地址；無預備檔回 code="missing"。"""
    try:
        validate_account_id(req.account_id)
        signer = ks.get_staged_agent_signer(req.account_id)
    except ValueError as e:
        return Response(ok=False, error=str(e), code="invalid")
    except Exception:  # noqa: BLE001
        logger.exception("keysvc staged_address 失敗 account=%s", req.account_id)
        return Response(ok=False, error="internal error", code="internal")
    if signer is None:
        return Response(ok=False, error=f"account {req.account_id} 無預備 agent key",
                        code="missing")
    return Response(ok=True, agent_address=signer.address)


def handle_promote(req: PromoteRequest, ks: EnvFileKeyStore,
                   now_s: Callable[[], float] = time.time) -> Response:
    """轉正：預備→正式（舊正式檔先硬連結成 agent.key.retired-<epoch>，全程 agent.key 存在）。
    成功回轉正後的正式位址。"""
    try:
        validate_account_id(req.account_id)
        ks.promote_staged(req.account_id, now_s())
        signer = ks.get_agent_signer(req.account_id)
    except ValueError as e:
        return Response(ok=False, error=str(e), code="invalid")
    except KeyError:
        return Response(ok=False, error=f"account {req.account_id} 無預備 agent key",
                        code="missing")
    except Exception:  # noqa: BLE001
        logger.exception("keysvc promote 失敗 account=%s", req.account_id)
        return Response(ok=False, error="internal error", code="internal")
    return Response(ok=True, agent_address=signer.address)


# 分派表：請求型別 → handler。未登記的型別一律回錯誤，不設預設分支（過去「不是 generate
# 就當 address」的 else 會把任何新 op 靜默當成唯讀查詢）。
_HANDLERS: dict[type, Callable[..., Response]] = {
    GenerateRequest: handle_generate,
    AddressRequest: handle_address,
    StageRequest: handle_stage,
    StagedAddressRequest: handle_staged_address,
    PromoteRequest: handle_promote,
}


def dispatch(req: object, ks: EnvFileKeyStore) -> Response:
    handler = _HANDLERS.get(type(req))
    if handler is None:
        return Response(ok=False, error="unsupported request", code="invalid")
    return handler(req, ks)


def serve_forever(sock_path: str, ks: EnvFileKeyStore,
                  authorize_peer: Callable[[socket.socket], bool],
                  stop=None) -> None:
    """監聽 unix socket；每個連線：授權 → 讀一個 request → 處理 → 回一個 response → 關。
    未授權連線直接關閉不處理。stop（threading.Event）供測試/優雅停止。"""
    p = Path(sock_path)
    if p.exists():
        p.unlink()
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    os.chmod(sock_path, 0o660)
    srv.listen(8)
    srv.settimeout(0.5)
    try:
        while stop is None or not stop.is_set():
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            # last-resort 連線層守衛：單一連線的任何失敗（含 client 提前斷線導致
            # readline/sendall 拋 BrokenPipeError/ConnectionResetError）只丟棄該連線，
            # 絕不逃出 while 迴圈害整個金鑰服務停擺（工程原則 3：大聲不吞、迴圈續命）。
            try:
                with conn:
                    if not authorize_peer(conn):
                        logger.warning("keysvc 拒絕未授權連線")
                        continue
                    line = conn.makefile("rb").readline()
                    try:
                        req = decode_request(line)
                        resp = dispatch(req, ks)
                    except ValueError as e:
                        resp = Response(ok=False, error=str(e))
                    except Exception:
                        logger.exception("keysvc 處理連線失敗")
                        resp = Response(ok=False, error="bad request")
                    conn.sendall(encode_response(resp))
            except Exception:  # 靜態訊息，不帶 line/req/私鑰
                logger.exception("keysvc 連線層失敗，丟棄此連線")
                continue
    finally:
        srv.close()
        if p.exists():
            p.unlink()
