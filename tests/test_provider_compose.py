"""The providers' compose file and console scripts agree, and every deploy runs the broker-backed providers.

Both compose files' containers are locked down, on countdown-server's network rather than the host's.

renderer/deploy/docker-compose.providers.yml runs each Python provider from the one image by its `command`, a console
script in providers/pyproject.toml: one missing there would crash-loop on the host. The five providers moved from
countdown-server ask the broker's internal API, so they list internal.env, and are in no compose profile, so every
deploy starts them like the rest (only the `dev` profile's services are left out of production's).
"""

import tomllib
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parent.parent
DEPLOY = ROOT / "renderer" / "deploy"
COMPOSE = DEPLOY / "docker-compose.providers.yml"
RENDERER_COMPOSE = DEPLOY / "docker-compose.renderer.yml"
PYPROJECT = ROOT / "providers" / "pyproject.toml"
IMAGE = "ghcr.io/nvor-labs/countdown-providers:"

# The services that ask the broker's internal API, each named for its package (countdown_providers.<name>).
BROKER_PROVIDERS = {"glow", "nrk", "developer", "parcel", "music"}


def services() -> dict[str, dict[str, Any]]:
    """Return the compose file's services, by name."""
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]


def scripts() -> dict[str, str]:
    """Return providers/pyproject.toml's console scripts: name to `module:function`."""
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]["scripts"]


def env_files(service: dict[str, Any]) -> list[str]:
    """Return the file names of a service's env_file entries (`${SECRETS_DIR:?...}/<name>`)."""
    return [entry.rsplit("/", 1)[-1] for entry in service.get("env_file", [])]


def test_every_python_service_runs_a_declared_console_script_and_every_script_has_a_service() -> None:
    """The commands of the services on the providers' image are exactly the console scripts."""
    commands = {service["command"] for service in services().values() if service["image"].startswith(IMAGE)}
    assert commands == set(scripts())


def test_each_service_runs_the_script_named_for_it_and_logs_under_its_tag() -> None:
    """`<name>` runs `countdown-provider-<name>` and logs as `provider-<name>`."""
    for name, service in services().items():
        assert service["logging"]["options"]["tag"] == f"provider-{name}"
        if service["image"].startswith(IMAGE):
            assert service["command"] == f"countdown-provider-{name}"


def test_the_broker_providers_run_their_packages_mains() -> None:
    """Each broker-backed provider's console script is its package's main."""
    declared = scripts()
    for name in BROKER_PROVIDERS:
        assert declared[f"countdown-provider-{name}"] == f"countdown_providers.{name}.main:main"


def test_the_broker_providers_are_in_no_profile_and_only_dev_services_are() -> None:
    """Every deploy runs the five: they're in no profile, and any service that is in one is dev's."""
    found = services()
    assert set(found) >= BROKER_PROVIDERS
    for name, service in found.items():
        if name in BROKER_PROVIDERS:
            assert "profiles" not in service, name
        else:
            assert set(service.get("profiles", [])) <= {"dev"}, name


def test_only_the_broker_providers_get_the_internal_api_token() -> None:
    """internal.env (INTERNAL_API_TOKEN) is listed by the five, beside redis.env, and by no other service."""
    found = services()
    assert {name for name, service in found.items() if "internal.env" in env_files(service)} == BROKER_PROVIDERS
    for name in BROKER_PROVIDERS:
        assert env_files(found[name]) == ["redis.env", "internal.env"], name


def test_the_broker_providers_get_time_to_finish_a_cycle_when_stopped() -> None:
    """Each runs its shard as one batch, which SIGTERM lets finish: more than docker's default 10 s."""
    for name in BROKER_PROVIDERS:
        assert services()[name].get("stop_grace_period") == "60s", name


@pytest.mark.parametrize("compose", [COMPOSE, RENDERER_COMPOSE], ids=["providers", "renderer"])
def test_every_container_runs_locked_down(compose: Path) -> None:
    """None writes files or needs privileges, so none is granted any, and each has a limit on its memory."""
    for name, service in yaml.safe_load(compose.read_text(encoding="utf-8"))["services"].items():
        assert service["read_only"] is True, name
        assert service["cap_drop"] == ["ALL"], name
        assert service["security_opt"] == ["no-new-privileges:true"], name
        assert service["mem_limit"], name


@pytest.mark.parametrize("compose", [COMPOSE, RENDERER_COMPOSE], ids=["providers", "renderer"])
def test_every_container_reaches_countdown_server_by_name_on_its_network(compose: Path) -> None:
    """Not on the host's network: Redis (and the broker, for its providers) by name on countdown-server's."""
    found = yaml.safe_load(compose.read_text(encoding="utf-8"))
    assert found["networks"] == {"countdown_internal": {"external": True}}
    for name, service in found["services"].items():
        assert "network_mode" not in service, name
        assert "ports" not in service, name
        assert service["networks"] == ["countdown_internal"], name
        assert service["environment"]["REDIS_URL"] == "redis://redis:6379/0", name
        asks_the_broker = name in BROKER_PROVIDERS and compose == COMPOSE
        expected = "http://countdown-server:5001" if asks_the_broker else None
        assert service["environment"].get("BROKER_INTERNAL_URL") == expected, name


def test_the_workers_send_their_metrics_to_countdown_servers_fluent_bit() -> None:
    """By name too, with the path the exporter needs."""
    found = yaml.safe_load(RENDERER_COMPOSE.read_text(encoding="utf-8"))["services"]
    for name in ("worker-1", "worker-2"):
        assert found[name]["environment"]["METRICS_URL"] == "http://fluent-bit-otlp:4318/v1/metrics"
