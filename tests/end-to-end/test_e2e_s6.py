import random
import pytest
import testinfra
import testinfra.host


# only build the image once, not every time a test is run
@pytest.fixture(scope="module", autouse=True)
def s6_docker_image(helpers):
    helpers.run(
        " ".join(
            [
                "docker buildx build",
                # TODO how to build image without using host network?
                "--network host",
                "--tag pyinfra-test-alpine-s6-overlay",
                "tests/end-to-end/s6",
            ]
        )
    )
    yield
    # remove the image after test run completed
    # TODO does keeping the image have benefits?
    # helpers.run("docker image rm pyinfra-test-alpine-s6-overlay")


# create a new container from the image for each test and remove it after the test
@pytest.fixture(autouse=True)
def new_s6_docker_container(helpers, request):
    docker_container_id, _ = helpers.run(
        " ".join(
            [
                "docker container run",
                f"--name {request.node.name}_" + "".join(random.choices("0123456789abcdef", k=6)),
                "-d",
                "pyinfra-test-alpine-s6-overlay",
            ]
        )
    )
    # remove additional newline appended
    docker_container_id = docker_container_id.strip()
    try:
        yield docker_container_id
    finally:
        helpers.run(f"docker container kill {docker_container_id}")
        # helpers.run(f"docker container rm {docker_container_id}")


# present=True where a set did not exist previously
@pytest.mark.end_to_end
@pytest.mark.end_to_end_s6
@pytest.mark.end_to_end_docker
def test_e2e_s6_manage_set_create(helpers):
    def check(host: testinfra.host.Host):
        assert host.file("/var/lib/s6-rc/repository/sources/new_set").exists

    helpers.run_container_test_host(
        "pyinfra-test-alpine-s6-overlay",
        "s6.manage_set the_set=new_set accept_frontend_warning=True",
        check,
    )


@pytest.mark.end_to_end
@pytest.mark.end_to_end_s6
@pytest.mark.end_to_end_docker
def test_e2e_s6_manage_set_delete(helpers):
    def check(host: testinfra.host.Host):
        assert not host.file("/var/lib/s6-rc/repository/sources/current").exists

    helpers.run_container_test_host(
        "pyinfra-test-alpine-s6-overlay",
        "s6.manage_set the_set=current present=False",
        check,
    )


@pytest.mark.end_to_end
@pytest.mark.end_to_end_s6
@pytest.mark.end_to_end_docker
def test_e2e_s6_set_copy(helpers):
    def check(host: testinfra.host.Host):
        assert (
            host.file("/var/lib/s6-rc/repository/sources/current").sha256sum
            == host.file("/var/lib/s6-rc/repository/sources/copy_of_current").sha256sum
        )

    helpers.run_container_test_host(
        "pyinfra-test-alpine-s6-overlay",
        "s6.set_copy dest=copy_of_current source=current repodir=/var/lib/s6-rc/repository",
        check,
    )


@pytest.mark.end_to_end
@pytest.mark.end_to_end_s6
@pytest.mark.end_to_end_docker
def test_e2e_s6_set_copy_idempotence(helpers, new_s6_docker_container):
    host = testinfra.get_host(f"docker://{new_s6_docker_container}")
    helpers.run_check_output(
        f"pyinfra -y @docker/{new_s6_docker_container} "
        + "s6.set_copy dest=copy_of_current source=current repodir=/var/lib/s6-rc/repository",
        expected_lines=["docker build complete"]
    )
    stat_pre = {}
    f = host.file("/var/lib/s6-rc/repository/sources/copy_of_current")
    stat_pre["mtime"] = f.mtime
    stat_pre["sha256sum"] = f.sha256sum
    helpers.run_check_output(
        f"pyinfra -y @docker/{new_s6_docker_container} "
        + "s6.set_copy dest=copy_of_current source=current repodir=/var/lib/s6-rc/repository",
        expected_lines=["docker build complete"]
    )
    stat_post = {}
    f = host.file("/var/lib/s6-rc/repository/sources/copy_of_current")
    stat_post["mtime"] = f.mtime
    stat_post["sha256sum"] = f.sha256sum

    assert stat_pre == stat_post


