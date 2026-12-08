import json
import stat

import pytest
from deploy.prepare_rpc_env import CHAINS, prepare
from qbitswap.rpc import Unavailable, providers


def test_two_network_bundle_and_scoped_headers(tmp_path):
    source = tmp_path / "bundle.env"
    output = tmp_path / "external.env"
    bundle = {
        f"{net}_SWAP_{chain}_RPC_{side}": f"https://{net.lower()}-{side.lower()}.example/{chain}/a$b"
        for net in ("ADEN", "MAINNET")
        for chain in CHAINS
        for side in "AB"
    }
    bundle.update(
        ADEN_SWAP_BITCOIN_RPC_A="https://bitcoin-testnet4.gateway.tatum.io",
        MAINNET_SWAP_BITCOIN_RPC_A="https://bitcoin-mainnet.gateway.tatum.io",
        ADEN_SWAP_TRON_RPC_HEADERS_B='{"X-Other":"test"}',
        TATUM_TESTNET_API_KEY="test-key",
    )
    source.write_text("\n".join(f"{k}={v}" for k, v in bundle.items()))
    prepare("aden", source, output)
    values = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert len(values) == 42 and stat.S_IMODE(output.stat().st_mode) == 0o600
    assert float(values["SWAP_BITCOIN_RPC_INTERVAL_A"]) == 0.5
    assert json.loads(values["SWAP_BITCOIN_RPC_HEADERS_A"]) == {"x-api-key": "test-key"}
    assert json.loads(values["SWAP_TRON_RPC_HEADERS_B"]) == {"X-Other": "test"}
    assert output.read_text().count("test-key") == 1
    prepare("main", source, output)
    previous = output.read_text()
    assert "test-key" not in previous and "X-Other" not in previous and "a$b" in previous
    source.write_text(source.read_text().replace("MAINNET_SWAP_BASE_RPC_B=", "UNUSED="))
    with pytest.raises(ValueError, match="MAINNET_SWAP_BASE_RPC_B"):
        prepare("main", source, output)
    assert output.read_text() == previous


def test_separate_trace_credentials_and_bitcoin_indexes(tmp_path, monkeypatch):
    source, output = tmp_path / "bundle", tmp_path / "workers"
    values = {
        f"ADEN_SWAP_{chain}_RPC_{side}": f"https://{side.lower()}.example/{chain}"
        for chain in CHAINS for side in "AB"
    }
    values.update(
        ADEN_SWAP_ARBITRUM_TRACE_RPC_A="https://arbitrum-one-sepolia.gateway.tatum.io",
        ADEN_SWAP_BASE_TRACE_RPC_A="https://base-sepolia.gateway.tatum.io",
        TATUM_TESTNET_API_KEY="trace-test-key",
        ADEN_SWAP_BITCOIN_ESPLORA="https://index.example/testnet4/api",
        ADEN_SWAP_BITCOIN_ESPLORA_FALLBACK="https://backup.example/testnet4/api",
    )
    source.write_text("\n".join(f"{k}={v}" for k, v in values.items()))
    prepare("aden", source, output)
    configured = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert configured["SWAP_BITCOIN_ESPLORA_FALLBACK"] == "https://backup.example/testnet4/api"
    monkeypatch.setenv("SWAP_NETWORK", "aden")
    for key, value in configured.items():
        monkeypatch.setenv(key, value)
    a, b = providers("arbitrum")
    assert "x-api-key" not in a.http.headers and "x-api-key" not in b.http.headers
    assert a.trace_endpoint.http.headers["x-api-key"] == "trace-test-key" and b.trace_endpoint is None
    assert a.trace_endpoint.interval == 0.5 and a.interval == 0
    base_a, base_b = providers("base")
    assert base_a.trace_endpoint.http.headers["x-api-key"] == "trace-test-key"
    assert "x-api-key" not in base_a.http.headers and "x-api-key" not in base_b.http.headers

    duplicate = "https://b.example/another-project"
    source.write_text(source.read_text().replace(values["ADEN_SWAP_ARBITRUM_TRACE_RPC_A"], duplicate))
    with pytest.raises(ValueError, match="distinct"):
        prepare("aden", source, output)
    monkeypatch.setenv("SWAP_ARBITRUM_TRACE_RPC_A", duplicate)
    with pytest.raises(Unavailable, match="independent"):
        providers("arbitrum")
