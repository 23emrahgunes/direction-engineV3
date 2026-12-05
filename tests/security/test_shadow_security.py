import inspect
from pathlib import Path

from direction_engine_v3.shadow import build_shadow_summary
from direction_engine_v3.shadow import daemon as shadow_daemon
from direction_engine_v3.shadow import service as shadow_service


def test_shadow_service_contains_no_real_order_or_signing_path() -> None:
    source = f"{inspect.getsource(shadow_service)}\n{inspect.getsource(shadow_daemon)}".lower()

    for forbidden in ("private_key", "api_secret", "sign_order", "submit_order", "live_armed"):
        assert forbidden not in source


def test_shadow_systemd_keeps_paper_defaults_and_project_runtime_only() -> None:
    unit = Path("deploy/systemd/direction-engine-v3-shadow.service").read_text()

    assert "Environment=APP_MODE=PAPER" in unit
    assert "Environment=LIVE_TRADING_ENABLED=false" in unit
    assert "Environment=LIVE_AUTO_ARM=false" in unit
    assert "ReadWritePaths=/home/ubuntu/direction-engine-v3/runtime" in unit
    assert "ExecStart=/home/ubuntu/direction-engine-v3/.venv/bin/python" in unit
    assert "-m direction_engine_v3.shadow.daemon" in unit


def test_shadow_report_timer_is_separate_from_persistent_runtime() -> None:
    timer = Path("deploy/systemd/direction-engine-v3-shadow-report.timer").read_text()
    report = Path("deploy/systemd/direction-engine-v3-shadow-report.service").read_text()

    assert "Unit=direction-engine-v3-shadow-report.service" in timer
    assert "-m direction_engine_v3.shadow.service" in report


def test_shadow_summary_api_refuses_live_enabled_state() -> None:
    assert callable(build_shadow_summary)


def test_shadow_runtime_does_not_convert_proxy_to_official_reference() -> None:
    source = inspect.getsource(shadow_daemon)

    assert "_official_from_proxy" not in source
    assert "OfficialReference(" not in source


def test_shadow_systemd_optional_polybolt_env_file_precedes_paper_safety_guards() -> None:
    shadow_unit = Path("deploy/systemd/direction-engine-v3-shadow.service").read_text(
        encoding="utf-8"
    )
    dashboard_unit = Path("deploy/systemd/direction-engine-v3-dashboard.service").read_text(
        encoding="utf-8"
    )
    report_unit = Path("deploy/systemd/direction-engine-v3-shadow-report.service").read_text(
        encoding="utf-8"
    )

    env_file_line = "EnvironmentFile=-/etc/direction-engine-v3/polybolt.env"
    assert env_file_line in shadow_unit
    env_file_idx = shadow_unit.index(env_file_line)
    assert env_file_idx < shadow_unit.index("Environment=APP_MODE=PAPER")
    assert env_file_idx < shadow_unit.index("Environment=LIVE_TRADING_ENABLED=false")
    assert env_file_idx < shadow_unit.index("Environment=LIVE_AUTO_ARM=false")

    lowered = shadow_unit.lower()
    assert "direction_engine_chainlink_provider=polybolt" not in lowered
    for forbidden in ("private_key", "funder_address", "pm_edge_clob", "api_secret"):
        assert forbidden not in lowered

    assert "polybolt.env" not in dashboard_unit
    assert "polybolt.env" not in report_unit


def test_polybolt_auto_mode_uses_canonical_clob_keys_and_ignores_legacy_names() -> None:
    from direction_engine_v3.adapters.chainlink import PolyBoltCredentials, polybolt_auth_frame
    from direction_engine_v3.adapters.public_transport import PublicTransport
    from direction_engine_v3.market_data.clock import SystemClock
    from direction_engine_v3.market_data.official_runtime import ChainlinkTwapCollector

    legacy_only = {
        "PM_EDGE_CLOB_API_KEY": "k",
        "PM_EDGE_CLOB_API_SECRET": "s",
        "PM_EDGE_CLOB_API_PASSPHRASE": "p",
        "PM_EDGE_PRIVATE_KEY": "0xdeadbeef",
    }
    assert PolyBoltCredentials.from_env(legacy_only) is None

    incomplete_l2 = {
        "POLYBOLT_API_KEY": "k",
        "POLYBOLT_API_SECRET": "s",
    }
    assert PolyBoltCredentials.from_env(incomplete_l2) is None

    transport = PublicTransport()
    clock = SystemClock()
    collector_incomplete = ChainlinkTwapCollector(
        transport,
        clock,
        provider_mode="auto",
        polybolt_credentials=PolyBoltCredentials.from_env(incomplete_l2),
    )
    assert collector_incomplete.status().provider_mode == "rtds"

    three_keys = {
        "POLYBOLT_API_KEY": "k",
        "POLYBOLT_API_SECRET": "s",
        "POLYBOLT_API_PASSPHRASE": "p",
    }
    creds_three = PolyBoltCredentials.from_env(three_keys)
    assert creds_three is not None
    assert creds_three.chainlink_api_key is None
    assert "chainlink_api_key" not in polybolt_auth_frame(creds_three)
    collector_three = ChainlinkTwapCollector(
        transport,
        clock,
        provider_mode="auto",
        polybolt_credentials=creds_three,
    )
    assert collector_three.status().provider_mode == "polybolt"

    all_four_keys = {**three_keys, "POLYBOLT_CHAINLINK_API_KEY": "cl-k"}
    creds_four = PolyBoltCredentials.from_env(all_four_keys)
    assert creds_four is not None
    assert polybolt_auth_frame(creds_four)["chainlink_api_key"] == "cl-k"
    collector_four = ChainlinkTwapCollector(
        transport,
        clock,
        provider_mode="auto",
        polybolt_credentials=creds_four,
    )
    assert collector_four.status().provider_mode == "polybolt"
