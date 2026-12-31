"""
Manager Docker containers, volumes and networks. These operations allow you to manage Docker from
the view of the current inventory host. See the :doc:`../connectors/docker` to use Docker containers
as inventory directly.
"""

from __future__ import annotations

import os
import shlex

from pyinfra import host
from pyinfra.api import HiddenValue, OperationError, QuoteString, StringCommand, operation
from pyinfra.facts.docker import (
    DockerAuths,
    DockerContainer,
    DockerImage,
    DockerNetwork,
    DockerPlugin,
    DockerVolume,
)

from .util.docker import ContainerSpec, handle_docker, parse_image_reference

DOCKER_HUB_SERVER = "https://index.docker.io/v1/"

# The keys containers/image can store for Docker Hub, all of which it collapses
# to ``docker.io`` when it enumerates stored logins.
_DOCKER_HUB_KEYS = frozenset({"docker.io", "index.docker.io", "registry-1.docker.io"})


def _normalize_registry_key(key: str) -> str:
    """
    Reduce an auth-file key to the key containers/image matches it against.

    Mirrors ``normalizeAuthFileKey`` and ``normalizeRegistry`` in containers/image,
    plus the ``index.docker.io`` -> ``docker.io`` remap that ``GetAllCredentials``
    applies while listing logins. A key carrying an ``http{s}://`` prefix loses
    the prefix and everything after the first ``/``, so
    ``https://index.docker.io/v1/`` and ``docker.io`` name the same registry;
    a bare key is returned unchanged.
    """
    for prefix in ("http://", "https://"):
        if key.startswith(prefix):
            key = key[len(prefix) :].partition("/")[0]
            break
    return "docker.io" if key in _DOCKER_HUB_KEYS else key


def _target_servers(server: str | None) -> frozenset[str]:
    """
    Normalised registry keys that count as an existing login to ``server``.

    Keys are compared after ``_normalize_registry_key`` because neither CLI
    stores Docker Hub under one spelling: Docker writes the URL form,
    ``podman login`` writes the key it was given, and ``prepareForEdit`` only
    rewrites ``docker.io`` to the URL form when ``DOCKER_CONFIG`` pins a
    Docker-compatible file.

    ``podman login`` with no registry argument stores the first
    ``unqualified-search-registries`` entry from ``registries.conf`` rather than
    Docker Hub, and ``podman logout`` resolves the default the same way. That
    entry is not necessarily Docker Hub: Fedora puts
    ``registry.fedoraproject.org`` first and RHEL ``registry.access.redhat.com``,
    with ``docker.io`` third on both. On such a host a no-argument Podman login
    is treated as absent and re-runs, and a no-argument logout reports
    "Not logged in" and skips the command, leaving the credentials in place.
    Pass ``server`` explicitly to check a specific registry.

    Sources for the rules above:
    - ``defaultRegistryWhenUnspecified``, shared by login and logout:
      https://github.com/containers/common/blob/a5ccdae846b629b5ceaefa6ffd5c6511409c3487/pkg/auth/auth.go#L392-L402
    - ``GetAllCredentials``, which normalises every stored key:
      https://github.com/containers/image/blob/df7e80d2d19872b61f352a8a182ec934dc0c2346/pkg/docker/config/config.go#L70-L103
    - ``prepareForEdit``, which rewrites ``docker.io`` only under
      ``DockerCompatAuthFilePath``:
      https://github.com/containers/image/blob/df7e80d2d19872b61f352a8a182ec934dc0c2346/pkg/docker/config/config.go#L501-L525
    - the shipped vendor search lists:
      https://github.com/podman-container-tools/container-libs/blob/common/v0.70.0/common/rpm/00-fedora-registries.conf
      https://github.com/podman-container-tools/container-libs/blob/common/v0.70.0/common/rpm/00-rhel-registries.conf
    """
    # ``login``/``logout`` treat an empty ``server`` as "unspecified" (they fall
    # back to ``DOCKER_HUB_SERVER`` for the message and omit the registry
    # argument), so match that here rather than searching for an empty key.
    if server:
        return frozenset({_normalize_registry_key(server)})
    return frozenset({"docker.io"})


