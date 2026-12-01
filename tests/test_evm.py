import json

import httpx
import pytest

import multicall
from portfolio.chains import abi
from portfolio.chains.base import Cursor, Target
from portfolio.chains.evm import AGGREGATE_BATCH, MULTICALL3, EvmAdapter
from portfolio.config import TokenCfg
from portfolio.models import Direction
from portfolio.retry import Unavailable

ME = "0xd8da6bf26964af9d7eed9e03e53415d37aa96045"
THEM = "0x1111111111111111111111111111111111111111"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
SCAM = "0x9999999999999999999999999999999999999999"
ZERO = "0x0000000000000000000000000000000000000000"

TOKENS = {"ethereum": [TokenCfg(chain="ethereum", contract=USDC, symbol="USDC",
                                decimals=6, coingecko_id="usd-coin")]}


def target(chains=("ethereum",), watch=("native", "tokens")):
    return Target(address=ME, label="main", watch=frozenset(watch), chains=tuple(chains))


def adapter(answers, tokens=TOKENS):
    """answers: method -> result, or method -> list of results consumed in order."""
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        batch = json.loads(request.content)
        requests.append([c["method"] for c in batch])
        out = []
        for call in batch:
            got = answers[call["method"]]
            if isinstance(got, list):
                got = got.pop(0)
            out.append({"jsonrpc": "2.0", "id": call["id"], "result": got})
        return httpx.Response(200, json=out)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return EvmAdapter("key", tokens, client=client,
                      url_template="http://{net}/{key}"), requests


def call_adapter(table, aggregate=True):
    """An adapter whose eth_calls are answered from a (to, calldata) table.

    `aggregate=False` makes the aggregator answer garbage, which is how a
    network without Multicall3 behaves - the point being that the calls still
    get answered.
    """
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        batch = json.loads(request.content)
        seen = []
        out = []
        for call in batch:
            params = call["params"][0]
            to, data = params["to"].lower(), params["data"]
            if to == MULTICALL3:
                seen.append(("aggregate", len(multicall.subcalls(data))))
                result = (multicall.answer(table, data) if aggregate
                          else "0xdeadbeef")
                out.append({"jsonrpc": "2.0", "id": call["id"], "result": result})
                continue
            seen.append((to, data, params.get("from")))
            got = table.get((to, data))
            if got is None:
                out.append({"jsonrpc": "2.0", "id": call["id"],
                            "error": {"code": 3, "message": "execution reverted"}})
            else:
                out.append({"jsonrpc": "2.0", "id": call["id"], "result": got})
        requests.append(seen)
        return httpx.Response(200, json=out)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return EvmAdapter("key", TOKENS, client=client,
                      url_template="http://{net}/{key}"), requests


A, B, C = THEM, USDC, SCAM
TABLE = {(A, "0x01"): "0x" + "11" * 32,
         (B, "0x02"): "0x" + "22" * 32,
         (C, "0x03"): "0x" + "33" * 32}


async def test_a_batch_of_calls_becomes_one_call_through_the_aggregator():
    """35 positions and 20 pools used to be 55 eth_calls, six round trips and
    five seconds of deliberate pacing, all of it inside one tick. Through
    Multicall3 it is one call, which the provider bills as one and the rate
    limit never sees."""
    a, requests = call_adapter(TABLE)
    got = await a.eth_call_many("ethereum", [(A, "0x01"), (B, "0x02"), (C, "0x03")])

    assert got == ["0x" + "11" * 32, "0x" + "22" * 32, "0x" + "33" * 32]
    assert requests == [[("aggregate", 3)]], "one request carrying all three"


async def test_a_reverting_call_inside_the_aggregate_answers_None():
    """What eth_call_many has always promised: answers line up with the calls
    and a revert is None. aggregate3 carries allowFailure per call, which is
    the only variant that can keep that promise - the others abandon the batch
    or refuse every failure."""
    a, _ = call_adapter(TABLE)
    got = await a.eth_call_many("ethereum", [(A, "0x01"), (B, "0xdead"), (C, "0x03")])
    assert got == ["0x" + "11" * 32, None, "0x" + "33" * 32]


async def test_a_call_that_needs_a_sender_is_never_aggregated():
    """Through Multicall3 the sender is Multicall3. Uniswap's position manager
    only tells the owner what collect() would pay, so aggregating that call
    would answer zero fees - plausibly, and forever."""
    a, requests = call_adapter(TABLE)
    await a.eth_call_many("ethereum", [(A, "0x01"), (B, "0x02")], sender=ME)

    assert requests == [[(A, "0x01", ME), (B, "0x02", ME)]]


async def test_an_aggregator_that_cannot_answer_falls_back_to_plain_calls():
    """A list of Nones would read as every position having closed: alerts,
    deleted rows, terminal zeros in the history. So an answer that is not the
    shape aggregate3 returns is not data - the calls are asked again plainly."""
    a, requests = call_adapter(TABLE, aggregate=False)
    got = await a.eth_call_many("ethereum", [(A, "0x01"), (B, "0x02")])

    assert got == ["0x" + "11" * 32, "0x" + "22" * 32]
    assert requests == [[("aggregate", 2)], [(A, "0x01", None), (B, "0x02", None)]]


