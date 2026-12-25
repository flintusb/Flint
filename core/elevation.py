"""Windows elevation relay and SEC-001 verified redirect files."""

import os
import stat
import subprocess

from core.cli_context import cli as _cli

_ELEVATION_PROMPT_TIMEOUT_SECONDS = 60.0

_ELEVATION_POLL_SECONDS = 0.1

_ELEVATION_STATUS_ARG = "--elevation-status"

_ELEVATION_STDOUT_ARG = "--elevation-stdout"

_ELEVATION_STDERR_ARG = "--elevation-stderr"

_ELEVATION_PATH_ARGS = {
    _ELEVATION_STATUS_ARG: "status",
    _ELEVATION_STDOUT_ARG: "stdout",
    _ELEVATION_STDERR_ARG: "stderr",
}

_ELEVATION_STATUS_IDENTITY_ARG = "--elevation-status-identity"

_ELEVATION_STDOUT_IDENTITY_ARG = "--elevation-stdout-identity"

_ELEVATION_STDERR_IDENTITY_ARG = "--elevation-stderr-identity"

_ELEVATION_IDENTITY_ARGS = {
    _ELEVATION_STATUS_IDENTITY_ARG: "status",
    _ELEVATION_STDOUT_IDENTITY_ARG: "stdout",
    _ELEVATION_STDERR_IDENTITY_ARG: "stderr",
}

_FILE_ATTRIBUTE_REPARSE_POINT = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)

_FileIdentity = tuple[int, int]

_POWERSHELL = os.path.join(
    os.environ.get("SystemRoot", r"C:\Windows"),
    "System32",
    "WindowsPowerShell",
    "v1.0",
    "powershell.exe",
)

def _file_identity(st: os.stat_result) -> _FileIdentity:
    """Return a stable file identity for a stat result."""
    return int(st.st_dev), int(st.st_ino)


def _format_file_identity(identity: _FileIdentity) -> str:
    return f"{identity[0]}:{identity[1]}"


def _parse_file_identity(value: str) -> _FileIdentity | None:
    dev, sep, ino = value.partition(":")
    if not sep:
        return None
    try:
        return int(dev), int(ino)
    except ValueError:
        return None


def _is_link_or_reparse(st: os.stat_result) -> bool:
    """True for symlinks, junctions or any other Windows reparse point."""
    if _cli.stat.S_ISLNK(st.st_mode):
        return True
    if getattr(st, "st_reparse_tag", 0):
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _cli._FILE_ATTRIBUTE_REPARSE_POINT)


def _create_elevation_file(path: str) -> _FileIdentity:
    """Create an empty relay file exclusively and return its identity."""
    flags = _cli.os.O_WRONLY | _cli.os.O_CREAT | _cli.os.O_EXCL
    if hasattr(_cli.os, "O_BINARY"):
        flags |= _cli.os.O_BINARY
    fd = _cli.os.open(path, flags, 0o600)
    try:
        st = _cli.os.fstat(fd)
    finally:
        _cli.os.close(fd)
    return _cli._file_identity(st)


def _open_verified_elevation_file(
    path: str,
    identity: _FileIdentity | None,
    *,
    append: bool = False,
    truncate: bool = False,
) -> int | None:
    """Open a relay file only when it is the exact file the parent created.

    The check happens on the opened handle (``fstat``), not on the path, so
    a reparse point or file swap racing the open cannot redirect the write.
    """
    if identity is None:
        _cli.logger.warning("elevation path %s has no identity token", path)
        return None
    try:
        parent_st = _cli.os.lstat(_cli.os.path.dirname(path) or ".")
        link_st = _cli.os.lstat(path)
    except OSError:
        _cli.logger.warning("elevation file %s is missing", path)
        return None
    if _cli._is_link_or_reparse(parent_st) or _cli._is_link_or_reparse(link_st):
        _cli.logger.warning("refusing reparse point at elevation path %s", path)
        return None
    flags = _cli.os.O_WRONLY
    if append:
        flags |= _cli.os.O_APPEND
    if hasattr(_cli.os, "O_BINARY"):
        flags |= _cli.os.O_BINARY
    if hasattr(_cli.os, "O_NOFOLLOW"):
        flags |= _cli.os.O_NOFOLLOW
    try:
        fd = _cli.os.open(path, flags)
    except OSError as exc:
        _cli.logger.warning("could not open elevation file %s: %s", path, exc)
        return None
    try:
        st = _cli.os.fstat(fd)
        if _cli._is_link_or_reparse(st) or _cli._file_identity(st) != identity:
            _cli.logger.warning(
                "elevation file %s does not match the expected identity",
                path,
            )
            _cli.os.close(fd)
            return None
        if not _cli.stat.S_ISREG(st.st_mode):
            _cli.logger.warning("elevation file %s is not a regular file", path)
            _cli.os.close(fd)
            return None
        if truncate:
            _cli.os.ftruncate(fd, 0)
    except OSError as exc:
        _cli.logger.warning("could not verify elevation file %s: %s", path, exc)
        try:
            _cli.os.close(fd)
        except OSError:
            pass
        return None
    return fd


