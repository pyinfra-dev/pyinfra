"""
Facts about Docker containers, volumes and networks. These facts give you information from the view
of the current inventory host. See the :doc:`../connectors/docker` to use Docker containers as
inventory directly.
"""

from __future__ import annotations
import os
import json
import shlex

from typing_extensions import override

from pyinfra.api import FactBase, ShortFactBase


def _docker_cmd(kwargs: dict) -> str:
    # Shell-quote the executable so a hostile ``docker_cmd`` value cannot inject
    # syntax into fact commands or the ``command -v`` precondition check.
    return shlex.quote(kwargs.get("docker_cmd") or "docker")


def _docker_inspect_all(docker_cmd: str, resource: str, list_command: str) -> str:
    return f"""
    ids=$({docker_cmd} {list_command}) && [ -n "$ids" ] && {docker_cmd} {resource} inspect $ids || echo "[]"
    """.strip()


class DockerFactBase(FactBase):
    abstract = True

    docker_type: str

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return _docker_cmd(kwargs)

    @override
    def process(self, output):
        output = "".join(output)
        return json.loads(output)


class _DockerJsonLinesFactBase(FactBase):
    abstract = True

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return _docker_cmd(kwargs)

    @override
    def process(self, output):
        return [json.loads(line) for line in output if line.strip()]


class DockerSystemInfo(DockerFactBase):
    """
    Returns ``docker system info`` output in JSON format.
    """

    @override
    def command(self, *args, **kwargs) -> str:
        docker_cmd = _docker_cmd(kwargs)
        return f'{docker_cmd} system info --format="{{{{json .}}}}"'


class DockerVersion(FactBase[str]):
    """
    Returns the Docker version.
    """

    @override
    def requires_command(self, *args, **kwargs) -> str:
        return _docker_cmd(kwargs)

    @override
    def command(self, *args, **kwargs) -> str:
        docker_cmd = _docker_cmd(kwargs)
        return f"{docker_cmd} --version"

    @override
    def process(self, output):
        return "".join(output).replace("\n", "")


# All Docker objects
#


class DockerContainers(DockerFactBase):
    """
    Returns ``docker inspect`` output for all Docker containers.
    """

    @override
    def command(self, *args, **kwargs) -> str:
        docker_cmd = _docker_cmd(kwargs)
        return _docker_inspect_all(docker_cmd, "container", "ps -qa")


class DockerImages(DockerFactBase):
    """
    Returns ``docker inspect`` output for all Docker images.
    """

    @override
    def command(self, *args, **kwargs) -> str:
        docker_cmd = _docker_cmd(kwargs)
        return _docker_inspect_all(docker_cmd, "image", "images -q")


class DockerNetworks(DockerFactBase):
    """
    Returns ``docker inspect`` output for all Docker networks.
    """

    @override
    def command(self, *args, **kwargs) -> str:
        docker_cmd = _docker_cmd(kwargs)
        return (
            f"ids=$({docker_cmd} network ls -q) && "
            f'if [ -n "$ids" ]; then {docker_cmd} network inspect $ids; '
            f'else echo "[]"; fi'
        )


class DockerVolumes(DockerFactBase):
    """
    Returns ``docker inspect`` output for all Docker volumes.
    """

    @override
    def command(self, *args, **kwargs) -> str:
        docker_cmd = _docker_cmd(kwargs)
        return f'ids=$({docker_cmd} volume ls -q) && if [ -n "$ids" ]; then {docker_cmd} volume inspect $ids; else echo "[]"; fi'


class DockerPlugins(DockerFactBase):
    """
    Returns ``docker plugin inspect`` output for all Docker plugins.
    """

    @override
    def command(self, *args, **kwargs) -> str:
        docker_cmd = _docker_cmd(kwargs)
        return _docker_inspect_all(docker_cmd, "plugin", "plugin ls -q")


# Single Docker objects
#


class DockerSingleMixin(DockerFactBase):
    @override
    def command(self, object_id: str, docker_cmd: str = "docker") -> str:
        return (
            f"{shlex.quote(docker_cmd)} {self.docker_type} inspect "
            f"{shlex.quote(object_id)} 2>&- || true"
        )


class DockerContainer(DockerSingleMixin):
    """
    Returns ``docker inspect`` output for a single Docker container.
    """

    docker_type = "container"


class DockerImage(DockerSingleMixin):
    """
    Returns ``docker inspect`` output for a single Docker image.
    """

    docker_type = "image"


class DockerNetwork(DockerSingleMixin):
    """
    Returns ``docker inspect`` output for a single Docker network.
    """

    docker_type = "network"


class DockerVolume(DockerSingleMixin):
    """
    Returns ``docker inspect`` output for a single Docker container.
    """

    docker_type = "volume"


class DockerPlugin(DockerSingleMixin):
    """
    Returns ``docker plugin inspect`` output for a single Docker plugin.
    """

    docker_type = "plugin"


# Derived facts: extract specific slices from the full inspect output.
#


