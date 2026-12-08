"""NTP補正した時刻まで、sleep中心で待つ。"""
import ctypes
import gc
import statistics
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

import ntplib

JST = timezone(timedelta(hours=9))

NTP_SERVERS = (
    "ntp.nict.jp",
    "ntp.jst.mfeed.ad.jp",
    "time.cloudflare.com",
)

# 3台×3回×0.5秒。これより残りが短い再同期は発火に食い込むので捨てる
_SYNC_BUDGET_SEC = 5.0
# httpx の keepalive は約5秒。期限切れ前に温め直す位置
_KEEPALIVE_LEAD_SEC = 4.0
_KEEPALIVE_MIN_LEFT_SEC = 2.0


class PreciseClock:
    """NTP補正済みの現在時刻を、単調時計の進みから返す。"""

    def __init__(self, servers=NTP_SERVERS):
        self.servers = servers
        self._anchor_perf = time.perf_counter()
        self._anchor_true = time.time()

    def now(self):
        return self._anchor_true + (time.perf_counter() - self._anchor_perf)

    def sync(self, samples=3, timeout=0.5):
        """複数NTPの最小遅延サンプルからオフセットの中央値を採る。"""
        client = ntplib.NTPClient()
        best = []
        for server in self.servers:
            results = []
            for _ in range(samples):
                try:
                    response = client.request(
                        server, version=3, timeout=timeout)
                    results.append((response.delay, response.offset))
                except Exception:
                    pass
            if results:
                best.append(min(results))
        if not best:
            print("⚠️ NTP取得失敗: 前回の補正値を維持します")
            return False

        offset = statistics.median(item[1] for item in best)
        self._anchor_perf = time.perf_counter()
        self._anchor_true = time.time() + offset
        print(
            f"🕐 NTP同期 offset={offset * 1000:+.1f}ms "
            f"(サーバー{len(best)}台)"
        )
        return True


def parse_fire_at(text):
    """
    JSTの時刻文字列を UNIX 秒にする。

    受け付ける形式:
      2026-11-23 14:00:00.000
      2026-11-23 14:00:00
      2026-11-23 14:00:00:000  （最後のコロンは小数部）
    """
    raw = text.strip()
    head, separator, tail = raw.partition(" ")
    parts = tail.split(":")
    if separator and len(parts) == 4:
        tail = ":".join(parts[:3]) + "." + parts[3]
        raw = f"{head} {tail}"

    fmt = "%Y-%m-%d %H:%M:%S.%f" if "." in raw else "%Y-%m-%d %H:%M:%S"
    try:
        parsed = datetime.strptime(raw, fmt)
    except ValueError as error:
        raise ValueError(
            "FIRE_AT は 'YYYY-MM-DD HH:MM:SS.mmm' 形式で指定してください "
            f"({text.strip()})"
        ) from error
    return parsed.replace(tzinfo=JST).timestamp()


def measure_spin_window(trials=20):
    """sleep(1ms) の最悪超過から、空回しに切り替える残り時間を決める。"""
    worst = 0.0
    for _ in range(trials):
        started = time.perf_counter()
        time.sleep(0.001)
        worst = max(worst, time.perf_counter() - started - 0.001)
    return min(max(worst * 1.5 + 0.0005, 0.001), 0.015)


def _begin_timer_resolution():
    if sys.platform != "win32":
        return None
    winmm = ctypes.windll.winmm
    if winmm.timeBeginPeriod(1) != 0:
        return None
    return winmm


def _end_timer_resolution(winmm):
    if winmm is not None:
        winmm.timeEndPeriod(1)


def _run_keepalive(keepalive):
    try:
        keepalive()
    except Exception as error:
        print(f"\n⚠️ 接続の温め直しに失敗しました（続行します）: {error}")


def wait_until(
    target_ts,
    clock,
    early=0.0,
    resync_at=(300, 60, 15),
    keepalive=None,
    keepalive_lead=_KEEPALIVE_LEAD_SEC,
    keepalive_min_left=_KEEPALIVE_MIN_LEFT_SEC,
    sync_budget=_SYNC_BUDGET_SEC,
    label="発火",
):
    """
    target_ts（UNIX秒）から early 秒前まで待って戻る。

    戻り値は目標とのずれ（ミリ秒、正なら遅れ）。
    再同期は大きい閾値から1つずつ。残りが sync_budget 以下なら同期しない。
    """
    fire_at = target_ts - early
    winmm = _begin_timer_resolution()
    try:
        spin = measure_spin_window()
        print(f"スピン幅: {spin * 1000:.1f}ms")

        clock.sync()
        pending = sorted(
            (point for point in resync_at if point < fire_at - clock.now()),
            reverse=True,
        )
        keepalive_done = keepalive is None
        gc_stopped = False
        last_print = 0.0

        try:
            while True:
                left = fire_at - clock.now()

                # 空回しの直前にGCが走ると数ms止まる。余裕があるうちに止める
                if not gc_stopped and left <= 0.5:
                    if left > spin + 0.05:
                        gc.collect()
                    gc.disable()
                    gc_stopped = True
                    continue

                if left <= spin:
                    break

                if pending and left <= pending[0]:
                    pending.pop(0)
                    if last_print:
                        print()
                        last_print = 0.0
                    if left > max(spin + 1.0, sync_budget):
                        clock.sync()
                    else:
                        print(
                            "⏭ 再同期を見送りました"
                            f"（残り {left:.1f}秒、{label}に食い込むため）"
                        )
                    continue

                if not keepalive_done and left <= keepalive_lead:
                    keepalive_done = True
                    if left > keepalive_min_left:
                        if last_print:
                            print()
                            last_print = 0.0
                        # 応答が遅いと発火を越えて止まるので待たない
                        threading.Thread(
                            target=_run_keepalive,
                            args=(keepalive,),
                            daemon=True,
                        ).start()
                    continue

                if left > 1.0 and time.perf_counter() - last_print >= 1.0:
                    print(
                        f"\r{label}まで {left:8.1f} 秒",
                        end="",
                        flush=True,
                    )
                    last_print = time.perf_counter()

                time.sleep(min(left / 2, 1.0))

            remaining = fire_at - clock.now()
            deadline = time.perf_counter() + max(0.0, remaining)
            while time.perf_counter() < deadline:
                pass
            lag_ms = (clock.now() - fire_at) * 1000
            print(f"\n🔥 {label} (目標との差 {lag_ms:+.3f}ms)")
            return lag_ms
        finally:
            if gc_stopped:
                gc.enable()
    finally:
        _end_timer_resolution(winmm)
