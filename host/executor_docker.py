"""Bounded Docker transport and exact registered-resource ownership checks."""

from __future__ import annotations

import json
import os
import selectors
import stat
import subprocess
import sys
import time
from pathlib import Path

from host.executor_profile import (
    ExecutorError,
    ExecutorProfile,
    canonical,
    profile_identity,
    sha,
)
from host.executor_publication import read_optional
from host.storage import FileBytes, OwnedDirectory

DOCKER = "/usr/local/bin/docker"


def verify_binary(profile: ExecutorProfile) -> None:
    fd = os.open(profile.supervisor_path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o755
            or info.st_size > 16 * 1048576
        ):
            raise ExecutorError("operator supervisor binary metadata differs")
        data = bytearray()
        while len(data) <= 16 * 1048576:
            part = os.read(fd, 65536)
            if not part:
                break
            data.extend(part)
        if sha(bytes(data)) != profile.supervisor_sha256 or os.fstat(fd) != info:
            raise ExecutorError("operator supervisor binary identity differs")
    finally:
        os.close(fd)


def bounded_process(
    argv: list[str], env: dict[str, str], *, timeout: float, maximum: int
) -> tuple[int, bytes, bytes]:
    process = subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    outputs = [bytearray(), bytearray()]
    selector = selectors.DefaultSelector()
    start = time.monotonic()
    try:
        for i, stream in enumerate((process.stdout, process.stderr)):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, selectors.EVENT_READ, i)
        while selector.get_map() or process.poll() is None:
            if time.monotonic() - start >= timeout:
                raise ExecutorError("Docker management deadline; shutdown unconfirmed")
            for key, _ in selector.select(0.05):
                data = os.read(key.fd, 65536)
                if not data:
                    selector.unregister(key.fileobj)
                else:
                    output = outputs[key.data]
                    if len(output) + len(data) > maximum:
                        raise ExecutorError("Docker transport output bound exceeded")
                    output.extend(data)
        return process.wait(timeout=1), bytes(outputs[0]), bytes(outputs[1])
    finally:
        selector.close()
        if process.poll() is None:
            process.kill()  # Only our owned CLI, never a claim of container shutdown.
            process.wait(timeout=2)
        process.stdout.close()
        process.stderr.close()