async def test_one_call_is_not_worth_aggregating():
    """The wrapper costs a payload and a decode; below two calls it buys
    nothing, and balanceOf on an empty market is exactly that case."""
    a, requests = call_adapter(TABLE)
    assert await a.eth_call_many("ethereum", [(A, "0x01")]) == ["0x" + "11" * 32]
    assert requests == [[(A, "0x01", None)]]


async def test_more_calls_than_fit_one_aggregate_are_split():
    """Every subcall shares the outer call's gas, so the payload is bounded -
    but by a batch size here rather than by the compute limit the plain path
    is paced against."""
    table = {(A, f"0x{i:02x}"): "0x" + f"{i:064x}" for i in range(1, 71)}
    a, requests = call_adapter(table)
    got = await a.eth_call_many("ethereum", list(table))

    assert got == list(table.values())
    assert [r[0] for r in requests] == [("aggregate", AGGREGATE_BATCH),
                                        ("aggregate", 70 - AGGREGATE_BATCH)]


def test_the_aggregate_payload_is_encoded_the_way_the_abi_says():
    """Hand-built, because the struct carries bytes and is therefore dynamic:
    the array is a count plus one offset per element, and those offsets are
    relative to the word after the count rather than to the payload. Getting
    that wrong still produces a plausible payload - it just dispatches the
    wrong calldata."""
    word = lambda n: f"{n:064x}"                                   # noqa: E731
    payload = abi.encode_aggregate3([(A, "0xaabbccdd"), (B, "0x11")])

    assert payload == (
        abi.selector(abi.AGGREGATE3)
        + word(0x20)                    # where the array starts
        + word(2)                       # two calls
        + word(0x40) + word(0xe0)       # each element, from after the count
        + word(int(A, 16)) + word(1) + word(0x60)
        + word(4) + "aabbccdd" + "00" * 28
        + word(int(B, 16)) + word(1) + word(0x60)
        + word(1) + "11" + "00" * 31)


def transfer_doc(uid, category, value_hex, from_=THEM, to=ME, contract=None, block="0x64"):
    return {"uniqueId": uid, "hash": uid.split(":")[0], "category": category,
            "from": from_, "to": to, "blockNum": block,
            "rawContract": {"value": value_hex, "address": contract, "decimal": "0x6"},
            "metadata": {"blockTimestamp": "2026-01-01T00:00:00.000Z"}}


BALANCES = {"eth_blockNumber": "0x100", "eth_getBalance": "0xde0b6b3a7640000",  # 1 ETH
            "alchemy_getTokenBalances": {"tokenBalances": [
                {"contractAddress": USDC, "tokenBalance": hex(1_000_000)}]}}


async def test_probe_is_a_single_round_trip():
    """Three questions batched into one HTTP request keeps quiet ticks cheap."""
    a, requests = adapter(dict(BALANCES))
    p = await a.probe(target(), "ethereum", Cursor())
    assert len(requests) == 1
    assert requests[0] == ["eth_blockNumber", "eth_getBalance", "alchemy_getTokenBalances"]
    assert p.changed is True


async def test_probe_notices_a_token_move_with_the_native_balance_unchanged():
    """Watching only ETH would miss a USDC transfer completely."""
    a, _ = adapter(dict(BALANCES))
    before = await a.probe(target(), "ethereum", Cursor())

    moved = dict(BALANCES)
    moved["alchemy_getTokenBalances"] = {"tokenBalances": [
        {"contractAddress": USDC, "tokenBalance": hex(2_000_000)}]}
    a2, _ = adapter(moved)
    after = await a2.probe(target(), "ethereum", Cursor(last_marker=before.marker))
    assert after.changed is True


async def test_probe_unchanged_when_nothing_moved():
    a, _ = adapter(dict(BALANCES))
    first = await a.probe(target(), "ethereum", Cursor())
    a2, _ = adapter(dict(BALANCES))
    second = await a2.probe(target(), "ethereum", Cursor(last_marker=first.marker))
    assert second.changed is False


async def test_first_sight_records_balances_without_replaying_history():
    a, requests = adapter(dict(BALANCES))
    probe = await a.probe(target(), "ethereum", Cursor())
    state = await a.fetch(target(), "ethereum", Cursor(), probe)
    assert state.transfers == []
    assert state.cursor.last_block == 0x100
    assert {b.symbol for b in state.balances} == {"ETH", "USDC"}
    assert len(requests) == 1, "baseline must not ask for transfers"