@pytest.mark.end_to_end
@pytest.mark.end_to_end_s6
@pytest.mark.end_to_end_docker
def test_e2e_s6_manage_set_prescriptions(helpers, new_s6_docker_container):
    helpers.run_check_output(
        f"pyinfra -y @docker/{new_s6_docker_container} "
        + 's6.manage_set \'[[], {"prescriptions": {"dbus-srv": "usable", "dbus-log": "usable", "polkit-srv": "usable", "polkit-log": "usable", "nix-daemon-srv": "active", "nix-daemon-log": "usable", "darkhttpd-srv": "active", "darkhttpd-log": "active"}}]\'',
        expected_lines=["docker build complete"],
    )

    host = testinfra.get_host(f"docker://{new_s6_docker_container}")
    status = host.check_output("s6-rc-set-status -r /var/lib/s6-rc/repository current")

    assert {
        "dbus-srv/usable",
        "dbus-log/usable",
        "polkit-srv/usable",
        "polkit-log/usable",
        "nix-daemon-srv/active",
        "nix-daemon-log/active",
        "darkhttpd-srv/active",
        "darkhttpd-log/active",
    } <= set(status.splitlines())


@pytest.mark.end_to_end
@pytest.mark.end_to_end_s6
@pytest.mark.end_to_end_docker
def test_e2e_s6_manage_set_commit(helpers, new_s6_docker_container):
    host = testinfra.get_host(f"docker://{new_s6_docker_container}")
    # should be automatically created by s6 repo init by the Dockerfile
    # old_mtime = host.file("/var/lib/s6-rc/repository/compiled/current").mtime
    assert not host.file("/var/lib/s6-rc/repository/compiled/current").exists
    helpers.run_check_output(
        f"pyinfra -y @docker/{new_s6_docker_container} "
        + 's6.manage_set \'[[], {"the_set": "current", "do_commit": true, "prescriptions": {"darkhttpd-srv": "active", "darkhttpd-log": "active"}}]\'',
        expected_lines=["docker build complete"],
    )

    assert host.file("/var/lib/s6-rc/repository/compiled/current").exists


# TODO tooling issue, "s6-rc-set-install: fatal: set current is not up-to-date; commit it first""
@pytest.mark.end_to_end
@pytest.mark.end_to_end_s6
@pytest.mark.end_to_end_docker
def test_e2e_s6_manage_set_commit_install(helpers, new_s6_docker_container):
    host = testinfra.get_host(f"docker://{new_s6_docker_container}")
    status_pre = host.check_output("s6-rc -c list")
    # enable nix-daemon and live install it
    helpers.run_check_output(
        f"pyinfra --debug -y @docker/{new_s6_docker_container} "
        + 's6.manage_set \'[[], {"the_set": "current", "do_commit": true, "do_install": true, "prescriptions": {"nix-daemon-srv": "active", "nix-daemon-log": "active"}}]\'',
        expected_lines=["docker build complete"],
    )
    status_post = host.check_output("s6-rc -c list")

    # nix daemon is down before the operation
    assert {
        "nix-daemon-srv/longrun//down/",
        "nix-daemon-log/longrun//down/",
    } <= set(status_pre.splitlines())
    # nix daemon is running after the operation
    assert {
        "nix-daemon-srv/longrun//up/",
        "nix-daemon-log/longrun//up/",
    } <= set(status_post.splitlines())


