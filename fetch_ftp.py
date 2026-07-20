"""FTP上の1ファイルを取得し、内容を標準出力へストリームする。"""

# 型注釈を実行時に即時評価せず、前方参照や型だけの依存を安全に扱う。
from __future__ import annotations

import argparse
import ftplib
import os
import socket
import sys
from collections.abc import Sequence

EXIT_SUCCESS = 0
EXIT_INTERNAL_ERROR = 1
EXIT_NOT_FOUND = 10
EXIT_PERMISSION_DENIED = 11
EXIT_COMMS_FAILURE = 12


class _ArgumentError(Exception):
    """コマンドライン引数が不正。"""


class _ArgumentParser(argparse.ArgumentParser):
    """argparseの終了コード2を内部エラー1へ統一する。"""

    def error(self, message: str) -> None:
        raise _ArgumentError(message)


def _parser() -> argparse.ArgumentParser:
    """コマンドライン引数を定義する。パスワードはFTP_PASSWORDから取得する。"""
    parser = _ArgumentParser(description="Fetch one file from an FTP server")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=21)
    parser.add_argument("--user", required=True)
    parser.add_argument("--remote-file", required=True)
    parser.add_argument("--timeout", type=float, default=30)
    return parser


def _safe_message(error: BaseException, password: str) -> str:
    """ログを1行に整形し、パスワードが含まれていれば伏せ字にする。"""
    message = str(error).replace("\r", " ").replace("\n", " ")
    if password:
        message = message.replace(password, "***")
    return message


def _log(phase: str, error: BaseException, password: str) -> None:
    error_name = type(error).__name__
    print(
        f"fetch_ftp: {phase}: {error_name}: {_safe_message(error, password)}",
        file=sys.stderr,
    )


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


def _transfer_error_code(error: BaseException) -> int | None:
    """転送エラーをNiFi側の振り分け用終了コードへ変換する。"""
    if isinstance(error, ftplib.error_perm):
        response = str(error)
        try:
            response_code = int(response[:3])
        except ValueError:
            return EXIT_COMMS_FAILURE

        if response_code != 550:
            return EXIT_COMMS_FAILURE

        response_lower = response.lower()
        not_found_phrases = ("no such", "not exist", "not found")
        if any(phrase in response_lower for phrase in not_found_phrases):
            return EXIT_NOT_FOUND
        return EXIT_PERMISSION_DENIED

    if _is_comms_error(error):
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


def _fetch(args: argparse.Namespace, password: str) -> int:
    """FTPへ接続・ログインし、指定ファイルをstdoutへ転送する。"""
    ftp: ftplib.FTP | None = None
    try:
        try:
            ftp = ftplib.FTP(timeout=args.timeout, encoding="utf-8")
            ftp.connect(args.host, args.port)
        except Exception as error:
            if isinstance(error, ftplib.error_perm) or _is_comms_error(error):
                _log("connect", error, password)
                return EXIT_COMMS_FAILURE
            raise

        try:
            ftp.login(args.user, password)
        except Exception as error:
            if isinstance(error, ftplib.error_perm) or _is_comms_error(error):
                _log("login", error, password)
                return EXIT_COMMS_FAILURE
            raise

        try:
            try:
                ftp.sendcmd("OPTS UTF8 ON")
            except Exception:
                pass

            # retrbinaryはバイナリモードを設定し、受信ブロックごとにstdoutへ書き込む。
            ftp.retrbinary("RETR " + args.remote_file, sys.stdout.buffer.write)
            sys.stdout.buffer.flush()
        except Exception as error:
            exit_code = _transfer_error_code(error)
            if exit_code is None:
                raise
            _log("transfer", error, password)
            return exit_code

        return EXIT_SUCCESS
    finally:
        if ftp is not None:
            _disconnect(ftp)


def main(argv: Sequence[str] | None = None) -> int:
    """引数を検証してFTP取得処理を実行し、結果に応じた終了コードを返す。"""
    password = os.environ.get("FTP_PASSWORD", "")
    try:
        try:
            args = _parser().parse_args(argv)
        except _ArgumentError as error:
            _log("arguments", error, password)
            return EXIT_INTERNAL_ERROR
        return _fetch(args, password)
    except Exception as error:
        _log("internal", error, password)
        return EXIT_INTERNAL_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