def _read_verified_elevation_text(
    path: str, identity: _FileIdentity | None
) -> str | None:
    """Read a relay file after confirming its identity."""
    if identity is None:
        return None
    try:
        parent_st = _cli.os.lstat(_cli.os.path.dirname(path) or ".")
        link_st = _cli.os.lstat(path)
    except OSError:
        return None
    if _cli._is_link_or_reparse(parent_st) or _cli._is_link_or_reparse(link_st):
        return None
    flags = _cli.os.O_RDONLY
    if hasattr(_cli.os, "O_BINARY"):
        flags |= _cli.os.O_BINARY
    if hasattr(_cli.os, "O_NOFOLLOW"):
        flags |= _cli.os.O_NOFOLLOW
    try:
        fd = _cli.os.open(path, flags)
    except OSError:
        return None
    try:
        st = _cli.os.fstat(fd)
        if _cli._is_link_or_reparse(st) or _cli._file_identity(st) != identity:
            return None
        with _cli.os.fdopen(
            fd, "r", encoding="utf-8", errors="replace", closefd=False
        ) as handle:
            return handle.read()
    except OSError:
        return None
    finally:
        try:
            _cli.os.close(fd)
        except OSError:
            pass


def _remove_elevation_dir(
    path: str, identity: _FileIdentity | None
) -> None:
    """Remove our temp dir only if it is still the directory we created."""
    try:
        st = _cli.os.lstat(path)
    except OSError:
        return
    if _cli._is_link_or_reparse(st):
        _cli.logger.warning("elevation temp directory became a reparse point")
        return
    if identity is not None and _cli._file_identity(st) != identity:
        _cli.logger.warning("elevation temp directory changed; leaving it in place")
        return
    _cli.shutil.rmtree(path, ignore_errors=True)


def _ps_quote(value: str) -> str:
    """Quote *value* as a PowerShell single-quoted string literal."""
    return "'" + value.replace("'", "''") + "'"


