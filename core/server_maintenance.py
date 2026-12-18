"""
Server Maintenance Detection & Per-Server Thread Shutdown Manager.

Provides centralized, thread-safe tracking of game server maintenance state keyed
by `(game_host, game_port)`. When a server enters maintenance (detected via explicit
protocol messages OR verified proxy-based connectivity probes), all registered
controllers/watchers/runners belonging to that specific server are stopped cleanly
without affecting threads belonging to any other servers.
"""

from __future__ import annotations

import os
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from core.config import settings


_MAINTENANCE_PHRASES_FOLDED = (
    "bao tri",
    "dang bao tri",
    "may chu bao tri",
    "server bao tri",
    "nang cap may chu",
    "dong cua",
    "tam dong",
    "tam ngung",
    "chua mo",
    "may chu dong",
    "server dong",
    "maintenance",
    "under maintenance",
    "server closed",
)

# Phrases that mean temporary busy / login conflict, NOT server maintenance.
_NON_MAINTENANCE_PHRASES_FOLDED = (
    "lam moi dang ban",
    "sai tai khoan",
    "sai mat khau",
    "bi khoa",
    "khong ton tai",
    "client khac",
    "noi khac",
    "dang online",
    "ket acc",
)


def _fold_text(text: str) -> str:
    """Normalizes Vietnamese text to lowercase ASCII for reliable phrase matching."""
    if not text:
        return ""
    s = str(text).strip().lower().replace("đ", "d")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return " ".join(s.split())


def is_maintenance_message(text: str) -> bool:
    """Returns True if an error/status message indicates server maintenance or closure."""
    folded = _fold_text(text)
    if not folded:
        return False
    if any(fp in folded for fp in _NON_MAINTENANCE_PHRASES_FOLDED):
        return False
    return any(phrase in folded for phrase in _MAINTENANCE_PHRASES_FOLDED)


def normalize_server_key(game_host: Optional[str] = None, game_port: Optional[int] = None) -> str:
    """Builds canonical server key '<host>:<port>' defaulting to current settings."""
    host = (str(game_host).strip().lower() if game_host else str(getattr(settings, "game_host", "")).strip().lower())
    try:
        port = int(game_port if game_port is not None else getattr(settings, "game_port", 10000))
    except Exception:
        port = 10000
    return f"{host}:{port}"


def get_configured_server_info(config: Optional[Dict[str, Any]] = None) -> Tuple[str, int, str, int, str]:
    """Returns (game_host, game_port, master_host, master_port, server_name) from config or settings."""
    srv = (config or {}).get("server", {}) if isinstance(config, dict) else {}
    g_host = str(srv.get("game_host") or getattr(settings, "game_host", "123.30.142.210")).strip()
    g_port = int(srv.get("game_port") or getattr(settings, "game_port", 10000))
    m_host = str(srv.get("master_host") or getattr(settings, "master_host", "123.30.142.219")).strip()
    m_port = int(srv.get("master_port") or getattr(settings, "master_port", 30000))
    s_name = str(srv.get("name") or getattr(settings, "game_server_name", f"{g_host}:{g_port}")).strip()
    return g_host, g_port, m_host, m_port, s_name


@dataclass
class ServerMaintenanceState:
    server_key: str
    game_host: str
    game_port: int
    master_host: str
    master_port: int
    server_name: str
    is_maintenance: bool = False
    reason: str = ""
    detected_at: float = 0.0
    last_verified_at: float = 0.0
    last_probe_trigger_at: float = 0.0
    probe_in_flight: bool = False
    recent_failures: List[Tuple[float, str, bool]] = field(default_factory=list)


