"""agent_authz：extraAgents 的單一解析模組（引擎與 API 共用）。"""
import pytest

from spark.agent_authz import (
    AGENT_VALIDITY_MARGIN_MS, AGENT_VALIDITY_MS, ALERT_THRESHOLDS_DAYS, DAY_MS,
    RENEW_BUTTON_DAYS, AgentApproval, agent_name_with_expiry, approval_valid_until_ms,
    days_left, find_agent, parse_extra_agents,
)
from spark.exchange.fakes import FakeAdapter
from spark.exchange.hyperliquid import HyperliquidAdapter

_E2_ADDR = "0x8497c37334049b35166dba9d876c0efc6ae42a67"
# E2 的真實主網回應（plan §1）
_E2_RAW = [{"name": "Filet", "address": _E2_ADDR, "validUntil": 1813604030960}]


def test_constants():
    assert DAY_MS == 86_400_000
    assert AGENT_VALIDITY_MS == 180 * DAY_MS
    assert AGENT_VALIDITY_MARGIN_MS == 3_600_000
    assert ALERT_THRESHOLDS_DAYS == (14, 7, 3, 1)
    assert RENEW_BUTTON_DAYS == 30


def test_parse_real_e2_response():
    assert parse_extra_agents(_E2_RAW) == [
        AgentApproval(address=_E2_ADDR, name="Filet", valid_until_ms=1813604030960)]


def test_parse_lowercases_address():
    got = parse_extra_agents([{"name": "x", "address": "0xAB" + "cd" * 19, "validUntil": 5}])
    assert got[0].address == ("0xAB" + "cd" * 19).lower()


def test_parse_empty_list_is_empty():
    assert parse_extra_agents([]) == []


@pytest.mark.parametrize("raw", [None, {}, {"address": "0x1"}, "x", 5])
def test_parse_non_list_raises(raw):
    with pytest.raises(ValueError):
        parse_extra_agents(raw)


def test_parse_skips_entries_without_address():
    raw = [{"name": "a"}, {"name": "b", "address": ""}, {"name": "c", "address": "0xAA"}]
    assert [a.name for a in parse_extra_agents(raw)] == ["c"]


def test_parse_valid_until_non_int_is_none():
    raw = [
        {"address": "0x01", "validUntil": "123"},
        {"address": "0x02", "validUntil": 1.5},
        {"address": "0x03", "validUntil": True},
        {"address": "0x04", "validUntil": None},
        {"address": "0x05"},
        {"address": "0x06", "validUntil": 7},
    ]
    assert [a.valid_until_ms for a in parse_extra_agents(raw)] == [
        None, None, None, None, None, 7]


def test_parse_missing_name_is_empty_string():
    assert parse_extra_agents([{"address": "0x01"}])[0].name == ""


def test_find_agent_case_insensitive_both_sides():
    agents = parse_extra_agents(_E2_RAW)
    assert find_agent(agents, _E2_ADDR.upper().replace("0X", "0x")) == agents[0]
    assert find_agent(agents, _E2_ADDR) == agents[0]
    assert find_agent(agents, "0x" + "00" * 20) is None
    assert find_agent([], _E2_ADDR) is None


def test_approval_valid_until_ms_anchor():
    assert approval_valid_until_ms(0) == 180 * DAY_MS - 3_600_000
    now = 1_800_000_000_000
    assert approval_valid_until_ms(now) == now + 180 * DAY_MS - 3_600_000


def test_agent_name_with_expiry():
    assert agent_name_with_expiry("filet", 1813604030960) == "filet valid_until 1813604030960"


def test_days_left_boundaries():
    now = 1_000_000
    assert days_left(now + 3 * DAY_MS, now) == 3          # 剛好整數天
    assert days_left(now + 3 * DAY_MS - 1, now) == 2      # 差 1ms → floor
    assert days_left(now + 1, now) == 0
    assert days_left(now, now) == 0
    assert days_left(now - 1, now) == -1                  # 已過期回負數
    assert days_left(now - DAY_MS, now) == -1
    assert days_left(now - DAY_MS - 1, now) == -2


# --- 讀取端 ---

class _PostInfo:
    """HyperliquidAdapter 的 Info 替身：只有 post()。"""
    def __init__(self, resp):
        self.resp = resp
        self.calls = []

    def post(self, path, body):
        self.calls.append((path, body))
        return self.resp


def test_hyperliquid_adapter_query_agents_and_addresses():
    info = _PostInfo(_E2_RAW)
    ad = HyperliquidAdapter("testnet", info=info)
    assert ad.query_agents("0xuser") == parse_extra_agents(_E2_RAW)
    assert ad.query_agent_addresses("0xuser") == [_E2_ADDR]
    assert info.calls[0] == ("/info", {"type": "extraAgents", "user": "0xuser"})


def test_hyperliquid_adapter_malformed_response_raises_not_empty():
    ad = HyperliquidAdapter("testnet", info=_PostInfo(None))
    with pytest.raises(ValueError):
        ad.query_agents("0xuser")
    with pytest.raises(ValueError):
        ad.query_agent_addresses("0xuser")


def test_fake_adapter_query_agents():
    fake = FakeAdapter(extra_agents=["0xABCD"],
                       extra_agent_names={"0xabcd": "Filet"},
                       extra_agent_valid_until_ms={"0xabcd": 99})
    assert fake.query_agents("u") == [
        AgentApproval(address="0xabcd", name="Filet", valid_until_ms=99)]
    assert fake.query_agent_addresses("u") == ["0xabcd"]
    # 未設定 → 預設 name "" / valid_until None
    plain = FakeAdapter(extra_agents=["0x01"])
    assert plain.query_agents("u") == [AgentApproval("0x01", "", None)]


def test_hl_gateway_agents_and_addresses_share_parser():
    from spark.publicapi.hl import HLGateway

    def post(url, body):
        assert url == "https://x/info" and body["type"] == "extraAgents"
        return _E2_RAW

    gw = HLGateway("https://x", post_fn=post, sleep_fn=lambda s: None)
    assert gw.agents("0xuser") == parse_extra_agents(_E2_RAW)
    assert gw.agent_addresses("0xuser") == [_E2_ADDR]


def test_hl_gateway_malformed_response_raises_not_empty():
    from spark.publicapi.hl import HLGateway
    gw = HLGateway("https://x", post_fn=lambda url, body: {"oops": 1},
                   sleep_fn=lambda s: None)
    with pytest.raises(ValueError):
        gw.agents("0xuser")