@operation()
def container(
    container: str,
    image: str = "",
    ports: list[str] | None = None,
    networks: list[str] | None = None,
    volumes: list[str] | None = None,
    env_vars: list[str] | None = None,
    env_files: list[str] | None = None,
    labels: list[str] | None = None,
    pull_always: bool = False,
    present: bool = True,
    force: bool = False,
    start: bool = True,
    restart_policy: str | None = None,
    auto_remove: bool = False,
    mounts: list[str] | None = None,
    privileged: bool = False,
    hostname: str | None = None,
    entrypoint: str | None = None,
    user: str | None = None,
    cpus: float | None = None,
    memory: str | None = None,
    extra_args: list[str] | None = None,
    dns: list[str] | None = None,
    command: str | None = None,
    docker_cmd: str = "docker",
):
    """
    Manage Docker containers

    + container: name to identify the container
    + image: container image and tag ex: nginx:alpine
    + networks: network list to attach on container
    + ports: port list to expose
    + volumes: volume list to map on container
    + env_vars: environment variable list to inject on container
    + env_files: list of files containing environment variables to inject on container
    + labels: Label list to attach to the container
    + pull_always: force image pull
    + force: remove a container with same name and create a new one
    + present: whether the container should be up and running
    + start: start or stop the container
    + restart_policy: restart policy to apply when a container exits
    + auto_remove: automatically remove the container and its associated anonymous volumes when it exits
    + mounts: list of ``--mount`` specifications (e.g. ``type=bind,source=/src,target=/app``)
    + privileged: give extended privileges to the container
    + hostname: container hostname
    + entrypoint: override the default entrypoint
    + user: username or UID to run as
    + cpus: number of CPUs (e.g. ``1.5``)
    + memory: memory limit (e.g. ``512m``, ``1g``)
    + extra_args: list of additional raw arguments passed to ``docker container create``
    + dns: list of dns servers to be used by the container
    + command: custom command to run on container start
    + docker_cmd: Docker-compatible CLI to substitute for ``docker`` (e.g. ``podman``)

    **Examples:**

    .. code:: python

        from pyinfra.operations import docker
        # Run a container
        docker.container(
            name="Deploy Nginx container",
            container="nginx",
            image="nginx:alpine",
            ports=["80:80"],
            present=True,
            force=True,
            networks=["proxy", "services"],
            volumes=["nginx_data:/usr/share/nginx/html"],
            pull_always=True,
            restart_policy="unless-stopped",
            auto_remove=True,
        )

        # Run a container with mounts and resource limits
        docker.container(
            name="Deploy app container",
            container="myapp",
            image="myapp:latest",
            mounts=["type=bind,source=/host/data,target=/app/data"],
            privileged=True,
            hostname="myapp-host",
            entrypoint="/bin/sh",
            user="1000:1000",
            cpus=2.0,
            memory="512m",
            extra_args=["--cap-add", "NET_ADMIN"],
        )

        # Stop a container
        docker.container(
            name="Stop Nginx container",
            container="nginx",
            start=False,
        )

        # Start a container
        docker.container(
            name="Start Nginx container",
            container="nginx",
            start=True,
        )

        # Run a custom command on container start
        # Note: you can omit the shell (sh -c) to use the default shell of the container
        docker.container(
            name="Run a custom command",
            container="alpine",
            command="sh -c 'echo Whatever you want'",
        )
    """

    want_spec = ContainerSpec(
        image,
        ports or list(),
        networks or list(),
        volumes or list(),
        env_vars or list(),
        env_files or list(),
        labels or list(),
        pull_always,
        restart_policy,
        auto_remove,
        mounts or list(),
        privileged,
        hostname,
        entrypoint,
        user,
        cpus,
        memory,
        extra_args or list(),
        dns or list(),
        command,
    )
    existent_container = host.get_fact(DockerContainer, object_id=container, docker_cmd=docker_cmd)

    container_spec_changes = want_spec.diff_from_inspect(existent_container)

    is_running = (
        (existent_container[0]["State"]["Status"] == "running")
        if existent_container and existent_container[0]
        else False
    )
    recreating = existent_container and (force or container_spec_changes)
    removing = existent_container and not present

    do_remove = recreating or removing
    do_create = (present and not existent_container) or recreating
    do_start = present and start and (recreating or not is_running)
    do_stop = not start and not removing and is_running

    if not existent_container and not present:
        host.noop(f"Container '{container}' is not present.")

    if do_remove:
        yield handle_docker(
            resource="container",
            command="remove",
            container=container,
            docker_cmd=docker_cmd,
        )

    if do_create:
        yield handle_docker(
            resource="container",
            command="create",
            container=container,
            spec=want_spec,
            docker_cmd=docker_cmd,
        )

    if do_start:
        yield handle_docker(
            resource="container",
            command="start",
            container=container,
            docker_cmd=docker_cmd,
        )

    if do_stop:
        yield handle_docker(
            resource="container",
            command="stop",
            container=container,
            docker_cmd=docker_cmd,
        )


