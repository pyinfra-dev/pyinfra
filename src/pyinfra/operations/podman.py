"""
Operations for managing Podman containers, images, volumes, networks, and
registry authentication.

These operations are thin proxies around the equivalent Docker operations,
routing all commands through the ``podman`` CLI instead of ``docker``.

``podman`` does not provide a ``plugin`` command, so there is no
``podman.plugin`` proxy. ``podman.network`` does not support the ``--scope``,
``--ingress``, ``--attachable``, ``--aux-address`` and ``--ipam-opt`` flags;
passing any of them raises :class:`~pyinfra.api.exceptions.OperationError`.
"""

from __future__ import annotations

from pyinfra.api import operation
from pyinfra.api.exceptions import OperationError
from pyinfra.operations import docker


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
):
    """
    Manage Podman containers.

    Proxy around :func:`pyinfra.operations.docker.container`; every command
    runs through ``podman`` instead of ``docker`` (``docker_cmd`` is fixed
    to ``podman``).

    + container: container name or ID
    + image: image to run, ex: nginx:alpine
    + ports: list of port mappings (``host:container``)
    + networks: list of networks to attach the container to
    + volumes: list of volumes to mount
    + env_vars: list of environment variables
    + env_files: list of environment files
    + labels: label list to attach to the container
    + pull_always: always pull the image before creating the container
    + present: whether the container should exist
    + force: force removal and recreation of an existing container
    + start: start the container after creation, or stop it when ``False`` and
      the container is running
    + restart_policy: restart policy for the container
    + auto_remove: automatically remove the container when it exits
    + mounts: list of mount specifications
    + privileged: run the container in privileged mode
    + hostname: container hostname
    + entrypoint: entrypoint for the container
    + user: user to run the container as
    + cpus: CPU limit
    + memory: memory limit
    + extra_args: additional raw arguments to ``podman container create``
    + dns: list of DNS servers to be used by the container
    + command: custom command to run on container start
    """
    yield from docker.container._inner(
        container=container,
        image=image,
        ports=ports,
        networks=networks,
        volumes=volumes,
        env_vars=env_vars,
        env_files=env_files,
        labels=labels,
        pull_always=pull_always,
        present=present,
        force=force,
        start=start,
        restart_policy=restart_policy,
        auto_remove=auto_remove,
        mounts=mounts,
        privileged=privileged,
        hostname=hostname,
        entrypoint=entrypoint,
        user=user,
        cpus=cpus,
        memory=memory,
        extra_args=extra_args,
        dns=dns,
        command=command,
        docker_cmd="podman",
    )


@operation()
def image(image: str, present: bool = True, force: bool = False):
    """
    Manage Podman images.

    Proxy around :func:`pyinfra.operations.docker.image`; every command runs
    through ``podman`` instead of ``docker`` (``docker_cmd`` is fixed to
    ``podman``).

    + image: Image and tag ex: nginx:alpine
    + present: whether the Podman image should exist
    + force: always pull the image if present is True
    """
    yield from docker.image._inner(
        image=image,
        present=present,
        force=force,
        docker_cmd="podman",
    )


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
):
    """
    Build a Podman image from a Containerfile or Dockerfile.

    Proxy around :func:`pyinfra.operations.docker.build`; the build runs
    through ``podman build`` instead of ``docker build`` (``docker_cmd`` is
    fixed to ``podman``). Passing ``build_cmd`` overrides the command the
    build is invoked with, including the binary, so it can run a different
    engine.

    + path: build context (local directory or git/http URL)
    + tags: tag or list of tags to apply to the built image (maps to ``-t``)
    + dockerfile: path to the Dockerfile (maps to ``-f``; relative to the context)
    + build_args: ``--build-arg`` values as a mapping
    + labels: ``--label`` values as a mapping
    + target: ``--target`` stage for multi-stage Dockerfiles
    + platform: ``--platform`` (e.g. ``linux/amd64``)
    + network: ``--network`` (e.g. ``host``)
    + cache_from: not supported; ``podman build`` expects a plain cache
      repository, not the BuildKit backend specs this operation accepts —
      raises ``OperationError``
    + cache_to: not supported, for the same reason as ``cache_from`` —
      raises ``OperationError``
    + secrets: list of raw ``--secret`` specs
    + pull: pass ``--pull`` to always fetch newer base images
    + no_cache: pass ``--no-cache``
    + force: rebuild even if all provided tags already exist locally
    + builder: not supported by Podman; raises ``OperationError``
    + build_cmd: command used to invoke the build, defaults to ``podman build``
    """

    if builder is not None or cache_from is not None or cache_to is not None:
        raise OperationError(
            "podman.build does not support --builder, --cache-from or --cache-to: "
            "podman build has no --builder option, and its --cache-from/--cache-to "
            "take a plain cache repository rather than the BuildKit backend specs "
            "(e.g. ``type=registry,ref=...``) that docker.build accepts",
        )

    yield from docker.build._inner(
        path=path,
        tags=tags,
        dockerfile=dockerfile,
        build_args=build_args,
        labels=labels,
        target=target,
        platform=platform,
        network=network,
        cache_from=cache_from,
        cache_to=cache_to,
        secrets=secrets,
        pull=pull,
        no_cache=no_cache,
        force=force,
        builder=builder,
        build_cmd=build_cmd,
        docker_cmd="podman",
    )


