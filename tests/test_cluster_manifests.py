"""The manifests in nvor-labs/cluster and this repository agree on what runs, on dev and in production.

They're read as the cluster gets them, built with kubectl, from a checkout in `cluster/` or in CLUSTER_DIR. Without one
these tests skip, except in CI, where they fail.
"""

import os
import shutil
import tomllib

import pytest
import smoke_cluster
from smoke_cluster import PROVIDERS, RENDERER, UNDEPLOYED, pod_spec, running_on

BIKES = "countdown-provider-bikes"
# The providers that ask the broker's internal API, each named for its package (countdown_providers.<name>).
BROKER_PROVIDERS = {"glow", "nrk", "developer", "parcel", "music"}
BROKER_WORKLOADS = {f"provider-{name}" for name in BROKER_PROVIDERS}


def scripts():
    """Return providers/pyproject.toml's console scripts: name to `module:function`."""
    pyproject = smoke_cluster.ROOT / "providers" / "pyproject.toml"
    return tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["scripts"]


def missing():
    """Return why the manifests can't be built here, or None."""
    if not (smoke_cluster.CLUSTER / "countdown").is_dir():
        return f"no checkout of nvor-labs/cluster in {smoke_cluster.CLUSTER}: clone it there, or set CLUSTER_DIR"
    if shutil.which("kubectl") is None:
        return "kubectl, which builds cluster's manifests, isn't installed"
    return None


@pytest.fixture(scope="session", params=["countdown", "prod/countdown"], ids=["dev", "production"])
def manifests(request):
    if reason := missing():
        if os.environ.get("CI"):
            pytest.fail(reason)
        pytest.skip(reason)
    return smoke_cluster.build(request.param)


@pytest.fixture
def workloads(manifests):
    """Everything that runs on this repository's images, by name."""
    found = [workload for image in (PROVIDERS, BIKES, RENDERER) for workload in running_on(image, manifests)]
    return {workload["metadata"]["name"]: workload for workload in found}


def container(workload):
    [only] = pod_spec(workload)["containers"]
    return only


def variables(workload):
    """Return the variables a workload is given by value."""
    return {variable["name"]: variable.get("value") for variable in container(workload)["env"]}


def secrets(workload):
    """Return the Secrets a workload reads, whole or a key of."""
    whole = {source["secretRef"]["name"] for source in container(workload).get("envFrom", [])}
    sources = [variable.get("valueFrom", {}) for variable in container(workload)["env"]]
    return whole | {source["secretKeyRef"]["name"] for source in sources if "secretKeyRef" in source}


def test_the_broker_providers_run_their_packages_mains():
    declared = scripts()
    for name in BROKER_PROVIDERS:
        assert declared[f"countdown-provider-{name}"] == f"countdown_providers.{name}.main:main"


def test_every_console_script_has_a_workload_and_every_workload_runs_one(manifests):
    commands = [container(workload)["command"] for workload in running_on(PROVIDERS, manifests)]
    deployed = {script for [script] in commands}
    assert len(commands) == len(deployed)
    assert deployed - set(scripts()) == set(), "cluster runs scripts that providers/pyproject.toml doesn't have"
    assert set(scripts()) - deployed - UNDEPLOYED == set(), "cluster's countdown/providers.yaml doesn't run these"


def test_only_scripts_without_a_workload_are_listed_as_undeployed(manifests):
    deployed = {container(workload)["command"][0] for workload in running_on(PROVIDERS, manifests)}
    assert set(scripts()) >= UNDEPLOYED
    assert deployed & UNDEPLOYED == set(), "cluster runs these now: take them out of UNDEPLOYED in dev/smoke_cluster.py"


def test_each_provider_is_named_for_its_script(manifests):
    """Its logs go by the workload's name."""
    for workload in running_on(PROVIDERS, manifests):
        assert container(workload)["command"] == [f"countdown-{workload['metadata']['name']}"]


def test_the_bikes_and_the_render_pool_run(manifests):
    assert [workload["metadata"]["name"] for workload in running_on(BIKES, manifests)] == ["provider-bikes"]
    pool = {
        workload["metadata"]["name"]: container(workload)["command"] for workload in running_on(RENDERER, manifests)
    }
    assert pool == {"render-worker": ["countdown-render-worker"], "render-ticker": ["countdown-render-ticker"]}


def test_none_is_turned_off(workloads):
    assert set(workloads) >= BROKER_WORKLOADS
    for name, workload in workloads.items():
        assert workload["spec"].get("replicas", 1) >= 1, name


def test_only_the_broker_providers_get_the_internal_api_and_its_token(workloads):
    assert {name for name, workload in workloads.items() if "internal" in secrets(workload)} == BROKER_WORKLOADS
    for name in BROKER_WORKLOADS:
        assert secrets(workloads[name]) == {"redis", "internal"}, name
    for name, workload in workloads.items():
        expected = "http://countdown-server:5001" if name in BROKER_WORKLOADS else None
        assert variables(workload).get("BROKER_INTERNAL_URL") == expected, name
        assert "INTERNAL_API_TOKEN" not in variables(workload), name


def test_the_internal_api_token_is_in_no_other_secret_they_read(manifests, workloads):
    keys = smoke_cluster.stand_ins(manifests)
    assert "INTERNAL_API_TOKEN" in keys["internal"]
    others = {secret for workload in workloads.values() for secret in secrets(workload)} - {"internal"}
    for secret in others:
        assert "INTERNAL_API_TOKEN" not in keys[secret], secret


def test_the_broker_providers_get_time_to_finish_a_cycle_when_stopped(workloads):
    """Each runs its shard as one batch, which SIGTERM lets finish: more than Kubernetes' 30 s."""
    for name in BROKER_WORKLOADS:
        assert pod_spec(workloads[name])["terminationGracePeriodSeconds"] >= 60, name


def test_every_container_is_locked_down(workloads):
    """None writes files or needs privileges, so none is granted any, and each has a limit on its memory."""
    for name, workload in workloads.items():
        assert container(workload)["securityContext"] == smoke_cluster.LOCKDOWN, name
        assert container(workload)["resources"]["limits"]["memory"], name
        volumes = [set(volume) - {"name"} for volume in pod_spec(workload).get("volumes", [])]
        assert volumes == [{"emptyDir"}], name


def test_every_container_reaches_redis_by_name_and_is_off_the_hosts_network(workloads):
    for name, workload in workloads.items():
        assert not pod_spec(workload).get("hostNetwork"), name
        assert "ports" not in container(workload), name
        assert variables(workload)["REDIS_URL"] == "redis://redis:6379/0", name


def test_the_workers_send_their_metrics_to_fluent_bit(workloads):
    """By name too, with the path the exporter needs."""
    assert variables(workloads["render-worker"])["METRICS_URL"] == "http://fluent-bit-otlp:4318/v1/metrics"
