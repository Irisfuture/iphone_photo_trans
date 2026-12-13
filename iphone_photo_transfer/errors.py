"""项目异常定义。"""


class IphoneTransferError(Exception):
    """所有项目异常的基类。"""


class DependencyError(IphoneTransferError):
    """缺少运行依赖，例如 pymobiledevice3 / sv-ttk。"""


class DeviceServiceError(IphoneTransferError):
    """Apple Mobile Device Service / usbmuxd 未安装或未启动。"""


class DeviceNotFoundError(IphoneTransferError):
    """没有检测到已连接的 iPhone。"""


class DeviceTrustError(IphoneTransferError):
    """设备尚未信任本电脑，或权限尚未允许。"""


class DeviceLockedError(IphoneTransferError):
    """iPhone 处于锁屏状态，或连接已断开。"""


class AfcError(IphoneTransferError):
    """AFC 协议或文件读取错误。"""

    def __init__(self, message, status=None, path=None):
        super().__init__(message)
        self.status = status
        self.path = path


class AfcFileNotFoundError(AfcError):
    """AFC 中不存在目标文件。"""


class PhotosDbError(IphoneTransferError):
    """无法读取或解析 iOS 照片数据库。"""


class AlbumNotFoundError(IphoneTransferError):
    """相册不存在，或相册结构不受支持。"""


class DestinationSpaceError(IphoneTransferError):
    """目标磁盘空间不足。"""


class TransferCancelled(IphoneTransferError):
    """用户取消了传输。"""


class BatchVerificationError(IphoneTransferError):
    """批次校验失败（文件数或总字节不一致）。"""