@operation()
def image(image: str, present: bool = True, force: bool = False, docker_cmd: str = "docker"):
    """
    Manage Docker images

    + image: Image and tag ex: nginx:alpine
    + present: whether the Docker image should exist
    + force: always pull the image if present is True
    + docker_cmd: Docker-compatible CLI to substitute for ``docker`` (e.g. ``podman``)

    **Examples:**

    .. code:: python

        # Pull a Docker image
        docker.image(
            name="Pull nginx image",
            image="nginx:alpine",
            present=True,
        )

        # Remove a Docker image
        docker.image(
            name="Remove nginx image",
            image:"nginx:image",
            present=False,
        )
    """
    image_info = parse_image_reference(image)
    if present:
        if force:
            # always pull the image if force is True
            yield handle_docker(
                resource="image",
                command="pull",
                image=image,
                docker_cmd=docker_cmd,
            )
            return
        else:
            existent_image = host.get_fact(DockerImage, object_id=image, docker_cmd=docker_cmd)
            if image_info.digest:
                # If a digest is specified, we must ensure the exact image is present
                if existent_image:
                    host.noop(f"Image with digest {image_info.digest} already exists!")
                else:
                    yield handle_docker(
                        resource="image",
                        command="pull",
                        image=image,
                        docker_cmd=docker_cmd,
                    )
            elif image_info.tag == "latest" or not image_info.tag:
                # If the tag is 'latest' or not specified, always pull to ensure freshness
                yield handle_docker(
                    resource="image",
                    command="pull",
                    image=image,
                    docker_cmd=docker_cmd,
                )
            else:
                # For other tags, check if the image exists
                if existent_image:
                    host.noop(f"Image with tag {image_info.tag} already exists!")
                else:
                    yield handle_docker(
                        resource="image",
                        command="pull",
                        image=image,
                        docker_cmd=docker_cmd,
                    )
    else:
        existent_image = host.get_fact(DockerImage, object_id=image, docker_cmd=docker_cmd)
        if existent_image:
            yield handle_docker(
                resource="image",
                command="remove",
                image=image,
                docker_cmd=docker_cmd,
            )
        else:
            host.noop(f"There is no {image} image!")


