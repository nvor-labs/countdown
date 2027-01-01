"""Smoke-test an image the way the cluster runs it: `dev/smoke_cluster.py countdown-providers` (or countdown-renderer).

It starts every workload that nvor-labs/cluster's manifests run on that image, side by side in Docker, on the local
image `<name>:ci`: the manifests' commands, settings, lockdown and limits, with stand-ins for the secrets. Each must
start its loop, keep going without a restart, and exit with 0 on SIGTERM. The render pool gets a Redis (REDIS_IMAGE)
too, and must draw a screen that's in it and no other.

A provider that asks the broker's internal API has up to two tokens to call it with in the cluster, and neither here:

- INTERNAL_API_TOKEN, from the Secret `internal`: empty, like every stand-in.
- An OAuth token from Pocket ID, which it gets by showing its pod's ServiceAccount token. The kubelet keeps that one in
  a folder mounted in the pod (a projected volume, read-only), and the OAUTH_ settings say where it is and where to
  trade it. The settings are passed on as they are, so the provider sets itself up as it does in the cluster. The folder
  is mounted read-only too, but empty: nothing here can make a token that Pocket ID would take, and the test's network
  has no way out to Pocket ID anyway.

So it has nothing to call the broker with: a call fails before anything is sent, as it does in the cluster when
Pocket ID gives no token and INTERNAL_API_TOKEN isn't set. It must still start and keep going.

The manifests are read from a checkout of cluster in `cluster/`, or in CLUSTER_DIR, with kubectl.
"""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

if TYPE_CHECKING:
    from collections.abc import Callable

type Manifest = dict[str, Any]

ROOT = Path(__file__).resolve().parent.parent
CLUSTER = Path(os.environ.get("CLUSTER_DIR") or ROOT / "cluster")
REGISTRY = "ghcr.io/nvor-labs"
PROVIDERS = "countdown-providers"
RENDERER = "countdown-renderer"

# The providers' console scripts that cluster has no workload for yet. cluster can only run a script once the releases
# on dev and production have it, so a new provider's is here until then (providers/README.md, "Adding a provider").
UNDEPLOYED: frozenset[str] = frozenset()

# What each image's processes log once they're up.
STARTED = {PROVIDERS: "Starting the ", RENDERER: "Starting the render "}
# How every container is locked down. One that isn't, or that has more, stops the test rather than run differently here.
LOCKDOWN = {
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
    "readOnlyRootFilesystem": True,
}
LOCKDOWN_ARGS = ["--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true"]

NETWORK = "countdown-smoke"
REDIS_PASSWORD = "ci"  # noqa: S105 -- a throwaway Redis's
POOLED, UNPOOLED = "ci0123456789", "ci9876543210"
WAIT_S = 30


def output(*command: str, check: bool = True, stderr: int | None = None) -> str:
    """Run a command and return what it wrote to stdout."""
    ran = subprocess.run(command, check=check, stdout=subprocess.PIPE, stderr=stderr, text=True)  # noqa: S603 -- ours
    return ran.stdout


def build(overlay: str = "countdown") -> list[Manifest]:
    """Return the manifests a folder of cluster builds: `countdown` is dev's, `prod/countdown` production's."""
    built = output("kubectl", "kustomize", str(CLUSTER / overlay))
    return [manifest for manifest in yaml.safe_load_all(built) if manifest]


def pod_spec(workload: Manifest) -> dict[str, Any]:
    """Return the spec of a workload's pods."""
    return workload["spec"]["template"]["spec"]


def running_on(image: str, manifests: list[Manifest]) -> list[Manifest]:
    """Return the workloads with a container on one of this repository's images, whatever its tag."""
    return [
        manifest
        for manifest in manifests
        if manifest["kind"] in {"Deployment", "StatefulSet"}
        and any(c["image"].partition(":")[0] == f"{REGISTRY}/{image}" for c in pod_spec(manifest)["containers"])
    ]


def stand_ins(manifests: list[Manifest]) -> dict[str, dict[str, str]]:
    """Return each Secret's keys, all empty but Redis's password: every process must start without the others.

    One with a generated value (`dataFrom`) names no keys, and nothing here reads it.
    """
    secrets = {
        manifest["metadata"]["name"]: {entry["secretKey"]: "" for entry in manifest["spec"].get("data", [])}
        for manifest in manifests
        if manifest["kind"] == "ExternalSecret"
    }
    secrets["redis"]["REDIS_PASSWORD"] = REDIS_PASSWORD
    return secrets


