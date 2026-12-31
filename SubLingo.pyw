"""SubLingo 桌面入口（可直接用 pythonw 运行，等价于 pythonw -m sublingo.desktop）。

通常无需直接运行本文件：安装桌面/开始菜单快捷方式后从快捷方式启动即可。
"""
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from sublingo.desktop import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