@operation()
def build(
    path: str,
    tags: str | list[str] | None = None,
    dockerfile: str | None = None,
    build_args: dict[str, str] | None = None,
    labels: dict[str, str] | None = None,
    target: str | None = None,
    platform: str | None = None,
    network: str | None = None,
    cache_from: str | list[str] | None = None,
    cache_to: str | list[str] | None = None,
    secrets: list[str] | None = None,
    pull: bool = False,
    no_cache: bool = False,
    force: bool = False,
    builder: str | None = None,
    build_cmd: str | None = None,
    docker_cmd: str = "docker",
):
    """
    Build a Docker image from a context directory or URL.

    + path: build context (local directory or git/http URL)
    + tags: tag or list of tags to apply to the built image (maps to ``-t``)
    + dockerfile: path to the Dockerfile (maps to ``-f``; relative to the context)
    + build_args: ``--build-arg`` values as a mapping
    + labels: ``--label`` values as a mapping
    + target: ``--target`` stage for multi-stage Dockerfiles
    + platform: ``--platform`` (e.g. ``linux/amd64``)
    + network: ``--network`` (e.g. ``host``)
    + cache_from: ``--cache-from`` value or list of values; accepts image
      references and full backend specs (e.g. ``type=registry,ref=...``,
      ``type=gha``, ``type=local,src=/tmp/.buildx-cache``)
    + cache_to: ``--cache-to`` value or list of values; same backend syntax as
      ``cache_from`` (BuildKit / ``docker buildx build`` only)
    + secrets: list of raw ``--secret`` specs (e.g. ``id=mysecret,src=/run/secret``)
    + pull: pass ``--pull`` to always fetch newer base images
    + no_cache: pass ``--no-cache``
    + force: rebuild even if all provided tags already exist locally
    + builder: optional name passed via ``--builder`` to select a buildx
      builder instance (BuildKit only)
    + build_cmd: command used to invoke the build, defaults to ``docker build``
      with ``docker_cmd`` substituted and shell-quoted; set to
      ``"docker buildx build"`` to force BuildKit
    + docker_cmd: Docker-compatible CLI to substitute for ``docker`` (e.g. ``podman``)

    Idempotency is tag-based: when ``tags`` is provided and ``force`` is false, the
    operation no-ops if every tag already exists on the target. Without ``tags``
    the build always runs (Docker's own layer cache still applies).

    **Examples:**

    .. code:: python

        from pyinfra.operations import docker

        # Build and tag a local context
        docker.build(
            name="Build app image",
            path="/srv/app",
            tags=["app:1.0", "app:latest"],
            build_args={"VERSION": "1.0"},
            pull=True,
        )

        # BuildKit cross-platform build from a custom Dockerfile,
        # using a named buildx builder and a registry cache backend
        docker.build(
            name="Build multi-arch app",
            path="/srv/app",
            tags="registry.io/app:arm64",
            dockerfile="docker/Dockerfile.prod",
            platform="linux/arm64",
            build_cmd="docker buildx build",
            builder="multiarch",
            cache_from="type=registry,ref=registry.io/app:cache",
            cache_to="type=registry,ref=registry.io/app:cache,mode=max",
        )
    """
    if build_cmd is None:
        build_cmd = f"{shlex.quote(docker_cmd)} build"

    if not path:
        raise OperationError("docker.build requires a context path")

    tag_list: list[str] = (
        [tags] if isinstance(tags, str) else list(tags) if tags is not None else []
    )
    cache_from_list: list[str] = (
        [cache_from]
        if isinstance(cache_from, str)
        else list(cache_from)
        if cache_from is not None
        else []
    )
    cache_to_list: list[str] = (
        [cache_to] if isinstance(cache_to, str) else list(cache_to) if cache_to is not None else []
    )

    if tag_list and not force:
        missing = [
            tag
            for tag in tag_list
            if not host.get_fact(DockerImage, object_id=tag, docker_cmd=docker_cmd)
        ]
        if not missing:
            host.noop(f"Image(s) {', '.join(tag_list)} already exist!")
            return

    command_bits: list[str | QuoteString] = [build_cmd]
    if builder:
        command_bits.extend(["--builder", QuoteString(builder)])
    for tag in tag_list:
        command_bits.extend(["-t", QuoteString(tag)])
    if dockerfile:
        command_bits.extend(["-f", QuoteString(dockerfile)])
    for key, value in (build_args or {}).items():
        command_bits.extend(["--build-arg", QuoteString(f"{key}={value}")])
    for key, value in (labels or {}).items():
        command_bits.extend(["--label", QuoteString(f"{key}={value}")])
    if target:
        command_bits.extend(["--target", QuoteString(target)])
    if platform:
        command_bits.extend(["--platform", QuoteString(platform)])
    if network:
        command_bits.extend(["--network", QuoteString(network)])
    for cache in cache_from_list:
        command_bits.extend(["--cache-from", QuoteString(cache)])
    for cache in cache_to_list:
        command_bits.extend(["--cache-to", QuoteString(cache)])
    for secret in secrets or []:
        command_bits.extend(["--secret", QuoteString(secret)])
    if pull:
        command_bits.append("--pull")
    if no_cache:
        command_bits.append("--no-cache")
    command_bits.append(QuoteString(path))

    yield StringCommand(*command_bits)


@operation()
def volume(
    volume: str,
    driver: str = "",
    labels: list[str] | None = None,
    options: list[str] | None = None,
    present: bool = True,
    docker_cmd: str = "docker",
):
    """
    Manage Docker volumes

    + volume: Volume name
    + driver: Docker volume storage driver
    + labels: Label list to attach in the volume
    + options: Driver-specific options
    + present: whether the Docker volume should exist
    + docker_cmd: Docker-compatible CLI to substitute for ``docker`` (e.g. ``podman``)

    **Examples:**

    .. code:: python

        # Create a Docker volume
        docker.volume(
            name="Create nginx volume",
            volume="nginx_data",
            present=True
        )
    """

    existent_volume = host.get_fact(DockerVolume, object_id=volume, docker_cmd=docker_cmd)

    if present:
        if existent_volume:
            host.noop("Volume already exists!")
            return

        yield handle_docker(
            resource="volume",
            command="create",
            volume=volume,
            driver=driver,
            labels=labels,
            options=options,
            present=present,
            docker_cmd=docker_cmd,
        )

    else:
        if existent_volume is None:
            host.noop(f"There is no {volume} volume!")
            return

        yield handle_docker(
            resource="volume",
            command="remove",
            volume=volume,
            docker_cmd=docker_cmd,
        )