def undeployed(script: str, workloads: list[Manifest]) -> Manifest:
    """Return a workload for a provider that has none yet: the weather's, which has nothing of its own, renamed."""
    [plain] = [workload for workload in workloads if workload["metadata"]["name"] == "provider-weather"]
    [container] = pod_spec(plain)["containers"]
    template = {"spec": pod_spec(plain) | {"containers": [container | {"command": [script]}]}}
    return plain | {"metadata": {"name": script.removeprefix("countdown-")}, "spec": {"template": template}}


def pods(workload: Manifest) -> list[str]:
    """Return the names to run a workload's pods under. A Deployment's are all alike, so one stands for them."""
    name, spec = workload["metadata"]["name"], workload["spec"]
    if workload["kind"] == "Deployment":
        return [name]
    first = spec.get("ordinals", {}).get("start", 0)
    return [f"{name}-{first + index}" for index in range(spec["replicas"])]


def environment(container: dict[str, Any], pod: str, secrets: dict[str, dict[str, str]]) -> dict[str, str]:
    """Return a container's variables. Where one comes from a source this doesn't know, it raises."""
    found: dict[str, str] = {}
    for source in container.get("envFrom", []):
        found |= secrets[source["secretRef"]["name"]]
    for variable in container.get("env", []):
        match variable:
            case {"value": value}:
                found[variable["name"]] = value
            case {"valueFrom": {"secretKeyRef": {"name": secret, "key": key}}}:
                found[variable["name"]] = secrets[secret][key]
            case {"valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}}}:
                found[variable["name"]] = pod
            case _:
                message = f"{pod}: can't give it the variable {variable}"
                raise ValueError(message)
    return found


def run_args(workload: Manifest, pod: str, image: str, secrets: dict[str, dict[str, str]]) -> list[str]:
    """Return the arguments of the `docker run` that starts a pod as the cluster would, on the local image."""
    spec = pod_spec(workload)
    [container] = spec["containers"]
    if container.get("securityContext") != LOCKDOWN:
        message = f"{pod}: its securityContext is {container.get('securityContext')}, not {LOCKDOWN}"
        raise ValueError(message)
    # Restarted if it stops, as in the cluster, so a crash loop shows as restarts.
    args = [f"--name={pod}", f"--hostname={spec.get('hostname', pod)}", "--restart=unless-stopped", *LOCKDOWN_ARGS]
    # Kubernetes' 256Mi is Docker's 256m.
    args.append(f"--memory={container['resources']['limits']['memory'].removesuffix('i').lower()}")
    # Without a grace period of its own it gets Docker's 10 s, not Kubernetes' 30: none needs longer.
    if "terminationGracePeriodSeconds" in spec:
        args.append(f"--stop-timeout={spec['terminationGracePeriodSeconds']}")
    volumes = {volume["name"]: volume for volume in spec.get("volumes", [])}
    for mount in container.get("volumeMounts", []):
        match volumes[mount["name"]]:
            case {"emptyDir": _}:
                args.append(f"--tmpfs={mount['mountPath']}")
            # A ServiceAccount token and nothing else: the one a provider shows Pocket ID. Its folder is there, which
            # nothing can write to, as in the cluster, but with no token in it (see the top of this file).
            case {"projected": {"sources": [{"serviceAccountToken": _}]}}:
                args.append(f"--tmpfs={mount['mountPath']}:ro")
            case volume:
                message = f"{pod}: can't give it the volume {volume}"
                raise ValueError(message)
    args += [f"--env={name}={value}" for name, value in environment(container, pod, secrets).items()]
    # Kubernetes' command replaces the image's entrypoint, and its args the image's command.
    command = container.get("command", [])
    args += [f"--entrypoint={program}" for program in command[:1]]
    return [*args, image, *command[1:], *container.get("args", [])]


def docker(*args: str) -> str:
    """Run a docker command and return its output."""
    return output("docker", *args).strip()


def logs(pod: str) -> str:
    """Return what a container has logged so far."""
    return output("docker", "logs", pod, stderr=subprocess.STDOUT)


def redis(*args: str, check: bool = True) -> str:
    """Run a command in the render pool's Redis and return its answer."""
    client = ["docker", "exec", "redis", "redis-cli", "-a", REDIS_PASSWORD, "--no-auth-warning"]
    return output(*client, *args, check=check).strip()


def kept_going(pod: str) -> bool:
    """Return whether a container is running and never restarted."""
    return docker("inspect", "-f", "{{.State.Running}} {{.RestartCount}}", pod) == "true 0"


def wait_for(condition: Callable[[], bool]) -> bool:
    """Wait up to WAIT_S for a condition, and return whether it came true."""
    for _ in range(WAIT_S):
        if condition():
            return True
        time.sleep(1)
    return condition()


def start_redis() -> None:
    """Start the render pool's Redis."""
    server = ["redis-server", "--requirepass", REDIS_PASSWORD, "--save", ""]
    docker("run", "-d", "--name=redis", f"--network={NETWORK}", os.environ["REDIS_IMAGE"], *server)
    if not wait_for(lambda: redis("PING", check=False) == "PONG"):
        sys.exit("::error::Redis didn't start")


def drawing_problems() -> list[str]:
    """Queue a screen that's in the pool, with nothing set up but the clock, and one that isn't. Return what's wrong."""
    fixture = json.loads((ROOT / "api/src/countdown_api/fixtures/config_store.json").read_text(encoding="utf-8"))
    redis("SET", f"v1:config:{POOLED}", json.dumps(fixture["value"] | {"tfl": {"stop_ids": []}}))
    redis("HSET", "v1:render:screens", POOLED, "ci-smoke")
    redis("LPUSH", "v1:render:jobs", POOLED, UNPOOLED)
    problems = []
    if not wait_for(lambda: redis("HEXISTS", f"v1:frame:{POOLED}", "etag") == "1"):
        problems.append("the render pool didn't draw the pooled screen")
    if redis("EXISTS", f"v1:frame:{UNPOOLED}") != "0":
        problems.append("the render pool drew a screen that isn't in it")
    return problems


def loop_problems(names: list[str], started: str) -> list[str]:
    """Return which containers never started their loop, or stopped or restarted since."""
    problems = []
    for name in names:
        logged = logs(name)
        if started not in logged:
            last = (logged.strip().splitlines() or ["it logged nothing"])[-1]
            problems.append(f"{name} didn't start its loop: {last}")
        elif not kept_going(name):
            problems.append(f"{name} stopped by itself")
    return problems


def stop_problems(names: list[str]) -> list[str]:
    """Stop the containers, print their logs, and return which didn't exit with 0."""
    docker("stop", *names)
    problems = []
    for name in names:
        print(f"::group::{name}\n{logs(name)}\n::endgroup::")
        code = docker("inspect", "-f", "{{.State.ExitCode}}", name)
        if code != "0":
            problems.append(f"{name} exited with {code}, not 0")
    return problems


def main(image: str) -> int:
    """Run everything the cluster runs on the image, print what's wrong, and return the exit status."""
    manifests = build()
    workloads = running_on(image, manifests)
    if image == PROVIDERS:
        workloads += [undeployed(script, workloads) for script in sorted(UNDEPLOYED)]
    secrets = stand_ins(manifests)
    runs = {pod: run_args(workload, pod, f"{image}:ci", secrets) for workload in workloads for pod in pods(workload)}
    names = list(runs)
    if len(names) < 2:  # noqa: PLR2004 -- both images run more than one
        sys.exit(f"::error::cluster runs only {names} on {image}")

    # No way out: no API, and for the providers no Redis either.
    docker("network", "create", "--internal", NETWORK)
    try:
        if image == RENDERER:
            start_redis()
        with ThreadPoolExecutor() as pool:
            list(
                pool.map(lambda args: docker("run", "-d", "--pull=never", f"--network={NETWORK}", *args), runs.values())
            )
        print(f"Started {len(names)}: {' '.join(names)}", flush=True)
        for name in names:
            wait_for(lambda name=name: STARTED[image] in logs(name) or not kept_going(name))
        problems = drawing_problems() if image == RENDERER else []
        problems += loop_problems(names, STARTED[image])
        problems += stop_problems(names)
    finally:
        output("docker", "rm", "-f", "redis", *names, check=False, stderr=subprocess.DEVNULL)
        docker("network", "rm", NETWORK)
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