@pytest.mark.end_to_end
@pytest.mark.end_to_end_s6
@pytest.mark.end_to_end_docker
def test_e2e_s6_service_stop_multi(helpers):
    def check(host: testinfra.host.Host):
        status = host.check_output("s6-rc -c list")
        # assert "dbus-srv/longrun/down/explicit" in status.splitlines()
        assert {
            "nix-daemon-srv/longrun//down/",
            "nix-daemon-log/longrun//down/",
            "polkit-srv/longrun//down/",
            "polkit-log/longrun//down/",
            "dbus-srv/longrun//down/",
            "dbus-log/longrun//down/",
        } <= set(status.splitlines())

    helpers.run_container_test_host(
        "pyinfra-test-alpine-s6-overlay",
        's6.service \'[[["nix-daemon-srv", "nix-daemon-log", "polkit-srv", "polkit-log", "dbus-srv", "dbus-log"]], {"running": false}]\'',
        check,
    )


@pytest.mark.end_to_end
@pytest.mark.end_to_end_s6
@pytest.mark.end_to_end_docker
def test_e2e_s6_service_start_multi_idempotence(helpers, new_s6_docker_container):
    host = testinfra.get_host(f"docker://{new_s6_docker_container}")

    # test if it starts the services
    helpers.run_check_output(
        f"pyinfra -y @docker/{new_s6_docker_container} "
        + 's6.service \'[[["nix-daemon-srv", "nix-daemon-log"]], {"running": true}]\'',
        expected_lines=["docker build complete"],
    )
    status = host.check_output("s6-rc -a list")
    assert {
        "dbus-srv",
        "dbus-log",
        "polkit-srv",
        "polkit-log",
        "nix-daemon-srv",
        "nix-daemon-log",
    } <= set(status.splitlines())

    # test for idempotence
    helpers.run_check_output(
        f"pyinfra -y @docker/{new_s6_docker_container} "
        + 's6.service \'[[["nix-daemon-srv", "nix-daemon-log"]], {"running": true}]\'',
        expected_lines=["docker build complete"],
    )
    status_new = host.check_output("s6-rc -a list")
    assert status == status_new


@pytest.mark.end_to_end
@pytest.mark.end_to_end_s6
@pytest.mark.end_to_end_docker
def test_e2e_s6_service_enable_multi_idempotence(helpers, new_s6_docker_container):
    host = testinfra.get_host(f"docker://{new_s6_docker_container}")

    # base test
    host.run_expect([0], "s6 set disable nix-daemon-srv nix-daemon-log darkhttpd-srv darkhttpd-log")
    helpers.run_check_output(
        f"pyinfra -y @docker/{new_s6_docker_container} "
        + 's6.service \'[[["nix-daemon-srv", "nix-daemon-log", "darkhttpd-srv", "darkhttpd-log"]], {"enabled": true}]\'',
        expected_lines=["docker build complete"],
    )
    old_enabled = host.check_output(
        "s6 set status nix-daemon-srv nix-daemon-log darkhttpd-srv darkhttpd-log"
    )

    assert {
        "nix-daemon-srv/active",
        "nix-daemon-log/active",
        "darkhttpd-srv/active",
        "darkhttpd-log/active",
    } <= set(old_enabled.splitlines())

    # idempotence
    new_enabled = host.check_output(
        "s6 set status nix-daemon-srv nix-daemon-log darkhttpd-srv darkhttpd-log"
    )

    assert set(old_enabled.splitlines()) == set(new_enabled.splitlines())


@pytest.mark.end_to_end
@pytest.mark.end_to_end_s6
@pytest.mark.end_to_end_docker
def test_e2e_s6_service_disable_multi(helpers, new_s6_docker_container):
    host = testinfra.get_host(f"docker://{new_s6_docker_container}")
    status_pre = host.check_output("s6-rc-set-status current")
    helpers.run_check_output(
        f"pyinfra -y @docker/{new_s6_docker_container} "
        + 's6.service \'[[["polkit-srv", "polkit-log"]], {"enabled": false}]\'',
        expected_lines=["docker build complete"],
    )
    status_post = host.check_output("s6-rc-set-status current")

    # before: polkit was enabled
    assert {
        "polkit-srv/active",
        "polkit-log/active",
    } <= set(status_pre.splitlines())
    # after: polkit has been disabled
    assert {
        "polkit-srv/usable",
        "polkit-log/usable",
    } <= set(status_post.splitlines())


