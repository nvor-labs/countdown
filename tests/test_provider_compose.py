"""The providers' compose file and console scripts agree, and the broker-backed providers stay off until the cutover.

renderer/deploy/docker-compose.providers.yml runs each Python provider from the one image by its `command`, a console
script in providers/pyproject.toml: one missing there would crash-loop on the host. The five providers moved from
countdown-server (they ask the broker's internal API, so they list internal.env) are in the compose profile
BROKER_PROFILE, which deploy.sh never turns on, so a deploy doesn't run them beside countdown-server's own copies. The
cutover turns them on by taking that profile out (see renderer/deploy/README.md).
"""

import tomllib
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).parent.parent
DEPLOY = ROOT / "renderer" / "deploy"
COMPOSE = DEPLOY / "docker-compose.providers.yml"
PYPROJECT = ROOT / "providers" / "pyproject.toml"
IMAGE = "ghcr.io/nvorkinn/countdown-providers:"

BROKER_PROFILE = "broker-providers"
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


def test_the_broker_providers_are_in_their_profile_and_nothing_else_is() -> None:
    """Exactly the five are in BROKER_PROFILE, alone; any other profiled service is dev's."""
    found = services()
    assert set(found) >= BROKER_PROVIDERS
    for name, service in found.items():
        if name in BROKER_PROVIDERS:
            assert service.get("profiles") == [BROKER_PROFILE], name
        else:
            assert BROKER_PROFILE not in service.get("profiles", []), name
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


def test_the_deploy_never_turns_the_broker_providers_profile_on() -> None:
    """Neither deploy.sh nor the workflow that runs it names the profile, so no deploy starts the five."""
    for path in (DEPLOY / "deploy.sh", ROOT / ".github" / "workflows" / "deploy.yml"):
        assert BROKER_PROFILE not in path.read_text(encoding="utf-8"), path