async def test_native_balance_is_marked_fee_bearing():
    """Gas drift on ETH must be absorbed, not reported as a missing transfer."""
    a, _ = adapter(dict(BALANCES))
    probe = await a.probe(target(), "ethereum", Cursor())
    state = await a.fetch(target(), "ethereum", Cursor(), probe)
    native = [b for b in state.balances if b.asset_key == "ethereum:native"][0]
    usdc = [b for b in state.balances if b.symbol == "USDC"][0]
    assert native.fee_bearing is True
    assert usdc.fee_bearing is False


async def test_scam_token_airdrop_is_ignored():
    """The whitelist is the anti-spam mechanism; nothing outside it is tracked."""
    answers = dict(BALANCES)
    answers["alchemy_getAssetTransfers"] = [
        {"transfers": [transfer_doc("0xa:log:1", "erc20", hex(500_000), contract=USDC),
                       transfer_doc("0xb:log:2", "erc20", hex(10**24), contract=SCAM)]},
        {"transfers": []}]
    a, _ = adapter(answers)
    probe = await a.probe(target(), "ethereum", Cursor())
    state = await a.fetch(target(), "ethereum",
                          Cursor(last_block=0x50, last_marker="old"), probe)
    assert [t.symbol for t in state.transfers] == ["USDC"]
    assert state.transfers[0].amount_raw == 500_000


async def test_amount_comes_from_the_exact_integer_not_the_float():
    """Alchemy's "value" field is a float and loses wei on large amounts."""
    big = 123456789012345678901  # > 2**53, unrepresentable as a float
    answers = dict(BALANCES)
    doc = transfer_doc("0xc:external", "external", hex(big), contract=None)
    doc["value"] = 123.45678901234568          # the lossy sibling field
    answers["alchemy_getAssetTransfers"] = [{"transfers": [doc]}, {"transfers": []}]
    a, _ = adapter(answers)
    probe = await a.probe(target(), "ethereum", Cursor())
    state = await a.fetch(target(), "ethereum",
                          Cursor(last_block=0x50, last_marker="old"), probe)
    assert state.transfers[0].amount_raw == big


async def test_two_movements_in_one_transaction_both_survive():
    """A swap emits several transfers under one hash; uid keeps them distinct."""
    answers = dict(BALANCES)
    answers["alchemy_getAssetTransfers"] = [
        {"transfers": [transfer_doc("0xsame:log:1", "erc20", hex(1000), contract=USDC),
                       transfer_doc("0xsame:log:2", "erc20", hex(2000), contract=USDC)]},
        {"transfers": []}]
    a, _ = adapter(answers)
    probe = await a.probe(target(), "ethereum", Cursor())
    state = await a.fetch(target(), "ethereum",
                          Cursor(last_block=0x50, last_marker="old"), probe)
    assert len(state.transfers) == 2
    assert len({t.uid for t in state.transfers}) == 2
    assert {t.tx_hash for t in state.transfers} == {"0xsame"}


async def test_outgoing_direction_and_counterparty():
    answers = dict(BALANCES)
    answers["alchemy_getAssetTransfers"] = [
        {"transfers": []},
        {"transfers": [transfer_doc("0xd:external", "external", hex(10**18),
                                    from_=ME, to=THEM)]}]
    a, _ = adapter(answers)
    probe = await a.probe(target(), "ethereum", Cursor())
    state = await a.fetch(target(), "ethereum",
                          Cursor(last_block=0x50, last_marker="old"), probe)
    t = state.transfers[0]
    assert (t.direction, t.counterparty, t.symbol) == (Direction.OUT, THEM, "ETH")
    assert t.effect == -(10**18), "an outgoing transfer lowers the balance"


@pytest.mark.parametrize("network", ["arbitrum", "bsc"])
async def test_networks_without_traces_do_not_request_internal_transfers(network):
    """Alchemy has no internal-transfer data there; asking errors with -32602."""
    captured = {}
    answers = dict(BALANCES)
    answers["alchemy_getTokenBalances"] = {"tokenBalances": []}
    answers["alchemy_getAssetTransfers"] = {"transfers": []}

    def handler(request):
        batch = json.loads(request.content)
        for call in batch:
            if call["method"] == "alchemy_getAssetTransfers":
                captured["categories"] = call["params"][0]["category"]
        return httpx.Response(200, json=[
            {"jsonrpc": "2.0", "id": c["id"], "result": answers[c["method"]]} for c in batch])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    a = EvmAdapter("key", {}, client=client, url_template="http://{net}/{key}")
    t = target(chains=(network,))
    probe = await a.probe(t, network, Cursor())
    await a.fetch(t, network, Cursor(last_block=0x50, last_marker="old"), probe)
    assert captured["categories"] == ["external", "erc20"]


async def test_bsc_native_balance_is_bnb_not_eth():
    """The native coin differs from the other three networks; ETH here would
    price the whole position off the wrong coin."""
    a, _ = adapter(dict(BALANCES), tokens={})
    t = target(chains=("bsc",))
    probe = await a.probe(t, "bsc", Cursor())
    state = await a.fetch(t, "bsc", Cursor(), probe)
    native = [b for b in state.balances if b.asset_key == "bsc:native"]
    assert [b.symbol for b in native] == ["BNB"]