class DockerInvocation:
    def __init__(
        self, profile: ExecutorProfile, root: Path, owned: OwnedDirectory, intent: dict
    ):
        self.profile, self.root, self.owned, self.intent = profile, root, owned, intent
        self.relative = "invocations/" + intent["q"]
        config = root / self.relative / "docker-config"
        self.prefix = [DOCKER, "--config", str(config), "--host", profile.endpoint]
        self.env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "HOME": str(config),
            "DOCKER_CONFIG": str(config),
            "LC_ALL": "C",
            "LANG": "C",
        }

    def save(self, phase: str | None = None) -> None:
        if phase is not None:
            self.intent["phase"] = phase
        path = self.relative + "/intent.json"
        data = canonical(self.intent)
        previous = read_optional(self.owned, path, 32 * 1048576)
        if previous is None:
            self.owned.write_new(path, data, mode=0o600)
        else:
            self.owned.write_new(path + ".new", data, mode=0o600)
            self.owned.move_expected(
                path + ".new",
                path,
                expected_source=FileBytes(data, 0o600),
                expected_destination=previous,
            )

    def call(
        self,
        args: list[str],
        *,
        allowed: tuple[int, ...] = (0,),
        missing: bool = False,
        timeout: float = 20,
        maximum: int = 32 * 1048576,
    ) -> tuple[int, bytes, bytes]:
        verify_binary(self.profile)
        self.intent["pending"] = self.prefix + args
        self.save()
        result = bounded_process(
            self.prefix + args, self.env, timeout=timeout, maximum=maximum
        )
        index = self.intent["commands"]
        record = {
            "argv": self.prefix + args,
            "exit": result[0],
            "stdout": result[1].decode("utf-8", "backslashreplace"),
            "stderr": result[2].decode("utf-8", "backslashreplace"),
        }
        self.owned.write_new(
            self.relative + f"/command-{index:05d}.json", canonical(record), mode=0o600
        )
        self.intent["commands"] += 1
        self.intent["pending"] = None
        self.save()
        if (
            missing
            and result[0] == 1
            and (b"No such container" in result[2] or b"no such volume" in result[2])
        ):
            return result
        if result[0] not in allowed:
            raise ExecutorError(
                "Docker command failed; registered state requires reconciliation"
            )
        return result

    def labels(self, role: str) -> dict[str, str]:
        return {
            "vise.controller": "b07-fixed-executor-v1",
            "vise.session": self.intent["session"],
            "vise.invocation": self.intent["q"],
            "vise.profile": profile_identity(self.profile),
            "vise.role": role,
        }

    def volume_options(self) -> dict[str, str]:
        lim = self.profile.limits
        return {
            "type": "tmpfs",
            "device": "tmpfs",
            "o": f"size={lim.output_bytes},nr_inodes={lim.output_inodes},uid=10001,gid=10001,mode=0700,nosuid,nodev,noexec",
        }

    def lookup(self, role: str, *, absent: bool = False) -> dict | None:
        kind = "volume" if role == "volume" else "container"
        target = self.intent["ids"].get(role, self.intent["names"][role])
        code, out, _ = self.call(
            [kind, "inspect", target], missing=absent, maximum=262144
        )
        if code == 1:
            return None
        value = json.loads(out)
        if type(value) is not list or len(value) != 1:
            raise ExecutorError("Docker inspect framing differs")
        return value[0]

    def verify_volume(self, value: dict) -> None:
        if (
            value["Name"] != self.intent["names"]["volume"]
            or value["Driver"] != "local"
            or value["Options"] != self.volume_options()
            or value["Labels"] != self.labels("volume")
            or value["Scope"] != "local"
        ):
            raise ExecutorError("volume ownership/configuration differs")

    def verify_container(self, role: str, value: dict) -> None:
        cfg, host, lim = value["Config"], value["HostConfig"], self.profile.limits
        expected_id = self.intent["ids"].get(role)
        expected_cmd = (
            ["holder"] if role == "holder" else ["run", self.intent["request"]]
        )
        expected_mounts = {
            (
                str(Path(self.profile.supervisor_path).resolve()),
                "/supervisor",
                "bind",
                False,
            ),
            (self.intent["names"]["volume"], "/out", "volume", role == "candidate"),
        }
        if role == "candidate":
            expected_mounts.add(
                (
                    str((self.root / self.relative / "source").resolve()),
                    "/src",
                    "bind",
                    False,
                )
            )

        def source(mount):
            if mount["Type"] == "volume":
                return mount["Name"]
            value = mount["Source"]
            expected = {item[0] for item in expected_mounts if item[2] == "bind"}
            # Docker Desktop exposes its exact host-sharing translation in inspect.
            if (
                sys.platform == "darwin"
                and value.startswith("/host_mnt/")
                and value[len("/host_mnt") :] in expected
            ):
                return value[len("/host_mnt") :]
            return str(Path(value).resolve())

        observed_mounts = {
            (source(m), m["Destination"], m["Type"], m["RW"]) for m in value["Mounts"]
        }
        expected_tmpfs = (
            {
                "/tmp": f"rw,noexec,nosuid,nodev,size={lim.tmp_bytes},nr_inodes={lim.output_inodes},uid=10001,gid=10001,mode=0700"
            }
            if role == "candidate"
            else {}
        )
        checks = (
            expected_id is None or value["Id"] == expected_id,
            value["Name"] == "/" + self.intent["names"][role],
            value["Image"] == self.profile.image_id,
            value["Platform"] == "linux",
            cfg["Image"] == self.profile.image_id,
            cfg["User"] == "10001:10001",
            cfg["Entrypoint"] == ["/supervisor"],
            cfg["Cmd"] == expected_cmd,
            cfg["Env"] == self.intent["image_env"],
            not cfg["Tty"],
            not cfg["OpenStdin"],
            not cfg.get("Volumes"),
            not cfg["WorkingDir"],
            not cfg["AttachStdin"],
            not cfg["StdinOnce"],
            cfg["StopTimeout"] == 1,
            all(cfg["Labels"].get(k) == v for k, v in self.labels(role).items()),
            cfg["Healthcheck"]["Test"] == ["NONE"],
            host["ReadonlyRootfs"],
            not host["Privileged"],
            not host["AutoRemove"],
            not host.get("Init"),
            host["NetworkMode"] == "none",
            host["PidMode"] == "",
            host["IpcMode"] == "private",
            host["CgroupnsMode"] == "private",
            host["Memory"] == lim.memory_bytes,
            host["MemorySwap"] == lim.memory_bytes,
            host["NanoCpus"] == lim.nano_cpus,
            host["PidsLimit"] == lim.pids,
            host["ShmSize"] == 1048576,
            host["LogConfig"] == {"Type": "none", "Config": {}},
            host["RestartPolicy"]["Name"] == "no",
            {str(c).lower() for c in host["CapDrop"]} == {"all"},
            not host.get("CapAdd"),
            host["SecurityOpt"] == ["no-new-privileges"],
            host["Ulimits"] == [{"Name": "core", "Soft": 0, "Hard": 0}],
            not host.get("Devices"),
            not host.get("PortBindings"),
            not host.get("Binds"),
            not host.get("DeviceRequests"),
            not host.get("DeviceCgroupRules"),
            not host.get("VolumesFrom"),
            not host.get("GroupAdd"),
            not host.get("ExtraHosts"),
            not host.get("Links"),
            not host.get("PublishAllPorts"),
            not host.get("UsernsMode"),
            not host.get("UTSMode"),
            (host.get("Tmpfs") or {}) == expected_tmpfs,
            observed_mounts == expected_mounts,
            len(value["Mounts"]) == len(expected_mounts),
        )
        if not all(checks):
            raise ExecutorError("container ownership/configuration differs")

    def create(self) -> None:
        for role in ("volume", "holder", "candidate"):
            if self.lookup(role, absent=True) is not None:
                raise ExecutorError(
                    "registered resource name already exists; no adoption"
                )
        _, data, _ = self.call(
            ["image", "inspect", self.profile.image_id], maximum=262144
        )
        image = json.loads(data)[0]
        if (
            image["Id"] != self.profile.image_id
            or image["Os"] != "linux"
            or image["Architecture"] != "arm64"
            or image["Config"].get("Volumes")
        ):
            raise ExecutorError("cached image identity/platform differs")
        self.intent["image_env"] = image["Config"]["Env"]
        self.save("CREATE_REGISTERED")
        args = ["volume", "create", "--driver", "local"]
        for key, val in self.labels("volume").items():
            args += ["--label", key + "=" + val]
        for key, val in self.volume_options().items():
            args += ["--opt", key + "=" + val]
        _, out, _ = self.call(args + [self.intent["names"]["volume"]])
        if out.decode().strip() != self.intent["names"]["volume"]:
            raise ExecutorError("volume create response differs")
        self.intent["ids"]["volume"] = self.intent["names"]["volume"]
        self.save()
        self.verify_volume(self.lookup("volume"))
        lim = self.profile.limits
        for role in ("holder", "candidate"):
            args = [
                "container",
                "create",
                "--pull",
                "never",
                "--platform",
                "linux/arm64",
                "--name",
                self.intent["names"][role],
            ]
            for key, val in self.labels(role).items():
                args += ["--label", key + "=" + val]
            args += [
                "--user",
                "10001:10001",
                "--network",
                "none",
                "--read-only",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                "--pids-limit",
                str(lim.pids),
                "--memory",
                str(lim.memory_bytes),
                "--memory-swap",
                str(lim.memory_bytes),
                "--cpus",
                str(lim.nano_cpus / 1000000000),
                "--shm-size",
                "1m",
                "--ipc",
                "private",
                "--cgroupns",
                "private",
                "--log-driver",
                "none",
                "--restart",
                "no",
                "--no-healthcheck",
                "--stop-timeout",
                "1",
                "--ulimit",
                "core=0:0",
                "--mount",
                f"type=bind,src={self.profile.supervisor_path},dst=/supervisor,readonly",
                "--mount",
                f"type=volume,src={self.intent['names']['volume']},dst=/out,volume-nocopy"
                + (",readonly" if role == "holder" else ""),
            ]
            if role == "candidate":
                args += [
                    "--mount",
                    f"type=bind,src={self.root / self.relative / 'source'},dst=/src,readonly",
                    "--tmpfs",
                    f"/tmp:rw,noexec,nosuid,nodev,size={lim.tmp_bytes},nr_inodes={lim.output_inodes},uid=10001,gid=10001,mode=0700",
                ]
            args += ["--entrypoint", "/supervisor", self.profile.image_id]
            args += ["holder"] if role == "holder" else ["run", self.intent["request"]]
            _, out, _ = self.call(args)
            self.intent["ids"][role] = out.decode().strip()
            self.save()
            self.verify_container(role, self.lookup(role))

    def cleanup(self) -> None:
        # Preflight every present resource before stopping or removing any.
        values = {
            role: self.lookup(role, absent=True)
            for role in ("candidate", "holder", "volume")
        }
        for role, value in values.items():
            if value is not None:
                if role == "volume":
                    self.verify_volume(value)
                else:
                    self.verify_container(role, value)
        for role in ("candidate", "holder"):
            value = values[role]
            if value is None:
                continue
            target = value["Id"]
            if value["State"]["Running"]:
                self.call(["container", "stop", "--timeout", "1", target])
            value = self.lookup(role)
            self.verify_container(role, value)
            if (
                value["State"]["Running"]
                or value["State"]["Paused"]
                or value["State"]["Restarting"]
                or value["State"]["Status"] not in ("exited", "created")
            ):
                raise ExecutorError("container termination unconfirmed")
            self.call(["container", "rm", target])
            if self.lookup(role, absent=True) is not None:
                raise ExecutorError("container removal unconfirmed")
        if values["volume"] is not None:
            self.verify_volume(self.lookup("volume"))
            self.call(["volume", "rm", self.intent["names"]["volume"]])
            if self.lookup("volume", absent=True) is not None:
                raise ExecutorError("volume removal unconfirmed")
        self.save("CLEANED")
