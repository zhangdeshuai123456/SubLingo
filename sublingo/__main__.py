"""SubLingo 启动入口：python -m sublingo"""
import asyncio
import sys

from .engine import setup_logging
from .server import SubLingoServer


def main():
    setup_logging()
    server = SubLingoServer()
    try:
        asyncio.run(server.run())
    except KeyboardInterrupt:
        print("\nSubLingo 已退出")
        sys.exit(0)


if __name__ == "__main__":
    main()
