"""
PVTK TCP Network Socket Client
Handles binary packet framing and streaming over persistent TCP connection.
"""

import socket
import struct
import time
from core.message import Message

import base64
import threading
import weakref
from typing import Optional, Dict, Any, Tuple
from core.message import Message

active_connections: "weakref.WeakSet[PVTKConnection]" = weakref.WeakSet()
active_conn_lock = threading.Lock()
global_pause_event = threading.Event()


def _normalize_stop_events(stop_event: Any = None) -> Tuple[threading.Event, ...]:
    """Converts None, a threading.Event, or an iterable of Events into a clean tuple."""
    if stop_event is None:
        return ()
    if hasattr(stop_event, "is_set"):
        return (stop_event,)
    try:
        return tuple(ev for ev in stop_event if ev is not None and hasattr(ev, "is_set"))
    except TypeError:
        return ()


def _is_server_in_maintenance_by_key(server_key: Optional[str]) -> bool:
    if not server_key or ":" not in str(server_key):
        return False
    try:
        host, port_str = str(server_key).rsplit(":", 1)
        port = int(port_str)
        from core.server_maintenance import ServerMaintenanceManager
        return ServerMaintenanceManager.is_in_maintenance(game_host=host, game_port=port)
    except Exception:
        return False


def is_stop_requested(stop_event: Any = None, server_key: Optional[str] = None) -> bool:
    """Returns True if global pause, any passed stop_event, or target server maintenance is active."""
    if global_pause_event.is_set():
        return True
    for ev in _normalize_stop_events(stop_event):
        try:
            if ev.is_set():
                return True
        except Exception:
            pass
    if server_key and _is_server_in_maintenance_by_key(server_key):
        return True
    return False


def _close_connections(conns) -> int:
    logout_packet = struct.pack(">Hh", 4, 3)
    closed_count = 0
    for conn in conns:
        try:
            sock = getattr(conn, "sock", None)
            if conn.is_connected and sock is not None:
                try:
                    sock.setblocking(False)
                    sock.send(logout_packet)
                except Exception:
                    pass
            conn.close()
            closed_count += 1
        except Exception:
            pass
    return closed_count


def graceful_shutdown_all() -> int:
    """
    Called by shutdown / signal handler on Ctrl+C, SIGTERM, or /stop.
    Attempts non-blocking 0x0003 (Leave Character) on connected sockets,
    then forcefully closes all tracked connections (including mid-connect sockets)
    without blocking so blocked worker threads return immediately.
    """
    with active_conn_lock:
        conns = list(active_connections)
        active_connections.clear()
    return _close_connections(conns)


def graceful_shutdown_matching(stop_event: Any = None, server_key: Optional[str] = None) -> int:
    """
    Forcefully closes only active connections tagged with matching stop_event(s) or server_key.
    Used when cancelling an event (/huy) or halting threads on a server entering maintenance.
    """
    target_events = _normalize_stop_events(stop_event)
    target_ids = {id(ev) for ev in target_events}
    norm_key = str(server_key).strip().lower() if server_key else None
    if not target_ids and not norm_key:
        return 0

    matched = []
    with active_conn_lock:
        for conn in list(active_connections):
            conn_key = getattr(conn, "server_key", None)
            conn_events = getattr(conn, "stop_events", ())
            key_match = bool(norm_key and conn_key and conn_key == norm_key)
            ev_match = bool(target_ids and any(id(ev) in target_ids for ev in conn_events))
            if key_match or ev_match:
                matched.append(conn)
                active_connections.discard(conn)
    return _close_connections(matched)


def pause_all_game_connections() -> int:
    """Marks global pause active so new connects abort immediately and closes all active sockets."""
    global_pause_event.set()
    return graceful_shutdown_all()


def resume_all_game_connections():
    """Clears the global pause gate before resuming or starting automation loops."""
    global_pause_event.clear()

