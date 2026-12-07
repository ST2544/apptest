#!/usr/bin/env python3
"""开发期入口：python -m apptest 等价于 apptest 命令。"""
import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
