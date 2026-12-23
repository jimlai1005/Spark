"""tests/test_keysvc_protocol.py"""
import pytest
from spark.keysvc.protocol import (
    encode_request, decode_request, encode_response, decode_response,
    GenerateRequest, Response, AddressRequest)


def test_request_roundtrip():
    line = encode_request(GenerateRequest(account_id="alice"))
    assert line.endswith(b"\n")
    req = decode_request(line)
    assert req.account_id == "alice"


def test_response_ok_roundtrip():
    line = encode_response(Response(ok=True, agent_address="0x" + "a" * 40))
    resp = decode_response(line)
    assert resp.ok and resp.agent_address == "0x" + "a" * 40 and resp.error is None


def test_response_err_roundtrip():
    resp = decode_response(encode_response(Response(ok=False, error="boom")))
    assert resp.ok is False and resp.error == "boom" and resp.agent_address is None


def test_decode_bad_op_rejected():
    import json
    with pytest.raises(ValueError):
        decode_request((json.dumps({"op": "read", "account_id": "x"}) + "\n").encode())


def test_decode_missing_account_rejected():
    import json
    with pytest.raises(ValueError):
        decode_request((json.dumps({"op": "generate"}) + "\n").encode())


def test_decode_non_object_rejected():
    with pytest.raises(ValueError):
        decode_request(b"[1, 2, 3]\n")


def test_address_request_roundtrip():
    line = encode_request(AddressRequest(account_id="alice"))
    assert line.endswith(b"\n")
    req = decode_request(line)
    assert isinstance(req, AddressRequest) and req.account_id == "alice"


def test_generate_request_type_preserved():
    req = decode_request(encode_request(GenerateRequest(account_id="alice")))
    assert isinstance(req, GenerateRequest)


def test_response_code_roundtrip():
    resp = decode_response(encode_response(Response(ok=False, error="x", code="exists")))
    assert resp.ok is False and resp.error == "x" and resp.code == "exists"


def test_response_code_absent_is_none():
    resp = decode_response(encode_response(Response(ok=True, agent_address="0x" + "a" * 40)))
    assert resp.code is None


# ── plan 2026-12-24 T3：stage／staged_address／promote ─────────────────────────

def test_new_ops_roundtrip_and_types_preserved():
    from spark.keysvc.protocol import PromoteRequest, StageRequest, StagedAddressRequest
    for cls, op in ((StageRequest, "stage"), (StagedAddressRequest, "staged_address"),
                    (PromoteRequest, "promote")):
        line = encode_request(cls(account_id="alice"))
        import json
        assert json.loads(line) == {"op": op, "account_id": "alice"}
        req = decode_request(line)
        assert type(req) is cls and req.account_id == "alice"


def test_all_five_ops_decode_to_distinct_types():
    import json
    from spark.keysvc.protocol import PromoteRequest, StageRequest, StagedAddressRequest
    expect = {"generate": GenerateRequest, "address": AddressRequest,
              "stage": StageRequest, "staged_address": StagedAddressRequest,
              "promote": PromoteRequest}
    for op, cls in expect.items():
        req = decode_request((json.dumps({"op": op, "account_id": "a"}) + "\n").encode())
        assert type(req) is cls


def test_decode_unknown_op_raises_valueerror():
    import json
    for op in ("PROMOTE", "stage ", "delete", "", None):
        with pytest.raises(ValueError):
            decode_request((json.dumps({"op": op, "account_id": "a"}) + "\n").encode())


def test_encode_unknown_request_type_raises_valueerror():
    with pytest.raises(ValueError):
        encode_request(object())  # type: ignore[arg-type]