def parse_proxy_string(proxy_str: str) -> Dict[str, Any]:
    """
    Parses various proxy formats:
    - http://user:pass@host:port or https://...
    - socks5://user:pass@host:port or socks5://host:port
    - host:port:user:pass
    - user:pass@host:port
    - host:port
    """
    proxy_str = proxy_str.strip()
    proto = "socks5"
    if proxy_str.startswith("http://"):
        proto = "http"
        proxy_str = proxy_str[7:]
    elif proxy_str.startswith("https://"):
        proto = "http"
        proxy_str = proxy_str[8:]
    elif proxy_str.startswith("socks5://"):
        proto = "socks5"
        proxy_str = proxy_str[9:]
    elif proxy_str.startswith("socks4://"):
        proto = "socks4"
        proxy_str = proxy_str[9:]

    user = None
    password = None

    if "@" in proxy_str:
        auth_part, host_part = proxy_str.split("@", 1)
        if ":" in auth_part:
            user, password = auth_part.split(":", 1)
        else:
            user = auth_part
        if ":" in host_part:
            h, p = host_part.split(":", 1)
            host, port = h, int(p)
        else:
            host, port = host_part, 1080 if proto.startswith("socks") else 8080
    elif proxy_str.count(":") == 3:
        # host:port:user:pass
        host, p, user, password = proxy_str.split(":", 3)
        port = int(p)
    elif proxy_str.count(":") == 1:
        # host:port
        host, p = proxy_str.split(":", 1)
        port = int(p)
    else:
        host = proxy_str
        port = 1080 if proto.startswith("socks") else 8080

    return {
        "proto": proto,
        "host": host,
        "port": port,
        "user": user,
        "password": password
    }


def _connect_socks5_with_reply(
    sock: socket.socket,
    target_host: str,
    target_port: int,
    user: str = None,
    password: str = None,
) -> Tuple[bool, int, bool]:
    """
    Performs SOCKS5 RFC 1928 / RFC 1929 Handshake on socket.
    Returns `(success, reply_code, proxy_responded)` where `proxy_responded=True`
    means the proxy itself answered the SOCKS5 greeting & CONNECT reply.
    """
    # 1. Greeting
    if user and password:
        sock.sendall(b"\x05\x02\x00\x02")  # Supports No Auth (0x00) and User/Pass (0x02)
    else:
        sock.sendall(b"\x05\x01\x00")      # No Auth only

    resp = sock.recv(2)
    if not resp or len(resp) < 2 or resp[0] != 0x05:
        return False, -1, False

    auth_method = resp[1]
    if auth_method == 0x02:  # User/Pass auth required
        if not user or not password:
            return False, -1, True
        u_bytes = user.encode("utf-8")
        p_bytes = password.encode("utf-8")
        auth_req = b"\x01" + bytes([len(u_bytes)]) + u_bytes + bytes([len(p_bytes)]) + p_bytes
        sock.sendall(auth_req)
        auth_resp = sock.recv(2)
        if not auth_resp or len(auth_resp) < 2 or auth_resp[1] != 0x00:
            return False, -1, True
    elif auth_method != 0x00:
        return False, -1, True

    # 2. Connect Command (RFC 1928)
    try:
        ip_bytes = socket.inet_aton(target_host)
        req = b"\x05\x01\x00\x01" + ip_bytes + struct.pack(">H", target_port)
    except Exception:
        host_bytes = target_host.encode("utf-8")
        req = b"\x05\x01\x00\x03" + bytes([len(host_bytes)]) + host_bytes + struct.pack(">H", target_port)

    sock.sendall(req)
    resp = sock.recv(10)
    if not resp or len(resp) < 4 or resp[0] != 0x05:
        return False, -1, True
    rep = int(resp[1])
    return (rep == 0x00), rep, True


def _connect_socks5(sock: socket.socket, target_host: str, target_port: int, user: str = None, password: str = None) -> bool:
    """Performs SOCKS5 RFC 1928 / RFC 1929 Handshake on socket."""
    ok, _rep, _responded = _connect_socks5_with_reply(sock, target_host, target_port, user=user, password=password)
    return ok


def probe_socks5_target(proxy_str: str, target_host: str, target_port: int, timeout: float = 3.5) -> Tuple[bool, int, bool]:
    """
    Tests whether `proxy_str` can connect to `target_host:target_port`.
    Returns `(ok, reply_code, proxy_alive)`.
    """
    if not proxy_str:
        return False, -1, False
    sock = None
    try:
        p_info = parse_proxy_string(proxy_str)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        sock.connect((p_info["host"], int(p_info["port"])))
        if p_info["proto"] == "http":
            ok = _connect_http_tunnel(sock, target_host, target_port, p_info["user"], p_info["password"])
            return ok, (0 if ok else -1), True
        return _connect_socks5_with_reply(sock, target_host, target_port, p_info["user"], p_info["password"])
    except Exception:
        return False, -1, False
    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass


