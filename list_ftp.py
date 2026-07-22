"""FTP上のファイルを再帰的に列挙し、前回の一覧と照合する。"""

# 型注釈を実行時に即時評価せず、前方参照や型だけの依存を安全に扱う。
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

# 終了コードはNiFi側でsuccessや各種failureへ振り分けるために使用する。
EXIT_SUCCESS = 0
EXIT_INTERNAL_ERROR = 1
EXIT_NOT_FOUND = 10
EXIT_PERMISSION_DENIED = 11
EXIT_COMMS_FAILURE = 12
EXIT_HISTORY_ERROR = 13

_UNSUPPORTED_CODES = {500, 501, 502}


# エラーの発生段階を型で区別し、終了コードとログ出力先を決める。
class _ArgumentError(Exception):
    pass


class _HistoryError(Exception):
    pass


class _CapabilityError(Exception):
    pass


class _MetadataError(Exception):
    pass


class _MaxDepthError(Exception):
    pass


class _MlsdFallback(Exception):
    pass


class _SchemaError(Exception):
    pass


class _ArgumentParser(argparse.ArgumentParser):
    """argparseの終了コード2を内部エラー1へ統一する。"""

    def error(self, message: str) -> None:
        raise _ArgumentError(message)


def _positive_float(value: str) -> float:
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return result


def _nonnegative_int(value: str) -> int:
    result = int(value)
    if result < 0:
        raise argparse.ArgumentTypeError("must be zero or greater")
    return result


def _positive_decimal(value: str) -> Decimal:
    # float丸め誤差を避けるため、argparseが渡す文字列からDecimalへ直接変換する
    # (floatを経由すると4.1*3600のような計算で境界値を割り込むことがある)。
    try:
        result = Decimal(value)
    except (InvalidOperation, ValueError) as error:
        raise argparse.ArgumentTypeError("must be a number") from error
    if not result.is_finite() or result <= 0:
        raise argparse.ArgumentTypeError("must be greater than zero")
    return result


def _parser() -> argparse.ArgumentParser:
    """コマンドライン引数を定義する。パスワードはFTP_PASSWORDから取得する。"""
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
    """ログを1行に整形し、パスワードが含まれていれば伏せ字にする。"""
    message = str(error).replace("\r", " ").replace("\n", " ")
    return message.replace(password, "***") if password else message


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
    """列挙エラーをNiFi側の振り分け用終了コードへ変換する。"""
    if isinstance(error, ftplib.error_perm):
        if _response_code(error) != 550:
            return EXIT_COMMS_FAILURE
        message = str(error).lower()
        if any(word in message for word in ("no such", "not exist", "not found")):
            return EXIT_NOT_FOUND
        return EXIT_PERMISSION_DENIED
    if isinstance(error, (_CapabilityError, _MetadataError)) or _is_comms_error(error):
        return EXIT_COMMS_FAILURE
    return None


def _disconnect(ftp: ftplib.FTP) -> None:
    """QUITに失敗してもソケットを閉じる。切断エラーは本処理の結果を変えない。"""
    try:
        ftp.quit()
    except Exception:
        try:
            ftp.close()
        except Exception:
            pass


def _connect(args: argparse.Namespace, password: str) -> ftplib.FTP:
    """FTPへ接続してログインし、制御接続とデータ接続のtimeoutを設定する。"""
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
            pass  # UTF-8の有効化を拒否するサーバーでも処理は継続する。
        return ftp
    except Exception:
        _disconnect(ftp)
        raise


def _supports_mlsd(ftp: ftplib.FTP) -> bool:
    """FEAT応答から、機械可読なMLSD/MLSTを利用できるか判定する。"""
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
    """履歴照合で使用する一意なフルパスを作る。"""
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
    """履歴と出力に共通する必須フィールドと型を検証する。"""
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
    """JSON一覧を検証し、フルパスから(mtime, size)を引ける履歴に変換する。"""
    if not isinstance(entries, list):
        raise _SchemaError("listing must be a JSON array")
    history: dict[str, tuple[int, int]] = {}
    previous: str | None = None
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
        if previous is not None and identifier < previous:
            raise _SchemaError("entries are not sorted by identifier")
        previous = identifier
    return history