class DockerContainerEnvs(ShortFactBase):
    """
    Returns environment variables for all Docker containers, keyed by container ID.
    """

    fact = DockerContainers

    @override
    def process_data(self, data):
        result = {}
        for container in data or []:
            container_id = container.get("Id")
            env_list = (container.get("Config") or {}).get("Env") or []
            env: dict = {}
            for entry in env_list:
                key, _, value = entry.partition("=")
                env[key] = value
            result[container_id] = env
        return result


class DockerContainerLabels(ShortFactBase):
    """
    Returns labels for all Docker containers, keyed by container ID.
    """

    fact = DockerContainers

    @override
    def process_data(self, data):
        return {
            container.get("Id"): (container.get("Config") or {}).get("Labels") or {}
            for container in data or []
        }


class DockerContainerMounts(ShortFactBase):
    """
    Returns mounts for all Docker containers, keyed by container ID.
    """

    fact = DockerContainers

    @override
    def process_data(self, data):
        return {container.get("Id"): container.get("Mounts") or [] for container in data or []}


class DockerContainerNetworks(ShortFactBase):
    """
    Returns networks for all Docker containers, keyed by container ID.
    """

    fact = DockerContainers

    @override
    def process_data(self, data):
        return {
            container.get("Id"): ((container.get("NetworkSettings") or {}).get("Networks") or {})
            for container in data or []
        }


class DockerContainerPorts(ShortFactBase):
    """
    Returns published port bindings for all Docker containers, keyed by container ID.
    """

    fact = DockerContainers

    @override
    def process_data(self, data):
        return {
            container.get("Id"): ((container.get("NetworkSettings") or {}).get("Ports") or {})
            for container in data or []
        }


class DockerImageLabels(ShortFactBase):
    """
    Returns labels for all Docker images, keyed by image ID.
    """

    fact = DockerImages

    @override
    def process_data(self, data):
        return {
            image.get("Id"): (
                (image.get("Config") or {}).get("Labels")
                or (image.get("ContainerConfig") or {}).get("Labels")
                or {}
            )
            for image in data or []
        }


class DockerImageLayers(ShortFactBase):
    """
    Returns layer digests for all Docker images, keyed by image ID.
    """

    fact = DockerImages

    @override
    def process_data(self, data):
        return {
            image.get("Id"): (image.get("RootFS") or {}).get("Layers") or [] for image in data or []
        }


class DockerNetworkLabels(ShortFactBase):
    """
    Returns labels for all Docker networks, keyed by network ID.
    """

    fact = DockerNetworks

    @override
    def process_data(self, data):
        return {network.get("Id"): network.get("Labels") or {} for network in data or []}


class DockerVolumeLabels(ShortFactBase):
    """
    Returns labels for all Docker volumes, keyed by volume name.
    """

    fact = DockerVolumes

    @override
    def process_data(self, data):
        return {volume.get("Name"): volume.get("Labels") or {} for volume in data or []}


# Facts that need their own docker command.
#


class DockerContainerFsChanges(DockerFactBase):
    """
    Returns filesystem changes for a single container (``docker diff``) as a list of
    ``{"path": ..., "change": "A"|"C"|"D"}`` entries.
    """

    @override
    def command(self, container_id: str, docker_cmd: str = "docker") -> str:
        return f"{shlex.quote(docker_cmd)} container diff {shlex.quote(container_id)} 2>&- || true"

    @override
    def process(self, output):
        changes = []
        for line in output:
            line = line.rstrip("\n")
            if not line or " " not in line:
                continue
            change, _, path = line.partition(" ")
            changes.append({"change": change, "path": path})
        return changes


class DockerContainerProcesses(DockerFactBase):
    """
    Returns processes running inside a single container (``docker top``) as a list of
    column dicts. Column names follow the ``ps`` output header.
    """

    @override
    def command(self, container_id: str, docker_cmd: str = "docker") -> str:
        return f"{shlex.quote(docker_cmd)} container top {shlex.quote(container_id)} 2>&- || true"

    @override
    def process(self, output):
        lines = [line for line in (line.rstrip("\n") for line in output) if line]
        if not lines:
            return []
        header = lines[0].split()
        processes = []
        for line in lines[1:]:
            fields = line.split(None, len(header) - 1)
            if len(fields) < len(header):
                fields += [""] * (len(header) - len(fields))
            processes.append(dict(zip(header, fields)))
        return processes


class DockerContainerStats(_DockerJsonLinesFactBase):
    """
    Returns resource-usage stats for all running containers (``docker stats``) as a list
    of dicts (one entry per container).
    """

    @override
    def command(self, *args, **kwargs) -> str:
        docker_cmd = _docker_cmd(kwargs)
        return docker_cmd + " stats --no-stream --format '{{json .}}'"


class DockerImageHistory(_DockerJsonLinesFactBase):
    """
    Returns the layer history of a single image (``docker history``) as a list of dicts.
    """

    @override
    def command(self, image_id: str, docker_cmd: str = "docker") -> str:
        return (
            f"{shlex.quote(docker_cmd)} image history --no-trunc --format '{{{{json .}}}}' "
            f"{shlex.quote(image_id)} 2>&- || true"
        )


