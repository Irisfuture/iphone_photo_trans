"""设备连接、信任与权限等待。

本模块对 pymobiledevice3 采用延迟导入：
- 即使依赖尚未安装，GUI 仍能启动并给出安装提示；
- 只依赖 pymobiledevice3 的核心 usbmux / lockdown 模块，避免其 AFC
  服务对 xonsh 等可选依赖的要求。
"""

import socket
import subprocess
import threading
import time
from typing import Callable, List, Optional

from .afc import AfcClient
from .errors import (
    DependencyError,
    DeviceLockedError,
    DeviceNotFoundError,
    DeviceServiceError,
    DeviceTrustError,
    IphoneTransferError,
)
from .models import DeviceInfo

APPLE_SERVICE_NAME = "Apple Mobile Device Service"


def _import_pymobiledevice3():
    try:
        from pymobiledevice3 import usbmux  # noqa: F401
        from pymobiledevice3.lockdown import create_using_usbmux  # noqa: F401
    except Exception as exc:
        raise DependencyError(
            "缺少 pymobiledevice3 或依赖不完整。请先运行 setup_env.ps1。原始错误: %s"
            % exc
        )
    return usbmux, create_using_usbmux


def check_apple_service() -> tuple:
    """查询 Apple Mobile Device Service / Apple Devices 是否在运行。

    Apple Devices 商店版不一定注册旧版 "Apple Mobile Device Service" 名称，
    但会启动 AppleMobileDeviceProcess 并监听 usbmux 端口 27015，因此这里
    同时检查服务名、进程名和端口。
    """
    installed = False
    running = False
    details = []

    try:
        completed = subprocess.run(
            ["sc", "query", APPLE_SERVICE_NAME],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        output = completed.stdout.decode("mbcs", errors="replace")
        if completed.returncode == 0:
            installed = True
            running = "RUNNING" in output.upper() or "正在运行" in output
        details.append(output.strip())
    except Exception as exc:
        details.append(str(exc))

    # 商店版 Apple Devices：usbmuxd 端口。
    if not running:
        try:
            with socket.create_connection(("127.0.0.1", 27015), timeout=1.0):
                installed = True
                running = True
                details.append("usbmuxd 27015 可连接")
        except OSError:
            pass

    # 商店版进程。
    try:
        import psutil

        for proc in psutil.process_iter(["name"]):
            name = (proc.info.get("name") or "").lower()
            if "applemobiledevice" in name or "usbmuxd" in name:
                installed = True
                running = True
                details.append("进程: " + name)
                break
    except Exception:
        pass

    return installed, running, "\n".join(details)


def list_devices() -> List:
    usbmux, _ = _import_pymobiledevice3()
    try:
        return usbmux.list_devices()
    except Exception as exc:
        text = str(exc)
        if (
            isinstance(exc, (ConnectionRefusedError, FileNotFoundError))
            or "actively refused" in text.lower()
            or "拒绝" in text
            or "usbmux" in text.lower()
        ):
            raise DeviceServiceError(
                "未检测到 Apple Mobile Device Service。请先安装并打开 Apple Devices"
                "（微软商店），然后重新插入 iPhone。"
            )
        raise DeviceServiceError("无法连接 usbmuxd: %s" % exc)


def connect(udid: Optional[str] = None, pair_timeout: float = 180.0) -> "DeviceSession":
    usbmux, create_using_usbmux = _import_pymobiledevice3()
    try:
        devices = usbmux.list_devices()
    except Exception as exc:
        raise DeviceServiceError("无法枚举 iPhone: %s" % exc)
    if not devices:
        raise DeviceNotFoundError("没有检测到已连接的 iPhone")

    try:
        lockdown = create_using_usbmux(
            serial=udid,
            autopair=True,
            pair_timeout=pair_timeout,
            connection_type="USB",
        )
    except Exception as exc:
        name = exc.__class__.__name__
        text = str(exc)
        if name in (
            "PairingDialogResponsePendingError",
            "NotTrustedError",
            "NotPairedError",
            "PasswordRequiredError",
            "UserDeniedPairingError",
        ):
            raise DeviceTrustError(
                "iPhone 尚未信任本电脑。请解锁手机，在弹窗中点“信任”，"
                "并输入锁屏密码。原始错误: %s" % text
            )
        if name in ("ConnectionTerminatedError", "ConnectionFailedError"):
            raise DeviceLockedError(
                "连接已中断。请保持 iPhone 解锁并重新连接数据线。原始错误: %s" % text
            )
        raise IphoneTransferError("连接 iPhone 失败: %s" % text)

    info = _read_device_info(lockdown)
    return DeviceSession(lockdown=lockdown, info=info)


def _read_device_info(lockdown) -> DeviceInfo:
    def get_value(key: str) -> str:
        try:
            value = lockdown.get_value(key=key)
            return "" if value is None else str(value)
        except Exception:
            return ""

    return DeviceInfo(
        name=get_value("DeviceName") or "iPhone",
        product_type=get_value("ProductType"),
        product_version=get_value("ProductVersion"),
        build_version=get_value("BuildVersion"),
        udid=get_value("UniqueDeviceID") or getattr(lockdown, "udid", "") or "",
        connection_type="USB",
    )


class DeviceSession:
    def __init__(self, lockdown, info: DeviceInfo):
        self.lockdown = lockdown
        self.info = info
        self.afc: Optional[AfcClient] = None

    def open_afc(self) -> AfcClient:
        if self.afc is None:
            self.afc = AfcClient(self.lockdown)
        return self.afc

    def close(self) -> None:
        if self.afc is not None:
            self.afc.close()
            self.afc = None
        try:
            self.lockdown.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


def wait_for_device(
    udid: Optional[str] = None,
    cancel_event: Optional[threading.Event] = None,
    on_status: Optional[Callable[[str, str], None]] = None,
    poll_seconds: float = 2.0,
) -> DeviceSession:
    """等待用户连接/解锁/信任 iPhone。

    on_status(state, message) 中的 state 可能为：
    need_device / need_trust / need_unlock / connected / apple_devices_missing
    """
    cancel_event = cancel_event or threading.Event()
    last_state = None

    def report(state: str, message: str) -> None:
        nonlocal last_state
        if state != last_state or state == "connected":
            last_state = state
            if on_status is not None:
                on_status(state, message)

    while not cancel_event.is_set():
        try:
            devices = list_devices()
            if not devices:
                report(
                    "need_device",
                    "请用 USB 数据线连接 iPhone，并保持手机解锁。",
                )
                cancel_event.wait(poll_seconds)
                continue

            report(
                "need_trust",
                "正在等待 iPhone 授权：请解锁手机；如弹出“信任此电脑”，请点“信任”并输入锁屏密码。",
            )
            session = connect(udid=udid, pair_timeout=180.0)
            report("connected", "已连接: %s" % session.info.display)
            return session
        except DependencyError:
            raise
        except DeviceServiceError:
            report(
                "apple_devices_missing",
                "未检测到 Apple Mobile Device Service。请安装 Apple Devices 并重新连接 iPhone。",
            )
            cancel_event.wait(poll_seconds)
        except DeviceTrustError:
            report(
                "need_trust",
                "请在 iPhone 上点“信任”，并输入锁屏密码；如出现“允许访问照片和视频”请点允许。",
            )
            cancel_event.wait(poll_seconds)
        except DeviceLockedError:
            report("need_unlock", "请解锁 iPhone 并保持屏幕常亮。")
            cancel_event.wait(poll_seconds)
        except DeviceNotFoundError:
            report("need_device", "请连接 iPhone 并保持解锁。")
            cancel_event.wait(poll_seconds)
        except Exception as exc:
            report(
                "error",
                "连接失败，将自动重试: %s" % exc,
            )
            cancel_event.wait(poll_seconds)

    raise DeviceNotFoundError("已取消等待设备")


def quick_probe() -> dict:
    """不等待、不配对，仅用于诊断界面。"""
    result = {
        "apple_service_installed": False,
        "apple_service_running": False,
        "apple_service_detail": "",
        "devices": [],
        "error": "",
    }
    installed, running, detail = check_apple_service()
    result["apple_service_installed"] = installed
    result["apple_service_running"] = running
    result["apple_service_detail"] = detail
    try:
        devices = list_devices()
        result["devices"] = [
            {
                "serial": getattr(d, "serial", ""),
                "connection_type": getattr(d, "connection_type", ""),
            }
            for d in devices
        ]
    except Exception as exc:
        result["error"] = str(exc)
    return result


def sleep_with_cancel(seconds: float, cancel_event: Optional[threading.Event]) -> bool:
    """返回 True 表示被取消。"""
    if cancel_event is None:
        time.sleep(seconds)
        return False
    return cancel_event.wait(seconds)