async def test_hyperliquid_only_address_is_not_polled_on_any_network():
    a, requests = adapter(dict(BALANCES))
    assert a.scopes(target(chains=("ethereum", "base"), watch=("hyperliquid",))) == []
    assert requests == []


async def test_bad_api_key_is_permanent_not_retried():
    def handler(request):
        return httpx.Response(401, json={"error": "bad key"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    a = EvmAdapter("nope", {}, client=client, url_template="http://{net}/{key}")
    from portfolio.retry import Permanent, Unavailable
    with pytest.raises(Permanent, match="ALCHEMY_API_KEY"):
        await a.probe(target(), "ethereum", Cursor())


VAULT = "0x46261bc7d0e9f2a35b4c6d8e0f1a2b3c4d5e6f70"
RATE_TOKENS = {"bsc": [TokenCfg(chain="bsc", contract=VAULT, symbol="vBTC",
                                decimals=18, coingecko_id="wrapped-bitcoin",
                                rate_call="convertToAssets(uint256)")]}


def vault_answers(shares, rate):
    return {"eth_blockNumber": "0x100", "eth_getBalance": "0x0",
            "alchemy_getTokenBalances": {"tokenBalances": [
                {"contractAddress": VAULT, "tokenBalance": hex(shares)}]},
            "eth_call": hex(rate)}


async def test_share_balance_is_reported_as_what_it_redeems_for():
    """The yield lives in the rate, so the share count alone looks frozen while
    the position grows."""
    a, requests = adapter(vault_answers(98625346708661549, 1034152000000000000),
                          tokens=RATE_TOKENS)
    t = target(chains=("bsc",))
    probe = await a.probe(t, "bsc", Cursor())
    state = await a.fetch(t, "bsc", Cursor(), probe)
    held = [b for b in state.balances if b.asset_key == f"bsc:{VAULT}"]
    assert held[0].amount_raw == 101993599549455758      # 0.098625 x 1.034152
    assert held[0].yield_bearing is True
    # One HTTP request still: the rate call rides in the same JSON-RPC batch.
    assert len(requests) == 1
    assert requests[0] == ["eth_blockNumber", "eth_getBalance",
                           "alchemy_getTokenBalances", "eth_call"]


async def test_rate_drift_below_four_decimals_is_not_a_change():
    """The rate moves every block. Treating that as news would turn every tick
    into a transfer fetch and never stop."""
    a, _ = adapter(vault_answers(10**18, 1034152000000000000), tokens=RATE_TOKENS)
    t = target(chains=("bsc",))
    first = await a.probe(t, "bsc", Cursor())

    b, _ = adapter(vault_answers(10**18, 1034152999999999999), tokens=RATE_TOKENS)
    nudged = await b.probe(t, "bsc", Cursor(last_marker=first.marker))
    assert nudged.changed is False

    c, _ = adapter(vault_answers(10**18, 1034200000000000000), tokens=RATE_TOKENS)
    real = await c.probe(t, "bsc", Cursor(last_marker=first.marker))
    assert real.changed is True


async def test_a_compound_style_rate_is_coarsened_by_its_own_scale():
    """exchangeRateStored() is scaled by 1e(18 - 8 + underlying), not by the
    token's decimals. Cut by the decimals, a 6-decimal market kept thirteen
    digits of it, one block of interest changed the marker, and every tick paid
    for a transfer fetch and a snapshot row per asset - for as long as the
    token stayed whitelisted."""
    ctoken = "0x5c0a7e11d2b3c4d5e6f708192a3b4c5d6e7f8091"
    tokens = {"ethereum": [TokenCfg(
        chain="ethereum", contract=ctoken, symbol="cUSDC", decimals=6,
        share_decimals=18, coingecko_id="usd-coin",
        rate_call="exchangeRateStored()")]}
    t = target(chains=("ethereum",))

    def answers(rate):
        return {"eth_blockNumber": "0x100", "eth_getBalance": "0x0",
                "alchemy_getTokenBalances": {"tokenBalances": [
                    {"contractAddress": ctoken, "tokenBalance": hex(5000 * 10**8)}]},
                "eth_call": hex(rate)}

    a, _ = adapter(answers(227123456780000), tokens=tokens)
    first = await a.probe(t, "ethereum", Cursor())
    state = await a.fetch(t, "ethereum", Cursor(), first)
    held = [b for b in state.balances if b.asset_key == f"ethereum:{ctoken}"]
    assert held[0].amount_raw == 113561728        # 5000 cUSDC = 113.561728 USDC

    b, _ = adapter(answers(227123466780000), tokens=tokens)     # one block of interest
    nudged = await b.probe(t, "ethereum", Cursor(last_marker=first.marker))
    assert nudged.changed is False

    c, _ = adapter(answers(227150000000000), tokens=tokens)     # a hundredth of a percent
    real = await c.probe(t, "ethereum", Cursor(last_marker=first.marker))
    assert real.changed is True


async def test_rebasing_token_without_a_rate_call_is_still_yield_bearing():
    """An Aave aToken grows with no rate to read; the flag is what stops it
    reading as money from nowhere."""
    atoken = "0x513c7e3a9c69ca3e22550ef58ac1c0088e918fff"
    tokens = {"arbitrum": [TokenCfg(chain="arbitrum", contract=atoken,
                                    symbol="aArbwstETH", decimals=18,
                                    yield_bearing=True)]}
    answers = {"eth_blockNumber": "0x100", "eth_getBalance": "0x0",
               "alchemy_getTokenBalances": {"tokenBalances": [
                   {"contractAddress": atoken, "tokenBalance": hex(5 * 10**18)}]}}
    a, requests = adapter(answers, tokens=tokens)
    t = target(chains=("arbitrum",))
    probe = await a.probe(t, "arbitrum", Cursor())
    state = await a.fetch(t, "arbitrum", Cursor(), probe)
    held = [b for b in state.balances if b.asset_key == f"arbitrum:{atoken}"]
    assert held[0].amount_raw == 5 * 10**18        # reported as-is, not converted
    assert held[0].yield_bearing is True
    assert "eth_call" not in requests[0]


ACCOUNTANT = "0xacc07a1b2c3d4e5f60718293a4b5c6d7e8f90a1b"
ON_ACCOUNTANT = {"base": [TokenCfg(
    chain="base", contract="0x46262ca8e1f0a3b46c5d7e9f0a1b2c3d4e5f6071",
    symbol="vBTCb", decimals=8, coingecko_id="wrapped-bitcoin",
    rate_call="getRate()", rate_from=ACCOUNTANT)]}


async def test_rate_can_live_on_another_contract_and_scale_by_token_decimals():
    """A share whose rate lives on a separate accountant speaks in the token's
    8 decimals, not 18; dividing by 1e18 here would report it as zero."""
    contract = "0x46262ca8e1f0a3b46c5d7e9f0a1b2c3d4e5f6071"
    answers = {"eth_blockNumber": "0x100", "eth_getBalance": "0x0",
               "alchemy_getTokenBalances": {"tokenBalances": [
                   {"contractAddress": contract, "tokenBalance": hex(4890426)}]},
               "eth_call": hex(102471438)}
    sent = []

    def handler(request):
        batch = json.loads(request.content)
        sent.extend(batch)
        out = []
        for call in batch:
            got = answers[call["method"]]
            out.append({"jsonrpc": "2.0", "id": call["id"], "result": got})
        return httpx.Response(200, json=out)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    a = EvmAdapter("key", ON_ACCOUNTANT, client=client,
                   url_template="http://{net}/{key}")
    t = target(chains=("base",))
    probe = await a.probe(t, "base", Cursor())
    state = await a.fetch(t, "base", Cursor(), probe)
    held = [b for b in state.balances if b.asset_key == f"base:{contract}"]
    assert held[0].amount_raw == 5011289          # 0.04890426 x 1.02471438
    assert held[0].yield_bearing is True

    ask = [c for c in sent if c["method"] == "eth_call"][0]["params"][0]
    assert ask["to"] == ACCOUNTANT, "the rate is asked of the accountant"
    assert ask["data"] == "0x679aefce", "getRate() takes no argument"


async def test_share_and_asset_decimals_can_differ():
    """A USDC vault holds 18-decimal shares and answers convertToAssets in
    USDC's 6. Scaling the call argument by the asset would ask for a millionth
    of a share and report the position twelve orders of magnitude short."""
    rewarder = "0x46263db9f201b4c57d6e8f0a1b2c3d4e5f607182"
    pool = "0x46264eca0312c5d68e7f9a0b1c2d3e4f50617283"
    tokens = {"ethereum": [TokenCfg(
        chain="ethereum", contract=rewarder, symbol="vUSDC", decimals=6,
        share_decimals=18, coingecko_id="usd-coin",
        rate_call="convertToAssets(uint256)", rate_from=pool)]}
    answers = {"eth_blockNumber": "0x100", "eth_getBalance": "0x0",
               "alchemy_getTokenBalances": {"tokenBalances": [
                   {"contractAddress": rewarder,
                    "tokenBalance": hex(4390077883900320389986)}]},
               "eth_call": hex(1100871)}          # USDC per share, 6 decimals
    sent = []

    def handler(request):
        batch = json.loads(request.content)
        sent.extend(batch)
        return httpx.Response(200, json=[
            {"jsonrpc": "2.0", "id": c["id"], "result": answers[c["method"]]}
            for c in batch])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    a = EvmAdapter("key", tokens, client=client, url_template="http://{net}/{key}")
    t = target(chains=("ethereum",))
    probe = await a.probe(t, "ethereum", Cursor())
    state = await a.fetch(t, "ethereum", Cursor(), probe)
    held = [b for b in state.balances if b.asset_key == f"ethereum:{rewarder}"]
    # convertToAssets(balance) on chain answers 4832911956; asking per whole
    # share instead truncates the rate to USDC's 6 decimals and loses 0.0025
    # USDC across 4390 shares. That is the price of one round trip, and it is
    # three orders of magnitude below the $1 alert threshold.
    assert held[0].amount_raw == 4832909430           # 4,832.909430 USDC
    assert held[0].decimals == 6

    ask = [c for c in sent if c["method"] == "eth_call"][0]["params"][0]
    assert ask["to"] == pool, "the rate comes from the pool, not the share"
    assert ask["data"].endswith(f"{10**18:064x}"), "asked in whole shares"


class FakeWithdrawals:
    """Records what it was asked for and answers with one withdrawal."""

    def __init__(self, transfers=()):
        self.transfers = list(transfers)
        self.asked = []

    async def since(self, address, start, tip):
        self.asked.append((address, start, tip))
        return list(self.transfers)

    async def aclose(self):
        pass


def _withdrawal(amount):
    from datetime import datetime, timezone
    from portfolio.models import Transfer
    return Transfer(tx_hash="beacon:1", uid="beacon:1", asset_key="ethereum:native",
                    amount_raw=amount, direction=Direction.IN,
                    counterparty="validator:999999", block_height=0x60,
                    ts=datetime(2026, 9, 6, tzinfo=timezone.utc),
                    symbol="ETH", decimals=18)


async def test_beacon_withdrawals_are_merged_into_ethereum_transfers():
    """They are not transactions, so nothing else reports them; unexplained,
    each arrival reads as money from nowhere and alerts."""
    answers = dict(BALANCES)
    answers["alchemy_getAssetTransfers"] = {"transfers": []}
    wd = FakeWithdrawals([_withdrawal(14423633 * 10**9)])
    client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json=[
            {"jsonrpc": "2.0", "id": c["id"], "result": answers[c["method"]]}
            for c in json.loads(r.content)])))
    a = EvmAdapter("key", {}, client=client, url_template="http://{net}/{key}",
                   withdrawals=wd)
    t = target(chains=("ethereum",), watch=("native", "tokens", "beacon"))
    probe = await a.probe(t, "ethereum", Cursor())
    state = await a.fetch(t, "ethereum",
                          Cursor(last_block=0x50, last_marker="old"), probe)
    assert [x.uid for x in state.transfers] == ["beacon:1"]
    assert wd.asked == [(ME, 0x51, 0x100)], "asked from the cursor, not genesis"


