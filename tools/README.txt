可选组件：ExifTool

程序不强制依赖 ExifTool。没有它时：
- 拍摄时间和 GPS 优先来自 iPhone 的 Photos.sqlite；
- 降级“按时间扫描 DCIM”模式仍可传输，但地点信息可能为空。

启用方法：
1. 从 ExifTool 官方网站下载 Windows 64-bit 便携版；
2. 解压后把 exiftool.exe（或 exiftool(-k).exe）放到：
   E:\iphone_photo_trans\tools\exiftool\
3. 重新启动程序。

ExifTool 只用于读取元数据，不会修改照片。
