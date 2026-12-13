"""iCloud 照片的可用性检查与用户辅助下载等待。

重要限制：iCloud 原片不能通过 USB/AFC 由电脑直接下载。程序只能：
1. 判断哪些照片不在手机本地（仅 iCloud）；
2. 检查电脑到 Apple/iCloud 的网络是否可达，并结合 iPhone 的网络/运营商状态做提示；
3. 请求用户在 iPhone 照片 App 中打开相册、下载原片，然后轮询 AFC 检测文件是否变为本地；
4. 下载失败/超时后，仅传输本地照片，并把 iCloud-only 照片的文件名等信息记录下来。
"""

import socket
import threading
import time
from typing import Callable, List, Optional, Tuple

APPLE_HOSTS = ("www.icloud.com", "gateway.icloud.com", "www.apple.com")


def check_pc_connectivity(timeout: float = 5.0) -> Tuple[bool, str]:
    results = []
    ok = False
    for host in APPLE_HOSTS:
        try:
            sock = socket.create_connection((host, 443), timeout=timeout)
            sock.close()
            results.append("%s 可达" % host)
            ok = True
            break
        except Exception as exc:
            results.append("%s 不可达（%s）" % (host, exc))
    return ok, "；".join(results)


def device_network_hint(lockdown) -> Tuple[bool, str]:
    """尽力判断 iPhone 是否具备联网条件。

    无法通过公开 lockdown 字段得到实时 Wi-Fi 连接状态，因此这里使用：
    - SIM 是否 ready（可蜂窝上网）
    - 设备是否支持 Wi-Fi
    作为“具备联网条件”的提示；真实下载仍需用户在手机上操作。
    """
    sim_ready = False
    supports_wifi = False
    details = []
    try:
        sim_status = lockdown.get_value(key="SIMStatus")
        sim_ready = str(sim_status) == "kCTSIMSupportSIMStatusReady"
        details.append("SIMStatus=%s" % sim_status)
    except Exception as exc:
        details.append("SIMStatus 读取失败: %s" % exc)
    try:
        wireless = lockdown.get_value(domain="com.apple.mobile.wireless_lockdown")
        if isinstance(wireless, dict):
            supports_wifi = bool(wireless.get("SupportsWifi"))
            details.append("SupportsWifi=%s" % supports_wifi)
    except Exception as exc:
        details.append("Wi-Fi 信息读取失败: %s" % exc)
    ok = sim_ready or supports_wifi
    return ok, "；".join(details)


def check_icloud_connectivity(device_hint: bool = True) -> Tuple[bool, str]:
    pc_ok, pc_detail = check_pc_connectivity()
    if not pc_ok:
        return False, "电脑无法连接 Apple/iCloud：" + pc_detail
    if not device_hint:
        return False, "未检测到 iPhone 具备联网条件（SIM/Wi-Fi 状态不可用）。"
    return True, pc_detail


def partition_assets(
    afc,
    assets: List,
    on_progress: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[List, List]:
    """把照片分成“手机本地可读”和“仅 iCloud/缺失”。"""
    local = []
    cloud = []
    total = len(assets)
    for index, asset in enumerate(assets, start=1):
        if cancel_event is not None and cancel_event.is_set():
            break
        try:
            exists = bool(afc.exists(asset.source_path))
        except Exception:
            exists = False
        if exists:
            local.append(asset)
        else:
            cloud.append(asset)
        if on_progress is not None:
            try:
                on_progress(
                    {
                        "phase": "partition",
                        "done": index,
                        "total": total,
                        "filename": asset.filename,
                        "local": len(local),
                        "cloud": len(cloud),
                    }
                )
            except Exception:
                pass
    return local, cloud


def wait_for_icloud_download(
    afc,
    cloud_assets: List,
    timeout: float = 180.0,
    interval: float = 3.0,
    on_progress: Optional[Callable[[dict], None]] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[List, List]:
    """轮询检测用户是否已在 iPhone 上下载了 iCloud 原片。"""
    pending = list(cloud_assets)
    newly_local = []
    if not pending:
        return newly_local, pending

    started = time.time()
    deadline = started + max(0.0, float(timeout))
    total = len(pending)
    last_name = ""

    while True:
        for asset in list(pending):
            if cancel_event is not None and cancel_event.is_set():
                break
            try:
                exists = bool(afc.exists(asset.source_path))
            except Exception:
                exists = False
            if exists:
                pending.remove(asset)
                newly_local.append(asset)
                last_name = asset.filename

        if on_progress is not None:
            try:
                on_progress(
                    {
                        "phase": "wait",
                        "elapsed": time.time() - started,
                        "timeout": timeout,
                        "remaining": len(pending),
                        "local": len(newly_local),
                        "total": total,
                        "filename": last_name,
                    }
                )
            except Exception:
                pass

        if not pending:
            break
        if cancel_event is not None and cancel_event.is_set():
            break
        if time.time() >= deadline:
            break
        wait_time = min(interval, max(0.0, deadline - time.time()))
        if cancel_event is not None:
            if cancel_event.wait(wait_time):
                break
        else:
            time.sleep(wait_time)

    return newly_local, pending
