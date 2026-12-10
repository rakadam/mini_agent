"""Pure-Python stdlib stdin/stdout <-> TCP bridge fallback for QEMU guestfwd -cmd:."""

from __future__ import annotations

import os
import selectors
import socket
import sys


def run_bridge(host: str, port: int) -> int:
    sock = socket.create_connection((host, port), timeout=15.0)
    sock.settimeout(None)
    sock.setblocking(False)

    stdin_fd = sys.stdin.fileno()
    stdout_fd = sys.stdout.fileno()
    os.set_blocking(stdin_fd, False)

    sel = selectors.DefaultSelector()
    sel.register(stdin_fd, selectors.EVENT_READ, data="stdin")
    sel.register(sock, selectors.EVENT_READ, data="sock")

    stdin_open = True
    sock_open = True

    try:
        while sock_open:
            events = sel.select(timeout=1.0)
            for key, _mask in events:
                if key.data == "stdin":
                    try:
                        data = os.read(stdin_fd, 65536)
                    except BlockingIOError:
                        continue
                    if not data:
                        sel.unregister(stdin_fd)
                        stdin_open = False
                        try:
                            sock.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                    else:
                        view = memoryview(data)
                        sent = 0
                        while sent < len(view):
                            try:
                                n = sock.send(view[sent:])
                                if n == 0:
                                    sock_open = False
                                    break
                                sent += n
                            except BlockingIOError:
                                selectors_wait = selectors.DefaultSelector()
                                try:
                                    selectors_wait.register(sock, selectors.EVENT_WRITE)
                                    selectors_wait.select(timeout=5.0)
                                finally:
                                    selectors_wait.close()
                elif key.data == "sock":
                    try:
                        data = sock.recv(65536)
                    except BlockingIOError:
                        continue
                    except OSError:
                        sock_open = False
                        break
                    if not data:
                        sock_open = False
                        break
                    view = memoryview(data)
                    written = 0
                    while written < len(view):
                        try:
                            n = os.write(stdout_fd, view[written:])
                            if n == 0:
                                sock_open = False
                                break
                            written += n
                        except BlockingIOError:
                            continue
            if not stdin_open and not sock_open:
                break
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        sel.close()
        try:
            sock.close()
        except OSError:
            pass
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        sys.stderr.write("Usage: python -m mini_agent_runner.tcp_bridge <host> <port>\n")
        return 2
    return run_bridge(args[0], int(args[1]))


if __name__ == "__main__":
    raise SystemExit(main())