@pytest.mark.end_to_end
@pytest.mark.end_to_end_s6
@pytest.mark.end_to_end_docker
def test_e2e_s6_service_enable_always_multi(helpers, new_s6_docker_container):
    host = testinfra.get_host(f"docker://{new_s6_docker_container}")
    status_pre = host.check_output("s6-rc-set-status current")
    helpers.run_check_output(
        f"pyinfra -y @docker/{new_s6_docker_container} "
        + 's6.service \'[[["polkit-srv", "polkit-log"]], {"enabled": true, "enabled_rx": "always"}]\'',
        expected_lines=["docker build complete"],
    )
    status_post = host.check_output("s6-rc-set-status current")

    # before: polkit was enabled
    assert {
        "polkit-srv/active",
        "polkit-log/active",
    } <= set(status_pre.splitlines())
    # after: polkit is enabled and marked essential
    assert {
        "polkit-srv/always",
        "polkit-log/always",
    } <= set(status_post.splitlines())


@pytest.mark.end_to_end
@pytest.mark.end_to_end_s6
@pytest.mark.end_to_end_docker
def test_e2e_s6_service_enable_masked_multi(helpers, new_s6_docker_container):
    host = testinfra.get_host(f"docker://{new_s6_docker_container}")
    status_pre = host.check_output("s6-rc-set-status current")
    helpers.run_check_output(
        f"pyinfra -y @docker/{new_s6_docker_container} "
        + 's6.service \'[[["polkit-srv", "polkit-log"]], {"enabled": false, "disabled_rx": "masked"}]\'',
        expected_lines=["docker build complete"],
    )
    status_post = host.check_output("s6-rc-set-status current")

    # before: polkit was enabled
    assert {
        "polkit-srv/active",
        "polkit-log/active",
    } <= set(status_pre.splitlines())
    # after: polkit is masked
    assert {
        "polkit-srv/masked",
        "polkit-log/masked",
    } <= set(status_post.splitlines())
    pass


# TODO tooling issue, "s6-rc-set-install: fatal: set current is not up-to-date; commit it first""
@pytest.mark.end_to_end
@pytest.mark.end_to_end_s6
@pytest.mark.end_to_end_docker
def test_e2e_s6_service_enable_commit_install_multi(helpers, new_s6_docker_container):
    host = testinfra.get_host(f"docker://{new_s6_docker_container}")
    set_status_pre = host.check_output("s6-rc-set-status current")
    live_status_pre = host.check_output("s6-rc -c list")
    # enable nix-daemon and live install it
    helpers.run_check_output(
        f"pyinfra -y @docker/{new_s6_docker_container} "
        + 's6.service \'[[["nix-daemon-srv", "nix-daemon-log"]], {"the_set": "current", "running": true, "enabled": true, "do_commit": true, "do_install": true}]\'',
        expected_lines=["docker build complete"],
    )
    set_status_post = host.check_output("s6-rc-set-status current")
    live_status_post = host.check_output("s6-rc -c list")

    # nix daemon is disabled before the operation
    assert {
        "nix-daemon-srv/usable",
        "nix-daemon-log/usable",
    } <= set(set_status_pre.splitlines())
    # nix daemon is down before the operation
    assert {
        "nix-daemon-srv/longrun//down/",
        "nix-daemon-log/longrun//down/",
    } <= set(live_status_pre.splitlines())
    # nix daemon is enabled after the operation
    assert {
        "nix-daemon-srv/active",
        "nix-daemon-log/active",
    } <= set(set_status_post.splitlines())
    # nix daemon is running after the operation
    assert {
        "nix-daemon-srv/longrun//up/",
        "nix-daemon-log/longrun//up/",
    } <= set(live_status_post.splitlines())