@operation()
def network(
    network: str,
    driver: str = "",
    gateway: str = "",
    ip_range: str = "",
    ipam_driver: str = "",
    subnet: str = "",
    scope: str = "",
    aux_addresses: dict[str, str] | None = None,
    opts: list[str] | None = None,
    ipam_opts: list[str] | None = None,
    labels: list[str] | None = None,
    ingress: bool = False,
    attachable: bool = False,
    present: bool = True,
    internal: bool = False,
    docker_cmd: str = "docker",
):
    """
    Manage docker networks

    + network: Network name
    + driver: Network driver ex: bridge or overlay
    + gateway: IPv4 or IPv6 Gateway for the master subnet
    + ip_range: Allocate container ip from a sub-range
    + ipam_driver: IP Address Management Driver
    + subnet: Subnet in CIDR format that represents a network segment
    + scope: Control the network's scope
    + aux_addresses: named aux addresses for the network
    + opts: Set driver specific options
    + ipam_opts: Set IPAM driver specific options
    + labels: Label list to attach in the network
    + ingress: Create swarm routing-mesh network
    + attachable: Enable manual container attachment
    + present: whether the Docker network should exist
    + internal: restrict external connectivity for the network
    + docker_cmd: Docker-compatible CLI to substitute for ``docker`` (e.g. ``podman``)

    Existing networks are not reconfigured when their options differ.

    **Examples:**

    .. code:: python

        # Create Docker network
        docker.network(
            network="nginx",
            attachable=True,
            present=True,
        )
    """
    existent_network = host.get_fact(DockerNetwork, object_id=network, docker_cmd=docker_cmd)

    if present:
        if existent_network:
            host.noop(f"Network {network} already exists!")
            return

        yield handle_docker(
            resource="network",
            command="create",
            network=network,
            driver=driver,
            gateway=gateway,
            ip_range=ip_range,
            ipam_driver=ipam_driver,
            subnet=subnet,
            scope=scope,
            aux_addresses=aux_addresses,
            opts=opts,
            ipam_opts=ipam_opts,
            labels=labels,
            ingress=ingress,
            attachable=attachable,
            internal=internal,
            present=present,
            docker_cmd=docker_cmd,
        )

    else:
        if existent_network is None:
            host.noop(f"Network {network} does not exist!")
            return

        yield handle_docker(
            resource="network",
            command="remove",
            network=network,
            docker_cmd=docker_cmd,
        )


@operation(is_idempotent=False)
def prune(
    all: bool = False,
    volumes: bool = False,
    filter: str = "",
    docker_cmd: str = "docker",
):
    """
    Execute a docker system prune.

    + all: Remove all unused images not just dangling ones
    + volumes: Prune anonymous volumes
    + filter: Provide filter values (e.g. "label=<key>=<value>" or "until=24h")
    + docker_cmd: Docker-compatible CLI to substitute for ``docker`` (e.g. ``podman``)

    **Examples:**

    .. code:: python

        # Remove dangling images
        docker.prune(
            name="remove dangling images",
        )

        # Remove all images and volumes
        docker.prune(
            name="Remove all images and volumes",
            all=True,
            volumes=True,
        )

        # Remove images older than 90 days
        docker.prune(
            name="Remove unused older than 90 days",
            filter="until=2160h"
        )
    """

    yield handle_docker(
        resource="system",
        command="prune",
        all=all,
        volumes=volumes,
        filter=filter,
        docker_cmd=docker_cmd,
    )