def _run_elevated_relaunch(ps: str) -> subprocess.Popen[str]:
    """Start the PowerShell UAC relay without a whole-operation timeout."""
    return _cli.subprocess.Popen(
        [_cli._POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", ps],
        stdout=_cli.subprocess.DEVNULL,
        stderr=_cli.subprocess.DEVNULL,
        text=True,
    )


def _attach_text_stream(stream: int) -> None:
    """Give a windowed child a writable text stream on *stream*.

    The frozen build is windowed, so ``sys.stdout``/``sys.stderr`` can be
    ``None`` even after the descriptor is redirected.  Attach wrappers in
    that case; otherwise :func:`_ensure_cli_stdio` would replace them with
    ``CONOUT$`` (or leave ``print`` with no stream at all).
    """
    current = _cli.sys.stdout if stream == 1 else _cli.sys.stderr
    if current is not None:
        try:
            current.fileno()
            return
        except (OSError, ValueError):
            pass
    try:
        wrapper = open(  # noqa: SIM115
            stream,
            "w",
            encoding="utf-8",
            errors="replace",
            closefd=False,
        )
    except OSError:
        return
    if stream == 1:
        _cli.sys.stdout = wrapper
    else:
        _cli.sys.stderr = wrapper


def _redirect_elevated_output(
    stdout_path: str | None,
    stderr_path: str | None,
    stdout_identity: _FileIdentity | None = None,
    stderr_identity: _FileIdentity | None = None,
) -> bool:
    """Point this elevated child's stdout/stderr at the parent's files.

    ``Start-Process -Verb RunAs`` rejects the ``-RedirectStandard*``
    parameters on Windows PowerShell 5.1 ("Parameter set cannot be
    resolved"), so the parent passes the paths as arguments and the child
    performs the redirection itself.  Every file must match the identity the
    parent created; returns False if any target is rejected.
    """
    targets: list[tuple[str, int, _FileIdentity | None]] = []
    if stdout_path:
        targets.append((stdout_path, 1, stdout_identity))
    if stderr_path:
        targets.append((stderr_path, 2, stderr_identity))
    if not targets:
        return True
    for stream_obj in (_cli.sys.stdout, _cli.sys.stderr):
        try:
            if stream_obj is not None:
                stream_obj.flush()
        except (OSError, ValueError):
            pass
    ok = True
    for path, stream, identity in targets:
        fd = _cli._open_verified_elevation_file(
            path, identity, truncate=True
        )
        if fd is None:
            ok = False
            continue
        try:
            _cli.os.dup2(fd, stream)
            if hasattr(_cli.os, "setmode"):
                # Keep the CRT from translating the already-CRLF text again.
                _cli.os.setmode(stream, _cli.os.O_BINARY)
            _cli._attach_text_stream(stream)
        except OSError:
            _cli.logger.warning("could not redirect elevation stream %d", stream)
            ok = False
        finally:
            if fd != stream:
                _cli.os.close(fd)
    return ok


def _consume_elevation_args(
    argv: list[str],
) -> tuple[dict[str, str], dict[str, _FileIdentity]]:
    """Strip the relay's internal flags from *argv* and return their values.

    The flags are only ever added by :func:`ensure_elevated`.  Removing them
    here keeps them out of command parsing, help output and any child that
    copies ``sys.argv``.
    """
    paths: dict[str, str] = {}
    identities: dict[str, _FileIdentity] = {}
    cleaned: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        key = _cli._ELEVATION_PATH_ARGS.get(token)
        if key is not None and index + 1 < len(argv):
            paths[key] = argv[index + 1]
            index += 2
            continue
        identity_key = _cli._ELEVATION_IDENTITY_ARGS.get(token)
        if identity_key is not None and index + 1 < len(argv):
            parsed = _cli._parse_file_identity(argv[index + 1])
            if parsed is not None:
                identities[identity_key] = parsed
            index += 2
            continue
        cleaned.append(token)
        index += 1
    argv[:] = cleaned
    return paths, identities


def _elevation_status_begin(
    status_path: str | None = None,
    status_identity: _FileIdentity | None = None,
) -> str | None:
    """Publish this process's PID to the parent relay, when asked to.

    The parent passes ``--elevation-status`` to the elevated child.  The
    path is consumed by :func:`main` before command dispatch, so it can
    never be mistaken for a command argument or leak into a grandchild.
    """
    path = status_path
    if not path:
        return None
    fd = _cli._open_verified_elevation_file(
        path, status_identity, truncate=True
    )
    if fd is None:
        return None
    try:
        with _cli.os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(f"started {_cli.os.getpid()}\n")
            handle.flush()
            _cli.os.fsync(handle.fileno())
    except OSError:
        _cli.logger.warning("could not write elevation status to %s", path)
        return None
    return path


def _elevation_status_end(
    path: str | None,
    rc: int,
    status_identity: _FileIdentity | None = None,
) -> None:
    """Record the child's exit code for the waiting parent."""
    if not path:
        return
    fd = _cli._open_verified_elevation_file(
        path, status_identity, append=True
    )
    if fd is None:
        _cli.logger.warning("could not append elevation status to %s", path)
        return
    try:
        with _cli.os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(f"exited {rc}\n")
            handle.flush()
            _cli.os.fsync(handle.fileno())
    except OSError:
        _cli.logger.warning("could not append elevation status to %s", path)


def _read_elevation_status(
    path: str, identity: _FileIdentity | None = None
) -> tuple[bool, int | None, int | None]:
    """Return ``(started, child_pid, child_rc)`` from the status file."""
    started = False
    child_pid: int | None = None
    child_rc: int | None = None
    text = _cli._read_verified_elevation_text(path, identity)
    if text is None:
        return started, child_pid, child_rc
    for line in text.splitlines():
        key, _, value = line.strip().partition(" ")
        if key == "started":
            try:
                child_pid = int(value)
            except ValueError:
                continue
            started = True
        elif key == "exited":
            try:
                child_rc = int(value)
            except ValueError:
                continue
    return started, child_pid, child_rc


def _stop_elevation_relay(proc: subprocess.Popen[str]) -> None:
    """End a relay whose UAC prompt was never answered."""
    try:
        proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
        return
    except _cli.subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=5)
    except (OSError, _cli.subprocess.TimeoutExpired):
        pass


