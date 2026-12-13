import os
import sys
import traceback

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


def main():
    try:
        from iphone_photo_transfer.gui import main as gui_main

        gui_main()
    except Exception as exc:
        detail = traceback.format_exc()
        try:
            import tkinter as tk
            from tkinter import messagebox

            root = tk.Tk()
            root.withdraw()
            messagebox.showerror(
                "启动失败",
                "程序启动失败：\n\n%s\n\n请先运行 setup_env.ps1 准备环境。\n\n%s"
                % (exc, detail[-2000:]),
            )
            root.destroy()
        except Exception:
            pass
        raise


if __name__ == "__main__":
    main()
