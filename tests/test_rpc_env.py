import json
import stat

import pytest
from deploy.prepare_rpc_env import CHAINS, prepare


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