class ServerMaintenanceManager:
    """
    Central coordinator tracking maintenance status per game server and stopping
    all threads registered under a server when that server goes into maintenance.
    """

    FAILURE_WINDOW_SEC = 90.0
    PROBE_DEBOUNCE_SEC = 20.0
    MIN_FAILS_WITH_MASTER_OK = 3
    MIN_FAILS_TOTAL = 5
    MIN_DISTINCT_PROXIES_FOR_PROBE = 3
    MIN_CONFIRMED_LIVE_PROXIES = 3

    _lock = threading.RLock()
    _states: Dict[str, ServerMaintenanceState] = {}
    _listeners: Dict[str, Dict[int, Callable[[str, str], None]]] = {}
    _next_listener_id: int = 1
    _sample_creds_provider: Optional[Callable[[], Optional[Tuple[str, str]]]] = None

    @classmethod
    def reset_for_tests(cls):
        """Resets all maintenance states and listeners (used by unit tests)."""
        with cls._lock:
            cls._states.clear()
            cls._listeners.clear()
            cls._next_listener_id = 1
            cls._sample_creds_provider = None

    @classmethod
    def set_sample_credentials_provider(cls, provider: Optional[Callable[[], Optional[Tuple[str, str]]]]):
        """Registers a callable returning (username, password) for optional 0x138F probes."""
        with cls._lock:
            cls._sample_creds_provider = provider

    @classmethod
    def _ensure_state_locked(
        cls,
        game_host: Optional[str] = None,
        game_port: Optional[int] = None,
        master_host: Optional[str] = None,
        master_port: Optional[int] = None,
        server_name: Optional[str] = None,
    ) -> ServerMaintenanceState:
        g_host = str(game_host or getattr(settings, "game_host", "123.30.142.210")).strip()
        g_port = int(game_port if game_port is not None else getattr(settings, "game_port", 10000))
        m_host = str(master_host or getattr(settings, "master_host", "123.30.142.219")).strip()
        m_port = int(master_port if master_port is not None else getattr(settings, "master_port", 30000))
        key = normalize_server_key(g_host, g_port)
        if server_name:
            s_name = str(server_name).strip()
        elif key == normalize_server_key():
            s_name = str(getattr(settings, "game_server_name", key)).strip()
        else:
            s_name = key

        state = cls._states.get(key)
        if state is None:
            state = ServerMaintenanceState(
                server_key=key,
                game_host=g_host,
                game_port=g_port,
                master_host=m_host,
                master_port=m_port,
                server_name=s_name,
            )
            cls._states[key] = state
        else:
            if master_host:
                state.master_host = m_host
            if master_port is not None:
                state.master_port = m_port
            if server_name:
                state.server_name = s_name
        return state

    @classmethod
    def register_stop_callback(
        cls,
        game_host: Optional[str],
        game_port: Optional[int],
        callback: Callable[[str, str], None],
    ) -> int:
        """
        Registers a callback `callback(server_key, reason)` invoked when the
        identified server enters maintenance. Returns a listener token for removal.
        """
        key = normalize_server_key(game_host, game_port)
        already_maint = False
        already_reason = ""
        with cls._lock:
            token = cls._next_listener_id
            cls._next_listener_id += 1
            cls._listeners.setdefault(key, {})[token] = callback
            st = cls._states.get(key)
            if st and st.is_maintenance:
                already_maint = True
                already_reason = st.reason or "Máy chủ đang bảo trì"

        if already_maint:
            try:
                callback(key, already_reason)
            except Exception:
                pass
        return token

    @classmethod
    def unregister_stop_callback(cls, token: Optional[int]):
        """Removes a previously registered server stop callback."""
        if not token:
            return
        with cls._lock:
            for callbacks in cls._listeners.values():
                callbacks.pop(token, None)

    @classmethod
    def is_server_in_maintenance(
        cls,
        game_host: Optional[str] = None,
        game_port: Optional[int] = None,
    ) -> bool:
        """Returns True if the given server (defaulting to current settings) is in maintenance."""
        key = normalize_server_key(game_host, game_port)
        with cls._lock:
            st = cls._states.get(key)
            return bool(st and st.is_maintenance)

    @classmethod
    def get_maintenance_info(
        cls,
        game_host: Optional[str] = None,
        game_port: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Returns current maintenance snapshot for a server."""
        key = normalize_server_key(game_host, game_port)
        with cls._lock:
            st = cls._states.get(key)
            if not st:
                return {
                    "server_key": key,
                    "is_maintenance": False,
                    "reason": "",
                    "detected_at": 0.0,
                    "last_verified_at": 0.0,
                }
            return {
                "server_key": st.server_key,
                "server_name": st.server_name,
                "game_host": st.game_host,
                "game_port": st.game_port,
                "is_maintenance": st.is_maintenance,
                "reason": st.reason,
                "detected_at": st.detected_at,
                "last_verified_at": st.last_verified_at,
            }

    @classmethod
    def _dispatch_stop_callbacks(cls, server_key: str, reason: str):
        with cls._lock:
            callbacks = list(cls._listeners.get(server_key, {}).values())

        def _invoke(cb):
            try:
                cb(server_key, reason)
            except Exception:
                pass

        for cb in callbacks:
            threading.Thread(
                target=_invoke,
                args=(cb,),
                daemon=True,
                name=f"MaintStop-{server_key}",
            ).start()

    @classmethod
    def mark_maintenance(
        cls,
        game_host: Optional[str] = None,
        game_port: Optional[int] = None,
        reason: str = "Máy chủ đang bảo trì",
        master_host: Optional[str] = None,
        master_port: Optional[int] = None,
        server_name: Optional[str] = None,
    ) -> bool:
        """
        Marks a server as under maintenance and immediately stops all threads/listeners
        registered for that server. Returns True if this call transitioned False -> True.
        """
        now = time.time()
        clean_reason = (str(reason or "").strip() or "Máy chủ đang bảo trì")
        with cls._lock:
            st = cls._ensure_state_locked(
                game_host=game_host,
                game_port=game_port,
                master_host=master_host,
                master_port=master_port,
                server_name=server_name,
            )
            was_maint = st.is_maintenance
            st.is_maintenance = True
            st.reason = clean_reason
            st.last_verified_at = now
            if not was_maint:
                st.detected_at = now
            server_key = st.server_key

        if not was_maint:
            print(
                f"\033[93m[SERVER BẢO TRÌ]\033[0m {st.server_name} ({server_key}): {clean_reason}. "
                f"Đang dừng toàn bộ luồng thuộc server này!",
                flush=True,
            )
            try:
                from core.network import graceful_shutdown_matching
                graceful_shutdown_matching(server_key=server_key)
            except Exception:
                pass
            cls._dispatch_stop_callbacks(server_key, clean_reason)
            return True
        return False

    @classmethod
    def clear_maintenance(
        cls,
        game_host: Optional[str] = None,
        game_port: Optional[int] = None,
    ) -> bool:
        """Clears maintenance flag for a server when it comes back online."""
        key = normalize_server_key(game_host, game_port)
        with cls._lock:
            st = cls._states.get(key)
            if not st or not st.is_maintenance:
                return False
            st.is_maintenance = False
            st.reason = ""
            st.recent_failures.clear()
            st.last_verified_at = time.time()
            return True

    @classmethod
    def report_explicit_maintenance(
        cls,
        game_host: Optional[str] = None,
        game_port: Optional[int] = None,
        reason: str = "",
        master_host: Optional[str] = None,
        master_port: Optional[int] = None,
        server_name: Optional[str] = None,
    ) -> bool:
        """
        Checks `reason` for maintenance keywords; if matched, marks server as in
        maintenance immediately. Returns True if `reason` indicated maintenance.
        """
        if not is_maintenance_message(reason):
            return False
        cls.mark_maintenance(
            game_host=game_host,
            game_port=game_port,
            reason=f"Server phản hồi bảo trì: {reason}",
            master_host=master_host,
            master_port=master_port,
            server_name=server_name,
        )
        return True

    @classmethod
    def record_connection_success(
        cls,
        game_host: Optional[str] = None,
        game_port: Optional[int] = None,
    ):
        """Clears recent failure streak when a real game connection succeeds."""
        key = normalize_server_key(game_host, game_port)
        with cls._lock:
            st = cls._states.get(key)
            if st:
                st.recent_failures.clear()

    @classmethod
    def record_connection_failure(
        cls,
        game_host: Optional[str] = None,
        game_port: Optional[int] = None,
        proxy: Optional[str] = None,
        master_host: Optional[str] = None,
        master_port: Optional[int] = None,
        server_name: Optional[str] = None,
        master_ok: bool = False,
        error_text: str = "",
        use_proxy: bool = True,
    ) -> bool:
        """
        Records a worker login/connect failure for a server.
        Immediately marks maintenance on explicit maintenance messages; otherwise, once
        enough distinct failures accumulate within `FAILURE_WINDOW_SEC`, launches a single
        debounced background verification probe. Returns True if already/now in maintenance.
        """
        if error_text and cls.report_explicit_maintenance(
            game_host=game_host,
            game_port=game_port,
            reason=error_text,
            master_host=master_host,
            master_port=master_port,
            server_name=server_name,
        ):
            return True

        now = time.time()
        should_spawn_probe = False
        probe_args: Optional[Tuple[str, int, str, int, str, bool]] = None

        with cls._lock:
            st = cls._ensure_state_locked(
                game_host=game_host,
                game_port=game_port,
                master_host=master_host,
                master_port=master_port,
                server_name=server_name,
            )
            if st.is_maintenance:
                return True

            cutoff = now - cls.FAILURE_WINDOW_SEC
            st.recent_failures = [item for item in st.recent_failures if item[0] >= cutoff]
            st.recent_failures.append((now, str(proxy or "").strip(), bool(master_ok)))

            master_ok_fails = [f for f in st.recent_failures if f[2]]
            distinct_master_ok_proxies = {f[1] for f in master_ok_fails if f[1]}
            distinct_all_proxies = {f[1] for f in st.recent_failures if f[1]}

            enough_with_master = (
                len(master_ok_fails) >= cls.MIN_FAILS_WITH_MASTER_OK
                and (not use_proxy or len(distinct_master_ok_proxies) >= cls.MIN_DISTINCT_PROXIES_FOR_PROBE)
            )
            enough_total = (
                len(st.recent_failures) >= cls.MIN_FAILS_TOTAL
                and (not use_proxy or len(distinct_all_proxies) >= cls.MIN_DISTINCT_PROXIES_FOR_PROBE)
            )

            if (
                (enough_with_master or enough_total)
                and not st.probe_in_flight
                and (now - st.last_probe_trigger_at >= cls.PROBE_DEBOUNCE_SEC)
            ):
                st.probe_in_flight = True
                st.last_probe_trigger_at = now
                should_spawn_probe = True
                probe_args = (
                    st.game_host,
                    st.game_port,
                    st.master_host,
                    st.master_port,
                    st.server_name,
                    use_proxy,
                )

        if should_spawn_probe and probe_args:
            threading.Thread(
                target=cls._run_async_probe,
                args=probe_args,
                daemon=True,
                name=f"MaintProbe-{probe_args[0]}:{probe_args[1]}",
            ).start()

        return False

    @classmethod
    def _run_async_probe(
        cls,
        game_host: str,
        game_port: int,
        master_host: str,
        master_port: int,
        server_name: str,
        use_proxy: bool,
    ):
        try:
            reachable, is_maint, reason = cls.probe_server_availability(
                game_host=game_host,
                game_port=game_port,
                master_host=master_host,
                master_port=master_port,
                server_name=server_name,
                use_proxy=use_proxy,
            )
            if reachable is False and is_maint:
                cls.mark_maintenance(
                    game_host=game_host,
                    game_port=game_port,
                    reason=reason,
                    master_host=master_host,
                    master_port=master_port,
                    server_name=server_name,
                )
        except Exception:
            pass
        finally:
            key = normalize_server_key(game_host, game_port)
            with cls._lock:
                st = cls._states.get(key)
                if st:
                    st.probe_in_flight = False

    @classmethod
    def _get_sample_credentials(cls) -> Optional[Tuple[str, str]]:
        with cls._lock:
            provider = cls._sample_creds_provider
        if provider:
            try:
                creds = provider()
                if creds and creds[0] and creds[1]:
                    return creds
            except Exception:
                pass

        for fname in ("accountsNV.txt", getattr(settings, "accounts_file_basename", "accounts.txt")):
            path = fname if os.path.isabs(fname) else os.path.join(settings.base_dir, fname)
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    for line in f:
                        line = line.strip()
                        if not line or line.startswith("#") or "|" not in line:
                            continue
                        parts = [p.strip() for p in line.split("|")]
                        if len(parts) >= 2 and parts[0] and parts[1]:
                            return parts[0], parts[1]
            except Exception:
                pass
        return None

    @classmethod
    def _probe_master_server_list_via_proxy(
        cls,
        proxy_str: str,
        game_host: str,
        game_port: int,
        master_host: str,
        master_port: int,
    ) -> Optional[Tuple[bool, str]]:
        """
        Queries Master Opcode 0x138F through a SOCKS5 proxy to inspect authoritative
        server status strings. Returns `(is_maintenance, detail)` or None if inconclusive.
        """
        creds = cls._get_sample_credentials()
        if not creds:
            return None

        from core.device_faker import DeviceFaker
        from core.message import Message
        from core.network import PVTKConnection
        import core.protocol as proto

        username, password = creds
        conn = PVTKConnection(master_host, master_port, timeout=5.0, proxy=proxy_str)
        if not conn.connect():
            return None

        try:
            dev = DeviceFaker.get_device_fingerprint(username)
            msg_ver = Message(getattr(proto, "LC_CHECKEDITION", 0x1388))
            msg_ver.putShort(1000)
            msg_ver.putInt(proto.CLIENT_BUILD_VERSION)
            msg_ver.putInt(111)
            msg_ver.putByte(5)
            msg_ver.putString("")
            msg_ver.putByte(0)
            if not conn.send_message(msg_ver):
                return None
            if not conn.receive_message(timeout=4.0):
                return None

            msg_login = Message(proto.LC_PLAYER_LOGIN)
            msg_login.putString(username)
            msg_login.putString(password)
            msg_login.putString(dev["client_ip"])
            msg_login.putString(dev["os"])
            msg_login.putString(dev["handset"])
            if not conn.send_message(msg_login):
                return None
            res_login = conn.receive_message(timeout=5.0)
            if not res_login:
                return None
            if res_login.getByte() != 0:
                err = res_login.getString() if res_login.hasRemaining() else ""
                if is_maintenance_message(err):
                    return True, f"Master báo bảo trì: {err}"
                return None

            if not conn.send_message(Message(0x138F)):
                return None
            res_srv = conn.receive_message(timeout=5.0)
            if not res_srv:
                return None

            target_host = game_host.strip().lower()
            area_size = res_srv.getByte()
            for _ in range(area_size):
                _a_id = res_srv.getShort()
                a_name = res_srv.getString()
                _a_cnt = res_srv.getByte()
                _a_st = res_srv.getByte()
                a_str = res_srv.getString()
                _a_tag = res_srv.getString()
                _a_code = res_srv.getBoolean()
                line_size = res_srv.getByte()
                for _ in range(line_size):
                    _l_id = res_srv.getShort()
                    l_name = res_srv.getString()
                    sock_url = res_srv.getString()
                    _wap_url = res_srv.getString()
                    _http_url = res_srv.getString()
                    _l_st = res_srv.getByte()
                    l_str = res_srv.getString() if res_srv.hasRemaining() else ""

                    clean_sock = sock_url.replace("socket://", "").replace("http://", "").strip()
                    if ":" in clean_sock:
                        h_part, p_part = clean_sock.split(":", 1)
                        try:
                            p_int = int(p_part)
                        except ValueError:
                            p_int = 10000
                    else:
                        h_part, p_int = clean_sock, 10000

                    if h_part.strip().lower() == target_host and p_int == int(game_port):
                        combined_status = " / ".join(s for s in (a_str, l_str) if s)
                        if is_maintenance_message(combined_status):
                            return True, f"Master báo [{a_name}/{l_name}]: {combined_status}"
                        return False, combined_status
            return None
        except Exception:
            return None
        finally:
            conn.close()

    @classmethod
    def _probe_single_proxy_pair(
        cls,
        proxy_str: str,
        game_host: str,
        game_port: int,
        master_host: str,
        master_port: int,
    ) -> Dict[str, Any]:
        """Tests one proxy against game_host:game_port and verifies proxy liveness."""
        from core.network import probe_socks5_target

        game_ok, game_rep, proxy_alive_game = probe_socks5_target(
            proxy_str, game_host, game_port, timeout=3.5
        )
        if game_ok:
            return {
                "proxy": proxy_str,
                "game_ok": True,
                "master_ok": True,
                "proxy_confirmed_live": True,
                "game_refused": False,
            }

        master_ok, _m_rep, proxy_alive_master = probe_socks5_target(
            proxy_str, master_host, master_port, timeout=3.5
        )
        inet_ok = False
        if not master_ok and (proxy_alive_game or proxy_alive_master):
            inet_ok, _i_rep, _ = probe_socks5_target(proxy_str, "1.1.1.1", 443, timeout=3.0)

        # SOCKS5 rep == 0x05 (Connection refused) proves proxy reached target IP and port is closed
        game_refused = bool(proxy_alive_game and game_rep == 0x05)
        proxy_confirmed_live = bool(master_ok or inet_ok or game_refused)
        return {
            "proxy": proxy_str,
            "game_ok": False,
            "master_ok": master_ok,
            "proxy_confirmed_live": proxy_confirmed_live,
            "game_refused": game_refused,
        }

    @classmethod
    def probe_server_availability(
        cls,
        game_host: Optional[str] = None,
        game_port: Optional[int] = None,
        master_host: Optional[str] = None,
        master_port: Optional[int] = None,
        server_name: Optional[str] = None,
        use_proxy: Optional[bool] = None,
        sample_limit: int = 8,
    ) -> Tuple[Optional[bool], bool, str]:
        """
        Verifies whether a game server is reachable or under maintenance.

        When `use_proxy=True`, ALL checks go strictly through SOCKS5 proxies
        (zero direct sockets from VPS IP to game/master servers). Distinguishes dead
        free proxies from real server maintenance by requiring confirmed-live proxies
        (reaching Master, 1.1.1.1:443, or receiving SOCKS5 Connection Refused 0x05).

        Returns:
            `(reachable, is_maintenance, reason)`
            - `(True, False, reason)`: server reachable & online
            - `(False, True, reason)`: server confirmed down / under maintenance
            - `(None, False, reason)`: inconclusive (e.g. insufficient live proxies)
        """
        import random
        import socket as _socket

        g_host = str(game_host or getattr(settings, "game_host", "123.30.142.210")).strip()
        g_port = int(game_port if game_port is not None else getattr(settings, "game_port", 10000))
        m_host = str(master_host or getattr(settings, "master_host", "123.30.142.219")).strip()
        m_port = int(master_port if master_port is not None else getattr(settings, "master_port", 30000))
        _s_name = str(server_name or getattr(settings, "game_server_name", f"{g_host}:{g_port}")).strip()

        from modules.free_proxy import FreeProxyManager

        if use_proxy is None:
            use_proxy = FreeProxyManager.is_use_proxy_enabled()

        if not use_proxy:
            s = None
            try:
                s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
                s.settimeout(3.5)
                s.connect((g_host, g_port))
                return True, False, "Server phản hồi bình thường (kết nối trực tiếp)"
            except Exception as e:
                return False, True, f"Không thể kết nối trực tiếp tới {g_host}:{g_port}: {e}"
            finally:
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass

        with FreeProxyManager._lock:
            all_proxies = list(FreeProxyManager._proxies)

        if len(all_proxies) < 5:
            try:
                FreeProxyManager.fetch_proxies(force=True)
            except Exception:
                pass
            with FreeProxyManager._lock:
                all_proxies = list(FreeProxyManager._proxies)

        if not all_proxies:
            return None, False, "Proxy pool trống, chưa thể xác minh trạng thái server"

        sample = random.sample(all_proxies, min(max(4, sample_limit), len(all_proxies)))
        results: List[Dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=min(6, len(sample))) as pool:
            futs = [
                pool.submit(cls._probe_single_proxy_pair, p, g_host, g_port, m_host, m_port)
                for p in sample
            ]
            for fut in as_completed(futs):
                try:
                    results.append(fut.result())
                except Exception:
                    pass

        master_ok_proxy = next((r["proxy"] for r in results if r.get("master_ok")), None)
        if master_ok_proxy:
            srv_status = cls._probe_master_server_list_via_proxy(
                master_ok_proxy, g_host, g_port, m_host, m_port
            )
            if srv_status is not None:
                srv_maint, detail = srv_status
                if srv_maint:
                    return False, True, detail

        game_ok_cnt = sum(1 for r in results if r.get("game_ok"))
        if game_ok_cnt >= 1:
            return True, False, f"Máy chủ {g_host}:{g_port} đang mở (kết nối qua Proxy thành công)"

        confirmed_pvtk = [r for r in results if r.get("master_ok") or r.get("game_refused")]
        master_up_cnt = sum(1 for r in results if r.get("master_ok"))
        refused_cnt = sum(1 for r in results if r.get("game_refused"))
        if master_up_cnt >= 2 or refused_cnt >= 2 or len(confirmed_pvtk) >= 2:
            if master_up_cnt >= 2:
                reason = (
                    f"Game Server {g_host}:{g_port} không phản hồi dù {master_up_cnt} Proxy "
                    f"kết nối được Master ({m_host}:{m_port})"
                )
            elif refused_cnt >= 2:
                reason = f"Game Server {g_host}:{g_port} từ chối kết nối qua {refused_cnt} Proxy (đóng cổng/bảo trì)"
            else:
                reason = (
                    f"Game Server {g_host}:{g_port} không mở dù {len(confirmed_pvtk)} Proxy xác thực được máy chủ PVTK"
                )
            return False, True, reason

        return (
            None,
            False,
            f"Chỉ có {len(confirmed_pvtk)}/{len(results)} Proxy thông cổng PVTK - chưa đủ kết luận server bảo trì",
        )
