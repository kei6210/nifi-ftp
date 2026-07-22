"""Recursively list FTP files and reconcile them with the previous listing."""

from __future__ import annotations

import argparse
import ftplib
import json
import math
import os
import posixpath
import re
import socket
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

EXIT_SUCCESS = 0
EXIT_INTERNAL_ERROR = 1
EXIT_NOT_FOUND = 10
EXIT_PERMISSION_DENIED = 11
EXIT_COMMS_FAILURE = 12
EXIT_HISTORY_ERROR = 13

_UNSUPPORTED_CODES = {500, 501, 502}


class _ArgumentError(Exception):
    """Raised instead of argparse's default exit status 2."""


class _HistoryError(Exception):
    """Raised when stdin is not a valid schema-v1 listing."""


class _CapabilityError(Exception):
    """Raised when a required FTP capability is unavailable or malformed."""


class _MetadataError(Exception):
    """Raised when complete metadata cannot be obtained for a file."""


class _MaxDepthError(Exception):
    """Raised when traversal would exceed the configured maximum depth."""


class _MlsdFallback(Exception):
    """Raised only when the first MLSD command is reported as unsupported."""


class _SchemaError(Exception):
    """Raised when generated output violates schema v1."""


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _ArgumentError(message)


def _positive_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return result


def _positive_decimal(value: str) -> Decimal:
    try:
        result = Decimal(value)
    except (InvalidOperation, ValueError) as error:
        raise argparse.ArgumentTypeError("must be a number") from error
    if not result.is_finite() or result <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return result


def _nonnegative_int(value: str) -> int:
    result = int(value)
    if result < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return result


def _parser() -> argparse.ArgumentParser:
    parser = _ArgumentParser(description="Recursively list and track FTP files")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=21)
    parser.add_argument("--user", required=True)
    parser.add_argument("--remote-path", required=True)
    parser.add_argument("--connect-timeout", type=_positive_float, default=30)
    parser.add_argument("--data-timeout", type=_positive_float, default=30)
    parser.add_argument("--max-depth", type=_nonnegative_int, default=32)
    parser.add_argument("--mtime-window-hours", type=_positive_decimal, default=None)
    return parser


def _safe_message(error: BaseException, password: str) -> str:
    message = str(error).replace("\r", " ").replace("\n", " ")
    if password:
        message = message.replace(password, "***")
    return message


def _log(phase: str, error: BaseException, password: str) -> None:
    print(
        f"list_ftp: {phase}: {type(error).__name__}: {_safe_message(error, password)}",
        file=sys.stderr,
    )


def _warn(phase: str, message: str, password: str) -> None:
    print(
        f"list_ftp: {phase}: warning: {_safe_message(RuntimeError(message), password)}",
        file=sys.stderr,
    )


def _response_code(error: BaseException) -> int | None:
    try:
        return int(str(error)[:3])
    except ValueError:
        return None


def _is_550(error: BaseException) -> bool:
    return isinstance(error, ftplib.error_perm) and _response_code(error) == 550


def _is_comms_error(error: BaseException) -> bool:
    return isinstance(
        error,
        (
            ftplib.error_temp,
            ftplib.error_reply,
            ftplib.error_proto,
            EOFError,
            TimeoutError,
            socket.gaierror,
            OSError,
        ),
    )


def _listing_error_code(error: BaseException) -> int | None:
    if isinstance(error, ftplib.error_perm):
        if _response_code(error) != 550:
            return EXIT_COMMS_FAILURE
        response = str(error).lower()
        if any(phrase in response for phrase in ("no such", "not exist", "not found")):
            return EXIT_NOT_FOUND
        return EXIT_PERMISSION_DENIED
    if isinstance(error, (_CapabilityError, _MetadataError)) or _is_comms_error(error):
        return EXIT_COMMS_FAILURE
    return None


def _disconnect(ftp: ftplib.FTP) -> None:
    try:
        ftp.quit()
    except Exception:
        try:
            ftp.close()
        except Exception:
            pass


def _connect(args: argparse.Namespace, password: str) -> ftplib.FTP:
    ftp = ftplib.FTP(timeout=args.connect_timeout, encoding="utf-8")
    try:
        ftp.connect(args.host, args.port)
        ftp.login(args.user, password)
        if ftp.sock is None:
            raise OSError("FTP control socket is unavailable after login")
        ftp.sock.settimeout(args.data_timeout)
        ftp.timeout = args.data_timeout
        try:
            ftp.sendcmd("OPTS UTF8 ON")
        except Exception:
            pass
        return ftp
    except Exception:
        _disconnect(ftp)
        raise


