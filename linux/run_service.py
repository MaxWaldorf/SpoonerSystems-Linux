#!/usr/bin/env python3
# Run server/dash_server.pyc on Linux, unchanged.
#
# The service is shipped as CPython 3.13 bytecode; the bytecode itself is
# portable, but two of its imports and its ctypes.windll calls are not.
# This launcher installs the shims (linux/shims/winreg.py, linux/shims/win32.py)
# and then executes the compiled module exactly as python would run it.
#
# Usage: python3.13 linux/run_service.py   (the venv in linux/.venv has grpc)
import importlib.machinery
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PYC = os.path.join(ROOT, "server", "dash_server.pyc")
SHIMS = os.path.join(HERE, "shims")

sys.path.insert(0, SHIMS)

import ctypes
import win32

win32.install()

# The service turns allow_reuse_address off (right on Windows, where it would let
# another program take the port). On Linux it only means "bind even while the
# last run's TIME-WAIT sockets linger", and still refuses a second listener; without
# it a restart within ~60 s dies with Errno 98 and the window stays empty.
import socket
import socketserver

_bind = socketserver.TCPServer.server_bind


def _server_bind(self):
    self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    _bind(self)


socketserver.TCPServer.server_bind = _server_bind

loader = importlib.machinery.SourcelessFileLoader("__main__", PYC)
spec = importlib.util.spec_from_loader("__main__", loader)
mod = importlib.util.module_from_spec(spec)
mod.__name__ = "__main__"
mod.__file__ = PYC
spec.loader.exec_module(mod)