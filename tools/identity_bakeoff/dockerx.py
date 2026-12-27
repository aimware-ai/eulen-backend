"""Docker, as the bake-off uses it: containers, readiness, and resource measurement.

Resource figures come from two independent sources so one can corroborate the other: `docker
stats` sampled once a second (CPU percent of the container's limit and resident memory), and the
container's own cgroup counters read with `docker exec` (cumulative CPU time in microseconds,
`memory.peak` and the anonymous-memory share of `memory.stat`). CPU *time* is the figure that
compares candidates, because a percentage depends on the sampling interval and a limit.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import statistics
import subprocess
import time
from dataclasses import dataclass, field
from typing import Any, Final

import httpx2

logger = logging.getLogger(__name__)

_UNITS: Final = {
    "B": 1,
    "KB": 1000,
    "MB": 1000**2,
    "GB": 1000**3,
    "KIB": 1024,
    "MIB": 1024**2,
    "GIB": 1024**3,
    "TIB": 1024**4,
}


class DockerError(RuntimeError):
    """A docker command exited non-zero."""


def docker(*args: str, timeout: float = 600.0, check: bool = True) -> str:
    """Run the docker CLI and return stdout; stderr is part of the error when it fails."""
    completed = subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if check and completed.returncode != 0:
        raise DockerError(
            f"docker {' '.join(args[:3])} failed ({completed.returncode}): "
            f"{completed.stderr.strip()[:600]}"
        )
    return completed.stdout


async def adocker(*args: str, timeout: float = 600.0, check: bool = True) -> str:
    return await asyncio.to_thread(docker, *args, timeout=timeout, check=check)


def parse_size(text: str) -> int:
    """`"1.23GiB"` or `"512kB"` to bytes, as `docker stats` prints them."""
    match = re.fullmatch(r"\s*([\d.]+)\s*([A-Za-z]+)\s*", text)
    if not match:
        return 0
    return int(float(match.group(1)) * _UNITS.get(match.group(2).upper(), 1))


@dataclass(frozen=True, slots=True)
class CgroupReading:
    """Cumulative counters read from inside a container's cgroup."""

    t: float
    cpu_usec: int
    memory_current: int
    memory_peak: int
    memory_anon: int


@dataclass(frozen=True, slots=True)
class StatsSample:
    t: float
    name: str
    cpu_percent: float
    memory_bytes: int


@dataclass(slots=True)
class Container:
    """One container the bake-off started."""

    name: str
    image: str
    started_at: float = 0.0
    ports: dict[int, int] = field(default_factory=dict)

    async def start(
        self,
        *,
        network: str,
        aliases: list[str] | None = None,
        env: dict[str, str] | None = None,
        volumes: dict[str, str] | None = None,
        writable_volumes: dict[str, str] | None = None,
        ports: dict[int, int] | None = None,
        cpus: float | None = None,
        memory: str | None = None,
        command: list[str] | None = None,
        entrypoint: str | None = None,
        user: str | None = None,
        extra_hosts: dict[str, str] | None = None,
    ) -> None:
        args = ["run", "-d", "--name", self.name, "--network", network]
        # A name the container resolves to one of the host's addresses, `host-gateway` most often:
        # how a container reaches a server the harness runs on the runner itself.
        for host, address in (extra_hosts or {}).items():
            args += ["--add-host", f"{host}:{address}"]
        for alias in aliases or []:
            args += ["--network-alias", alias]
        for key, value in (env or {}).items():
            args += ["-e", f"{key}={value}"]
        for host, target in (volumes or {}).items():
            args += ["-v", f"{host}:{target}:ro"]
        # `volumes` are read-only: every use of them so far is a certificate authority. A volume
        # that an identity provider writes its signing keys into is the other case, and it gets its
        # own parameter rather than a mode flag, so a read-only mount stays the default.
        for host, target in (writable_volumes or {}).items():
            args += ["-v", f"{host}:{target}"]
        for host_port, container_port in (ports or {}).items():
            args += ["-p", f"127.0.0.1:{host_port}:{container_port}"]
        if cpus is not None:
            args += ["--cpus", str(cpus)]
        if memory is not None:
            args += ["--memory", memory, "--memory-swap", memory]
        if entrypoint is not None:
            args += ["--entrypoint", entrypoint]
        if user is not None:
            args += ["--user", user]
        args.append(self.image)
        args += command or []
        self.started_at = time.monotonic()
        await adocker(*args)
        self.ports = dict(ports or {})

    async def exec(self, *command: str, check: bool = True, timeout: float = 120.0) -> str:
        return await adocker("exec", self.name, *command, check=check, timeout=timeout)

    async def logs(self) -> str:
        return await asyncio.to_thread(self._logs)

    def _logs(self) -> str:
        completed = subprocess.run(
            ["docker", "logs", self.name],
            capture_output=True,
            text=True,
            check=False,
        )
        return completed.stdout + completed.stderr

    async def stop(self, *, remove: bool = True) -> None:
        await adocker("stop", "-t", "10", self.name, check=False)
        if remove:
            await adocker("rm", "-f", self.name, check=False)

    async def restart(self) -> float:
        started = time.monotonic()
        await adocker("restart", "-t", "10", self.name)
        self.started_at = time.monotonic()
        return time.monotonic() - started

    async def cgroup(self) -> CgroupReading | None:
        """Counters from inside the container; `None` when the runtime hides them."""
        script = (
            "cat /sys/fs/cgroup/cpu.stat; echo '--'; "
            "cat /sys/fs/cgroup/memory.current; echo '--'; "
            "cat /sys/fs/cgroup/memory.peak 2>/dev/null || echo 0; echo '--'; "
            "grep -E '^anon ' /sys/fs/cgroup/memory.stat"
        )
        try:
            out = await self.exec("sh", "-c", script, check=True, timeout=30.0)
        except (DockerError, subprocess.TimeoutExpired):
            return None
        sections = [part.strip() for part in out.split("--")]
        if len(sections) < 4:
            return None
        cpu = re.search(r"usage_usec\s+(\d+)", sections[0])
        anon = re.search(r"anon\s+(\d+)", sections[3])
        try:
            return CgroupReading(
                t=time.time(),
                cpu_usec=int(cpu.group(1)) if cpu else 0,
                memory_current=int(sections[1]),
                memory_peak=int(sections[2]),
                memory_anon=int(anon.group(1)) if anon else 0,
            )
        except ValueError:
            return None

    async def image_size(self) -> int:
        out = await adocker("image", "inspect", "-f", "{{.Size}}", self.image, check=False)
        return int(out.strip() or 0)