def _supports_mlsd(ftp: ftplib.FTP) -> bool:
    try:
        response = ftp.sendcmd("FEAT")
    except ftplib.error_perm as error:
        if _response_code(error) in _UNSUPPORTED_CODES:
            return False
        raise
    supported = any(
        line.strip().upper().startswith("MLST") for line in response.splitlines()
    )
    if supported:
        try:
            ftp.sendcmd("OPTS MLST type;size;modify;")
        except Exception:
            pass
    return supported


def _normalize_path(path: str) -> str:
    normalized = posixpath.normpath(path)
    return "/" if normalized == "/" else normalized.rstrip("/")


def _join(directory: str, name: str) -> str:
    return _normalize_path(posixpath.join(directory, name))


def _identifier(path: str, filename: str) -> str:
    return posixpath.join(path, filename)


def _validate_args(args: argparse.Namespace) -> None:
    if not args.host:
        raise _ArgumentError("host must not be empty")
    if not args.user:
        raise _ArgumentError("user must not be empty")
    if not 1 <= args.port <= 65535:
        raise _ArgumentError("port must be between 1 and 65535")
    if not posixpath.isabs(args.remote_path):
        raise _ArgumentError("remote-path must be absolute")
    args.remote_path = _normalize_path(args.remote_path)


def _validate_common_entry(entry: object, index: int) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise _SchemaError(f"entry {index} must be an object")
    required = ("v", "filename", "path", "rel_dir", "size", "mtime", "status")
    missing = [name for name in required if name not in entry]
    if missing:
        raise _SchemaError(f"entry {index} is missing {', '.join(missing)}")
    if type(entry["v"]) is not int or entry["v"] != 1:
        raise _SchemaError(f"entry {index} must have integer v=1")
    for field in ("filename", "path", "rel_dir", "status"):
        if not isinstance(entry[field], str):
            raise _SchemaError(f"entry {index} field {field} must be a string")
    for field in ("size", "mtime"):
        if type(entry[field]) is not int or entry[field] < 0:
            raise _SchemaError(
                f"entry {index} field {field} must be a nonnegative integer"
            )
    return entry


def _validate_entries(entries: object, *, output: bool) -> dict[str, tuple[int, int]]:
    if not isinstance(entries, list):
        raise _SchemaError("listing must be a JSON array")
    history: dict[str, tuple[int, int]] = {}
    previous_identifier: str | None = None
    for index, raw_entry in enumerate(entries):
        entry = _validate_common_entry(raw_entry, index)
        identifier = _identifier(entry["path"], entry["filename"])
        if identifier in history:
            raise _SchemaError(f"duplicate identifier: {identifier}")
        history[identifier] = (entry["mtime"], entry["size"])
        if not output:
            continue
        if (
            not posixpath.isabs(entry["path"])
            or _normalize_path(entry["path"]) != entry["path"]
        ):
            raise _SchemaError(f"entry {index} path is not normalized and absolute")
        if (
            not entry["filename"]
            or posixpath.basename(entry["filename"]) != entry["filename"]
            or entry["filename"] in {".", ".."}
        ):
            raise _SchemaError(f"entry {index} filename is not a basename")
        rel_dir = entry["rel_dir"]
        if rel_dir and (
            posixpath.isabs(rel_dir)
            or _normalize_path(rel_dir) != rel_dir
            or rel_dir in {".", ".."}
            or rel_dir.startswith("../")
        ):
            raise _SchemaError(f"entry {index} rel_dir is not normalized and relative")
        if entry["status"] not in {"new", "seen"}:
            raise _SchemaError(f"entry {index} status is invalid")
        if previous_identifier is not None and identifier < previous_identifier:
            raise _SchemaError("entries are not sorted by identifier")
        previous_identifier = identifier
    return history


def _load_history(raw: bytes) -> dict[str, tuple[int, int]]:
    try:
        decoded = raw.decode("utf-8")
        entries = json.loads(decoded)
        return _validate_entries(entries, output=False)
    except (UnicodeDecodeError, json.JSONDecodeError, _SchemaError) as error:
        raise _HistoryError(f"invalid history: {error}") from error


def _read_stdin() -> bytes:
    buffer = getattr(sys.stdin, "buffer", None)
    if buffer is not None:
        return buffer.read()
    return sys.stdin.read().encode("utf-8")


