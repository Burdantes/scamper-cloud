from __future__ import annotations

from pathlib import Path

import pytest

from controller import monthly, paired_launch
from tests.required.test_monthly import write_config


def value(args: list[str], flag: str) -> str | None:
    return args[args.index(flag) + 1] if flag in args else None


@pytest.fixture
def schedule(tmp_path: Path) -> monthly.MonthlySchedule:
    return monthly.load_schedule(write_config(tmp_path / "monthly.json"))


def provider(schedule: monthly.MonthlySchedule, name: str) -> monthly.ProviderSchedule:
    return next(p for p in schedule.providers if p.provider == name)


RATES = {"--trace-rate": 3000, "--trace6-rate": None, "--rr-rate": 2000}


def test_gcp_gets_concurrent_standard_and_premium_twin(schedule) -> None:
    standard, premium = paired_launch.submissions(
        schedule, provider(schedule, "gcp"), "20261205", RATES, provider(schedule, "gcp")
    )

    # Concurrent: neither waits for the other to finish.
    assert "--wait-for-completion" not in standard + premium
    assert value(standard, "--run-id") == "monthly-gcp-20261205"
    assert value(standard, "--routing-tier") == "standard"
    assert value(premium, "--run-id") == "monthly-gcp-20261205-premium"
    assert value(premium, "--object-prefix") == "runs/monthly/20261205-premium/gcp"
    assert value(premium, "--routing-tier") == "premium"
    assert value(premium, "--measurements") == "trace,rr"
    assert "--trace6-targets" not in premium
    # Overrides apply to both; unset rates keep the schedule's value.
    for args in (standard, premium):
        assert value(args, "--trace-rate") == "3000"
        assert value(args, "--rr-rate") == "2000"
        assert value(args, "--trace6-rate") == str(schedule.trace6_rate)
    # The twin differs from the standard run only where it must.
    differing = {
        flag for flag in set(standard) | set(premium)
        if flag.startswith("--") and value(standard, flag) != value(premium, flag)
    }
    assert differing <= {"--run-id", "--object-prefix", "--routing-tier",
                         "--measurements", "--trace6-targets", "--max-trace6-targets"}


def test_aws_has_no_routing_tier_and_no_twin(schedule) -> None:
    (only,) = paired_launch.submissions(
        schedule, provider(schedule, "aws"), "20261205", RATES, provider(schedule, "aws")
    )
    assert "--routing-tier" not in only
    assert value(only, "--run-id") == "monthly-aws-20261205"


def test_no_premium_submits_standard_alone(schedule) -> None:
    (only,) = paired_launch.submissions(
        schedule, provider(schedule, "azure"), "20261205", RATES, None
    )
    assert value(only, "--routing-tier") == "standard"


def test_refuses_regions_outside_the_schedule(tmp_path: Path) -> None:
    config = write_config(tmp_path / "monthly.json")
    with pytest.raises(SystemExit, match="not in the gcp schedule"):
        paired_launch.main(["gcp", "--cycle", "20261205", "--config", str(config),
                            "--regions", "us-central1,mars-north1", "--dry-run"])


def test_refuses_when_launch_check_drops_a_region(tmp_path: Path, monkeypatch, capsys) -> None:
    config = write_config(tmp_path / "monthly.json")
    monkeypatch.setattr(monthly, "_launch_readiness", lambda _p: {
        "ready": False, "errors": ["us-central1: unavailable"], "eligible_regions": ["us-east1"],
    })
    monkeypatch.setattr(paired_launch.submit, "main", lambda _a: pytest.fail("submitted"))

    assert paired_launch.main(["gcp", "--cycle", "20261205", "--config", str(config)]) == 1
    assert "ineligible_regions" in capsys.readouterr().out


def test_premium_twin_can_cover_more_regions(schedule) -> None:
    """Azure regions that reject Internet routing still take MicrosoftNetwork."""
    from dataclasses import replace

    azure = provider(schedule, "azure")
    wider = replace(azure, regions=("eastus", "austriaeast"), max_instances=2)

    standard, premium = paired_launch.submissions(schedule, azure, "20261205", RATES, wider)

    assert value(standard, "--regions") == "eastus"
    assert value(standard, "--max-instances") == "1"
    assert value(premium, "--regions") == "eastus,austriaeast"
    assert value(premium, "--max-instances") == "2"
    assert value(premium, "--routing-tier") == "premium"


def test_premium_regions_get_their_own_launch_check(tmp_path: Path, monkeypatch, capsys) -> None:
    config = write_config(tmp_path / "monthly.json")
    checked = []

    def readiness(candidate):
        checked.append(candidate.regions)
        if len(checked) == 1:
            return {"ready": True, "errors": []}
        return {"ready": False, "errors": ["eastus: unavailable"], "eligible_regions": ["westus"]}

    monkeypatch.setattr(monthly, "_launch_readiness", readiness)
    monkeypatch.setattr(paired_launch.submit, "main", lambda _a: pytest.fail("submitted"))

    assert paired_launch.main(["azure", "--cycle", "20261205", "--config", str(config),
                               "--premium-regions", "eastus"]) == 1
    assert len(checked) == 2
    assert '"twin": "premium"' in capsys.readouterr().out