@operation()
def volume(
    volume: str,
    driver: str = "",
    labels: list[str] | None = None,
    options: list[str] | None = None,
    present: bool = True,
):
    """
    Manage Podman volumes.

    Proxy around :func:`pyinfra.operations.docker.volume`; every command
    runs through ``podman`` instead of ``docker`` (``docker_cmd`` is fixed
    to ``podman``).

    + volume: volume name
    + driver: volume driver
    + labels: label list to attach to the volume
    + options: driver-specific options
    + present: whether the Podman volume should exist
    """
    yield from docker.volume._inner(
        volume=volume,
        driver=driver,
        labels=labels,
        options=options,
        present=present,
        docker_cmd="podman",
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
):
    """
    Manage Podman networks.

    Proxy around :func:`pyinfra.operations.docker.network`; every command
    runs through ``podman`` instead of ``docker`` (``docker_cmd`` is fixed
    to ``podman``).

    + network: network name
    + driver: network driver
    + gateway: IPv4 or IPv6 gateway for the master subnet
    + ip_range: allocate container IPs from a sub-range
    + ipam_driver: IP address management driver
    + subnet: subnet in CIDR format
    + scope: not supported by Podman; leave empty
    + aux_addresses: not supported by Podman; leave empty
    + opts: driver-specific options
    + ipam_opts: not supported by Podman; leave ``None``
    + labels: label list to attach to the network
    + ingress: not supported by Podman; leave ``False``
    + attachable: not supported by Podman; leave ``False``
    + internal: pass ``--internal`` to ``podman network create``
    + present: whether the Podman network should exist

    ``podman network create`` does not support ``--scope``, ``--ingress``,
    ``--attachable``, ``--aux-address`` or ``--ipam-opt``; passing any of
    them raises an ``OperationError``.
    """
    if scope or ingress or attachable or aux_addresses or ipam_opts:
        raise OperationError(
            "podman.network does not support --scope, --ingress, --attachable, "
            "--aux-address or --ipam-opt",
        )
    yield from docker.network._inner(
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
        docker_cmd="podman",
    )


@operation(is_idempotent=False)
def prune(all: bool = False, volumes: bool = False, filter: str = ""):
    """
    Prune unused Podman resources.

    Proxy around :func:`pyinfra.operations.docker.prune`; the command runs
    through ``podman system prune`` instead of ``docker system prune``
    (``docker_cmd`` is fixed to ``podman``).

    + all: remove all unused images, not just dangling ones
    + volumes: prune anonymous volumes
    + filter: provide filter values (e.g. ``label=<key>=<value>`` or ``until=24h``)

    This operation is not idempotent: it always shells out to Podman.
    """
    yield from docker.prune._inner(
        all=all,
        volumes=volumes,
        filter=filter,
        docker_cmd="podman",
    )


