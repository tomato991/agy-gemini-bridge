#!/usr/bin/env python3
"""Minimal pure-stdlib read-only stdio MCP server for Gemini.app Connected Apps.

Python 3.8+ compatible, strictly ASCII, zero shell execution, zero network,
zero arbitrary file paths, and zero recursive Gemini calls.

Exposes exactly 3 read-only tools:
- ``ping``: liveness check
- ``get_capabilities``: filtered view of sibling ``capabilities.json`` (cap 50)
- ``read_public_receipt``: allowlisted receipt JSON under
  ``~/.agy-bridge/gemini-app/public_receipts/<id>.json`` with ``O_NOFOLLOW``,
  owner UID check, ``0400``/``0600`` mode check, single-link, and 32 KiB cap.
"""
from __future__ import annotations

import json
import math
import os
import pwd
import re
import stat
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SERVER_NAME = "agy-public-readonly"
SERVER_VERSION = "0.1.0"
PROTOCOL_VERSION = "2024-11-05"
_SUPPORTED_PROTOCOL_VERSIONS = (PROTOCOL_VERSION,)
MAX_LINE_BYTES = 65536
MAX_DRAIN_BYTES = 256 * 1024
MAX_RECEIPT_BYTES = 32768
MAX_CAPABILITIES_BYTES = 512 * 1024
MAX_CAPABILITIES_RETURNED = 50
_RECEIPT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|z|[+-]\d{2}:?\d{2})?")
_PUBLIC_TEXT_RE = re.compile(r"[A-Za-z0-9 ._:+-]{0,128}")
_VALID_STATUSES = (
    "LIVE_VERIFIED",
    "SCHEMA_ONLY",
    "GUI_CONFIRM_REQUIRED",
    "DELEGATED",
    "BLOCKED",
    "UNKNOWN",
)
_ALLOWED_RECEIPT_KEYS = (
    "receipt_id",
    "status",
    "metric",
    "value",
    "count",
    "elapsed_sec",
    "timestamp",
    "sha256",
    "model_label",
)
_SAFE_RECEIPT_VALUE_ERRORS = frozenset(
    (
        "invalid_receipt_id",
        "receipt_dir_unavailable",
        "receipt_dir_untrusted",
        "dirfd_unsupported",
        "receipt_open_failed",
        "receipt_not_regular",
        "receipt_hardlink_rejected",
        "receipt_owner_mismatch",
        "receipt_mode_rejected",
        "receipt_too_large",
        "receipt_invalid_json",
        "receipt_id_mismatch",
    )
)
_DEFAULT_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
_DEFAULT_RECEIPTS_DIR = _DEFAULT_HOME / ".agy-bridge" / "gemini-app" / "public_receipts"
_SCRIPT_DIR = Path(__file__).resolve().parent

_TOOL_SCHEMAS: List[Dict[str, Any]] = [
    {
        "name": "ping",
        "description": "Read-only liveness check for the agy-public-readonly MCP pilot.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "get_capabilities",
        "description": "List up to 50 entries from the bundled Gemini.app capability registry.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "layer": {"type": "integer", "minimum": 1, "maximum": 5},
                "status": {"type": "string", "enum": list(_VALID_STATUSES)},
                "query": {"type": "string", "maxLength": 64},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "read_public_receipt",
        "description": "Read allowlisted numeric/status fields from a vetted public receipt JSON.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "receipt_id": {
                    "type": "string",
                    "pattern": r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$",
                },
            },
            "required": ["receipt_id"],
            "additionalProperties": False,
        },
    },
]


class _ProtocolError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _no_dup_pairs_hook(pairs: List[Tuple[str, Any]]) -> Dict[str, Any]:
    obj: Dict[str, Any] = {}
    for k, v in pairs:
        if k in obj:
            raise ValueError("duplicate_json_key")
        obj[k] = v
    return obj


def _reject_bad_constant(val: str) -> Any:
    raise ValueError("invalid_json_constant:" + val)


def _strict_json_loads(raw_text: str) -> Any:
    return json.loads(
        raw_text,
        object_pairs_hook=_no_dup_pairs_hook,
        parse_constant=_reject_bad_constant,
    )