def _elevated_child_running(pid: int) -> bool:
    """True while *pid* is still alive (Windows only; used after relay loss)."""
    if _cli.os.name != "nt":
        return False
    try:
        kernel32 = _cli.ctypes.windll.kernel32
        # Handles are pointer-sized. Without argtypes every call below
        # truncates them to a C int, so a 64-bit handle can be closed under
        # the wrong value while the real one leaks.
        kernel32.OpenProcess.argtypes = [
            _cli.ctypes.c_uint32,  # dwDesiredAccess
            _cli.ctypes.c_int,  # bInheritHandle
            _cli.ctypes.c_uint32,  # dwProcessId
        ]
        kernel32.OpenProcess.restype = _cli.ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = [_cli.ctypes.c_void_p, _cli.ctypes.c_uint32]
        kernel32.WaitForSingleObject.restype = _cli.ctypes.c_uint32
        kernel32.CloseHandle.argtypes = [_cli.ctypes.c_void_p]
        kernel32.CloseHandle.restype = _cli.ctypes.c_int
        handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        if not handle:
            return False
        try:
            # WAIT_TIMEOUT means the process object is not signalled yet.
            return bool(kernel32.WaitForSingleObject(handle, 0) == 0x102)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


def _wait_for_elevated_child(
    proc: subprocess.Popen[str],
    status_path: str,
    child_pid: int | None,
    status_identity: _FileIdentity | None = None,
) -> tuple[int | None, int | None]:
    """Wait for the relay and, if it died first, the child it launched.

    The relay normally lives for the whole operation (``Start-Process
    -Wait``), so ``proc.wait()`` has no timeout.  If the relay was stopped
    while the child was already starting, keep waiting on the child's PID
    and its status file before returning: temp redirect files may only be
    removed once nothing can still be writing.
    """
    relay_rc = proc.wait()
    _started, pid, child_rc = _cli._read_elevation_status(
        status_path, status_identity
    )
    child_pid = child_pid if child_pid is not None else pid
    if child_rc is None and child_pid is not None:
        while _cli._elevated_child_running(child_pid):
            _started, _pid, child_rc = _cli._read_elevation_status(
                status_path, status_identity
            )
            if child_rc is not None:
                break
            _cli.time.sleep(_cli._ELEVATION_POLL_SECONDS)
        if child_rc is None:
            _started, _pid, child_rc = _cli._read_elevation_status(
                status_path, status_identity
            )
    return relay_rc, child_rc