def _connect_http_tunnel(sock: socket.socket, target_host: str, target_port: int, user: str = None, password: str = None) -> bool:
    """Performs HTTP CONNECT Tunneling Handshake on socket."""
    req_lines = [
        f"CONNECT {target_host}:{target_port} HTTP/1.1",
        f"Host: {target_host}:{target_port}",
        "Proxy-Connection: Keep-Alive",
        "User-Agent: Mozilla/5.0"
    ]
    if user and password:
        creds = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("utf-8")
        req_lines.append(f"Proxy-Authorization: Basic {creds}")
    req_lines.append("\r\n")

    req_data = "\r\n".join(req_lines).encode("utf-8")
    sock.sendall(req_data)

    resp_data = bytearray()
    while b"\r\n\r\n" not in resp_data:
        chunk = sock.recv(1024)
        if not chunk:
            break
        resp_data.extend(chunk)
        if len(resp_data) > 8192:
            break

    header_text = resp_data.decode("latin-1", errors="ignore")
    first_line = header_text.split("\r\n", 1)[0]
    if " 200 " in first_line or first_line.startswith("HTTP/1.1 200") or first_line.startswith("HTTP/1.0 200"):
        return True
    return False


class PVTKConnection:
    MAX_RX_BUF_BYTES = 1024 * 1024  # 1 MB cap per connection

    def __init__(
        self,
        host: str,
        port: int,
        timeout: float = 15.0,
        proxy: Optional[str] = None,
        stop_event: Optional[Any] = None,
        server_key: Optional[str] = None,
    ):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.proxy = proxy
        self.stop_events: Tuple[threading.Event, ...] = _normalize_stop_events(stop_event)
        self.server_key: Optional[str] = str(server_key).strip().lower() if server_key else None
        self.sock: Optional[socket.socket] = None
        self.is_connected = False
        self._closed = False
        self._rx_buf: bytearray = bytearray()
        self.lock = threading.RLock()

    def has_buffered_data(self) -> bool:
        return bool(self.is_connected and len(self._rx_buf) >= 4)

    def connect(self) -> bool:
        self.close()
        if is_stop_requested(self.stop_events, self.server_key):
            return False
        try:
            self._closed = False
            self._rx_buf = bytearray()
            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.sock.settimeout(self.timeout)

            # Register before blocking connect() so shutdown can abort stalled handshakes
            with active_conn_lock:
                active_connections.add(self)
            if is_stop_requested(self.stop_events, self.server_key):
                self.is_connected = False
                self.close()
                return False

            if self.proxy:
                # Tunnel through proxy
                p_info = parse_proxy_string(self.proxy)
                proxy_host = p_info["host"]
                proxy_port = p_info["port"]
                proto = p_info["proto"]
                user = p_info["user"]
                password = p_info["password"]

                # Connect to Proxy server
                self.sock.connect((proxy_host, proxy_port))

                # Handshake
                if proto == "http":
                    success = _connect_http_tunnel(self.sock, self.host, self.port, user, password)
                else:
                    # Default SOCKS5
                    success = _connect_socks5(self.sock, self.host, self.port, user, password)
                    if not success and not self._closed and not self.proxy.startswith("socks5://"):
                        # If default SOCKS5 failed and user didn't explicitly prefix socks5://, try HTTP CONNECT
                        try:
                            old_sock = self.sock
                            self.sock = None
                            if old_sock is not None:
                                try:
                                    old_sock.close()
                                except Exception:
                                    pass
                            if self._closed or is_stop_requested(self.stop_events, self.server_key):
                                return False
                            self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                            self.sock.settimeout(self.timeout)
                            self.sock.connect((proxy_host, proxy_port))
                            success = _connect_http_tunnel(self.sock, self.host, self.port, user, password)
                        except Exception:
                            success = False

                if not success or self._closed or is_stop_requested(self.stop_events, self.server_key):
                    self.is_connected = False
                    self.close()
                    return False
            else:
                # Direct connection
                self.sock.connect((self.host, self.port))
                if self._closed or is_stop_requested(self.stop_events, self.server_key):
                    self.is_connected = False
                    self.close()
                    return False

            self.is_connected = True
            return True
        except Exception:
            self.is_connected = False
            self.close()
            return False

    def send_message(self, msg: Message) -> bool:
        with self.lock:
            if not self.is_connected or not self.sock:
                return False
            try:
                self.sock.settimeout(self.timeout)
                data = msg.getDataBytes()
                self.sock.sendall(data)
                return True
            except Exception:
                self.close()
                return False

    def receive_message(self, timeout: float = None) -> Message:
        """
        Receives exactly one complete protocol message from the TCP stream.
        Uses persistent _rx_buf accumulator to prevent partial-packet desynchronization on timeout.
        """
        with self.lock:
            if not self.is_connected or not self.sock:
                return None

            start_time = time.time()
            timeout_val = timeout if timeout is not None else self.timeout

            try:
                while self.is_connected and self.sock:
                    # 1. If buffer has at least 4 bytes (header: 2 bytes len + 2 bytes type)
                    if len(self._rx_buf) >= 4:
                        total_len = struct.unpack(">H", self._rx_buf[:2])[0]
                        if total_len < 4:
                            # Malformed header, skip 2 bytes
                            del self._rx_buf[:2]
                            continue
                        if len(self._rx_buf) >= total_len:
                            msg_type = struct.unpack(">h", self._rx_buf[2:4])[0]
                            payload = bytes(self._rx_buf[4:total_len])
                            del self._rx_buf[:total_len]
                            if not self._rx_buf:
                                self._rx_buf = bytearray()
                            return Message(msg_type, payload)

                    # 2. Need more data to form complete packet
                    elapsed = time.time() - start_time
                    remaining_time = timeout_val - elapsed
                    if remaining_time <= 0:
                        return None

                    self.sock.settimeout(max(0.05, remaining_time))
                    try:
                        chunk = self.sock.recv(16384)
                    except socket.timeout:
                        return None
                    except Exception:
                        self.close()
                        return None

                    if not chunk:
                        self.close()
                        return None
                    self._rx_buf.extend(chunk)
                    if len(self._rx_buf) > self.MAX_RX_BUF_BYTES:
                        self._rx_buf = bytearray()
                        self.close()
                        return None
            except socket.timeout:
                return None
            except Exception:
                self.close()
                return None
            return None

    def send_and_wait(self, msg: Message, expected_type: int = None, timeout: float = 10.0) -> Message:
        """Sends a request message and waits for the specific response opcode."""
        with self.lock:
            if not self.send_message(msg):
                return None
            start_time = time.time()
            while time.time() - start_time < timeout:
                remaining = timeout - (time.time() - start_time)
                if remaining <= 0:
                    break
                res = self.receive_message(timeout=min(2.0, remaining))
                if res is None:
                    if not self.is_connected or not self.sock:
                        return None
                    continue
                if expected_type is None or res.type == expected_type:
                    return res
            return None

    def drain_buffer(self, max_duration: float = 0.5) -> int:
        """
        Đọc và vứt hết tất cả packet đang pending trong TCP buffer.
        Dùng trước khi gửi Quiz request để tránh send_and_wait bị nghẽn bởi packet thế giới.
        Returns: Số packet đã drain.
        """
        with self.lock:
            count = 0
            end_time = time.time() + max_duration
            while time.time() < end_time:
                res = self.receive_message(timeout=0.05)
                if res is None:
                    break
                count += 1
            return count

    def _recv_exact(self, num_bytes: int) -> bytes:
        with self.lock:
            data = bytearray()
            while len(data) < num_bytes:
                packet = self.sock.recv(num_bytes - len(data))
                if not packet:
                    self.close()
                    break
                data.extend(packet)
            return bytes(data)

    def close(self):
        self.is_connected = False
        self._closed = True
        sock = self.sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass

        acquired = self.lock.acquire(timeout=0.3)
        try:
            if acquired:
                self.sock = None
                self._rx_buf = bytearray()
        finally:
            if acquired:
                self.lock.release()

        with active_conn_lock:
            active_connections.discard(self)

    def __del__(self):
        sock = getattr(self, "sock", None)
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
            self.sock = None