class DockerAuths(FactBase[list[str]]):
    """
    Returns the list of registry servers the current user is authenticated
    against.

    With ``docker_cmd="docker"`` the Docker config
    (``${DOCKER_CONFIG:-$HOME/.docker}/config.json``) is read.

    With ``docker_cmd="podman"`` the auth files Podman itself resolves are
    read. ``REGISTRY_AUTH_FILE`` and ``DOCKER_CONFIG`` each pin a single file,
    and Podman uses only that file when either is set; otherwise Podman reads
    the runtime auth file (``$XDG_RUNTIME_DIR/containers/auth.json``, or
    ``/run/containers/$(id -u)/auth.json`` when that variable is unset), the
    XDG config auth file
    (``${XDG_CONFIG_HOME:-$HOME/.config}/containers/auth.json``) and the
    Docker config (``${DOCKER_CONFIG:-$HOME/.docker}/config.json``).

    Returns an empty list if no config file exists or no auths are stored, or
    when the credentials are held by a credential helper: entries under
    ``credHelpers`` are resolved by an external binary that this command cannot
    invoke, so such a registry is not reported.

    + docker_cmd: Docker-compatible CLI to substitute for ``docker``
    + merged: when ``True`` (the default) the auths from every file Podman
      reads are merged, which is what ``docker.login`` relies on for
      idempotency. ``docker.logout`` passes ``False`` for Podman because
      ``podman logout`` only edits the pinned file, or the runtime auth file
      when neither variable is set.
    """

    @override
    def command(self, docker_cmd: str = "docker", merged: bool = True) -> str:
        if not os.path.basename(docker_cmd).startswith("podman"):
            auth_file = "${DOCKER_CONFIG:-$HOME/.docker}/config.json"
            return f'config="{auth_file}"; [ -r "$config" ] && cat "$config" || echo "{{}}"'

        # Mirror containers/image's auth-file resolution: `REGISTRY_AUTH_FILE`
        # becomes `AuthFilePath` and `DOCKER_CONFIG` becomes
        # `DockerCompatAuthFilePath`, and either one marks the path
        # user-specified, so Podman uses that single file and skips the
        # fallbacks. `merged=False` reads only the file `podman logout` edits:
        # the pinned one, or the runtime auth file when neither is set.
        #
        # The runtime auth file is `$XDG_RUNTIME_DIR/containers/auth.json`, but
        # the per-UID fallback is `/run/containers/<uid>/auth.json` - without
        # the extra `containers` segment, which `defaultPerUIDPathFormat`
        # already includes.
        #
        # Sources:
        # - getAuthFilePaths, where `userSpecifiedPath` skips the fallbacks:
        #   https://github.com/containers/image/blob/df7e80d2d19872b61f352a8a182ec934dc0c2346/pkg/docker/config/config.go#L143-L172
        # - getPathToAuthWithOS, the per-UID and XDG forms:
        #   https://github.com/containers/image/blob/df7e80d2d19872b61f352a8a182ec934dc0c2346/pkg/docker/config/config.go#L550-L588
        # - GetDefaultAuthFile, REGISTRY_AUTH_FILE over DOCKER_CONFIG:
        #   https://github.com/containers/common/blob/a5ccdae846b629b5ceaefa6ffd5c6511409c3487/pkg/auth/auth.go#L52-L65
        runtime_auth = (
            'if [ -n "${XDG_RUNTIME_DIR:-}" ]; then '
            'runtime="$XDG_RUNTIME_DIR/containers/auth.json"; else '
            'runtime="/run/containers/$(id -u)/auth.json"; fi; '
        )
        fallbacks = (
            ""
            if not merged
            else (
                ' "${XDG_CONFIG_HOME:-$HOME/.config}/containers/auth.json"'
                ' "${DOCKER_CONFIG:-$HOME/.docker}/config.json"'
            )
        )

        sep = "__PYINFRA_DOCKERAUTS__"
        return (
            'if [ -n "${REGISTRY_AUTH_FILE:-}" ]; then set -- "$REGISTRY_AUTH_FILE"; '
            'elif [ -n "${DOCKER_CONFIG:-}" ]; then set -- "$DOCKER_CONFIG/config.json"; '
            f'else {runtime_auth}set -- "$runtime"{fallbacks}; fi; '
            f'sep="{sep}"; '
            'for f in "$@"; do '
            '[ -r "$f" ] || continue; '
            'cat "$f"; printf "%s\\n" "$sep"; '
            "done"
        )

    @override
    def process(self, output: list[str]) -> list[str]:
        auths: dict[str, object] = {}
        for chunk in "".join(output).split("__PYINFRA_DOCKERAUTS__"):
            chunk = chunk.strip()
            if not chunk:
                continue
            try:
                data = json.loads(chunk)
            except json.JSONDecodeError:
                continue
            # A truncated or partial write can leave valid JSON that is not an
            # object, or an ``auths`` key that is not a mapping; skip those
            # rather than failing the host.
            if not isinstance(data, dict):
                continue
            auths_section = data.get("auths")
            if isinstance(auths_section, dict):
                auths.update(auths_section)
        return list(auths.keys())
