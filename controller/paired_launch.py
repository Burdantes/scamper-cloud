"""Launch one provider's monthly campaign, plus a premium-routing twin.

A routing-tier comparison needs a standard and a premium campaign running at
the same time, so that the tier is the only difference between them. The
monthly dispatcher cannot do that: it submits providers serially, waits for
each, and names runs only by cycle. This reuses its schedule, launch check and
argument builder, so the standard campaign is exactly what the dispatcher would
submit, and then:

- submits without waiting, so both campaigns of one provider run concurrently;
- applies optional rate and region overrides for this launch only;
- submits a premium twin (GCP, Azure) under ``monthly-PROVIDER-CYCLE-premium``
  and ``runs/monthly/CYCLE-premium/PROVIDER``. The twin measures IPv4 trace and
  RR only, since external IPv6 is already premium-routed on both providers.

AWS has no routing tier, so it gets the standard campaign alone.

Run on the controller as root, from the active release so the environment
files are loaded and ``controller`` is importable:

  cd /opt/scamper-cloud/current && sudo scamper-controller-run \\
      .venv/bin/python -m controller.paired_launch gcp --cycle 20261205 --dry-run
"""
from __future__ import annotations

import argparse
import json
from dataclasses import replace

from controller import monthly, submit


def set_arg(args: list[str], flag: str, value: str | None) -> list[str]:
    """Set FLAG to VALUE in an argument list, or drop FLAG when VALUE is None."""
    if flag in args:
        index = args.index(flag)
        del args[index:index + 2]
    if value is not None:
        args.extend([flag, value])
    return args


def premium_twin(standard: list[str], provider: str, cycle: str) -> list[str]:
    twin = list(standard)
    set_arg(twin, "--run-id", f"monthly-{provider}-{cycle}-premium")
    set_arg(twin, "--object-prefix", f"runs/monthly/{cycle}-premium/{provider}")
    set_arg(twin, "--measurements", "trace,rr")
    set_arg(twin, "--trace6-targets", None)
    set_arg(twin, "--max-trace6-targets", None)
    return set_arg(twin, "--routing-tier", "premium")


def standard_args(
    schedule: monthly.MonthlySchedule,
    provider: monthly.ProviderSchedule,
    cycle: str,
    rates: dict[str, int | None],
) -> list[str]:
    args = monthly._submission_args(schedule, provider, cycle)
    args.remove("--wait-for-completion")
    for flag, value in rates.items():
        if value is not None:
            set_arg(args, flag, str(value))
    if provider.provider in submit.ROUTING_TIER_ENV:
        set_arg(args, "--routing-tier", "standard")
    return args


def submissions(
    schedule: monthly.MonthlySchedule,
    provider: monthly.ProviderSchedule,
    cycle: str,
    rates: dict[str, int | None],
    premium: monthly.ProviderSchedule | None,
) -> list[list[str]]:
    """The standard campaign and, when PREMIUM is given, its premium twin.

    PREMIUM is normally PROVIDER itself. It may cover different regions: some
    Azure regions reject Internet routing yet accept MicrosoftNetwork, so the
    twin can measure from regions the standard run cannot.
    """
    standard = standard_args(schedule, provider, cycle, rates)
    if premium is None or provider.provider not in submit.ROUTING_TIER_ENV:
        return [standard]
    twin = premium_twin(
        standard_args(schedule, premium, cycle, rates), provider.provider, cycle
    )
    return [standard, twin]


def resolve(
    provider: monthly.ProviderSchedule,
) -> tuple[monthly.ProviderSchedule | None, dict]:
    """Launch-check PROVIDER and pin its images, or explain why not."""
    launch = monthly._launch_readiness(provider)
    errors, warnings = monthly._launch_failures_and_warnings(launch)
    if errors:
        return None, {"launch_errors": errors}
    effective = monthly._eligible_provider(provider, launch)
    # The region list is a completeness contract: refuse rather than quietly
    # launch fewer regions than were asked for.
    if effective.regions != provider.regions:
        dropped = sorted(set(provider.regions) - set(effective.regions))
        return None, {"ineligible_regions": dropped, "warnings": warnings}
    if provider.provider == "gcp" and launch.get("worker_image"):
        effective = replace(effective, worker_image=launch["worker_image"],
                            worker_image_project=launch["worker_image_project"])
    if provider.provider == "azure" and launch.get("image_versions"):
        effective = replace(effective, worker_image_versions_by_region=launch["image_versions"])
    return effective, {}


def with_regions(
    provider: monthly.ProviderSchedule, value: str | None
) -> monthly.ProviderSchedule:
    if not value:
        return provider
    requested = tuple(region.strip() for region in value.split(","))
    unknown = sorted(set(requested) - set(provider.regions))
    if unknown:
        raise SystemExit(f"regions not in the {provider.provider} schedule: {unknown}")
    return replace(provider, regions=requested, max_instances=len(requested))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("provider", choices=sorted(submit.DRIVER_MODULES))
    parser.add_argument("--cycle", required=True, type=monthly.cycle_label)
    parser.add_argument("--config", type=monthly.Path, default=monthly.CONFIG_PATH)
    parser.add_argument(
        "--regions",
        help="comma-separated subset of the configured regions for this launch",
    )
    parser.add_argument(
        "--premium-regions",
        help=(
            "comma-separated regions for the premium twin only; defaults to the "
            "standard run's regions"
        ),
    )
    parser.add_argument("--trace-rate", type=submit.positive_int)
    parser.add_argument("--trace6-rate", type=submit.positive_int)
    parser.add_argument("--rr-rate", type=submit.positive_int)
    parser.add_argument(
        "--no-premium", action="store_true", help="submit the standard campaign only"
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.premium_regions and args.no_premium:
        build_parser().error("--premium-regions conflicts with --no-premium")
    schedule = monthly.load_schedule(args.config)
    configured = next(p for p in schedule.providers if p.provider == args.provider)
    if args.premium_regions and args.provider not in submit.ROUTING_TIER_ENV:
        build_parser().error(f"{args.provider} has no premium twin")

    standard, problem = resolve(with_regions(configured, args.regions))
    if standard is None:
        print(json.dumps({"provider": args.provider, **problem}, indent=2))
        return 1
    premium = None
    if not args.no_premium:
        premium = standard
        if args.premium_regions:
            premium, problem = resolve(with_regions(configured, args.premium_regions))
            if premium is None:
                print(json.dumps({"provider": args.provider, "twin": "premium",
                                  **problem}, indent=2))
                return 1

    rates = {"--trace-rate": args.trace_rate, "--trace6-rate": args.trace6_rate,
             "--rr-rate": args.rr_rate}
    print(f"{args.provider}: cycle {args.cycle}, standard {len(standard.regions)} regions"
          + (f", premium {len(premium.regions)} regions" if premium else ""))
    for submission in submissions(schedule, standard, args.cycle, rates, premium):
        code = submit.main([*submission, "--dry-run"] if args.dry_run else submission)
        if code:
            return code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
