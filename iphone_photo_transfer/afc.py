"""最小化的 AFC（Apple File Conduit）客户端。

这里只实现照片导出需要的只读能力：
- stat / exists / isdir
- listdir
- 流式读取文件（1MB 分块，不把整张照片读进内存）

AFC 协议本身是公开的，报文使用小端 64 位字段。实现不依赖
pymobiledevice3 的 AFC 服务类，从而避免在 Python 3.8 上安装
xonsh / pygnuutils 等较重的可选依赖。
"""

import struct
from datetime import datetime
from typing import Dict, Iterator, Optional

from .errors import AfcError, AfcFileNotFoundError

AFCMAGIC = b"CFA6LPAA"
HEADER_FMT = "<8sQQQQ"
HEADER_SIZE = struct.calcsize(HEADER_FMT)

OP_STATUS = 0x00000001
OP_DATA = 0x00000002
OP_READ_DIR = 0x00000003
OP_GET_FILE_INFO = 0x0000000A
OP_FILE_OPEN = 0x0000000D
OP_FILE_OPEN_RES = 0x0000000E
OP_READ = 0x0000000F
OP_FILE_CLOSE = 0x00000014

MODE_RDONLY = 0x00000001
MAX_READ_SIZE = 4 * 1024 * 1024

STATUS_SUCCESS = 0
STATUS_OBJECT_NOT_FOUND = 8

STATUS_NAMES = {
    0: "SUCCESS",
    1: "UNKNOWN_ERROR",
    2: "OP_HEADER_INVALID",
    3: "NO_RESOURCES",
    4: "READ_ERROR",
    5: "WRITE_ERROR",
    6: "UNKNOWN_PACKET_TYPE",
    7: "INVALID_ARG",
    8: "OBJECT_NOT_FOUND",
    9: "OBJECT_IS_DIR",
    10: "PERM_DENIED",
    11: "SERVICE_NOT_CONNECTED",
    12: "OP_TIMEOUT",
    13: "TOO_MUCH_DATA",
    14: "END_OF_DATA",
    15: "OP_NOT_SUPPORTED",
    16: "OBJECT_EXISTS",
    17: "OBJECT_BUSY",
    18: "NO_SPACE_LEFT",
    19: "OP_WOULD_BLOCK",
    20: "IO_ERROR",
    21: "OP_INTERRUPTED",
    22: "OP_IN_PROGRESS",
    23: "INTERNAL_ERROR",
}


