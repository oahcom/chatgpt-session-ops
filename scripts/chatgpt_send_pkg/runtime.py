# Generated Wave 6 implementation module.
# Executed in the compatibility facade's shared globals.

import base64
import contextlib
import copy
import csv
import fcntl
import gzip
import hashlib
import http.client
import inspect
import ipaddress
import math
import stat
import json
import os
import re
import shlex
import socket
import stat
import ssl
import struct
import subprocess
import sys
import unicodedata
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from datetime import datetime
if os.path.dirname(os.path.abspath(__file__)) not in sys.path:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pow_solver import solve  # noqa: E402
BASE = os.path.abspath(
    os.environ.get("CHATGPT_RUNTIME_DIR")
    or os.environ.get("CHATGPT_SESSION_OPS_RUNTIME_DIR")
    or os.path.dirname(os.path.abspath(__file__))
)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/157.0.0.0 Safari/537.36 Edg/157.0.4341.60")
CTX = ssl.create_default_context()
_OPENAI_COOKIE_DOMAINS = ("chatgpt.com", "openai.com")
API_BASE = os.environ.get("CHATGPT_BASE", "https://chatgpt.com").rstrip("/")
DEFAULT_SEND_TIMEOUT = 600
SEND_TIMEOUT = None
def _parse_timeout(raw):
    """把一次超时配置收敛成正整数秒；不可用返回 None（由调用方决定回退到哪个默认）。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        v = int(s, 10)
    except (TypeError, ValueError):
        print("WARN: 超时值不是整数：%r —— 按未指定处理" % (raw,), flush=True)
        return None
    if v <= 0:
        print("WARN: 超时必须 > 0（收到 %r）—— 按未指定处理" % (raw,), flush=True)
        return None
    return v
def _extract_timeout_flag(argv):
    """从 argv 里摘出 `--timeout N` / `--timeout=N`，返回 (原始值或 None, 剩余 argv)。

    为什么要先摘出来：这个脚本没有 argparse，`<conv_id> <prompt_file>` 的位置校验
    是 `len(args) != 2`——`--timeout 600` 留在 args 里会被当成第三个位置参数，
    所有既有调用方式（不带 --timeout）必须继续可用，带 --timeout 也不能变位置语义。
    """
    out, value, seen = [], None, False
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--timeout" or a.startswith("--timeout="):
            if seen:
                raise ValueError("--timeout 重复指定")
            if a == "--timeout":
                if i + 1 >= len(argv):
                    raise ValueError("--timeout 需要秒数（形如 --timeout 600）")
                value = argv[i + 1]
                i += 2
            else:
                value = a.split("=", 1)[1]
                i += 1
            seen = True
            continue
        out.append(a)
        i += 1
    return value, out
SEND_TIMEOUT = _parse_timeout(os.environ.get("CHATGPT_SEND_TIMEOUT"))
SEND_TIMEOUT_SOURCE = "env" if SEND_TIMEOUT is not None else ""
def _cap_timeout(default):
    """辅助请求（tail/GET 全文）的超时上限：只允许 --timeout 收紧，绝不放宽。

    为什么不直接全用 --timeout：这些 GET 本来是 90/120s 的短请求，给 600s 只会让
    卡死的 GET 更慢；给 --timeout 60 时它们必须跟着一起变短，否则探针仍会拖满 90s。
    """
    if SEND_TIMEOUT is None:
        return default
    return min(default, SEND_TIMEOUT)