def ensure_elevated(argv: list[str]) -> int | None:
    """Return None when already elevated (or elevation is unavailable),
    otherwise relaunch elevated and return the child's exit code.

    The child's own exit codes pass through unchanged (1 fail, 2 cancelled,
    3 usage) and its stdout/stderr are relayed verbatim, so scripts keep
    the documented contract and always receive a RESULT line. Only a
    declined or denied UAC prompt itself maps to EXIT_NO_ADMIN.

    Only the UAC prompt is bounded (60 s).  Once the child reports that it
    started, the parent waits for it however long the flash/wipe takes and
    cleans up the redirect directory only after both processes have exited.
    """
    try:
        if _cli.ctypes.windll.shell32.IsUserAnAdmin():
            return None
    except Exception:
        return None
    _cli._eprint("administrator privileges required - relaunching elevated...")
    # When argv[0] is a real .exe (pip launcher or frozen binary), launch
    # it directly; otherwise wrap in python.exe (dev mode).
    if argv[0].lower().endswith(".exe") and _cli.os.path.isfile(argv[0]):
        exe = argv[0]
        args_list = list(argv[1:])
    else:
        exe = _cli.sys.executable
        args_list = list(argv)
    tmp: str | None = None
    tmp_identity: _FileIdentity | None = None
    try:
        tmp = _cli.tempfile.mkdtemp(prefix="flint-elev-")
        tmp_stat = _cli.os.lstat(tmp)
        if _cli._is_link_or_reparse(tmp_stat):
            raise OSError("elevation temp directory is a reparse point")
        tmp_identity = _cli._file_identity(tmp_stat)
        out_file = _cli.os.path.join(tmp, "stdout.txt")
        err_file = _cli.os.path.join(tmp, "stderr.txt")
        status_file = _cli.os.path.join(tmp, "status.txt")
        out_identity = _cli._create_elevation_file(out_file)
        err_identity = _cli._create_elevation_file(err_file)
        status_identity = _cli._create_elevation_file(status_file)
        # Re-check before handing the paths to the elevated child.  The child
        # verifies each opened handle again; this catches a swap early.
        dir_check = _cli.os.lstat(tmp)
        if (
            _cli._is_link_or_reparse(dir_check)
            or _cli._file_identity(dir_check) != tmp_identity
        ):
            raise OSError("elevation temp directory changed")
        for path, identity in (
            (out_file, out_identity),
            (err_file, err_identity),
            (status_file, status_identity),
        ):
            file_check = _cli.os.lstat(path)
            if (
                _cli._is_link_or_reparse(file_check)
                or _cli._file_identity(file_check) != identity
            ):
                raise OSError("elevation redirect file changed")
    except OSError as exc:
        _cli._eprint(f"could not prepare elevation redirect files: {exc}")
        if tmp is not None:
            _cli._remove_elevation_dir(tmp, tmp_identity)
        return _cli.EXIT_NO_ADMIN
    assert tmp is not None
    # Paths travel as ordinary arguments: -Verb RunAs cannot redirect the
    # child's handles, and the elevation broker is not required to preserve
    # this process's environment block.  Each path is paired with the file
    # identity the parent created (SEC-001).
    child_args = list(args_list)
    for path_flag, identity_flag, path, identity in (
        (
            _cli._ELEVATION_STATUS_ARG,
            _cli._ELEVATION_STATUS_IDENTITY_ARG,
            status_file,
            status_identity,
        ),
        (
            _cli._ELEVATION_STDOUT_ARG,
            _cli._ELEVATION_STDOUT_IDENTITY_ARG,
            out_file,
            out_identity,
        ),
        (
            _cli._ELEVATION_STDERR_ARG,
            _cli._ELEVATION_STDERR_IDENTITY_ARG,
            err_file,
            err_identity,
        ),
    ):
        child_args.extend(
            [
                path_flag,
                path,
                identity_flag,
                _cli._format_file_identity(identity),
            ]
        )
    # Build the child's command line with the Windows (MSVCRT) quoting rules
    # and hand it to Start-Process as ONE verbatim string. Wrapping every
    # argument in PowerShell single quotes used to pass the quote characters
    # through to the child, where only double quotes are special: `flint
    # flash` arrived as `"'flash'"` and paths with spaces split apart.
    ps_args = _cli.subprocess.list2cmdline([str(arg) for arg in child_args])
    stdout_text = ""
    stderr_text = ""
    try:
        ps = (
            "$ErrorActionPreference = 'Stop'; "
            "try { "
            f"$p = Start-Process -FilePath {_cli._ps_quote(exe)} "
            f"-ArgumentList {_cli._ps_quote(ps_args)} "
            f"-Verb RunAs -Wait -PassThru; "
            "exit $p.ExitCode "
            "} catch { exit 255 }"
        )
        try:
            proc = _cli._run_elevated_relaunch(ps)
        except OSError as exc:
            _cli._eprint(f"could not relaunch elevated: {exc}")
            return _cli.EXIT_NO_ADMIN

        deadline = _cli.time.monotonic() + _cli._ELEVATION_PROMPT_TIMEOUT_SECONDS
        started = False
        child_pid: int | None = None
        relay_exited = False
        while True:
            started, child_pid, _child_rc = _cli._read_elevation_status(
                status_file, status_identity
            )
            if started:
                break
            if proc.poll() is not None:
                # The relay exited: UAC was declined, or the launch failed
                # before a child could report in. Re-read once in case the
                # child wrote its status just before the relay exited.
                started, child_pid, _child_rc = _cli._read_elevation_status(
                    status_file, status_identity
                )
                relay_exited = True
                break
            if _cli.time.monotonic() >= deadline:
                # The prompt was never accepted: no child can be writing.
                # Stop the relay, then re-check for the narrow race where
                # the child started at the same instant.
                _cli._stop_elevation_relay(proc)
                started, child_pid, _child_rc = _cli._read_elevation_status(
                    status_file, status_identity
                )
                relay_exited = True
                break
            _cli.time.sleep(_cli._ELEVATION_POLL_SECONDS)

        if not started:
            if relay_exited and proc.returncode not in (None, 255):
                _cli._eprint(
                    f"elevation relaunch failed (exit {proc.returncode})"
                )
            else:
                _cli._eprint(
                    "elevation prompt timed out or was not accepted "
                    "(UAC denied)"
                )
            return _cli.EXIT_NO_ADMIN

        # Wait for the child even when the relay already exited.  The
        # prompt-timeout path stops the relay, but the child may have
        # reported ``started`` at the same instant: returning now would
        # delete the redirect directory while the write is still running.
        relay_rc, child_rc = _cli._wait_for_elevated_child(
            proc, status_file, child_pid, status_identity
        )
        # Prefer the child's own exit code; the relay mirrors it, but the
        # status file survives a relay crash.
        rc = child_rc if child_rc is not None else relay_rc
    finally:
        stdout_text = (
            _cli._read_verified_elevation_text(out_file, out_identity) or ""
        )
        stderr_text = (
            _cli._read_verified_elevation_text(err_file, err_identity) or ""
        )
        # Safe now: the child has exited (or never started).
        _cli._remove_elevation_dir(tmp, tmp_identity)
    if stdout_text:
        _cli._print(stdout_text.rstrip("\r\n"))
    if stderr_text:
        _cli._eprint(stderr_text.rstrip("\r\n"))
    if rc == 255:
        _cli._eprint("elevation denied (UAC prompt not accepted)")
        return _cli.EXIT_NO_ADMIN
    if rc in (_cli.EXIT_OK, _cli.EXIT_FAIL, _cli.EXIT_CANCELLED, _cli.EXIT_USAGE):
        return int(rc)
    _cli._eprint(f"elevation relaunch failed (exit {rc})")
    return _cli.EXIT_NO_ADMIN

__all__ = ['_ELEVATION_IDENTITY_ARGS', '_ELEVATION_PATH_ARGS', '_ELEVATION_POLL_SECONDS', '_ELEVATION_PROMPT_TIMEOUT_SECONDS', '_ELEVATION_STATUS_ARG', '_ELEVATION_STATUS_IDENTITY_ARG', '_ELEVATION_STDERR_ARG', '_ELEVATION_STDERR_IDENTITY_ARG', '_ELEVATION_STDOUT_ARG', '_ELEVATION_STDOUT_IDENTITY_ARG', '_FILE_ATTRIBUTE_REPARSE_POINT', '_POWERSHELL', '_FileIdentity', '_attach_text_stream', '_consume_elevation_args', '_create_elevation_file', '_elevated_child_running', '_elevation_status_begin', '_elevation_status_end', '_file_identity', '_format_file_identity', '_is_link_or_reparse', '_open_verified_elevation_file', '_parse_file_identity', '_ps_quote', '_read_elevation_status', '_read_verified_elevation_text', '_redirect_elevated_output', '_remove_elevation_dir', '_run_elevated_relaunch', '_stop_elevation_relay', '_wait_for_elevated_child', 'ensure_elevated']