def _load_history(raw: bytes) -> dict[str, tuple[int, int]]:
    """stdinのUTF-8 JSONを読み、照合用の履歴へ変換する。初回は[]を渡す。"""
    try:
        return _validate_entries(json.loads(raw.decode("utf-8")), output=False)
    except (UnicodeDecodeError, json.JSONDecodeError, _SchemaError) as error:
        raise _HistoryError(f"invalid history: {error}") from error


def _read_stdin() -> bytes:
    buffer = getattr(sys.stdin, "buffer", None)
    return buffer.read() if buffer is not None else sys.stdin.read().encode("utf-8")


def _probe_directory(ftp: ftplib.FTP, path: str) -> str:
    """CWDを使ってディレクトリか確認し、サーバー上の正規パスを返す。"""
    saved = ftp.pwd()
    try:
        ftp.cwd(path)
        return _normalize_path(ftp.pwd())
    finally:
        ftp.cwd(saved)


def _normalize_nlst_entries(
    entries: Sequence[str], target_dir: str, password: str
) -> list[tuple[str, str]]:
    """サーバーごとに異なるNLSTの相対・絶対パス応答を統一する。"""
    target = _normalize_path(target_dir)
    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    for raw_name in entries:
        if not isinstance(raw_name, str):
            raise _CapabilityError("NLST returned a non-string entry")
        normalized = _normalize_path(raw_name)
        if posixpath.isabs(raw_name) and target != "/":
            prefix = target + "/"
            if normalized != target and not normalized.startswith(prefix):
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
        result.append((filename, _join(target, filename)))
    return result


def _nlst_entries(ftp: ftplib.FTP, target_dir: str) -> list[str]:
    """パス指定NLSTを拒否するサーバーでは対象へ移動して再試行する。"""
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
    """SIZE取得前にTYPE Iを一度だけ送信する。"""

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
    """FTPのUTC更新日時をUnix秒へ変換する。小数秒は切り捨てる。"""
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


def _metadata(
    ftp: ftplib.FTP,
    fullpath: str,
    binary: _BinaryMode,
    facts: dict[str, str] | None = None,
) -> tuple[int, int]:
    """MLSD factsを優先し、不足項目だけSIZE/MDTMで補完する。"""
    try:
        if facts is None:
            return _fetch_size(ftp, fullpath, binary), _fetch_modify(ftp, fullpath)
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


def _observation(
    root: str, parent: str, filename: str, size: int, mtime: int
) -> dict[str, Any]:
    relative = posixpath.relpath(parent, root)
    return {
        "filename": filename,
        "path": parent,
        "rel_dir": "" if relative == "." else relative,
        "size": size,
        "mtime": mtime,
    }