def _probe_directory(ftp: ftplib.FTP, path: str) -> str:
    saved = ftp.pwd()
    try:
        ftp.cwd(path)
        return _normalize_path(ftp.pwd())
    finally:
        ftp.cwd(saved)


def _normalize_nlst_entries(
    entries: Sequence[str], target_dir: str, password: str
) -> list[tuple[str, str]]:
    normalized_target = _normalize_path(target_dir)
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_name in entries:
        if not isinstance(raw_name, str):
            raise _CapabilityError("NLST returned a non-string entry")
        raw_normalized = _normalize_path(raw_name)
        if posixpath.isabs(raw_name) and normalized_target != "/":
            prefix = normalized_target + "/"
            if raw_normalized != normalized_target and not raw_normalized.startswith(
                prefix
            ):
                _warn(
                    "listing",
                    f"ignoring NLST path outside target: {raw_name}",
                    password,
                )
                continue
        filename = posixpath.basename(raw_name)
        if filename in {"", ".", ".."}:
            continue
        if filename in seen:
            _warn("listing", f"ignoring duplicate NLST basename: {filename}", password)
            continue
        seen.add(filename)
        result.append((filename, _join(normalized_target, filename)))
    return result


def _nlst_entries(ftp: ftplib.FTP, target_dir: str) -> list[str]:
    try:
        return ftp.nlst(target_dir)
    except ftplib.error_perm as error:
        if _response_code(error) != 550:
            raise
        saved = ftp.pwd()
        entered = False
        try:
            ftp.cwd(target_dir)
            entered = True
            try:
                return ftp.nlst()
            except ftplib.error_perm as retry_error:
                if _response_code(retry_error) == 550:
                    raise ftplib.error_perm(
                        "550 unable to distinguish empty directory from listing denial"
                    ) from retry_error
                raise
        finally:
            if entered:
                ftp.cwd(saved)


class _BinaryMode:
    def __init__(self, ftp: ftplib.FTP) -> None:
        self.ftp = ftp
        self.enabled = False

    def ensure(self) -> None:
        if self.enabled:
            return
        try:
            self.ftp.voidcmd("TYPE I")
        except Exception as error:
            raise _CapabilityError(f"TYPE I failed: {error}") from error
        self.enabled = True


