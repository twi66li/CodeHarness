"""Optional container sandbox executor for run_tests and bash (stdlib only)."""

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time
from typing import Protocol
import uuid

from .workspace_files import file_digest, protected


DEFAULT_DOCKER_IMAGE = "python:3.12-slim"


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    output: str


class Executor(Protocol):
    mode: str

    def python_executable(self) -> str: ...

    def format_path(self, target: Path, workspace_root: Path) -> str: ...

    def run_argv(self, argv: list[str], cwd: Path, env: dict[str, str], timeout: float,
                 *, pass_env: tuple[str, ...] = ()) -> ExecResult: ...

    def run_shell(self, command: str, cwd: Path, env: dict[str, str], timeout: float,
                  *, pass_env: tuple[str, ...] = ()) -> ExecResult: ...


def _valid_token(value: str, label: str) -> str:
    text = value.strip()
    if not text or any(ch.isspace() for ch in text):
        raise ValueError(f"{label} 不能为空且不能包含空白字符")
    return text


class DockerExecutor:
    """Run commands inside an ephemeral, network-isolated, resource-capped Docker container."""

    mode = "docker"

    def __init__(self, image: str = DEFAULT_DOCKER_IMAGE, *, memory: str = "512m",
                 cpus: str = "1", pids_limit: int = 64, network: str = "none",
                 excluded_paths: tuple[Path, ...] = ()):
        self.image = _valid_token(image, "sandbox image")
        if self.image.startswith("-"):
            raise ValueError("sandbox image 必须是镜像名")
        self.memory = _valid_token(memory, "sandbox memory")
        self.cpus = _valid_token(cpus, "sandbox cpus")
        self.network = _valid_token(network, "sandbox network")
        if type(pids_limit) is not int or pids_limit < 1:
            raise ValueError("pids_limit 必须是正整数")
        if not re.fullmatch(r"[0-9]+(\.[0-9]+)?", self.cpus):
            raise ValueError("sandbox cpus 必须是正数")
        self.pids_limit = pids_limit
        self.excluded_paths = {path.resolve() for path in excluded_paths}
        self._temp = None
        self._root = None
        self._staged_files = {}

    def close(self):
        if self._temp is not None:
            self._temp.cleanup()
            self._temp = None
        self._root = None
        self._staged_files = {}

    def _reusable(self, staged: Path, files: dict) -> bool:
        # A previous command may have created hidden files, links or special nodes.
        # Discard the entire temporary copy if its shape is no longer safe to reuse.
        parents = {p for relative in files for p in relative.parents}
        seen = set()
        for current, dirs, names in os.walk(staged):
            for name in dirs + names:
                path = Path(current) / name
                relative = path.relative_to(staged)
                if path.is_symlink() or path.resolve() != path:
                    return False
                if path.is_dir():
                    if relative not in parents:
                        return False
                elif relative not in files or not path.is_file() or path.stat().st_nlink != 1:
                    return False
                else:
                    seen.add(relative)
        return seen == self._staged_files.keys()

    def exclude_store(self, path: Path):
        path = path.resolve()
        self.excluded_paths.update(path.with_name(path.name + suffix)
                                   for suffix in ("", "-wal", "-shm", "-journal"))

    def python_executable(self) -> str:
        return "python"

    def format_path(self, target: Path, workspace_root: Path) -> str:
        rel = target.resolve().relative_to(workspace_root.resolve()).as_posix()
        return rel or "."

    def container_env(self, env: dict[str, str], pass_env: tuple[str, ...]) -> dict[str, str]:
        selected = {
            "HOME": "/tmp",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONIOENCODING": "utf-8",
        }
        for name in pass_env:
            if name in env:
                selected[name] = env[name]
        return selected

    def build_command(self, inner_argv: list[str], cwd: Path, env: dict[str, str],
                      container_name: str, *, pass_env: tuple[str, ...] = ()) -> list[str]:
        cmd = [
            "docker", "run", "--rm", "--init",
            "--name", container_name,
            "--network", self.network,
            "--memory", self.memory,
            "--cpus", self.cpus,
            "--pids-limit", str(self.pids_limit),
            "--read-only",
            "--tmpfs", "/tmp:rw,nosuid,nodev,size=64m",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "-w", "/workspace",
            "-v", f"{cwd.resolve()}:/workspace:rw",
        ]
        if hasattr(os, "getuid") and hasattr(os, "getgid"):
            cmd.extend(["--user", f"{os.getuid()}:{os.getgid()}"])
        for key, value in self.container_env(env, pass_env).items():
            cmd.extend(["-e", f"{key}={value}"])
        cmd.append(self.image)
        cmd.extend(inner_argv)
        return cmd

    @staticmethod
    def _files(root: Path, excluded: set[Path]):
        def allowed(path: Path) -> bool:
            return (not protected(path.name) and path not in excluded
                    and not path.is_symlink() and path.resolve() == path)

        for current, directories, names in os.walk(root):
            directory = Path(current)
            directories[:] = [name for name in directories if allowed(directory / name)]
            for name in names:
                path = directory / name
                if allowed(path) and path.is_file():
                    yield path.relative_to(root)

    @staticmethod
    def _fingerprint(path: Path) -> tuple[str, int] | None:
        if not path.exists():
            return None
        mode = path.stat().st_mode
        if not stat.S_ISREG(mode):
            raise RuntimeError(f"Docker 工作区同步只支持普通文件：{path.name}")
        return file_digest(path), stat.S_IMODE(mode)

    def _sync(self, root: Path, staged: Path, before: dict, excluded: set[Path]):
        after = {path: self._fingerprint(staged / path) for path in self._files(staged, excluded)}
        for relative in before.keys() - after.keys():
            path = staged / relative
            if path.is_symlink() or path.resolve() != path or path.exists():
                raise RuntimeError(f"Docker 工作区同步只支持普通文件：{relative.as_posix()}")
        changed = sorted(path for path in before.keys() | after.keys() if before.get(path) != after.get(path))
        if not changed:
            return after

        def check(relative: Path):
            target = root / relative
            if (target.is_symlink() or target.resolve() != target
                    or self._fingerprint(target) != before.get(relative)):
                raise RuntimeError(f"容器运行期间工作区文件已变化：{relative.as_posix()}")

        with tempfile.TemporaryDirectory(prefix=".codeharness-patch-", dir=root) as temp:
            prepared, applied = [], []
            for index, relative in enumerate(changed):
                check(relative)
                target = root / relative
                backup = shutil.copy2(target, Path(temp) / f"before-{index}") if relative in before else None
                replacement = (shutil.copy2(staged / relative, Path(temp) / f"after-{index}")
                               if relative in after else None)
                prepared.append((relative, target, backup, replacement))

            try:
                for relative, target, backup, replacement in prepared:
                    check(relative)
                    if replacement is None:
                        target.unlink()
                    else:
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(replacement, target)
                    applied.append((target, backup))
            except (OSError, RuntimeError):
                for target, backup in reversed(applied):
                    if backup is None:
                        target.unlink()
                    else:
                        os.replace(backup, target)
                raise
        return after

    def _run(self, inner_argv: list[str], cwd: Path, env: dict[str, str], timeout: float,
             pass_env: tuple[str, ...]) -> ExecResult:
        started = time.monotonic()
        root = cwd.resolve()
        try:
            staged = Path(self._temp.name).resolve() if self._temp else None
            before = {}
            for relative in self._files(root, self.excluded_paths | {staged}):
                before[relative] = self._fingerprint(root / relative)
                if time.monotonic() - started >= timeout:
                    raise subprocess.TimeoutExpired("docker", timeout)
            if self._root != root or not self._reusable(staged, before):
                self.close()
                self._root = root
                self._temp = tempfile.TemporaryDirectory(prefix="codeharness-sandbox-")
                staged = Path(self._temp.name).resolve()
            excluded = {staged / path.relative_to(root) for path in self.excluded_paths if path.is_relative_to(root)}
            for relative, fingerprint in before.items():
                if self._staged_files.get(relative) == fingerprint:
                    continue
                target = staged / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    target.unlink()
                shutil.copy2(root / relative, target, follow_symlinks=False)
                if target.is_symlink() or self._fingerprint(target) != fingerprint:
                    raise RuntimeError(f"准备容器副本期间工作区文件已变化：{relative.as_posix()}")
                if time.monotonic() - started >= timeout:
                    raise subprocess.TimeoutExpired("docker", timeout)
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                raise subprocess.TimeoutExpired("docker", timeout)
            result = self._run_container(inner_argv, staged, env, remaining, pass_env)
            self._staged_files = self._sync(root, staged, before, excluded)
            return result
        except BaseException:
            self.close()
            raise

    def _run_container(self, inner_argv: list[str], staged: Path, env: dict[str, str], timeout: float,
                       pass_env: tuple[str, ...]) -> ExecResult:
        name = f"codeharness-{uuid.uuid4().hex[:12]}"
        cmd = self.build_command(inner_argv, staged, env, name, pass_env=pass_env)
        try:
            process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        except FileNotFoundError as exc:
            raise RuntimeError("未检测到 docker 命令，请安装并启动 Docker，或改用 --sandbox local") from exc
        try:
            output, _ = process.communicate(timeout=timeout)
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            try:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=10)
            except (OSError, subprocess.SubprocessError):
                pass
            process.kill()
            process.communicate()
            raise
        return ExecResult(process.returncode, output.decode("utf-8", errors="replace"))

    def run_argv(self, argv: list[str], cwd: Path, env: dict[str, str], timeout: float,
                 *, pass_env: tuple[str, ...] = ()) -> ExecResult:
        return self._run(argv, cwd, env, timeout, pass_env)

    def run_shell(self, command: str, cwd: Path, env: dict[str, str], timeout: float,
                  *, pass_env: tuple[str, ...] = ()) -> ExecResult:
        return self._run(["sh", "-c", command], cwd, env, timeout, pass_env)