def _traverse(
    ftp: ftplib.FTP,
    root: str,
    max_depth: int,
    password: str,
    *,
    use_mlsd: bool,
) -> list[dict[str, Any]]:
    """MLSDまたはNLSTを使って再帰探索する共通実装。"""
    observations: list[dict[str, Any]] = []
    visited: set[str] = set()
    binary = _BinaryMode(ftp)
    first_mlsd = True

    def inaccessible(directory: str, error: ftplib.error_perm) -> None:
        _warn(
            "traversal",
            f"skipping inaccessible directory {directory}: {error}",
            password,
        )

    def list_directory(
        directory: str, depth: int
    ) -> list[tuple[str, str, dict[str, str], str]] | None:
        """(名前, 種別, facts, フルパス)の一覧を返す。子の550はスキップする。"""
        nonlocal first_mlsd
        if not use_mlsd:
            try:
                raw_entries = _nlst_entries(ftp, directory)
            except ftplib.error_perm as error:
                if depth > 0 and _is_550(error):
                    inaccessible(directory, error)
                    return None
                raise
            return [
                (name, "", {}, fullpath)
                for name, fullpath in _normalize_nlst_entries(
                    raw_entries, directory, password
                )
            ]

        is_first = first_mlsd
        first_mlsd = False
        try:
            raw_entries = list(ftp.mlsd(directory))
        except ftplib.error_perm as error:
            code = _response_code(error)
            if is_first and code in _UNSUPPORTED_CODES:
                raise _MlsdFallback(str(error)) from error
            if depth > 0 and _is_550(error):
                inaccessible(directory, error)
                return None
            if code in _UNSUPPORTED_CODES:
                raise _CapabilityError(
                    f"MLSD failed after traversal began: {error}"
                ) from error
            raise

        entries = []
        for name, original_facts in raw_entries:
            if not isinstance(name, str) or not isinstance(original_facts, dict):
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
            if posixpath.basename(name) != name or name in {"", ".", ".."}:
                raise _CapabilityError(f"MLSD returned an invalid name: {name}")
            entries.append((name, entry_type, facts, _join(directory, name)))
        return entries

    def visit(directory: str, depth: int, canonical: str | None = None) -> None:
        try:
            canonical_path = canonical or _probe_directory(ftp, directory)
        except ftplib.error_perm as error:
            if depth > 0 and _is_550(error):
                inaccessible(directory, error)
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

        entries = list_directory(directory, depth)
        if entries is None:
            return
        for filename, entry_type, facts, fullpath in entries:
            if entry_type == "file":
                size, mtime = _metadata(ftp, fullpath, binary, facts)
                observations.append(
                    _observation(root, directory, filename, size, mtime)
                )
            elif entry_type == "dir":
                visit(fullpath, depth + 1)
            else:
                # NLSTやtype不明のMLSDではCWDの成否でディレクトリとファイルを判別する。
                try:
                    child_canonical = _probe_directory(ftp, fullpath)
                except ftplib.error_perm as error:
                    if not _is_550(error):
                        raise
                    size, mtime = _metadata(ftp, fullpath, binary)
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
    """現在値を履歴と照合し、new/seenを付与してフルパス順に並べる。"""
    records = []
    for observation in observations:
        identifier = _identifier(observation["path"], observation["filename"])
        current = (observation["mtime"], observation["size"])
        record = {"v": 1, **observation}
        record["status"] = "seen" if history.get(identifier) == current else "new"
        records.append(record)
    records.sort(key=lambda item: _identifier(item["path"], item["filename"]))
    return records


def _reference_time() -> int:
    """mtime-window判定の基準時刻をUTC epoch秒(整数)で1回だけ取得する。"""
    return int(datetime.now(UTC).timestamp())


def _filter_mtime_window(
    observations: Sequence[dict[str, Any]], reference_time: int, window: Decimal
) -> list[dict[str, Any]]:
    """基準時刻からwindow時間以内(境界含む)に更新されたファイルのみ残す。

    未来のmtime(基準時刻より新しい)も差が負になり判定式を自動的に満たすため対象に含める。
    """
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
    """接続、機能判定、探索、履歴照合を実行し、終了コードとJSONを返す。"""
    ftp: ftplib.FTP | None = None
    try:
        # mtime-window-hours指定時のみ、接続前に基準時刻を1回だけ取得する。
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
                    observations = _traverse(
                        ftp, args.remote_path, args.max_depth, password, use_mlsd=True
                    )
                except _MlsdFallback as error:
                    _warn(
                        "features", f"MLSD unsupported; using NLST: {error}", password
                    )
                    observations = _traverse(
                        ftp, args.remote_path, args.max_depth, password, use_mlsd=False
                    )
            else:
                observations = _traverse(
                    ftp, args.remote_path, args.max_depth, password, use_mlsd=False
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
        return EXIT_SUCCESS, json.dumps(
            records, ensure_ascii=False, separators=(",", ":")
        ) + "\n"
    finally:
        if ftp is not None:
            _disconnect(ftp)


def main(argv: Sequence[str] | None = None) -> int:
    """引数と履歴を検証してFTP一覧処理を実行する。"""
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
