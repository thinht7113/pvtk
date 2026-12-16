"""
Special Watcher Manager for the top 5 accounts in PVTK 24/7 Automation.
- Acc 1 (index 0): Watch Item Market (SGD) + Snatch Luck Money + Claim Online Rewards
- Acc 2 (index 1): Watch Character Market + Snatch Luck Money + Claim Online Rewards
- Acc 3, 4, 5 (index 2, 3, 4): Snatch Luck Money + Claim Online Rewards
- Seamless Telegram notification forwarding for rare items, characters, and luck money.
"""

import threading
from typing import List, Tuple, Dict, Any, Optional

from core.config import settings
from core.server_maintenance import ServerMaintenanceManager
from modules.character_market_watcher import MultiAccountMarketWatcher

class SpecialWatcherManager:
    def __init__(
        self,
        accounts: List[Tuple],
        telegram_bot=None,
        game_host: Optional[str] = None,
        game_port: Optional[int] = None,
        master_host: Optional[str] = None,
        master_port: Optional[int] = None,
        server_name: Optional[str] = None,
    ):
        self.accounts = list(accounts)
        self.telegram_bot = telegram_bot
        self.game_host = str(game_host or settings.game_host).strip()
        self.game_port = int(game_port if game_port is not None else settings.game_port)
        self.master_host = str(master_host or settings.master_host).strip()
        self.master_port = int(master_port if master_port is not None else settings.master_port)
        self.server_name = str(server_name or settings.game_server_name).strip()
        self.watcher: Optional[MultiAccountMarketWatcher] = None
        self.thread: Optional[threading.Thread] = None
        self.is_running = False
        self.total_won_gold = 0
        self._maint_token: Optional[int] = None

    def start(self):
        if self.is_running:
            return
        if not self.accounts:
            print("[SPECIAL WATCHER] Không có tài khoản nào cho các acc đặc biệt.")
            return
        if ServerMaintenanceManager.is_server_in_maintenance(self.game_host, self.game_port):
            print(f"[SPECIAL WATCHER] Máy chủ {self.server_name} ({self.game_host}:{self.game_port}) đang bảo trì, bỏ qua khởi động.")
            return

        ServerMaintenanceManager.unregister_stop_callback(self._maint_token)
        self._maint_token = ServerMaintenanceManager.register_stop_callback(
            self.game_host,
            self.game_port,
            lambda _sk, _reason: self.stop(timeout=2.0),
        )

        self.is_running = True
        self.thread = threading.Thread(target=self._run_watcher, daemon=True, name="SpecialWatcherThread")
        self.thread.start()
        print(f"[SPECIAL WATCHER] Đã khởi động {len(self.accounts)} Acc đặc biệt theo dõi Sở Nhân Vật & SGD (Đoạt Lì Xì: ĐÃ TẮT).")

    def _run_watcher(self):
        try:
            self.watcher = MultiAccountMarketWatcher(
                accounts_file="accountsNV.txt",
                storage_char_file="storage/market_characters.json",
                storage_item_file="storage/market_items.json",
                telegram_bot=self.telegram_bot,
                game_host=self.game_host,
                game_port=self.game_port,
                master_host=self.master_host,
                master_port=self.master_port,
                server_name=self.server_name,
            )

            from modules.character_market_watcher import _is_use_proxy_enabled
            from modules.free_proxy import FreeProxyManager

            def _load_special_accounts():
                accs = [
                    (acc[0], acc[1], acc[2] if len(acc) >= 3 else None)
                    for acc in self.accounts
                ]
                if _is_use_proxy_enabled() and any(not a[2] for a in accs):
                    accs = FreeProxyManager.assign_proxies_to_accounts(accs)
                    self.accounts = list(accs)
                return accs

            self.watcher.load_accounts = _load_special_accounts

            # [ĐÃ TẮT ĐOẠT LÌ XÌ] Tạm đóng hook thống kê đoạt lì xì
            # orig_on_luck = self.watcher.on_luck_money_won
            # def hooked_on_luck_money_won(worker, gold_won, new_total_gold, sender_name, note):
            #     self.total_won_gold += gold_won
            #     orig_on_luck(worker, gold_won, new_total_gold, sender_name, note)
            #
            # self.watcher.on_luck_money_won = hooked_on_luck_money_won

            # Start watcher main loop
            self.watcher.run()
        except Exception as e:
            import logging
            logging.getLogger("PVTK_247").error(f"[SPECIAL WATCHER LỖI KHỞI ĐỘNG] {e}", exc_info=True)
            print(f"[SPECIAL WATCHER ERR] {e}")
        finally:
            self.is_running = False

    def stop(self, timeout: float = 5.0):
        self.is_running = False
        ServerMaintenanceManager.unregister_stop_callback(self._maint_token)
        self._maint_token = None
        watcher = self.watcher
        if watcher:
            watcher.stop()
        if self.thread and self.thread is not threading.current_thread() and self.thread.is_alive():
            try:
                self.thread.join(timeout=timeout)
            except Exception:
                pass
        self.thread = None
        self.watcher = None

    def get_status(self) -> Dict[str, Any]:
        if not self.watcher:
            return {
                "active": self.is_running,
                "online_count": 0,
                "total_workers": len(self.accounts),
                "active_threads": 0,
                "total_won_gold": self.total_won_gold
            }
        online_cnt = sum(1 for w in self.watcher.workers if w.is_connected or (w.conn and getattr(w.conn, "is_connected", False)))
        active_th = sum(1 for w in self.watcher.workers if getattr(w, "thread", None) and w.thread.is_alive())
        return {
            "active": self.is_running,
            "online_count": online_cnt,
            "total_workers": len(self.watcher.workers) if self.watcher.workers else len(self.accounts),
            "active_threads": active_th,
            "total_won_gold": self.total_won_gold
        }

    def get_connected_usernames(self) -> List[str]:
        """Danh sách tên đăng nhập của các acc watcher đang thực sự online."""
        if not self.watcher or not self.is_running:
            return []
        return [w.user for w in self.watcher.workers if w.is_connected or (w.conn and getattr(w.conn, "is_connected", False))]

    def get_gold_balances(self) -> Dict[str, int]:
        """Truy vấn số dư KNB (vàng) thực tế của các tài khoản đoạt lì xì (Chạy song song toàn bộ luồng)."""
        import concurrent.futures
        balances: Dict[str, int] = {}
        if self.watcher and self.watcher.workers:
            workers = list(self.watcher.workers)
            def _get_worker_gold(w):
                try:
                    return w.user, w.query_current_gold()
                except Exception:
                    return w.user, getattr(w, "current_gold", 0)

            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(workers))) as executor:
                futures = {executor.submit(_get_worker_gold, w): w for w in workers}
                try:
                    for fut in concurrent.futures.as_completed(futures, timeout=2.5):
                        user, g = fut.result()
                        balances[user] = g
                except concurrent.futures.TimeoutError:
                    pass

            for w in workers:
                if w.user not in balances:
                    balances[w.user] = getattr(w, "current_gold", 0)
        else:
            for acc in self.accounts:
                balances[acc[0]] = 0
        return balances

    def send_all_knb(self, target_id: str, amount_per_account: Optional[int] = None) -> Dict[str, Any]:
        """
        Chuyển KNB hiện có của các tài khoản đoạt lì xì tới target_id qua thư in-game.
        Nếu amount_per_account được chỉ định (ví dụ = 1): chỉ gửi số KNB này từ mỗi tài khoản (Test Mode).
        Chạy gửi song song (ThreadPoolExecutor) để tối ưu tốc độ và không bị nghẽn nếu một acc chờ timeout.
        """
        import concurrent.futures
        results: Dict[str, Dict[str, Any]] = {}
        total_sent = 0
        if self.watcher and self.watcher.workers:
            workers = list(self.watcher.workers)
            def _send_worker(w):
                try:
                    ok, sent_amount, msg = w.send_gold_to_target(target_id, amount=amount_per_account)
                    return w.user, ok, sent_amount, msg
                except Exception as e:
                    return w.user, False, 0, str(e)

            with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(workers))) as executor:
                futures = [executor.submit(_send_worker, w) for w in workers]
                for fut in concurrent.futures.as_completed(futures):
                    user, ok, sent_amount, msg = fut.result()
                    results[user] = {
                        "success": ok,
                        "amount": sent_amount,
                        "message": msg
                    }
                    if ok:
                        total_sent += sent_amount
        return {
            "target": target_id,
            "total_sent": total_sent,
            "amount_per_account": amount_per_account,
            "details": results
        }

    def trigger_in_session_lottery(self):
        """Tài khoản accountsNV.txt được cấu hình cố định treo online 24/24, không ngắt phiên để rút thưởng."""
        return []

    def trigger_in_session_quiz(self):
        """Tài khoản accountsNV.txt được cấu hình cố định treo online 24/24, không ngắt phiên để vấn đáp."""
        return []

    def query_item_price(self, keyword: str) -> List[Dict[str, Any]]:
        """Tra cứu thống kê giá lịch sử của vật phẩm từ price_tracker."""
        if self.watcher and hasattr(self.watcher, "price_tracker") and self.watcher.price_tracker:
            return self.watcher.price_tracker.query_item_price(keyword)
        from modules.item_price_tracker import ItemPriceTracker
        tracker = ItemPriceTracker(db_path="storage/item_price_history.json")
        return tracker.query_item_price(keyword)


