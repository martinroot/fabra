"""Run candidate-authored Python code in a disposable user/mount/network namespace.

Only the selected custom-tool directory is visible as /work. System runtime is
read-only. Candidate code cannot see the host app tree or environment, open network
sockets, mount filesystems, or spawn/exec processes after seccomp is installed. A
module may export run(payload_dict) or run(**named_input_fields); both return JSON.
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{1,63}$")
MAX_SOURCE_FILE = 256_000
MAX_SOURCE_TOTAL = 1_000_000
MAX_SOURCE_FILES = 32
MAX_INPUT_BYTES = 64_000
MAX_RESULT_BYTES = 12_000_000
MAX_TIMEOUT = 20
INNER_PYTHON = "/usr/bin/python3.12"
SITE_PACKAGES = "/var/www/fabra/.venv/lib/python3.12/site-packages"
UNSHARE = "/usr/bin/unshare"
MOUNT = "/usr/bin/mount"
UMOUNT = "/usr/bin/umount"

INNER_CODE = r'''import base64, contextlib, ctypes, importlib.util, inspect, io, json, pathlib, sys
sys.path.insert(0, "/opt/site-packages")
sys.path.insert(0, "/work")
class Bound(io.StringIO):
    def write(self, text):
        if len(self.getvalue()) + len(text) > 8192:
            raise ValueError("candidate stdout/stderr exceeded 8KB")
        return super().write(text)
def install_filter():
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS failed")
    sec = ctypes.CDLL("libseccomp.so.2")
    sec.seccomp_init.argtypes = [ctypes.c_uint32]
    sec.seccomp_init.restype = ctypes.c_void_p
    sec.seccomp_syscall_resolve_name.argtypes = [ctypes.c_char_p]
    sec.seccomp_syscall_resolve_name.restype = ctypes.c_int
    sec.seccomp_rule_add.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int, ctypes.c_uint]
    sec.seccomp_load.argtypes = [ctypes.c_void_p]
    sec.seccomp_release.argtypes = [ctypes.c_void_p]
    ctx = sec.seccomp_init(0x7fff0000)
    if not ctx:
        raise RuntimeError("seccomp filter initialization failed")
    try:
        blocked = ("socket", "socketpair", "connect", "bind", "listen", "accept", "accept4", "sendto", "recvfrom",
                   "sendmsg", "recvmsg", "mount", "umount2", "pivot_root", "chroot", "unshare", "setns", "ptrace",
                   "bpf", "perf_event_open", "keyctl", "fork", "vfork", "clone", "clone3", "execve", "execveat",
                   "open_by_handle_at", "name_to_handle_at")
        for name in blocked:
            number = sec.seccomp_syscall_resolve_name(name.encode())
            if number >= 0 and sec.seccomp_rule_add(ctx, 0x00050001, number, 0) != 0:
                raise RuntimeError("could not block syscall: " + name)
        if sec.seccomp_load(ctx) != 0:
            raise RuntimeError("seccomp filter load failed")
    finally:
        sec.seccomp_release(ctx)
install_filter()
slug = sys.argv[1]
payload = json.loads(base64.b64decode(sys.argv[2]).decode("utf-8"))
path = pathlib.Path("/work") / (slug + ".py")
spec = importlib.util.spec_from_file_location("candidate_tool", str(path))
if spec is None or spec.loader is None:
    raise ValueError("candidate module could not be loaded")
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
run = getattr(module, "run", None)
if not callable(run):
    raise ValueError("candidate module must export run(payload: dict) or run(**input_fields)")
out, err = Bound(), Bound()
sig = inspect.signature(run)
params = list(sig.parameters.values())
normal = [p for p in params if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)]
required = [p for p in normal if p.default is inspect.Parameter.empty]
var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
payload_style = len(required) == 1 and required[0].name in {"payload", "data", "input", "args", "request", "context"} and required[0].name not in payload
with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
    if payload_style:
        result = run(payload)
    elif var_kw or (normal and all(p.name in payload for p in required)):
        selected = payload if var_kw else {p.name: payload[p.name] for p in normal if p.name in payload}
        result = run(**selected)
    elif not params:
        result = run()
    elif len(required) <= 1:
        result = run(payload)
    else:
        raise TypeError("run() must accept one payload dict or named fields present in the input")
if not isinstance(result, dict):
    raise ValueError("candidate run() must return a JSON object")
encoded = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
if len(encoded.encode("utf-8")) > 11500000:
    raise ValueError("candidate result exceeds 11.5MB")
print(json.dumps({"ok": True, "result": result, "stdout": out.getvalue(), "stderr": err.getvalue()}, ensure_ascii=False, allow_nan=False))
'''


class SandboxTimeout(TimeoutError):
    pass


class SandboxExecutionError(RuntimeError):
    pass


def _validate_source_dir(source_dir: str | Path, slug: str) -> tuple[Path, Path]:
    if not SLUG_RE.fullmatch(str(slug or "")):
        raise ValueError("invalid custom-tool slug")
    raw = Path(source_dir)
    if raw.is_symlink():
        raise ValueError("custom-tool directory cannot be a symlink")
    root = raw.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("custom-tool directory required")
    source = root / (str(slug) + ".py")
    if source.is_symlink() or not source.is_file():
        raise ValueError("candidate tool source file required; symlinks are rejected")
    total = 0
    count = 0
    for path in root.iterdir():
        if path.is_symlink() or not path.is_file() or path.suffix != ".py":
            raise ValueError("custom-tool workspace may contain only regular .py files")
        count += 1
        size = path.stat().st_size
        if size > MAX_SOURCE_FILE:
            raise ValueError("candidate source file exceeds 256KB")
        total += size
    if count > MAX_SOURCE_FILES or total > MAX_SOURCE_TOTAL:
        raise ValueError("custom-tool source quota exceeded")
    return root, source


def _drop_child_privileges(rootfs: str, cpu_seconds: int):
    os.chroot(rootfs)
    os.chdir("/work")
    resource.setrlimit(resource.RLIMIT_CPU, (cpu_seconds, cpu_seconds + 1))
    resource.setrlimit(resource.RLIMIT_AS, (384 * 1024 * 1024, 384 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024, 16 * 1024 * 1024))
    resource.setrlimit(resource.RLIMIT_NOFILE, (48, 48))
    resource.setrlimit(resource.RLIMIT_NPROC, (16, 16))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(38, 1, 0, 0, 0) != 0:  # PR_SET_NO_NEW_PRIVS
        raise OSError(ctypes.get_errno(), "PR_SET_NO_NEW_PRIVS failed")
    class Header(ctypes.Structure):
        _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]
    class Data(ctypes.Structure):
        _fields_ = [("effective", ctypes.c_uint32), ("permitted", ctypes.c_uint32), ("inheritable", ctypes.c_uint32)]
    header = Header(0x20080522, 0)
    data = (Data * 2)()
    if libc.capset(ctypes.byref(header), ctypes.byref(data)) != 0:
        raise OSError(ctypes.get_errno(), "dropping sandbox capabilities failed")


def _inner(rootfs: str, source_dir: str, slug: str, payload_b64: str, timeout: int) -> int:
    rootfs_path = Path(tempfile.mkdtemp(prefix="fabra-code-sandbox-", dir="/tmp"))
    mounted: list[Path] = []
    work = rootfs_path / "work"
    for name in ("usr", "lib", "lib64", "tmp", "work", "etc", "opt"):
        (rootfs_path / name).mkdir(parents=True, exist_ok=True)
    site_target=rootfs_path/'opt'/'site-packages';site_target.mkdir(parents=True,exist_ok=True)
    try:
        subprocess.run([MOUNT, "--make-rprivate", "/"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        sources=[("/usr",rootfs_path/'usr'),("/lib",rootfs_path/'lib'),("/lib64",rootfs_path/'lib64'),(source_dir,work)]
        if Path(SITE_PACKAGES).is_dir():sources.append((SITE_PACKAGES,site_target))
        for source, target in sources:
            subprocess.run([MOUNT, "--bind", source, str(target)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            mounted.append(target)
            subprocess.run([MOUNT, "-o", "remount,ro,bind", str(target)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        subprocess.run([MOUNT, "-t", "tmpfs", "-o", "size=16m,nodev,nosuid,noexec", "tmpfs", str(rootfs_path / "tmp")],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        mounted.append(rootfs_path / "tmp")
        with tempfile.TemporaryFile() as stdout, tempfile.TemporaryFile() as stderr:
            argv = [INNER_PYTHON, "-I", "-S", "-c", INNER_CODE, slug, payload_b64]
            proc = subprocess.Popen(argv, cwd="/", env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONIOENCODING": "utf-8"},
                                    stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
                                    preexec_fn=lambda: _drop_child_privileges(str(rootfs_path), min(timeout, MAX_TIMEOUT)))
            try:
                code = proc.wait(timeout=timeout + 1)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                print(json.dumps({"ok": False, "error": "candidate execution timed out"}))
                return 124
            stdout.seek(0); out = stdout.read(MAX_RESULT_BYTES + 1)
            stderr.seek(0); err = stderr.read(8192)
        if len(out) > MAX_RESULT_BYTES:
            print(json.dumps({"ok": False, "error": "candidate output exceeded 12MB"}))
            return 1
        if code == -signal.SIGXCPU:
            print(json.dumps({"ok": False, "error": "candidate CPU time exceeded"}))
            return 124
        if code != 0:
            print(json.dumps({"ok": False, "error": err.decode("utf-8", "replace")[-4000:] or f"candidate exit {code}"}, ensure_ascii=False))
            return code or 1
        sys.stdout.write(out.decode("utf-8", "strict"))
        return 0
    except subprocess.CalledProcessError as exc:
        message = exc.stderr.decode("utf-8", "replace")[-2000:] if isinstance(exc.stderr, bytes) else str(exc)
        print(json.dumps({"ok": False, "error": "sandbox namespace setup failed: " + message}, ensure_ascii=False))
        return 125
    finally:
        for target in reversed(mounted):
            subprocess.run([UMOUNT, str(target)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not any(os.path.ismount(rootfs_path / name) for name in ("usr", "lib", "lib64", "tmp", "work", "opt/site-packages")):
            shutil.rmtree(rootfs_path, ignore_errors=True)


def run_tool(source_dir: str | Path, slug: str, payload: dict, timeout: int = 10) -> dict:
    root, _source = _validate_source_dir(source_dir, slug)
    if not isinstance(payload, dict):
        raise ValueError("candidate tool input must be a JSON object")
    if not 1 <= int(timeout) <= MAX_TIMEOUT:
        raise ValueError(f"timeout must be 1..{MAX_TIMEOUT} seconds")
    payload_raw = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(payload_raw) > MAX_INPUT_BYTES:
        raise ValueError("candidate tool input exceeds 64KB")
    payload_b64 = base64.b64encode(payload_raw).decode("ascii")
    python = sys.executable
    env = {"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "PYTHONIOENCODING": "utf-8"}
    argv = [UNSHARE, "--kill-child=SIGKILL", "--user", "--map-root-user", "--mount", "--net", "--pid", "--fork",
            python, "-I", "-S", str(Path(__file__).resolve()), "--inner", str(root), str(slug), payload_b64, str(int(timeout))]
    try:
        proc = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=int(timeout) + 5, check=False, start_new_session=True)
    except subprocess.TimeoutExpired as exc:
        raise SandboxTimeout("candidate execution timed out and its namespace was stopped") from exc
    if len(proc.stdout.encode("utf-8", "replace")) > MAX_RESULT_BYTES:
        raise SandboxExecutionError("sandbox runner output exceeded 12MB")
    try:
        data = json.loads(proc.stdout.strip())
    except Exception as exc:
        raise SandboxExecutionError("sandbox runner returned no valid JSON: " + (proc.stderr or proc.stdout)[-2000:]) from exc
    if proc.returncode == 124:
        raise SandboxTimeout(str(data.get("error") or "candidate execution timed out"))
    if proc.returncode != 0 or not data.get("ok"):
        raise SandboxExecutionError(str(data.get("error") or proc.stderr or "candidate execution failed")[:4000])
    result = data.get("result")
    if not isinstance(result, dict):
        raise ValueError("candidate tool must return a JSON object")
    return {"result": result, "stdout": str(data.get("stdout") or "")[:8192], "stderr": str(data.get("stderr") or "")[:8192],
            "isolation": {"user_namespace": True, "mount_namespace": True, "network_namespace": True,
                          "chroot": True, "seccomp": True, "read_only_runtime": True}}


def _main():
    if len(sys.argv) == 6 and sys.argv[1] == "--inner":
        root, slug, payload_b64, timeout = sys.argv[2], sys.argv[3], sys.argv[4], int(sys.argv[5])
        raise SystemExit(_inner(root, root, slug, payload_b64, timeout))
    raise SystemExit("invalid runner invocation")


if __name__ == "__main__":
    _main()