@operation()
def plugin(
    plugin: str,
    alias: str | None = None,
    present: bool = True,
    enabled: bool = True,
    plugin_options: dict[str, str] | None = None,
    docker_cmd: str = "docker",
):
    """
    Manage Docker plugins

    + plugin: Plugin name
    + alias: Alias for the plugin (optional)
    + present: Whether the plugin should be installed
    + enabled: Whether the plugin should be enabled
    + plugin_options: Options to pass to the plugin
    + docker_cmd: Docker-compatible CLI to substitute for ``docker`` (e.g. ``podman``)

    **Examples:**

    .. code:: python

        # Install and enable a Docker plugin
        docker.plugin(
            name="Install and enable a Docker plugin",
            plugin="username/my-awesome-plugin:latest",
            alias="my-plugin",
            present=True,
            enabled=True,
            plugin_options={"option1": "value1", "option2": "value2"},
        )
    """
    plugin_name = alias if alias else plugin
    existent_plugin = host.get_fact(DockerPlugin, object_id=plugin_name, docker_cmd=docker_cmd)
    if existent_plugin:
        existent_plugin = existent_plugin[0]

    if present:
        if existent_plugin:
            existing_options: dict[str, str] = {}
            if plugin_options:
                existing_options_raw = existent_plugin.get("Settings", {}).get("Env", {})
                if isinstance(existing_options_raw, list):
                    existing_options = dict(
                        option.split("=", 1) for option in existing_options_raw if "=" in option
                    )
                else:
                    existing_options = existing_options_raw
            plugin_options_different = plugin_options and existing_options != plugin_options
            if plugin_options_different:
                # Update options on existing plugin
                if existent_plugin["Enabled"]:
                    yield handle_docker(
                        resource="plugin",
                        command="disable",
                        plugin=plugin_name,
                        docker_cmd=docker_cmd,
                    )
                yield handle_docker(
                    resource="plugin",
                    command="set",
                    plugin=plugin_name,
                    enabled=enabled,
                    existent_options=existing_options,
                    required_options=plugin_options,
                    docker_cmd=docker_cmd,
                )
                if enabled:
                    yield handle_docker(
                        resource="plugin",
                        command="enable",
                        plugin=plugin_name,
                        docker_cmd=docker_cmd,
                    )
            else:
                # Options are the same, check if enabled state is different
                if existent_plugin["Enabled"] == enabled:
                    host.noop(
                        f"Plugin '{plugin_name}' is already installed with the same options "
                        f"and {'enabled' if enabled else 'disabled'}."
                    )
                    return
                else:
                    command = "enable" if enabled else "disable"
                    yield handle_docker(
                        resource="plugin",
                        command=command,
                        plugin=plugin_name,
                        docker_cmd=docker_cmd,
                    )
        else:
            yield handle_docker(
                resource="plugin",
                command="install",
                plugin=plugin,
                alias=alias,
                enabled=enabled,
                plugin_options=plugin_options,
                docker_cmd=docker_cmd,
            )
    else:
        if not existent_plugin:
            host.noop(f"Plugin '{plugin_name}' is not installed.")
            return
        yield handle_docker(
            resource="plugin",
            command="remove",
            plugin=plugin_name,
            docker_cmd=docker_cmd,
        )


@operation(_hidden_args=("password",))
def login(
    username: str,
    password: str,
    server: str | None = None,
    force: bool = False,
    docker_cmd: str = "docker",
):
    """
    Log in to a Docker registry.

    + username: username to authenticate with
    + password: password to authenticate with
    + server: registry server to log in to (defaults to Docker Hub for Docker,
      and to Podman's first ``unqualified-search-registries`` entry)
    + force: re-run the login command even if already authenticated
    + docker_cmd: Docker-compatible CLI to substitute for ``docker`` (e.g. ``podman``)

    Idempotency is checked against the auth files the CLI resolves:
    ``${DOCKER_CONFIG:-$HOME/.docker}/config.json`` for Docker, and for Podman
    the single file pinned by ``${REGISTRY_AUTH_FILE}`` or ``${DOCKER_CONFIG}``,
    otherwise the runtime auth file (``$XDG_RUNTIME_DIR/containers/auth.json``,
    or ``/run/containers/$(id -u)/auth.json`` when unset),
    ``${XDG_CONFIG_HOME:-$HOME/.config}/containers/auth.json`` and
    ``${DOCKER_CONFIG:-$HOME/.docker}/config.json``. If the server is already
    present, the operation is a no-op. Use ``force=True`` to re-run the login
    command (e.g. after rotating credentials). A registry whose credentials come
    from a ``credHelpers`` helper rather than the auth file is not seen, so it
    re-runs the login on every deploy.

    The password is piped to the ``login --password-stdin`` subcommand so it is not
    exposed on the command line, and is masked in pyinfra's command log.

    **Examples:**

    .. code:: python

        from pyinfra.operations import docker

        # Log in to a private registry
        docker.login(
            name="Log in to private registry",
            server="myregistry.io:5000",
            username="ci",
            password="s3cret",
        )

        # Log in to Docker Hub
        docker.login(
            name="Log in to Docker Hub",
            username="ci",
            password="s3cret",
        )
    """
    if not username:
        raise OperationError("docker.login requires a username")
    if not password:
        raise OperationError("docker.login requires a password")

    target_server = server or DOCKER_HUB_SERVER

    if not force:
        existing_auths = host.get_fact(DockerAuths, docker_cmd=docker_cmd)
        if not _target_servers(server).isdisjoint(map(_normalize_registry_key, existing_auths)):
            host.noop(f"Already logged in to Docker registry {target_server}")
            return

    command_bits: list[str | QuoteString] = [
        "printf '%s'",
        QuoteString(HiddenValue(password)),
        "|",
        QuoteString(docker_cmd),
        "login",
        "--username",
        QuoteString(username),
        "--password-stdin",
    ]
    if server:
        command_bits.append(QuoteString(server))

    yield StringCommand(*command_bits)