def _safe_read_bounded_bytes(path: Path, max_bytes: int, err_prefix: str = "file") -> bytes:
    flags = os.O_RDONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    fd = -1
    try:
        fd = os.open(str(path), flags)
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValueError(err_prefix + "_not_regular")
        if fst.st_uid not in (0, os.getuid()) or (fst.st_mode & 0o022) != 0:
            raise ValueError(err_prefix + "_untrusted")
        if fst.st_nlink != 1:
            raise ValueError(err_prefix + "_hardlink_rejected")
        if fst.st_size > max_bytes:
            raise ValueError(err_prefix + "_too_large")
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(8192, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(err_prefix + "_too_large")
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        raise ValueError(err_prefix + "_unavailable")
    finally:
        if fd >= 0:
            os.close(fd)


def _public_registry_text(val: Any) -> str:
    if isinstance(val, str) and _PUBLIC_TEXT_RE.fullmatch(val) is not None:
        return val
    return ""


def _tool_get_capabilities(args: Dict[str, Any], registry_path: Optional[Path] = None) -> Dict[str, Any]:
    allowed = frozenset(("layer", "status", "query"))
    extra = set(args.keys()) - allowed
    if extra:
        raise _ProtocolError(-32602, "unexpected_arguments")
    layer = args.get("layer")
    if layer is not None and (isinstance(layer, bool) or not isinstance(layer, int) or not (1 <= layer <= 5)):
        raise _ProtocolError(-32602, "invalid_layer")
    status = args.get("status")
    if status is not None and (not isinstance(status, str) or status not in _VALID_STATUSES):
        raise _ProtocolError(-32602, "invalid_status")
    query = args.get("query")
    if query is not None and (not isinstance(query, str) or len(query) > 64):
        raise _ProtocolError(-32602, "invalid_query")

    rp = registry_path if registry_path is not None else (_SCRIPT_DIR / "capabilities.json")
    try:
        raw = _safe_read_bounded_bytes(rp, MAX_CAPABILITIES_BYTES, err_prefix="registry")
        reg = _strict_json_loads(raw.decode("utf-8"))
        if not isinstance(reg, dict) or not isinstance(reg.get("capabilities"), list):
            raise ValueError("registry_shape")
        caps = reg["capabilities"]
        validated: List[Dict[str, Any]] = []
        for it in caps:
            if not isinstance(it, dict):
                raise ValueError("registry_item_shape")
            item_layer = it.get("layer")
            if isinstance(item_layer, bool) or not isinstance(item_layer, int):
                raise ValueError("registry_layer_type")
            item_status = _public_registry_text(it.get("status"))
            if item_status and item_status not in _VALID_STATUSES:
                item_status = ""
            validated.append(
                {
                    "id": _public_registry_text(it.get("id")),
                    "layer": item_layer,
                    "kind": _public_registry_text(it.get("kind")),
                    "risk": _public_registry_text(it.get("risk")),
                    "status": item_status,
                    "owner": _public_registry_text(it.get("owner")),
                }
            )
        validated.sort(key=lambda row: str(row["id"]))
    except (ValueError, RecursionError, OSError, TypeError):
        raise _ProtocolError(-32000, "registry_unavailable")

    q_low = (query or "").strip().lower()
    items: List[Dict[str, Any]] = []
    for pub in validated:
        if layer is not None and pub["layer"] != layer:
            continue
        if status is not None and pub["status"] != status:
            continue
        if q_low:
            hay = "{} {} {} {} {} {}".format(
                pub["id"],
                pub["layer"],
                pub["kind"],
                pub["risk"],
                pub["status"],
                pub["owner"],
            ).lower()
            if q_low not in hay:
                continue
        items.append(pub)
        if len(items) >= MAX_CAPABILITIES_RETURNED:
            break
    return {"ok": True, "count": len(items), "capped_at": MAX_CAPABILITIES_RETURNED, "capabilities": items}


def _safe_open_receipt_bytes(receipt_id: str, receipts_dir: Path) -> bytes:
    if not isinstance(receipt_id, str) or _RECEIPT_ID_RE.fullmatch(receipt_id) is None:
        raise ValueError("invalid_receipt_id")
    if not (hasattr(os, "supports_dir_fd") and os.open in os.supports_dir_fd):
        raise ValueError("dirfd_unsupported")
    base = Path(receipts_dir).expanduser()
    dir_flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        dir_flags |= os.O_DIRECTORY
    if hasattr(os, "O_NOFOLLOW"):
        dir_flags |= os.O_NOFOLLOW
    dir_fd = -1
    file_fd = -1
    try:
        try:
            dir_fd = os.open(str(base), dir_flags)
        except OSError:
            raise ValueError("receipt_dir_unavailable")
        dst = os.fstat(dir_fd)
        if not stat.S_ISDIR(dst.st_mode) or dst.st_uid != os.getuid() or (dst.st_mode & 0o022) != 0:
            raise ValueError("receipt_dir_untrusted")
        flags = os.O_RDONLY
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        if hasattr(os, "O_NONBLOCK"):
            flags |= os.O_NONBLOCK
        fname = receipt_id + ".json"
        file_fd = os.open(fname, flags, dir_fd=dir_fd)
        fst = os.fstat(file_fd)
        if not stat.S_ISREG(fst.st_mode):
            raise ValueError("receipt_not_regular")
        if fst.st_nlink != 1:
            raise ValueError("receipt_hardlink_rejected")
        if fst.st_uid != os.getuid():
            raise ValueError("receipt_owner_mismatch")
        mode = stat.S_IMODE(fst.st_mode)
        if mode not in (0o600, 0o400):
            raise ValueError("receipt_mode_rejected")
        if fst.st_size > MAX_RECEIPT_BYTES:
            raise ValueError("receipt_too_large")
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(file_fd, min(8192, MAX_RECEIPT_BYTES + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_RECEIPT_BYTES:
                raise ValueError("receipt_too_large")
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError:
        raise ValueError("receipt_open_failed")
    finally:
        if file_fd >= 0:
            os.close(file_fd)
        if dir_fd >= 0:
            os.close(dir_fd)


def _filter_receipt_fields(data: Dict[str, Any], rid: str) -> Dict[str, Any]:
    if "receipt_id" in data and (not isinstance(data["receipt_id"], str) or data["receipt_id"] != rid):
        raise ValueError("receipt_id_mismatch")
    filtered: Dict[str, Any] = {}
    for k in _ALLOWED_RECEIPT_KEYS:
        if k not in data:
            continue
        val = data[k]
        if k == "receipt_id":
            filtered[k] = rid
        elif k == "sha256":
            if isinstance(val, str) and _SHA256_RE.fullmatch(val) is not None:
                filtered[k] = val
        elif k == "status":
            if isinstance(val, str) and val in _VALID_STATUSES:
                filtered[k] = val
        elif k == "timestamp":
            if isinstance(val, str) and _TIMESTAMP_RE.fullmatch(val) is not None:
                filtered[k] = val
        elif k in ("value", "count", "elapsed_sec"):
            if type(val) in (int, float) and math.isfinite(val):
                filtered[k] = val
        elif k in ("metric", "model_label"):
            if isinstance(val, str) and _PUBLIC_TEXT_RE.fullmatch(val) is not None:
                filtered[k] = val
    filtered["receipt_id"] = rid
    return filtered


def _tool_read_public_receipt(args: Dict[str, Any], receipts_dir: Optional[Path] = None) -> Dict[str, Any]:
    if set(args.keys()) != {"receipt_id"}:
        raise _ProtocolError(-32602, "invalid_arguments")
    rid = args.get("receipt_id")
    if not isinstance(rid, str) or _RECEIPT_ID_RE.fullmatch(rid) is None:
        raise _ProtocolError(-32602, "invalid_receipt_id")
    raw = _safe_open_receipt_bytes(rid, receipts_dir if receipts_dir is not None else _DEFAULT_RECEIPTS_DIR)
    try:
        data = _strict_json_loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("receipt_invalid_json")
    if not isinstance(data, dict):
        raise ValueError("receipt_invalid_json")
    return {"ok": True, "receipt": _filter_receipt_fields(data, rid)}


def _tool_error_result(message: str) -> Dict[str, Any]:
    return {
        "isError": True,
        "content": [{"type": "text", "text": json.dumps({"ok": False, "error": message}, ensure_ascii=True)}],
    }


class ReadOnlyMCPServer:
    def __init__(
        self,
        *,
        registry_path: Optional[Path] = None,
        receipts_dir: Optional[Path] = None,
    ) -> None:
        self.initialized = False
        self.ready = False
        self.registry_path = registry_path
        self.receipts_dir = receipts_dir

    def _ok(self, msg_id: Any, result: Dict[str, Any]) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _err(self, msg_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}

    def handle_line(self, raw_line: bytes) -> Optional[Dict[str, Any]]:
        try:
            return self._handle_line_inner(raw_line)
        except Exception:
            return self._err(None, -32603, "internal_error")

    def _handle_line_inner(self, raw_line: bytes) -> Optional[Dict[str, Any]]:
        body_len = len(raw_line) - 1 if raw_line.endswith(b"\n") else len(raw_line)
        if body_len > MAX_LINE_BYTES:
            return self._err(None, -32600, "line_too_large")
        if not raw_line.strip():
            return None
        try:
            payload = _strict_json_loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            return self._err(None, -32700, "parse_error")
        if not isinstance(payload, dict):
            return self._err(None, -32600, "invalid_request")
        if "id" in payload and type(payload["id"]) not in (str, int):
            return self._err(None, -32600, "invalid_request")
        if payload.get("jsonrpc") != "2.0" or not isinstance(payload.get("method"), str):
            return self._err(None, -32600, "invalid_request")
        method = payload["method"]
        msg_id = payload.get("id")
        is_notification = "id" not in payload
        params = payload.get("params")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            return None if is_notification else self._err(msg_id, -32602, "invalid_params")

        if method == "initialize":
            if is_notification:
                return None
            if self.initialized:
                return self._err(msg_id, -32600, "invalid_request")
            self.initialized = True
            req_ver = params.get("protocolVersion")
            proto_ver = req_ver if isinstance(req_ver, str) and req_ver in _SUPPORTED_PROTOCOL_VERSIONS else PROTOCOL_VERSION
            return self._ok(
                msg_id,
                {
                    "protocolVersion": proto_ver,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            )
        if method == "notifications/initialized":
            if not is_notification:
                return self._err(msg_id, -32600, "invalid_request")
            if self.initialized:
                self.ready = True
            return None
        if method == "ping":
            return None if is_notification else self._ok(msg_id, {})
        if method.startswith("tools/") and not self.ready:
            return None if is_notification else self._err(msg_id, -32002, "not_initialized")
        if method == "tools/list":
            return None if is_notification else self._ok(msg_id, {"tools": _TOOL_SCHEMAS})
        if method == "tools/call":
            name = params.get("name")
            args = params.get("arguments")
            if args is None:
                args = {}
            if not isinstance(name, str) or not isinstance(args, dict):
                return self._err(msg_id, -32602, "invalid_tool_call")
            try:
                if name == "ping":
                    if args:
                        raise _ProtocolError(-32602, "unexpected_arguments")
                    out = {"ok": True, "server": SERVER_NAME, "version": SERVER_VERSION}
                elif name == "get_capabilities":
                    out = _tool_get_capabilities(args, registry_path=self.registry_path)
                elif name == "read_public_receipt":
                    out = _tool_read_public_receipt(args, receipts_dir=self.receipts_dir)
                else:
                    return None if is_notification else self._err(msg_id, -32602, "unknown_tool")
                return self._ok(msg_id, {"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=True)}]})
            except _ProtocolError as exc:
                return self._err(msg_id, exc.code, exc.message)
            except ValueError as exc:
                first = exc.args[0] if exc.args else None
                code = first if isinstance(first, str) and first in _SAFE_RECEIPT_VALUE_ERRORS else "internal_error"
                return self._ok(msg_id, _tool_error_result(code))
            except Exception:
                return self._ok(msg_id, _tool_error_result("internal_error"))
        return None if is_notification else self._err(msg_id, -32601, "method_not_found")


def main() -> int:
    srv = ReadOnlyMCPServer()
    stdin_buf = sys.stdin.buffer
    max_frame_bytes = MAX_LINE_BYTES + 1
    try:
        while True:
            line = stdin_buf.readline(max_frame_bytes + 1)
            if not line:
                return 0
            if len(line) <= max_frame_bytes:
                if not line.strip():
                    continue
                try:
                    resp = srv.handle_line(line)
                except Exception:
                    resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32603, "message": "internal_error"}}
                if resp is not None:
                    sys.stdout.write(json.dumps(resp, ensure_ascii=True) + "\n")
                    sys.stdout.flush()
                continue
            found_newline = line.endswith(b"\n")
            remaining = MAX_DRAIN_BYTES - len(line)
            while not found_newline and remaining > 0:
                part = stdin_buf.readline(min(65536, remaining))
                if not part:
                    break
                remaining -= len(part)
                if b"\n" in part:
                    found_newline = True
                    break
            err_frame = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "line_too_large"}}
            sys.stdout.write(json.dumps(err_frame, ensure_ascii=True) + "\n")
            sys.stdout.flush()
            if not found_newline:
                return 2
    except BrokenPipeError:
        try:
            devnull_fd = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull_fd, sys.stdout.fileno())
            os.close(devnull_fd)
        except OSError:
            pass
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