async def test_withdrawals_are_not_fetched_where_they_cannot_happen():
    """Only Ethereum has beacon withdrawals, and only if the address says so."""
    answers = dict(BALANCES)
    answers["alchemy_getAssetTransfers"] = {"transfers": []}

    async def run(chain, watch):
        wd = FakeWithdrawals()
        client = httpx.AsyncClient(transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json=[
                {"jsonrpc": "2.0", "id": c["id"], "result": answers[c["method"]]}
                for c in json.loads(r.content)])))
        a = EvmAdapter("key", {}, client=client, url_template="http://{net}/{key}",
                       withdrawals=wd)
        t = target(chains=(chain,), watch=watch)
        probe = await a.probe(t, chain, Cursor())
        await a.fetch(t, chain, Cursor(last_block=0x50, last_marker="old"), probe)
        return wd.asked

    assert await run("arbitrum", ("native", "beacon")) == []
    assert await run("ethereum", ("native", "tokens")) == []
    assert await run("ethereum", ("native", "beacon")) != []


async def test_a_beacon_only_address_is_still_polled_on_ethereum():
    """Config demands `chains` only when native or tokens are watched, so an
    address watching beacon alone passes validation with none. scopes() then
    built its list from that empty tuple and returned nothing, so the address
    was never polled and its withdrawals were never read - while the validator
    balances kept arriving from the beacon source, which made the hole silent:
    numbers present, withdrawals missing. Withdrawals land on L1 by protocol,
    not by preference, so ethereum is the answer rather than an error."""
    a, _ = adapter(dict(BALANCES))
    assert a.scopes(target(chains=(), watch=("beacon",))) == ["ethereum"]


