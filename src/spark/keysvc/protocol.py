"""src/spark/keysvc/protocol.py
key-service 的 socket 協定：newline 結尾的 JSON。五個操作：generate（寫）、
address（唯讀，desync 自癒用，設計定案 12）、stage／staged_address／promote（預備金鑰與
轉正，plan 2026-12-24 T3）。op 字串與請求型別由 _OP_BY_TYPE 單一對照表決定。
私鑰絕不出現在任何訊息——回應只帶 agent 地址或錯誤。"""
import json
from dataclasses import dataclass


@dataclass(frozen=True)
class GenerateRequest:
    account_id: str


@dataclass(frozen=True)
class AddressRequest:
    account_id: str


@dataclass(frozen=True)
class StageRequest:
    account_id: str


@dataclass(frozen=True)
class StagedAddressRequest:
    account_id: str


@dataclass(frozen=True)
class PromoteRequest:
    account_id: str


Request = (GenerateRequest | AddressRequest | StageRequest | StagedAddressRequest
           | PromoteRequest)

_OP_BY_TYPE: dict[type, str] = {
    GenerateRequest: "generate",
    AddressRequest: "address",
    StageRequest: "stage",
    StagedAddressRequest: "staged_address",
    PromoteRequest: "promote",
}
_TYPE_BY_OP: dict[str, type] = {op: t for t, op in _OP_BY_TYPE.items()}


@dataclass(frozen=True)
class Response:
    ok: bool
    agent_address: str | None = None
    error: str | None = None
    code: str | None = None  # 結構化錯誤碼："exists"|"invalid"|"missing"|"internal"；成功 None


def encode_request(req: Request) -> bytes:
    op = _OP_BY_TYPE.get(type(req))
    if op is None:
        raise ValueError(f"unsupported request type: {type(req).__name__}")
    return (json.dumps({"op": op, "account_id": req.account_id}) + "\n").encode()


def decode_request(line: bytes) -> Request:
    d = json.loads(line.decode())
    if not isinstance(d, dict):
        raise ValueError("request must be a JSON object")
    acct = d.get("account_id")
    if not acct:
        raise ValueError("missing account_id")
    op = d.get("op")
    cls = _TYPE_BY_OP.get(op) if isinstance(op, str) else None
    if cls is None:
        raise ValueError(f"unsupported op: {op!r}")
    return cls(account_id=acct)


def encode_response(resp: Response) -> bytes:
    body = {"ok": resp.ok}
    if resp.agent_address is not None:
        body["agent_address"] = resp.agent_address
    if resp.error is not None:
        body["error"] = resp.error
    if resp.code is not None:
        body["code"] = resp.code
    return (json.dumps(body) + "\n").encode()


def decode_response(line: bytes) -> Response:
    d = json.loads(line.decode())
    return Response(ok=bool(d.get("ok")), agent_address=d.get("agent_address"),
                     error=d.get("error"), code=d.get("code"))