async def create_network(name: str) -> None:
    await adocker("network", "create", name, check=False)


async def remove_network(name: str) -> None:
    await adocker("network", "rm", name, check=False)


async def _image_present(image: str) -> bool:
    """Whether the daemon already has this tag, asked in a way that cannot raise."""
    return bool(await adocker("image", "inspect", "--format", "{{.Id}}", image, check=False))


async def pull(image: str) -> float:
    """Make an image available locally and return how long that took.

    A tag this repository built itself has no registry to come from, so a failed pull is only an
    error when the daemon does not already have the image: that is the deployment's own image, and
    it is why this falls back rather than passing `check=False` and pretending it worked.
    """
    started = time.monotonic()
    try:
        await adocker("pull", "-q", image, timeout=1200.0)
    except DockerError:
        if not await _image_present(image):
            raise
        logger.info("%s is not in a registry; using the copy this machine built", image)
    return time.monotonic() - started


async def wait_http(
    url: str, *, timeout: float = 240.0, ok: tuple[int, ...] = (200,), interval: float = 0.5
) -> float:
    """Poll `url` until it answers with one of `ok`; returns the seconds waited."""
    started = time.monotonic()
    async with httpx2.AsyncClient(timeout=5.0) as client:
        last: str = "no response"
        while time.monotonic() - started < timeout:
            try:
                response = await client.get(url)
                if response.status_code in ok:
                    return time.monotonic() - started
                last = f"HTTP {response.status_code}"
            except httpx2.HTTPError as error:
                last = type(error).__name__
            await asyncio.sleep(interval)
    raise TimeoutError(f"{url} not ready after {timeout:.0f}s ({last})")


async def wait_postgres(container: str, user: str) -> None:
    """Poll `pg_isready` in `container` once a second until it accepts, for up to a minute.

    Over TCP, because the image initialises a new database through a temporary server that listens
    on the socket alone and is then stopped: a caller that asked there could connect in between.

    Does not raise when the minute runs out: what the caller starts next fails against the database
    with that service's own error, which says more than a timeout here would.
    """
    for _ in range(60):
        answer = await adocker(
            "exec", container, "pg_isready", "-h", "127.0.0.1", "-U", user, check=False
        )
        if "accepting" in answer:
            return
        await asyncio.sleep(1.0)


class Sampler:
    """Samples `docker stats` for a set of containers on a fixed cadence."""

    def __init__(self, names: list[str], interval: float = 1.0) -> None:
        self._names = names
        self._interval = interval
        self.samples: list[StatsSample] = []
        self._task: asyncio.Task[None] | None = None

    async def _loop(self) -> None:
        while True:
            started = time.monotonic()
            try:
                out = await adocker(
                    "stats", "--no-stream", "--format", "{{json .}}", *self._names, timeout=30.0
                )
                now = time.time()
                for line in out.splitlines():
                    row: dict[str, Any] = json.loads(line)
                    used = str(row.get("MemUsage", "0B / 0B")).split("/")[0]
                    self.samples.append(
                        StatsSample(
                            t=now,
                            name=str(row.get("Name", "")),
                            cpu_percent=float(str(row.get("CPUPerc", "0")).rstrip("%") or 0),
                            memory_bytes=parse_size(used),
                        )
                    )
            except (DockerError, subprocess.TimeoutExpired, ValueError):
                logger.debug("stats sample failed", exc_info=True)
            await asyncio.sleep(max(0.0, self._interval - (time.monotonic() - started)))

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def window(self, name: str, start: float, end: float) -> dict[str, float]:
        """Mean and peak of the sampled values for one container between two wall-clock times."""
        rows = [s for s in self.samples if s.name == name and start <= s.t <= end]
        if not rows:
            return {"samples": 0}
        cpu = [row.cpu_percent for row in rows]
        mem = [row.memory_bytes for row in rows]
        return {
            "samples": len(rows),
            "cpu_percent_mean": round(statistics.fmean(cpu), 2),
            "cpu_percent_max": round(max(cpu), 2),
            "memory_mib_mean": round(statistics.fmean(mem) / 1024**2, 1),
            "memory_mib_max": round(max(mem) / 1024**2, 1),
        }


def cgroup_delta(before: CgroupReading | None, after: CgroupReading | None) -> dict[str, float]:
    """CPU seconds consumed and the memory high-water between two readings."""
    if before is None or after is None:
        return {}
    return {
        "cpu_seconds": round((after.cpu_usec - before.cpu_usec) / 1e6, 3),
        "memory_peak_mib": round(after.memory_peak / 1024**2, 1),
        "memory_anon_mib": round(after.memory_anon / 1024**2, 1),
        "memory_current_mib": round(after.memory_current / 1024**2, 1),
        "wall_seconds": round(after.t - before.t, 2),
    }