@operation()
def logout(server: str | None = None, docker_cmd: str = "docker"):
    """
    Log out of a Docker registry.

    + server: registry server to log out of (defaults to Docker Hub for Docker,
      and to Podman's first ``unqualified-search-registries`` entry)
    + docker_cmd: Docker-compatible CLI to substitute for ``docker`` (e.g. ``podman``)

    No-ops when the server is not present in the file the logout command
    edits: ``${DOCKER_CONFIG:-$HOME/.docker}/config.json`` for Docker, and for
    Podman the file pinned by ``${REGISTRY_AUTH_FILE}`` or ``${DOCKER_CONFIG}``,
    or the runtime auth file (``$XDG_RUNTIME_DIR/containers/auth.json``, or
    ``/run/containers/$(id -u)/auth.json`` when unset) when neither is set.
    Entries in the other Podman auth files are not removed by
    ``podman logout`` and are therefore treated as logged out for Podman.
    A registry whose credentials are held by a credential helper
    (``credHelpers``) is likewise treated as logged out, since
    ``DockerAuths`` cannot query the helper.

    **Examples:**

    .. code:: python

        from pyinfra.operations import docker

        # Log out of a private registry
        docker.logout(
            name="Log out of private registry",
            server="myregistry.io:5000",
        )

        # Log out of Docker Hub
        docker.logout(name="Log out of Docker Hub")
    """
    target_server = server or DOCKER_HUB_SERVER

    # `podman logout` only edits the Podman auth file, so Docker-config-only
    # entries are not removed by it. The no-op check looks only at that file
    # so a futile `podman logout` is not re-run on every deploy.
    existing_auths = host.get_fact(
        DockerAuths,
        docker_cmd=docker_cmd,
        merged=not os.path.basename(docker_cmd).startswith("podman"),
    )
    if _target_servers(server).isdisjoint(map(_normalize_registry_key, existing_auths)):
        host.noop(f"Not logged in to Docker registry {target_server}")
        return

    command_bits: list[str | QuoteString] = [QuoteString(docker_cmd), "logout"]
    if server:
        command_bits.append(QuoteString(server))

    yield StringCommand(*command_bits)