def _parse_modify(value: str) -> int:
    match = re.fullmatch(r"(\d{14})(?:\.\d+)?", value)
    if match is None:
        raise ValueError(f"invalid modify timestamp: {value}")
    parsed = datetime.strptime(match.group(1), "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    timestamp = int(parsed.timestamp())
    if timestamp < 0:
        raise ValueError(f"modify timestamp predates the Unix epoch: {value}")
    return timestamp


def _fetch_size(ftp: ftplib.FTP, fullpath: str, binary: _BinaryMode) -> int:
    binary.ensure()
    size = ftp.size(fullpath)
    if type(size) is not int or size < 0:
        raise ValueError(f"invalid SIZE response for {fullpath}")
    return size


def _fetch_modify(ftp: ftplib.FTP, fullpath: str) -> int:
    response = ftp.sendcmd("MDTM " + fullpath)
    if not response.startswith("213 "):
        raise ValueError(f"invalid MDTM response for {fullpath}: {response}")
    return _parse_modify(response[4:].strip())


def _metadata_from_facts(
    ftp: ftplib.FTP,
    fullpath: str,
    facts: dict[str, str],
    binary: _BinaryMode,
) -> tuple[int, int]:
    try:
        try:
            size = int(facts["size"])
            if size < 0:
                raise ValueError
        except (KeyError, TypeError, ValueError):
            size = _fetch_size(ftp, fullpath, binary)
        try:
            mtime = _parse_modify(facts["modify"])
        except (KeyError, TypeError, ValueError):
            mtime = _fetch_modify(ftp, fullpath)
        return size, mtime
    except Exception as error:
        raise _MetadataError(
            f"metadata retrieval failed for {fullpath}: {error}"
        ) from error


def _metadata_from_commands(
    ftp: ftplib.FTP, fullpath: str, binary: _BinaryMode
) -> tuple[int, int]:
    try:
        return _fetch_size(ftp, fullpath, binary), _fetch_modify(ftp, fullpath)
    except Exception as error:
        raise _MetadataError(
            f"metadata retrieval failed for {fullpath}: {error}"
        ) from error


def _relative_dir(root: str, directory: str) -> str:
    relative = posixpath.relpath(directory, root)
    return "" if relative == "." else relative


def _observation(
    root: str, parent: str, filename: str, size: int, mtime: int
) -> dict[str, Any]:
    return {
        "filename": filename,
        "path": parent,
        "rel_dir": _relative_dir(root, parent),
        "size": size,
        "mtime": mtime,
    }


def _traverse_mlsd(
    ftp: ftplib.FTP, root: str, max_depth: int, password: str
) -> list[dict[str, Any]]:
    observations: list[dict[str, Any]] = []
    visited: set[str] = set()
    binary = _BinaryMode(ftp)
    first_mlsd = True

    def visit(directory: str, depth: int, canonical: str | None = None) -> None:
        nonlocal first_mlsd
        try:
            canonical_path = canonical or _probe_directory(ftp, directory)
        except ftplib.error_perm as error:
            if depth > 0 and _is_550(error):
                _warn(
                    "traversal",
                    f"skipping inaccessible directory {directory}: {error}",
                    password,
                )
                return
            raise
        if canonical_path in visited:
            _warn(
                "traversal",
                f"cycle detected at {directory} ({canonical_path})",
                password,
            )
            return
        if depth > max_depth:
            raise _MaxDepthError(
                f"directory depth {depth} exceeds max-depth {max_depth}: {directory}"
            )
        visited.add(canonical_path)

        is_first = first_mlsd
        first_mlsd = False
        try:
            entries = list(ftp.mlsd(directory))
        except ftplib.error_perm as error:
            if is_first and _response_code(error) in _UNSUPPORTED_CODES:
                raise _MlsdFallback(str(error)) from error
            if depth > 0 and _is_550(error):
                _warn(
                    "traversal",
                    f"skipping inaccessible directory {directory}: {error}",
                    password,
                )
                return
            if _response_code(error) in _UNSUPPORTED_CODES:
                raise _CapabilityError(
                    f"MLSD failed after traversal began: {error}"
                ) from error
            raise

        for returned_name, original_facts in entries:
            if not isinstance(returned_name, str) or not isinstance(
                original_facts, dict
            ):
                raise _CapabilityError("MLSD returned a malformed entry")
            try:
                facts = {
                    str(key).lower(): value for key, value in original_facts.items()
                }
            except Exception as error:
                raise _CapabilityError("MLSD returned malformed facts") from error
            raw_type = facts.get("type")
            entry_type = raw_type.lower() if isinstance(raw_type, str) else ""
            if entry_type in {"cdir", "pdir"}:
                continue
            if posixpath.basename(returned_name) != returned_name or returned_name in {
                "",
                ".",
                "..",
            }:
                raise _CapabilityError(
                    f"MLSD returned an invalid name: {returned_name}"
                )
            fullpath = _join(directory, returned_name)
            if entry_type == "file":
                size, mtime = _metadata_from_facts(ftp, fullpath, facts, binary)
                observations.append(
                    _observation(root, directory, returned_name, size, mtime)
                )
                continue
            if entry_type == "dir":
                visit(fullpath, depth + 1)
                continue

            try:
                child_canonical = _probe_directory(ftp, fullpath)
            except ftplib.error_perm as error:
                if not _is_550(error):
                    raise
                size, mtime = _metadata_from_commands(ftp, fullpath, binary)
                observations.append(
                    _observation(root, directory, returned_name, size, mtime)
                )
            else:
                visit(fullpath, depth + 1, child_canonical)

    visit(root, 0)
    return observations


def _traverse_nlst(
    ftp: ftplib.FTP, root: str, max_depth: int, password: str
) -> list[dict[str, Any]]:
    observations: list[dict[str, Any]] = []
    visited: set[str] = set()
    binary = _BinaryMode(ftp)

    def visit(directory: str, depth: int, canonical: str | None = None) -> None:
        try:
            canonical_path = canonical or _probe_directory(ftp, directory)
        except ftplib.error_perm as error:
            if depth > 0 and _is_550(error):
                _warn(
                    "traversal",
                    f"skipping inaccessible directory {directory}: {error}",
                    password,
                )
                return
            raise
        if canonical_path in visited:
            _warn(
                "traversal",
                f"cycle detected at {directory} ({canonical_path})",
                password,
            )
            return
        if depth > max_depth:
            raise _MaxDepthError(
                f"directory depth {depth} exceeds max-depth {max_depth}: {directory}"
            )
        visited.add(canonical_path)
        try:
            raw_entries = _nlst_entries(ftp, directory)
        except ftplib.error_perm as error:
            if depth > 0 and _is_550(error):
                _warn(
                    "traversal",
                    f"skipping inaccessible directory {directory}: {error}",
                    password,
                )
                return
            raise
        entries = _normalize_nlst_entries(raw_entries, directory, password)
        for filename, fullpath in entries:
            try:
                child_canonical = _probe_directory(ftp, fullpath)
            except ftplib.error_perm as error:
                if not _is_550(error):
                    raise
                size, mtime = _metadata_from_commands(ftp, fullpath, binary)
                observations.append(
                    _observation(root, directory, filename, size, mtime)
                )
            else:
                visit(fullpath, depth + 1, child_canonical)

    visit(root, 0)
    return observations


def _records(
    observations: Sequence[dict[str, Any]], history: dict[str, tuple[int, int]]
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for observation in observations:
        identifier = _identifier(observation["path"], observation["filename"])
        current = (observation["mtime"], observation["size"])
        record = {"v": 1, **observation}
        record["status"] = "seen" if history.get(identifier) == current else "new"
        records.append(record)
    records.sort(key=lambda item: _identifier(item["path"], item["filename"]))
    return records


def _reference_time() -> int:
    return int(datetime.now(UTC).timestamp())


def _filter_mtime_window(
    observations: Sequence[dict[str, Any]], reference_time: int, window: Decimal
) -> list[dict[str, Any]]:
    window_seconds = window * Decimal(3600)
    return [
        observation
        for observation in observations
        if Decimal(reference_time - observation["mtime"]) <= window_seconds
    ]


def _run(
    args: argparse.Namespace,
    password: str,
    history: dict[str, tuple[int, int]],
) -> tuple[int, str | None]:
    ftp: ftplib.FTP | None = None
    try:
        reference_time = (
            _reference_time() if args.mtime_window_hours is not None else None
        )
        try:
            ftp = _connect(args, password)
        except Exception as error:
            if isinstance(error, ftplib.error_perm) or _is_comms_error(error):
                _log("connect", error, password)
                return EXIT_COMMS_FAILURE, None
            raise

        try:
            use_mlsd = _supports_mlsd(ftp)
        except Exception as error:
            if isinstance(error, ftplib.error_perm) or _is_comms_error(error):
                _log("features", error, password)
                return EXIT_COMMS_FAILURE, None
            raise

        try:
            if use_mlsd:
                try:
                    observations = _traverse_mlsd(
                        ftp, args.remote_path, args.max_depth, password
                    )
                except _MlsdFallback as error:
                    _warn(
                        "features", f"MLSD unsupported; using NLST: {error}", password
                    )
                    observations = _traverse_nlst(
                        ftp, args.remote_path, args.max_depth, password
                    )
            else:
                observations = _traverse_nlst(
                    ftp, args.remote_path, args.max_depth, password
                )
        except _MaxDepthError as error:
            _log("traversal", error, password)
            return EXIT_INTERNAL_ERROR, None
        except Exception as error:
            exit_code = _listing_error_code(error)
            if exit_code is None:
                raise
            _log("listing", error, password)
            return exit_code, None

        if reference_time is not None:
            observations = _filter_mtime_window(
                observations, reference_time, args.mtime_window_hours
            )
        records = _records(observations, history)
        try:
            _validate_entries(records, output=True)
        except _SchemaError as error:
            _log("output-schema", error, password)
            return EXIT_INTERNAL_ERROR, None
        return (
            EXIT_SUCCESS,
            json.dumps(records, ensure_ascii=False, separators=(",", ":")) + "\n",
        )
    finally:
        if ftp is not None:
            _disconnect(ftp)


def main(argv: Sequence[str] | None = None) -> int:
    """Run recursive FTP listing and history reconciliation."""
    password = os.environ.get("FTP_PASSWORD", "")
    try:
        try:
            args = _parser().parse_args(argv)
            _validate_args(args)
        except (ValueError, _ArgumentError) as error:
            _log("arguments", error, password)
            return EXIT_INTERNAL_ERROR
        try:
            history = _load_history(_read_stdin())
        except _HistoryError as error:
            _log("history", error, password)
            return EXIT_HISTORY_ERROR
        exit_code, payload = _run(args, password, history)
        if exit_code == EXIT_SUCCESS:
            if payload is None:
                raise RuntimeError("successful run did not produce a payload")
            sys.stdout.write(payload)
        return exit_code
    except Exception as error:
        _log("internal", error, password)
        return EXIT_INTERNAL_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