@operation(_hidden_args=("password",))
def login(username: str, password: str, server: str | None = None, force: bool = False):
    """
    Log in to a Podman registry.

    Proxy around :func:`pyinfra.operations.docker.login`; the command runs
    through ``podman login`` instead of ``docker login`` (``docker_cmd`` is
    fixed to ``podman``).

    Idempotency is checked against the auth files Podman resolves: the single
    file pinned by ``${REGISTRY_AUTH_FILE}`` or ``${DOCKER_CONFIG}``, or the
    runtime auth file, the XDG config auth file and the Docker config when
    neither is set. If the server is already present, the operation is a
    no-op. Use ``force=True`` to re-run the login command (e.g. after rotating
    credentials).

    + username: username to authenticate with
    + password: password to authenticate with
    + server: registry server to log in to (defaults to Docker Hub)
    + force: log in even if the auth file already has an entry for the server

    The password is piped to the ``login --password-stdin`` subcommand so it
    is not exposed on the command line, and is masked in pyinfra's command log.
    """
    yield from docker.login._inner(
        username=username,
        password=password,
        server=server,
        force=force,
        docker_cmd="podman",
    )


@operation()
def logout(server: str | None = None):
    """
    Log out of a Podman registry.

    Proxy around :func:`pyinfra.operations.docker.logout`; the command runs
    through ``podman logout`` instead of ``docker logout`` (``docker_cmd`` is
    fixed to ``podman``).

    No-ops when the server is not present in the file ``podman logout`` edits:
    the one pinned by ``${REGISTRY_AUTH_FILE}`` or ``${DOCKER_CONFIG}``, or the
    runtime auth file (``$XDG_RUNTIME_DIR/containers/auth.json``, or
    ``/run/containers/$(id -u)/auth.json`` when unset) when neither is set.

    + server: registry server to log out of (defaults to Docker Hub)
    """
    yield from docker.logout._inner(
        server=server,
        docker_cmd="podman",
    )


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
):
    """
    Deploy a Podman Compose stack on the target.

    Proxy around :func:`pyinfra.operations.docker.compose`; compose runs
    through ``podman compose`` instead of ``docker compose``
    (``compose_command`` is fixed to ``podman compose``).

    + project_directory: project directory on the target (maps to
      ``--project-directory``). Compose discovers ``compose.yaml`` /
      ``compose.yml`` / ``docker-compose.yaml`` / ``docker-compose.yml`` inside
      this directory by default, as :func:`docker.compose` does.
    + files: optional path or list of paths to specific compose file(s)
    + project_name: compose project name (maps to ``--project-name``)
    + present: ``True`` runs ``up -d``, ``False`` runs ``down``
    + pull: policy for ``up -d --pull`` (``None``, ``"always"``, ``"missing"``, ``"never"``)
    + build: pass ``--build`` on ``up``
    + force_recreate: pass ``--force-recreate`` on ``up``
    + remove_orphans: pass ``--remove-orphans`` on ``up`` / ``down``
    + remove_volumes: pass ``-v`` on ``down`` (only honored when ``present=False``)

    This operation is not idempotent from pyinfra's perspective: it always
    shells out to compose.
    """
    yield from docker.compose._inner(
        project_directory=project_directory,
        files=files,
        project_name=project_name,
        present=present,
        pull=pull,
        build=build,
        force_recreate=force_recreate,
        remove_orphans=remove_orphans,
        remove_volumes=remove_volumes,
        compose_command="podman compose",
    )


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
):
    """
    Run a command inside an existing Podman container (``podman exec``).

    Proxy around :func:`pyinfra.operations.docker.container_exec`; the
    command runs through ``podman exec`` instead of ``docker exec``
    (``docker_cmd`` is fixed to ``podman``).

    + container: name or ID of the target container
    + command: command to run. A string is run through the container's shell
      (``sh -c``) so pipes/redirects work; a list is passed straight through
      as ``argv`` with no shell
    + user: run as this user (maps to ``--user``)
    + workdir: working directory inside the container (maps to ``--workdir``)
    + env: environment variables to set (maps to repeated ``--env``)
    + detach: run in the background (maps to ``--detach``)
    + privileged: give extended privileges to the command (maps to ``--privileged``)
    + tty: allocate a pseudo-TTY (maps to ``--tty``)

    This operation is not idempotent: it always runs the command. The target
    container must already exist and be running.
    """
    yield from docker.container_exec._inner(
        container=container,
        command=command,
        user=user,
        workdir=workdir,
        env=env,
        detach=detach,
        privileged=privileged,
        tty=tty,
        docker_cmd="podman",
    )