@operation(is_idempotent=False)
def compose(
    project_directory: str,
    files: str | list[str] | None = None,
    project_name: str | None = None,
    present: bool = True,
    pull: str | None = None,
    build: bool = False,
    force_recreate: bool = False,
    remove_orphans: bool = True,
    remove_volumes: bool = False,
    compose_command: str = "docker compose",
):
    """
    Deploy a Docker Compose stack on the target.

    + project_directory: project directory on the target (maps to
      ``--project-directory``). Compose discovers ``compose.yaml`` /
      ``compose.yml`` / ``docker-compose.yaml`` / ``docker-compose.yml`` inside
      this directory by default.
    + files: optional path or list of paths to specific compose file(s) on the
      target (maps to ``-f``); use this to override the default discovery or to
      layer overrides.
    + project_name: compose project name (maps to ``--project-name``; defaults
      to compose's own default — typically the basename of ``project_directory``)
    + present: ``True`` runs ``up -d``, ``False`` runs ``down``
    + pull: policy for ``up -d --pull`` (``None``, ``"always"``, ``"missing"``, ``"never"``)
    + build: pass ``--build`` on ``up``
    + force_recreate: pass ``--force-recreate`` on ``up``
    + remove_orphans: pass ``--remove-orphans`` on ``up`` / ``down``
    + remove_volumes: pass ``-v`` on ``down`` (only honored when ``present=False``)
    + compose_command: compose binary to invoke; use ``"docker-compose"`` for v1

    This operation is not idempotent from pyinfra's perspective: it always shells out
    to compose. Docker itself skips services whose definition has not changed, so
    re-runs are safe and cheap.

    ``_env`` and ``_chdir`` are the standard pyinfra global operation kwargs and
    work here without any special handling, which is useful for compose variable
    interpolation.

    **Examples:**

    .. code:: python

        from pyinfra.operations import docker, files

        # Upload the compose file then bring the stack up using compose's
        # default discovery (looks for compose.yaml / docker-compose.yml in
        # the project directory)
        files.put(
            name="Upload compose file",
            src="files/docker-compose.yml",
            dest="/srv/app/docker-compose.yml",
        )
        docker.compose(
            name="Deploy app stack",
            project_directory="/srv/app",
            project_name="app",
            _env={"DIR_STORAGE": "/srv/app/data"},
        )

        # Layer a base compose file with an override
        docker.compose(
            name="Deploy app stack with override",
            project_directory="/srv/app",
            files=["docker-compose.yml", "docker-compose.prod.yml"],
        )

        # Tear the stack down, including named volumes
        docker.compose(
            name="Remove app stack",
            project_directory="/srv/app",
            project_name="app",
            present=False,
            remove_volumes=True,
        )
    """
    if not project_directory:
        raise OperationError("docker.compose requires a project_directory")

    if pull is not None and pull not in ("always", "missing", "never"):
        raise OperationError(
            'docker.compose pull must be one of None, "always", "missing", "never"',
        )

    file_list: list[str] = (
        [files] if isinstance(files, str) else list(files) if files is not None else []
    )

    command_bits: list[str | QuoteString] = [compose_command]
    command_bits.extend(["--project-directory", QuoteString(project_directory)])
    if project_name:
        command_bits.extend(["--project-name", QuoteString(project_name)])
    for compose_file in file_list:
        command_bits.extend(["-f", QuoteString(compose_file)])

    if present:
        command_bits.append("up -d")
        if pull:
            command_bits.extend(["--pull", pull])
        if build:
            command_bits.append("--build")
        if force_recreate:
            command_bits.append("--force-recreate")
        if remove_orphans:
            command_bits.append("--remove-orphans")
    else:
        command_bits.append("down")
        if remove_volumes:
            command_bits.append("-v")
        if remove_orphans:
            command_bits.append("--remove-orphans")

    yield StringCommand(*command_bits)


@operation(is_idempotent=False)
def container_exec(
    container: str,
    command: str | list[str],
    user: str | None = None,
    workdir: str | None = None,
    env: dict[str, str] | None = None,
    detach: bool = False,
    privileged: bool = False,
    tty: bool = False,
    docker_cmd: str = "docker",
):
    """
    Run a command inside an existing Docker container (``docker exec``).

    + container: name or ID of the target container
    + command: command to run. A string is run through the container's shell
      (``sh -c``) so pipes/redirects work; a list is passed straight through as
      ``argv`` with no shell
    + user: run as this user (maps to ``--user``)
    + workdir: working directory inside the container (maps to ``--workdir``)
    + env: environment variables to set (maps to repeated ``--env``)
    + detach: run in the background (maps to ``--detach``)
    + privileged: give extended privileges to the command (maps to ``--privileged``)
    + tty: allocate a pseudo-TTY (maps to ``--tty``)
    + docker_cmd: Docker-compatible CLI to substitute for ``docker`` (e.g. ``podman``)

    This operation is not idempotent: it always runs the command. The target
    container must already exist and be running.

    **Examples:**

    .. code:: python

        from pyinfra.operations import docker

        # Run a shell command (pipes/redirects work)
        docker.container_exec(
            name="Migrate the database",
            container="app",
            command="./manage.py migrate 2>&1 | tee /var/log/migrate.log",
        )

        # Pass an explicit argv (no shell)
        docker.container_exec(
            name="Touch a file as appuser",
            container="app",
            command=["touch", "/srv/ready"],
            user="appuser",
            workdir="/srv",
            env={"STAGE": "prod"},
        )
    """
    if not container:
        raise OperationError("docker.container_exec requires a container")

    if not command:
        raise OperationError("docker.container_exec requires a command")

    command_bits: list[str | QuoteString] = [QuoteString(docker_cmd), "exec"]

    if detach:
        command_bits.append("--detach")
    if privileged:
        command_bits.append("--privileged")
    if tty:
        command_bits.append("--tty")
    if user is not None:
        command_bits.extend(["--user", QuoteString(user)])
    if workdir is not None:
        command_bits.extend(["--workdir", QuoteString(workdir)])
    for key, value in (env or {}).items():
        command_bits.extend(["--env", QuoteString(f"{key}={value}")])

    command_bits.append(QuoteString(container))

    if isinstance(command, list):
        command_bits.extend(QuoteString(arg) for arg in command)
    else:
        command_bits.extend(["sh -c", QuoteString(command)])

    yield StringCommand(*command_bits)