class AfcClient:
    SERVICE_NAME = "com.apple.afc"

    def __init__(self, lockdown, service_name: Optional[str] = None):
        self.service_name = service_name or self.SERVICE_NAME
        self.service = lockdown.start_lockdown_service(self.service_name)
        self.packet_num = 0
        try:
            self.service.socket.settimeout(90.0)
        except Exception:
            pass

    def close(self) -> None:
        try:
            self.service.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()

    def _build_header(self, operation: int, payload: bytes) -> bytes:
        length = HEADER_SIZE + len(payload)
        header = struct.pack(
            HEADER_FMT, AFCMAGIC, length, length, self.packet_num, operation
        )
        self.packet_num += 1
        return header

    def _send(self, operation: int, payload: bytes = b"") -> None:
        self.service.sendall(self._build_header(operation, payload) + payload)

    def _recv_exact(self, size: int) -> bytes:
        try:
            return self.service.recvall(size)
        except Exception as exc:
            raise AfcError("读取 AFC 响应失败，请检查 iPhone 是否已断开: %s" % exc)

    def _recv_packet(self):
        header = self._recv_exact(HEADER_SIZE)
        magic, entire_length, this_length, packet_num, operation = struct.unpack(
            HEADER_FMT, header
        )
        if magic != AFCMAGIC:
            raise AfcError("AFC 响应头无效")
        if entire_length < HEADER_SIZE or entire_length > 64 * 1024 * 1024:
            raise AfcError("AFC 响应长度异常: %s" % entire_length)
        payload_length = entire_length - HEADER_SIZE
        payload = self._recv_exact(payload_length) if payload_length else b""
        return operation, payload

    @staticmethod
    def _parse_status(payload: bytes) -> int:
        if len(payload) < 8:
            return 0
        return int(struct.unpack("<Q", payload[:8])[0])

    def _request(self, operation: int, payload: bytes = b"") -> bytes:
        self._send(operation, payload)
        response_op, response_payload = self._recv_packet()
        if response_op == OP_STATUS:
            status = self._parse_status(response_payload)
            if status != STATUS_SUCCESS:
                self._raise_status(status)
            return b""
        if response_op != OP_DATA:
            raise AfcError("AFC 返回了意外的操作码: 0x%X" % response_op)
        return response_payload

    @staticmethod
    def _raise_status(status: int, path: str = "") -> None:
        name = STATUS_NAMES.get(status, "UNKNOWN")
        message = "AFC 操作失败: %s (%d)" % (name, status)
        if path:
            message += "，路径: %s" % path
        if status == STATUS_OBJECT_NOT_FOUND:
            raise AfcFileNotFoundError(message, status=status, path=path)
        raise AfcError(message, status=status, path=path)

    @staticmethod
    def _encode_text(value: str) -> bytes:
        if "\x00" in value:
            raise AfcError("AFC 路径中不能包含 NUL 字符")
        return value.encode("utf-8")

    @staticmethod
    def _decode_text(value: bytes) -> str:
        return value.decode("utf-8", errors="replace")

    def stat(self, path: str) -> Dict:
        path = _normalize_device_path(path)
        try:
            payload = self._request(
                OP_GET_FILE_INFO, self._encode_text(path) + b"\x00"
            )
        except AfcError as exc:
            # iOS 对不存在文件常常返回 READ_ERROR(4)，部分返回 OBJECT_NOT_FOUND(8)。
            if exc.status in (4, STATUS_OBJECT_NOT_FOUND):
                raise AfcFileNotFoundError(
                    "AFC 中不存在: %s" % path, status=exc.status, path=path
                )
            raise
        fields = payload.split(b"\x00")
        result = {}
        index = 0
        while index + 1 < len(fields):
            key = fields[index]
            value = fields[index + 1]
            if not key:
                index += 1
                continue
            result[self._decode_text(key)] = self._decode_text(value)
            index += 2

        if not result:
            raise AfcError("AFC 返回了空的文件信息", path=path)
        try:
            result["st_size"] = int(result.get("st_size", 0) or 0)
            result["st_blocks"] = int(result.get("st_blocks", 0) or 0)
            mtime_ns = int(result.get("st_mtime", 0) or 0)
            birth_ns = int(result.get("st_birthtime", 0) or 0)
        except ValueError:
            raise AfcError("AFC 文件信息格式异常", path=path)
        result["st_mtime_ns"] = mtime_ns
        result["st_birthtime_ns"] = birth_ns
        result["st_mtime"] = (
            datetime.fromtimestamp(mtime_ns / 1e9) if mtime_ns else None
        )
        result["st_birthtime"] = (
            datetime.fromtimestamp(birth_ns / 1e9) if birth_ns else None
        )
        return result

    def exists(self, path: str) -> bool:
        try:
            self.stat(path)
            return True
        except AfcFileNotFoundError:
            return False

    def isdir(self, path: str) -> bool:
        try:
            return self.stat(path).get("st_ifmt") == "S_IFDIR"
        except AfcFileNotFoundError:
            return False

    def listdir(self, path: str) -> list:
        path = _normalize_device_path(path)
        payload = self._request(OP_READ_DIR, self._encode_text(path) + b"\x00")
        parts = [p for p in payload.split(b"\x00") if p]
        names = [self._decode_text(p) for p in parts]
        if len(names) >= 2 and names[0] == "." and names[1] == "..":
            names = names[2:]
        return [name for name in names if name not in (".", "..")]

    def open(self, path: str) -> int:
        path = _normalize_device_path(path)
        payload = struct.pack("<Q", MODE_RDONLY) + self._encode_text(path) + b"\x00"
        self._send(OP_FILE_OPEN, payload)
        response_op, response = self._recv_packet()
        if response_op == OP_STATUS:
            status = self._parse_status(response)
            if status != STATUS_SUCCESS:
                self._raise_status(status, path)
            raise AfcError("AFC 未返回文件句柄", path=path)
        # 真实设备返回 FILE_OPEN_RES(0x0E)，部分实现返回 DATA。
        if response_op not in (OP_FILE_OPEN_RES, OP_DATA):
            raise AfcError(
                "AFC FILE_OPEN 返回了意外的操作码: 0x%X" % response_op, path=path
            )
        if len(response) < 8:
            raise AfcError("AFC 返回的文件句柄无效", path=path)
        return int(struct.unpack("<Q", response[:8])[0])

    def close_file(self, handle: int) -> None:
        self._request(OP_FILE_CLOSE, struct.pack("<Q", handle))

    def read(self, handle: int, size: int) -> bytes:
        response = self._request(OP_READ, struct.pack("<QQ", int(handle), int(size)))
        return response

    def iter_file(self, path: str, chunk_size: int = 1024 * 1024) -> Iterator[bytes]:
        """流式读取设备文件。调用方负责处理异常/断点。"""
        path = _normalize_device_path(path)
        info = self.stat(path)
        if info.get("st_ifmt") == "S_IFDIR":
            raise AfcError("目标是文件夹，不是文件", path=path)
        remaining = int(info.get("st_size", 0) or 0)
        handle = self.open(path)
        try:
            while remaining > 0:
                request_size = min(max(1, chunk_size), remaining, MAX_READ_SIZE)
                chunk = self.read(handle, request_size)
                if not chunk:
                    raise AfcError("AFC 读取提前结束", path=path)
                remaining -= len(chunk)
                yield chunk
        finally:
            try:
                self.close_file(handle)
            except Exception:
                pass

    def get_file_contents(self, path: str, max_size: int = 8 * 1024 * 1024) -> bytes:
        info = self.stat(path)
        size = int(info.get("st_size", 0) or 0)
        if size > max_size:
            raise AfcError(
                "文件过大（%d 字节），请使用流式读取" % size, path=path
            )
        return b"".join(self.iter_file(path, chunk_size=max(1, min(size, 1024 * 1024))))


def _normalize_device_path(path: str) -> str:
    text = (path or "/").replace("\\", "/")
    if not text.startswith("/"):
        text = "/" + text
    while "//" in text:
        text = text.replace("//", "/")
    return text.rstrip("/") or "/"