async def test_an_explicit_chain_list_still_wins_for_a_beacon_address():
    a, _ = adapter(dict(BALANCES))
    assert a.scopes(target(chains=("base",), watch=("beacon", "native"))) == ["base"]


async def test_a_provider_error_never_carries_the_api_key():
    """An adapter failure becomes text: pipeline puts it in ScanResult.failed and
    the bot prints those lines into a Telegram message. httpx's own message for a
    bad status contains the whole URL, and the Alchemy key is a path segment of
    it - so a provider answering 429 was enough to publish the key to the chat."""
    from portfolio.retry import Unavailable

    def handler(request):
        return httpx.Response(429, json={"error": "rate limited"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    a = EvmAdapter("s3cret-alchemy-key", {}, client=client,
                   url_template="http://{net}/{key}")
    with pytest.raises(Unavailable) as caught:
        await a.probe(target(), "ethereum", Cursor())
    assert "s3cret-alchemy-key" not in str(caught.value)
    assert "429" in str(caught.value), "the status is what the reader needs"


INTERNAL_ERROR = {"code": -32603, "message": "Internal error"}
# The shape seen in production on 2026-11-30, inside an HTTP 200 batch. Only the
# message was logged; the code is Alchemy's documented one for this case.
OVER_THROUGHPUT = {"code": 429, "message": (
    "Your app has exceeded its compute units per second capacity. If you have "
    "retries enabled, you can safely ignore this message. If not, check out "
    "https://docs.alchemy.com/reference/throughput")}


def _internal_error_then(faults, monkeypatch, error=INTERNAL_ERROR):
    """A provider whose first `faults` batches carry `error` on every call."""
    monkeypatch.setattr("portfolio.chains.evm.asyncio.sleep", _no_sleep)
    sent = []

    def handler(request):
        batch = json.loads(request.content)
        sent.append(batch)
        if len(sent) <= faults:
            return httpx.Response(200, json=[
                {"jsonrpc": "2.0", "id": c["id"],
                 "error": error}
                for c in batch])
        return httpx.Response(200, json=[
            {"jsonrpc": "2.0", "id": c["id"], "result": BALANCES[c["method"]]}
            for c in batch])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return EvmAdapter("k", TOKENS, client=client,
                      url_template="http://{net}/{key}"), sent


async def _no_sleep(_):
    return None


async def test_an_alchemy_internal_error_is_asked_once_more(monkeypatch):
    """Alchemy answers `Internal error` inside an HTTP 200 now and then (twice in
    two days in production). It used to be Permanent: no second attempt and a
    traceback in the log, although asking again gets the data."""
    a, sent = _internal_error_then(1, monkeypatch)
    probe = await a.probe(target(), "ethereum", Cursor())
    assert len(sent) == 2
    assert probe.marker


async def test_an_internal_error_twice_skips_the_scope_for_this_tick(monkeypatch):
    """Two in a row is not worth a third batch on every tick: the scope becomes
    Unavailable - a quiet line and the next tick asks again - never Permanent."""
    from portfolio.retry import Unavailable

    a, sent = _internal_error_then(99, monkeypatch)
    with pytest.raises(Unavailable, match="Internal error"):
        await a.probe(target(), "ethereum", Cursor())
    assert len(sent) == 2, "one resend, not three"


async def test_running_over_the_compute_unit_rate_is_asked_once_more(monkeypatch):
    """Running over the free tier's compute units per second arrives inside an
    HTTP 200 batch, not as a 429 status. Read as a final answer, it was logged
    as an unexpected failure with a traceback, and the scope was skipped,
    although the limit only holds for that second."""
    a, sent = _internal_error_then(1, monkeypatch, error=OVER_THROUGHPUT)
    probe = await a.probe(target(), "ethereum", Cursor())
    assert len(sent) == 2
    assert probe.marker


@pytest.mark.parametrize("error", [OVER_THROUGHPUT, {"code": -32005, "message": (
    "Your app has exceeded its compute units per second capacity.")}])
async def test_a_rate_limit_twice_skips_the_scope_quietly(monkeypatch, error):
    """Twice in a row, the scope becomes Unavailable: a warning without a
    traceback, and the next tick asks again. It is recognised by the message
    too, so a different code for the same answer is not Permanent."""
    from portfolio.retry import Unavailable

    a, sent = _internal_error_then(99, monkeypatch, error=error)
    with pytest.raises(Unavailable, match="compute units per second"):
        await a.probe(target(), "ethereum", Cursor())
    assert len(sent) == 2


async def test_a_final_rpc_error_is_not_asked_again(monkeypatch):
    """A bad parameter answers the same every time; resending it only doubles
    the compute units spent on a question that already has its answer."""
    from portfolio.retry import Permanent

    monkeypatch.setattr("portfolio.chains.evm.asyncio.sleep", _no_sleep)
    sent = []

    def handler(request):
        batch = json.loads(request.content)
        sent.append(batch)
        return httpx.Response(200, json=[
            {"jsonrpc": "2.0", "id": c["id"],
             "error": {"code": -32602, "message": "invalid params"}} for c in batch])

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    a = EvmAdapter("k", {}, client=client, url_template="http://{net}/{key}")
    with pytest.raises(Permanent):
        await a.probe(target(), "ethereum", Cursor())
    assert len(sent) == 1


def test_redact_leaves_short_strings_alone():
    """A one-character or empty key would turn every message into asterisks;
    an unset key is empty, and adapters are constructed with it routinely."""
    from portfolio.retry import redact

    assert redact("no key here", "") == "no key here"
    assert redact("a fine message", "a") == "a fine message"
    assert redact("url/v2/abcdefgh12", "abcdefgh12") == "url/v2/***"


DEBT = "0xea51d7853eefb32b6ee06b1c12e6dcca88be0ffe"
DEBT_TOKENS = {"ethereum": [TokenCfg(chain="ethereum", contract=DEBT,
                                     symbol="variableDebtEthUSDC", decimals=6,
                                     coingecko_id="usd-coin", debt=True)]}


async def test_a_debt_balance_is_reported_negative():
    """A debt token's balance is what is owed. Reported as a positive holding it
    is added to the portfolio total, which is then wrong by twice the loan."""
    answers = {"eth_blockNumber": "0x100", "eth_getBalance": "0x0",
               "alchemy_getTokenBalances": {"tokenBalances": [
                   {"contractAddress": DEBT, "tokenBalance": hex(1_000_000_000)}]}}
    a, _ = adapter(answers, tokens=DEBT_TOKENS)
    t = target()
    probe = await a.probe(t, "ethereum", Cursor())
    state = await a.fetch(t, "ethereum", Cursor(), probe)
    held = [b for b in state.balances if b.asset_key == f"ethereum:{DEBT}"]
    assert held[0].amount_raw == -1_000_000_000
    assert held[0].debt is True
    assert held[0].yield_bearing is False, "debt has its own rule, by size"



async def test_silent_mint_rides_from_the_whitelist_into_the_balance():
    """The pipeline decides by the snapshot alone. A flag lost on the way turns
    every deposit into the contract back into an anomaly."""
    stake = "0x" + "5" * 40
    tokens = {"ethereum": [TokenCfg(chain="ethereum", contract=stake, symbol="sSTAKE",
                                    decimals=18, silent_mint=True)]}
    answers = {"eth_blockNumber": "0x100", "eth_getBalance": "0x0",
               "alchemy_getTokenBalances": {"tokenBalances": [
                   {"contractAddress": stake, "tokenBalance": hex(10**18)}]}}
    a, _ = adapter(answers, tokens=tokens)
    t = target()
    probe = await a.probe(t, "ethereum", Cursor())
    state = await a.fetch(t, "ethereum", Cursor(), probe)
    held = [b for b in state.balances if b.asset_key == f"ethereum:{stake}"]
    assert held[0].silent_mint is True and held[0].yield_bearing is False

def test_receiving_a_debt_token_moves_the_balance_down():
    """Debt tokens are minted to the borrower, and Alchemy reports the mint as
    an ordinary incoming transfer. Counted as income it disagrees with the
    negative balance by twice the amount, and the reconciliation that should
    have explained the borrow invents an anomaly instead."""
    raw = transfer_doc("m1:0", "erc20", hex(500_000_000), from_=ZERO, to=ME,
                       contract=DEBT)
    made = EvmAdapter._to_transfer(raw, "ethereum", Direction.IN,
                                   {DEBT: DEBT_TOKENS["ethereum"][0]}, ME)
    assert made.amount_raw == 500_000_000, "the message still says how much"
    assert made.effect == -500_000_000, "but net worth went down"


def test_repaying_a_debt_token_moves_the_balance_up():
    raw = transfer_doc("b1:0", "erc20", hex(500_000_000), from_=ME, to=ZERO,
                       contract=DEBT)
    made = EvmAdapter._to_transfer(raw, "ethereum", Direction.OUT,
                                   {DEBT: DEBT_TOKENS["ethereum"][0]}, ME)
    assert made.effect == 500_000_000


async def test_a_token_balance_the_provider_could_not_read_is_not_zero():
    """A null with an error beside it used to become 0. After a real balance
    that is an anomaly alert; on a yield-bearing token it is a silent negative
    "vault yield" and a zeroed row that the next good tick books as a day's
    earnings."""
    broken = dict(BALANCES)
    broken["alchemy_getTokenBalances"] = {"tokenBalances": [
        {"contractAddress": USDC, "tokenBalance": None, "error": "unavailable"}]}
    a, _ = adapter(broken)
    with pytest.raises(Unavailable):
        await a.probe(target(), "ethereum", Cursor())


async def test_a_whitelisted_token_absent_from_the_answer_is_not_zero_either():
    a, _ = adapter(dict(BALANCES, alchemy_getTokenBalances={"tokenBalances": []}))
    with pytest.raises(Unavailable):
        await a.probe(target(), "ethereum", Cursor())


async def test_a_null_result_in_the_probe_batch_costs_the_tick():
    """`_hex(None)` is 0, and a native balance of 0 after 1 ETH is money
    leaving with no transfer to explain it."""
    a, _ = adapter(dict(BALANCES, eth_getBalance=None))
    with pytest.raises(Unavailable):
        await a.probe(target(), "ethereum", Cursor())


async def test_a_rate_call_that_answers_nothing_costs_the_tick():
    """An empty answer is a rate of zero, and a rate of zero reports the shares
    unscaled: the holding collapses on this tick and recovers on the next, as
    two silent accruals."""
    a, _ = adapter(dict(vault_answers(10**18, 0), eth_call="0x"), tokens=RATE_TOKENS)
    with pytest.raises(Unavailable):
        await a.probe(target(chains=("bsc",)), "bsc", Cursor())
