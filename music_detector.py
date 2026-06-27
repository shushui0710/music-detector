"""
music_detector.py  v5.3
后台听歌识曲程序 - 静默运行 + 可视化日志窗口 + 双引擎兜底

v5.3 (2026-06-27):
  - ACRCloud → AcoustID 替换（完全免费，开源）
  - fpcalc 便携二进制生成指纹 + AcoustID HTTP API 查询
  - 零额外 Pip 依赖（仅需 fpcalc.exe，launcher 自动下载）
  - AcoustID 曲库 = MusicBrainz，与 Shazam 数据库完全互补
  - 识曲结果标注来源 (Shazam / AcoustID)

v5.2 (2026-06-27):
  - 新增 ACRCloud 兜底引擎（已移除，不可用/付费原因）

v5.1 (2026-06-24):
  - 采样时长 8s→12s，提高单次覆盖率
  - 检测间隔 45s→30s，缩减漏检窗口
  - 新增失败重试：无匹配时 5s 后录新片段再试一次
"""
import sys
if sys.version_info < (3, 9):
    sys.exit("需要 Python 3.9 或更高版本，当前版本: " + sys.version)

import asyncio
import ctypes
import threading
import concurrent.futures
import logging
import logging.handlers
import os
import subprocess               # for fpcalc
import urllib.parse
import io
import wave
import re
import queue
import tkinter as tk
import tkinter.ttk as ttk
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime

# ────────────── 启动前自检 ──────────────
BASE_DIR = Path(__file__).parent
STARTUP_ERROR_FILE = BASE_DIR / "startup_error.txt"

def _startup_error(msg: str):
    with open(STARTUP_ERROR_FILE, "w", encoding="utf-8") as f:
        f.write(msg + "\n")
    sys.exit(msg)

try:
    STARTUP_ERROR_FILE.unlink(missing_ok=True)
except Exception:
    pass

# 依赖检查
_missing_deps = []
try:    import numpy as np
except ImportError: _missing_deps.append("numpy")
try:    import soundcard as sc
except ImportError: _missing_deps.append("soundcard")
try:    import pystray
except ImportError: _missing_deps.append("pystray")
try:    from PIL import Image, ImageDraw
except ImportError: _missing_deps.append("Pillow")
try:    from shazamio import Shazam
except ImportError: _missing_deps.append("shazamio")

# requests 用于 AcoustID HTTP API（shazamio 的依赖，通常已安装）
try:    import requests as _requests
except ImportError: _requests = None

if _missing_deps:
    _startup_error(
        f"缺少以下 Python 依赖包：{', '.join(_missing_deps)}\n\n"
        f"请运行: pip install {' '.join(_missing_deps)}"
    )


# ═══════════════════════════════════════════════════════════
# 配置
# ═══════════════════════════════════════════════════════════
RECORD_SECONDS      = 12
DETECT_INTERVAL     = 30
SHAZAM_TIMEOUT      = 15
SHAZAM_TIMEOUT_RETRY= 10
RECORD_TIMEOUT      = RECORD_SECONDS + 5
MAX_RETRIES         = 1
RETRY_DELAY         = 5
SAMPLE_RATE         = 44100
CHANNELS            = 2
RESULT_LOG_FILE     = BASE_DIR / "music_log.txt"
RUNTIME_LOG_FILE    = BASE_DIR / "runtime_log.txt"
LOG_MAX_BYTES       = 5 * 1024 * 1024
LOG_BACKUP_COUNT    = 3
BACKOFF_BASE        = 1
BACKOFF_MAX         = 300
DEVICE_CONFIG_FILE  = BASE_DIR / "device_config.json"
ACOUSTID_CONFIG_FILE = BASE_DIR / "acoustid_config.json"
ACOUSTID_TIMEOUT    = 12  # AcoustID 单次请求超时（秒）


# ═══════════════════════════════════════════════════════════
# ResultEntry & ResultManager
# ═══════════════════════════════════════════════════════════
@dataclass
class ResultEntry:
    time: str
    title: str
    artist: str
    album: str
    netease_url: str
    source: str = ""

    def to_log_line(self) -> str:
        album_part = f" | 专辑：{self.album}" if self.album else ""
        src_part = f" | 来源：{self.source}" if self.source else ""
        return f"[{self.time}] 歌曲：{self.title} | 歌手：{self.artist}{album_part}{src_part} | 网易云：{self.netease_url}"

    def to_copy_text(self) -> str:
        lines = [
            f"歌曲：{self.title}",
            f"歌手：{self.artist}",
        ]
        if self.album:
            lines.append(f"专辑：{self.album}")
        lines.append(f"识别时间：{self.time}")
        if self.source:
            lines.append(f"识别引擎：{self.source}")
        lines.append(f"网易云搜索：{self.netease_url}")
        return "\n".join(lines)


def _parse_result_line(line: str) -> ResultEntry | None:
    """从日志行解析 ResultEntry，兼容旧格式（无来源字段 / 旧版前缀）"""
    m = re.match(
        r'\[(.*?)\].*?歌曲：(.+?) \| 歌手：(.+?)'
        r'(?: \| 专辑：(.+?))?(?: \| 来源：(.+?))? \| 网易云：(https?://\S+)',
        line
    )
    if m:
        return ResultEntry(
            time=m.group(1),
            title=m.group(2),
            artist=m.group(3),
            album=(m.group(4) or ""),
            source=(m.group(5) or ""),
            netease_url=m.group(6),
        )
    return None


def _load_existing_results(path: Path) -> list[ResultEntry]:
    results = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                entry = _parse_result_line(line)
                if entry:
                    results.append(entry)
    return results


class ResultManager:
    """线程安全的结果管理器，负责持久化 + GUI 推送"""

    def __init__(self, file_path: Path, gui_queue: queue.Queue):
        self._file = file_path
        self._queue = gui_queue
        self._results: list[ResultEntry] = _load_existing_results(file_path)
        self._lock = threading.Lock()

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._results)

    def get_all(self) -> list[ResultEntry]:
        with self._lock:
            return list(self._results)

    def add(self, entry: ResultEntry):
        with self._lock:
            self._results.append(entry)
            self._append_file(entry)
        self._queue.put(("result", entry))

    def delete(self, index: int) -> bool:
        with self._lock:
            if 0 <= index < len(self._results):
                self._results.pop(index)
                self._rewrite_file()
                self._queue.put(("result_deleted", index))
                return True
        return False

    def clear(self):
        with self._lock:
            self._results.clear()
            self._rewrite_file()
        self._queue.put(("results_cleared", None))

    def _append_file(self, entry: ResultEntry):
        try:
            with open(self._file, "a", encoding="utf-8") as f:
                f.write(entry.to_log_line() + "\n")
        except Exception:
            pass

    def _rewrite_file(self):
        try:
            with open(self._file, "w", encoding="utf-8") as f:
                for e in self._results:
                    f.write(e.to_log_line() + "\n")
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════
# 跨线程消息队列
# ═══════════════════════════════════════════════════════════
_gui_queue: queue.Queue = queue.Queue()
_result_manager: ResultManager | None = None


# ═══════════════════════════════════════════════════════════
# 运行时日志（仅内部运行信息，不包含识曲结果）
# ═══════════════════════════════════════════════════════════
class _GuiLogHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
            _gui_queue.put(("runtime", msg))
        except Exception:
            pass

def _setup_runtime_logger() -> logging.Logger:
    lg = logging.getLogger("music_detector_runtime")
    lg.setLevel(logging.INFO)
    if lg.handlers:
        return lg
    fmt = logging.Formatter("[%(asctime)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    # 文件
    try:
        fh = logging.handlers.RotatingFileHandler(
            RUNTIME_LOG_FILE, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT,
            encoding="utf-8"
        )
        fh.setFormatter(fmt)
        lg.addHandler(fh)
    except Exception:
        pass
    # GUI 推送
    gh = _GuiLogHandler()
    gh.setFormatter(fmt)
    lg.addHandler(gh)
    return lg

runtime_log = _setup_runtime_logger()
runtime_log.info("─── 程序启动 v5.3 ───")


# ═══════════════════════════════════════════════════════════
# 设备偏好
# ═══════════════════════════════════════════════════════════
import json as _json

def _load_device_pref() -> str | None:
    try:
        if DEVICE_CONFIG_FILE.exists():
            return _json.loads(DEVICE_CONFIG_FILE.read_text("utf-8")).get("device") or None
    except Exception:
        pass
    return None

def _save_device_pref(name: str | None):
    try:
        DEVICE_CONFIG_FILE.write_text(
            _json.dumps({"device": name}, ensure_ascii=False, indent=2), "utf-8")
    except Exception:
        pass

def _load_acoustid_config() -> dict | None:
    """加载 AcoustID 配置。返回 dict 或 None（不可用）"""
    try:
        if ACOUSTID_CONFIG_FILE.exists():
            cfg = _json.loads(ACOUSTID_CONFIG_FILE.read_text("utf-8"))
            apikey = (cfg.get("api_key") or "").strip()
            if apikey:
                return {"api_key": apikey, "timeout": ACOUSTID_TIMEOUT}
    except Exception:
        pass
    return None


def _find_fpcalc() -> Path | None:
    """查找 fpcalc 可执行文件。优先级：env → 项目目录 → PATH"""
    # 1. FPCALC 环境变量
    env_p = os.environ.get("FPCALC", "")
    if env_p and Path(env_p).is_file():
        return Path(env_p)
    # 2. 项目目录下
    for name in ("fpcalc.exe", "fpcalc"):
        p = BASE_DIR / name
        if p.is_file():
            return p
    # 3. PATH
    import shutil
    p = shutil.which("fpcalc")
    if p:
        return Path(p)
    return None

def _enumerate_loopback_devices() -> list:
    try:    return list(sc.all_microphones(include_loopback=True))
    except: return []


# ═══════════════════════════════════════════════════════════
# 单例锁
# ═══════════════════════════════════════════════════════════
_MUTEX_NAME = r"Local\MusicDetector_SingletonLock"
_mutex: ctypes.wintypes.HANDLE | None = None

def _acquire_lock() -> bool:
    global _mutex
    _mutex = ctypes.windll.kernel32.CreateMutexW(None, False, _MUTEX_NAME)
    if _mutex == 0: return False
    if ctypes.windll.kernel32.GetLastError() == 183:
        ctypes.windll.kernel32.CloseHandle(_mutex); _mutex = None
        return False
    return True

def _release_lock():
    global _mutex
    if _mutex:
        ctypes.windll.kernel32.ReleaseMutex(_mutex)
        ctypes.windll.kernel32.CloseHandle(_mutex)
        _mutex = None


# ═══════════════════════════════════════════════════════════
# 设备检测（启动自检）
# ═══════════════════════════════════════════════════════════
def _find_any_loopback():
    try:    mics = sc.all_microphones(include_loopback=True)
    except: return None
    if not mics: return None
    for m in mics:
        if any(k in m.name.lower() for k in ("loopback", "stereo mix", "立体声混音", "what u hear")):
            return m
    for m in mics:
        if getattr(m, "is_loopback", False): return m
    for m in mics:
        nl = m.name.lower()
        if any(k in nl for k in ("speaker", "headphone", "扬声器", "耳机", "output", "播放")) \
           and not any(k in nl for k in ("microphone", "麦克风", "mic", "line")):
            return m
    return None

def _check_loopback_device() -> bool:
    dev = _find_any_loopback()
    if dev is not None:
        runtime_log.info(f"内录设备: {dev.name}")
        return True
    try:    all_mics = sc.all_microphones(include_loopback=True)
    except: all_mics = []
    names = "\n".join(f"  - {m.name}" for m in all_mics) if all_mics else "  (无)"
    _startup_error(
        "未找到可用的内录设备。\n\n"
        "请尝试：\n"
        "  1. 右键喇叭 → 声音设置 → 更多声音设置 → 录制\n"
        "  2. 空白处右键 → 显示禁用的设备\n"
        "  3. 如有「立体声混音」→ 启用\n\n"
        f"当前设备：\n{names}"
    )
    return False

_check_loopback_device()

# AcoustID 可用性检查
_acoustid_config = _load_acoustid_config()
_fpcalc_path: Path | None = _find_fpcalc() if _acoustid_config else None
if _acoustid_config and _fpcalc_path:
    runtime_log.info("AcoustID 兜底引擎已就绪")
elif not _acoustid_config:
    runtime_log.info("AcoustID 未配置 API Key (acoustid_config.json)，仅使用 Shazam")
elif not _fpcalc_path:
    runtime_log.info("AcoustID 未找到 fpcalc，仅使用 Shazam（运行 launcher 自动安装）")


# ═══════════════════════════════════════════════════════════
# 图标
# ═══════════════════════════════════════════════════════════
def _create_icon(active: bool = True) -> Image.Image:
    sz = 64
    img = Image.new("RGBA", (sz, sz), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    bg = (30, 30, 30, 230) if active else (80, 80, 80, 180)
    d.ellipse([2, 2, sz - 2, sz - 2], fill=bg)
    d.rectangle([30, 14, 35, 42], fill=(255, 255, 255))
    d.ellipse([20, 38, 36, 50], fill=(255, 255, 255))
    return img


# ═══════════════════════════════════════════════════════════
# MusicDetector
# ═══════════════════════════════════════════════════════════
class MusicDetector:
    def __init__(self):
        self._stop_event  = threading.Event()
        self._pause_event = threading.Event()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="recorder")
        self._shazam: Shazam | None = None
        self._acoustid_ready: bool = bool(_acoustid_config and _fpcalc_path)
        self._last_key = ""
        self._loopback_device = None
        self._selected_device_name: str | None = _load_device_pref()
        if self._selected_device_name:
            runtime_log.info(f"设备偏好: {self._selected_device_name}")

        # 关联 ResultManager
        global _result_manager
        _result_manager = ResultManager(RESULT_LOG_FILE, _gui_queue)

    # ── 属性 ──
    @property
    def is_running(self) -> bool: return not self._stop_event.is_set()

    @property
    def is_detecting(self) -> bool: return not self._pause_event.is_set()

    @property
    def current_device_name(self) -> str:
        d = self._find_loopback()
        return d.name if d else "(无设备)"

    @property
    def selected_device_name(self) -> str | None: return self._selected_device_name

    # ── 设备 ──
    def set_device(self, name: str | None):
        self._selected_device_name = name
        self._loopback_device = None
        _save_device_pref(name)
        runtime_log.info(f"切换设备: {name or '自动'}")

    @staticmethod
    def get_available_devices() -> list:
        return _enumerate_loopback_devices()

    # ── 控制 ──
    def pause(self):
        self._pause_event.set()
        runtime_log.info("已暂停")

    def resume(self):
        self._pause_event.clear()
        runtime_log.info("已恢复")

    def toggle(self) -> bool:
        if self.is_detecting: self.pause()
        else: self.resume()
        return self.is_detecting

    def stop(self):
        self._stop_event.set()
        self._pause_event.clear()
        try:
            if sys.version_info >= (3, 9):
                self._executor.shutdown(wait=False, cancel_futures=True)
            else:
                self._executor.shutdown(wait=False)
        except RuntimeError:
            pass
        runtime_log.info("程序已退出")

    # ── Shazam ──
    def _get_shazam(self) -> Shazam:
        if self._shazam is None: self._shazam = Shazam()
        return self._shazam

    async def _reset_shazam(self):
        old = self._shazam
        self._shazam = None
        if old:
            try:
                s = getattr(old, '_session', None)
                if s and hasattr(s, 'close'): await s.close()
            except: pass

    async def _cleanup_shazam(self):
        await self._reset_shazam()

    # ── AcoustID ──
    async def _acoustid_recognize(self, wav_bytes: bytes, loop) -> dict | None:
        """AcoustID 识曲（fpcalc 指纹 + HTTP API），失败返回 None"""
        if not self._acoustid_ready:
            return None

        tmp = BASE_DIR / "_acoustid_tmp.wav"
        try:
            tmp.write_bytes(wav_bytes)
        except OSError:
            return None

        try:
            # Step 1: fpcalc 生成指纹
            try:
                proc = await asyncio.wait_for(
                    loop.run_in_executor(self._executor, lambda: subprocess.run(
                        [str(_fpcalc_path), str(tmp)],
                        capture_output=True, text=True, timeout=20,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )),
                    timeout=22,
                )
            except asyncio.TimeoutError:
                runtime_log.info("[AcoustID] fpcalc 超时")
                return None

            if proc.returncode != 0:
                runtime_log.info(f"[AcoustID] fpcalc 错误: {proc.stderr.strip()[:100]}")
                return None

            duration = 0
            fingerprint = ""
            for line in proc.stdout.splitlines():
                if line.startswith("DURATION="):
                    try: duration = int(float(line.split("=", 1)[1]))
                    except ValueError: pass
                elif line.startswith("FINGERPRINT="):
                    fingerprint = line.split("=", 1)[1].strip()

            if not fingerprint:
                runtime_log.info("[AcoustID] fpcalc 未生成指纹")
                return None
            if duration <= 0:
                duration = RECORD_SECONDS

            # Step 2: AcoustID HTTP API 查询
            api_key = _acoustid_config["api_key"]
            try:
                resp = await asyncio.wait_for(
                    loop.run_in_executor(self._executor, lambda: _requests.get(
                        "https://api.acoustid.org/v2/lookup",
                        params={
                            "client": api_key,
                            "meta": "recordings+releasegroups+compress",
                            "duration": duration,
                            "fingerprint": fingerprint,
                        },
                        timeout=ACOUSTID_TIMEOUT,
                    )),
                    timeout=ACOUSTID_TIMEOUT + 3,
                )
            except asyncio.TimeoutError:
                runtime_log.info("[AcoustID] API 超时")
                return None
            except Exception as e:
                runtime_log.info(f"[AcoustID] API 请求失败: {e}")
                return None

            if resp.status_code != 200:
                runtime_log.info(f"[AcoustID] HTTP {resp.status_code}")
                return None

            try:
                data = resp.json()
            except Exception as e:
                runtime_log.info(f"[AcoustID] JSON 解析失败: {e}")
                return None

            if data.get("status") != "ok" or not data.get("results"):
                runtime_log.info("[AcoustID] 无匹配结果")
                return None

            best = data["results"][0]
            recordings = best.get("recordings", [])
            if not recordings:
                runtime_log.info("[AcoustID] 无录音匹配")
                return None

            rec = recordings[0]
            title = rec.get("title", "未知") or "未知"
            artists = rec.get("artists", [])
            if artists:
                artist = artists[0].get("name", "未知") or "未知"
            else:
                artist = "未知"
            album = ""
            rg = rec.get("releasegroups", [])
            if rg:
                album = rg[0].get("title", "") or ""

            ac_id = best.get("id", "")
            key = f"acoustid:{ac_id}" if ac_id else ""

            runtime_log.info(f"[AcoustID 命中] {artist} - {title}")
            return {
                "title": title, "artist": artist, "album": album,
                "key": key, "source": "AcoustID",
            }
        finally:
            tmp.unlink(missing_ok=True)

    # ── 设备查找 ──
    def _find_loopback(self):
        if self._loopback_device is not None:
            return self._loopback_device
        if self._selected_device_name:
            try:
                for m in sc.all_microphones(include_loopback=True):
                    if m.name == self._selected_device_name:
                        self._loopback_device = m
                        return m
            except: pass
            runtime_log.info(f"指定设备不可用: {self._selected_device_name}，回退自动")
            self._selected_device_name = None
            _save_device_pref(None)
        dev = _find_any_loopback()
        if dev: self._loopback_device = dev
        return dev

    def _invalidate_device(self):
        self._loopback_device = None

    # ── 录音 ──
    def _record_sync(self) -> bytes:
        device = self._find_loopback()
        if device is None:
            raise RuntimeError("未找到内录设备")
        nf = int(SAMPLE_RATE * RECORD_SECONDS)
        data = device.record(samplerate=SAMPLE_RATE, numframes=nf, channels=CHANNELS)
        clipped = np.clip(data * 32767, -32768, 32767).astype(np.int16)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(CHANNELS); wf.setsampwidth(2); wf.setframerate(SAMPLE_RATE)
            wf.writeframes(clipped.tobytes())
        return buf.getvalue()

    # ── 识曲（Shazam 主引擎）──
    async def _recognize_shazam(self, wav_bytes: bytes, timeout: int = SHAZAM_TIMEOUT) -> dict | None:
        try:
            shazam = self._get_shazam()
            result = await asyncio.wait_for(shazam.recognize(wav_bytes), timeout=timeout)
            if result and "track" in result:
                t = result["track"]
                secs = t.get("sections") or []
                alb = ""
                if secs:
                    meta = secs[0].get("metadata") or []
                    if meta: alb = meta[0].get("text", "")
                return {
                    "title":  t.get("title", "未知"),
                    "artist": t.get("subtitle", "未知"),
                    "album":  alb,
                    "key":    t.get("key", ""),
                    "source": "Shazam",
                }
            else:
                runtime_log.info("[Shazam 无匹配] 音频未识别到歌曲")
        except asyncio.TimeoutError:
            runtime_log.info("[Shazam 超时]")
            await self._reset_shazam()
        except Exception as e:
            runtime_log.info(f"[Shazam 错误] {e}")
            await self._reset_shazam()
        return None

    # ── 双引擎识曲（Shazam → AcoustID 兜底）──
    async def _recognize_with_fallback(self, wav_bytes: bytes, loop, timeout: int = SHAZAM_TIMEOUT) -> dict | None:
        """先走 Shazam，失败则走 AcoustID"""
        info = await self._recognize_shazam(wav_bytes, timeout)
        if info:
            return info
        info = await self._acoustid_recognize(wav_bytes, loop)
        return info

    # ── 记录结果 ──
    def _record_result(self, info: dict):
        title  = info.get("title", "未知")
        artist = info.get("artist", "未知")
        album  = info.get("album", "")
        source = info.get("source", "")
        q = urllib.parse.quote(f"{artist} {title}")
        url = f"https://music.163.com/#/search/m/?s={q}&type=1"
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        entry = ResultEntry(time=now, title=title, artist=artist, album=album, netease_url=url, source=source)
        global _result_manager
        if _result_manager:
            _result_manager.add(entry)

    # ── 主循环 ──
    async def _sleep_interruptible(self, sec: int):
        for _ in range(int(sec)):
            if self._stop_event.is_set(): return
            await asyncio.sleep(1)

    async def _record_once(self, loop) -> bytes | None:
        """录一次音，失败返回 None"""
        try:
            fut = loop.run_in_executor(self._executor, self._record_sync)
            wav = await asyncio.wait_for(fut, timeout=RECORD_TIMEOUT)
            return wav
        except asyncio.TimeoutError:
            runtime_log.info("[录音超时]")
        except Exception as e:
            runtime_log.info(f"[录音错误] {e}")
        return None

    async def _main_async(self):
        loop = asyncio.get_running_loop()
        runtime_log.info(
            f"开始监听系统音频 (每{DETECT_INTERVAL}s录音{RECORD_SECONDS}s, "
            f"引擎: Shazam + AcoustID兜底, 最多{MAX_RETRIES}次重试)…"
        )
        bo = BACKOFF_BASE

        while not self._stop_event.is_set():
            if self._pause_event.is_set():
                await loop.run_in_executor(None, self._pause_event.wait, 1.0)
                continue

            # ── 主录音 + 识曲 ──
            wav = await self._record_once(loop)
            if wav is None:
                await self._sleep_interruptible(bo)
                bo = min(bo * 2, BACKOFF_MAX)
                self._invalidate_device()
                continue
            bo = BACKOFF_BASE

            if self._stop_event.is_set():
                del wav; break

            info = await self._recognize_with_fallback(wav, loop)
            del wav

            if info:
                # 识别成功 → 记录（去重）
                key = info.get("key", "")
                src = info.get("source", "?")
                if key and key != self._last_key:
                    self._record_result(info)
                    self._last_key = key
                    runtime_log.info(f"[{src}] 识别成功: {info.get('artist')} - {info.get('title')}")
            else:
                # ── 失败重试（录新片段，不是重放同一段）──
                for retry_i in range(MAX_RETRIES):
                    if self._stop_event.is_set():
                        break
                    await asyncio.sleep(RETRY_DELAY)
                    if self._stop_event.is_set():
                        break

                    wav_retry = await self._record_once(loop)
                    if wav_retry is None:
                        continue

                    info_retry = await self._recognize_with_fallback(
                        wav_retry, loop, timeout=SHAZAM_TIMEOUT_RETRY)
                    del wav_retry

                    if info_retry:
                        key_retry = info_retry.get("key", "")
                        if key_retry and key_retry != self._last_key:
                            self._record_result(info_retry)
                            self._last_key = key_retry
                            src_r = info_retry.get("source", "?")
                            runtime_log.info(f"[重试{retry_i+1}成功 via {src_r}]")
                        break
                    runtime_log.info(f"[重试{retry_i+1}/{MAX_RETRIES}失败]")

            # ── 等待下一个周期 ──
            for _ in range(DETECT_INTERVAL):
                if self._stop_event.is_set():
                    break
                await asyncio.sleep(1)

    def _run_thread(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        try:
            self._loop.run_until_complete(self._main_async())
        except Exception as e:
            runtime_log.info(f"[主循环异常] {e}")
        finally:
            try: self._loop.run_until_complete(self._cleanup_shazam())
            except: pass
            try: self._loop.close()
            except: pass

    def start(self):
        self._thread = threading.Thread(target=self._run_thread, name="detector", daemon=True)
        self._thread.start()


# ═══════════════════════════════════════════════════════════
# 可视化日志窗口 (tkinter)
# ═══════════════════════════════════════════════════════════
class LogViewer:
    """tkinter 日志窗口：双标签页，实时更新，支持复制/删除"""

    BG      = "#1e1e1e"
    FG      = "#d4d4d4"
    ACCENT  = "#007acc"
    BTN_BG  = "#3c3c3c"
    BTN_FG  = "#cccccc"
    DANGER  = "#c95b5b"

    def __init__(self):
        self._root = tk.Tk()
        self._root.title("听歌识曲 · 日志")
        self._root.geometry("780x560")
        self._root.configure(bg=self.BG)
        self._root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._visible = True

        # 样式
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TNotebook", background=self.BG, borderwidth=0)
        style.configure("TNotebook.Tab", background=self.BTN_BG, foreground=self.BTN_FG,
                        padding=[16, 6], borderwidth=0)
        style.map("TNotebook.Tab", background=[("selected", self.ACCENT)],
                  foreground=[("selected", "#ffffff")])
        style.configure("TFrame", background=self.BG)

        # Notebook
        self._notebook = ttk.Notebook(self._root)
        self._notebook.pack(fill=tk.BOTH, expand=True, padx=2, pady=(2, 0))

        # ── 标签页 1：识曲结果 ──
        self._result_frame = ttk.Frame(self._notebook)
        self._notebook.add(self._result_frame, text=" 识曲结果 ")

        self._result_canvas = tk.Canvas(self._result_frame, bg=self.BG, highlightthickness=0)
        self._result_scroll = ttk.Scrollbar(self._result_frame, orient=tk.VERTICAL,
                                             command=self._result_canvas.yview)
        self._result_inner = ttk.Frame(self._result_canvas)
        self._result_inner.bind("<Configure>",
            lambda e: self._result_canvas.configure(scrollregion=self._result_canvas.bbox("all")))
        self._result_win = self._result_canvas.create_window((0, 0), window=self._result_inner,
                                                              anchor="nw", tags="inner")
        self._result_canvas.configure(yscrollcommand=self._result_scroll.set)

        self._result_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self._result_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self._result_canvas.bind("<Configure>", self._on_canvas_resize)
        self._result_canvas.bind_all("<MouseWheel>", self._on_mousewheel)

        # 结果项缓存
        self._result_widgets: list[tk.Widget] = []

        # ── 标签页 2：运行日志 ──
        self._runtime_frame = ttk.Frame(self._notebook)
        self._notebook.add(self._runtime_frame, text=" 运行日志 ")

        self._runtime_text = tk.Text(self._runtime_frame, bg=self.BG, fg=self.FG,
                                      insertbackground=self.FG, wrap=tk.WORD,
                                      font=("Consolas", 10), state=tk.DISABLED,
                                      relief=tk.FLAT, borderwidth=0)
        self._runtime_scroll = ttk.Scrollbar(self._runtime_frame, orient=tk.VERTICAL,
                                              command=self._runtime_text.yview)
        self._runtime_text.configure(yscrollcommand=self._runtime_scroll.set)
        self._runtime_text.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(8, 0), pady=4)
        self._runtime_scroll.pack(side=tk.RIGHT, fill=tk.Y, pady=4)

        # ── 底部状态栏 ──
        self._status = tk.Label(self._root, text="就绪", anchor=tk.W,
                                bg="#333333", fg="#888888", font=("", 9), padx=10)
        self._status.pack(side=tk.BOTTOM, fill=tk.X)

        # 启动轮询
        self._poll_queue()

    # ── 公开方法 ──
    def show(self):
        if not self._visible:
            self._root.deiconify()
            self._visible = True

    def hide(self):
        if self._visible:
            self._root.withdraw()
            self._visible = False

    def toggle(self):
        if self._visible: self.hide()
        else: self.show()

    def run(self):
        self._root.mainloop()

    def stop(self):
        try: self._root.quit()
        except: pass

    # ── 内部 ──
    def _on_close(self):
        self.hide()

    def _on_canvas_resize(self, event):
        w = event.width
        self._result_canvas.itemconfig("inner", width=w)

    def _on_mousewheel(self, event):
        self._result_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _poll_queue(self):
        """每 150ms 检查队列，在主线程更新 UI"""
        try:
            while True:
                msg = _gui_queue.get_nowait()
                self._handle_message(msg)
        except queue.Empty:
            pass
        self._root.after(150, self._poll_queue)

    def _handle_message(self, msg):
        mtype = msg[0]
        if mtype == "result":
            self._add_result_card(msg[1])
        elif mtype == "result_deleted":
            self._remove_result_card(msg[1])
        elif mtype == "results_cleared":
            self._clear_result_cards()
        elif mtype == "runtime":
            self._append_runtime(msg[1])

    # ── 结果卡片 ──
    def _add_result_card(self, entry: ResultEntry):
        idx = len(self._result_widgets)

        card = tk.Frame(self._result_inner, bg="#2a2a2a", bd=0, highlightthickness=0)
        card.pack(fill=tk.X, padx=6, pady=(0, 2))

        # 时间
        tk.Label(card, text=entry.time, bg="#2a2a2a", fg="#888888",
                 font=("Consolas", 9), anchor=tk.W).pack(side=tk.LEFT, padx=(8, 12))

        # 歌曲信息
        info_text = f"{entry.artist} — {entry.title}"
        if entry.album:
            info_text += f"  [{entry.album}]"
        tk.Label(card, text=info_text, bg="#2a2a2a", fg=self.FG,
                 font=("", 10), anchor=tk.W).pack(side=tk.LEFT, fill=tk.X, expand=True)

        # 复制按钮
        def _make_copy(e):
            def cb():
                self._root.clipboard_clear()
                self._root.clipboard_append(e.to_copy_text())
                self._flash_status("已复制到剪贴板")
            return cb

        btn_copy = tk.Button(card, text="复制", command=_make_copy(entry),
                             bg=self.BTN_BG, fg=self.BTN_FG, relief=tk.FLAT,
                             font=("", 9), padx=8, pady=1, cursor="hand2",
                             activebackground="#505050", activeforeground="#ffffff")
        btn_copy.pack(side=tk.RIGHT, padx=(0, 4), pady=4)

        # 删除按钮
        def _make_del(i):
            def cb():
                global _result_manager
                if _result_manager and _result_manager.delete(i):
                    self._flash_status("已删除")
            return cb

        btn_del = tk.Button(card, text="删除", command=_make_del(idx),
                            bg=self.BTN_BG, fg=self.DANGER, relief=tk.FLAT,
                            font=("", 9), padx=8, pady=1, cursor="hand2",
                            activebackground="#505050", activeforeground="#ff6666")
        btn_del.pack(side=tk.RIGHT, padx=0, pady=4)

        self._result_widgets.append(card)
        self._scroll_to_bottom()
        self._update_status()

    def _remove_result_card(self, index: int):
        if 0 <= index < len(self._result_widgets):
            self._result_widgets[index].destroy()
            self._result_widgets.pop(index)
            # 更新后续卡片的删除索引
            for i in range(index, len(self._result_widgets)):
                card = self._result_widgets[i]
                for child in card.winfo_children():
                    if isinstance(child, tk.Button) and child.cget("text") == "删除":
                        child.configure(command=self._make_delete_callback(i))
            self._update_status()

    def _make_delete_callback(self, idx: int):
        def cb():
            global _result_manager
            if _result_manager and _result_manager.delete(idx):
                self._flash_status("已删除")
        return cb

    def _clear_result_cards(self):
        for w in self._result_widgets:
            w.destroy()
        self._result_widgets.clear()
        self._update_status()

    def _scroll_to_bottom(self):
        self._root.after(50, lambda: self._result_canvas.yview_moveto(1.0))

    def _update_status(self):
        n = len(self._result_widgets)
        self._status.configure(text=f"共 {n} 条识曲记录")

    def _flash_status(self, text: str):
        self._status.configure(text=text)
        self._root.after(2000, self._update_status)

    # ── 运行日志 ──
    def _append_runtime(self, line: str):
        self._runtime_text.configure(state=tk.NORMAL)
        self._runtime_text.insert(tk.END, line + "\n")
        self._runtime_text.see(tk.END)
        self._runtime_text.configure(state=tk.DISABLED)

    # ── 清理日志 ──
    def clear_runtime(self):
        self._runtime_text.configure(state=tk.NORMAL)
        self._runtime_text.delete("1.0", tk.END)
        self._runtime_text.configure(state=tk.DISABLED)
        # 清空运行时日志文件
        try:
            open(RUNTIME_LOG_FILE, "w", encoding="utf-8").close()
        except: pass

    def clear_results(self):
        global _result_manager
        if _result_manager:
            _result_manager.clear()


# ═══════════════════════════════════════════════════════════
# 托盘菜单
# ═══════════════════════════════════════════════════════════
_log_viewer: LogViewer | None = None

def _build_device_submenu(detector: MusicDetector):
    devices = detector.get_available_devices()
    items = []

    def on_auto(icon, item):
        detector.set_device(None); icon.update_menu()
    def auto_label(item) -> str:
        return "✓ 自动选择" if detector.selected_device_name is None else "  自动选择"
    items.append(pystray.MenuItem(auto_label, on_auto))

    if devices:
        items.append(pystray.Menu.SEPARATOR)
        for dev in devices:
            name = dev.name
            def _cb(device_name):
                def f(icon, item): detector.set_device(device_name); icon.update_menu()
                return f
            def _lbl(device_name):
                def f(item) -> str:
                    cur = detector.selected_device_name
                    if cur == device_name: return f"✓ {device_name}"
                    if cur is None and detector.current_device_name == device_name: return f"◉ {device_name}"
                    return f"  {device_name}"
                return f
            items.append(pystray.MenuItem(_lbl(name), _cb(name)))
    else:
        items.append(pystray.MenuItem("  (无可用设备)", None))
    return pystray.Menu(*items)


def _build_menu(detector: MusicDetector):

    def on_toggle(icon, item):
        detecting = detector.toggle()
        icon.icon = _create_icon(active=detecting)
        icon.update_menu()

    def on_show_log(icon, item):
        global _log_viewer
        if _log_viewer:
            _log_viewer.show()

    def on_clear_logs(icon, item):
        global _log_viewer
        if _log_viewer:
            _log_viewer.clear_results()
            _log_viewer.clear_runtime()
        # 清空识曲日志文件
        try:
            open(RESULT_LOG_FILE, "w", encoding="utf-8").close()
        except: pass

    def on_open_file(icon, item):
        try: os.startfile(str(RESULT_LOG_FILE))
        except: pass

    def on_refresh(icon, item):
        icon.menu = _build_menu(detector)
        icon.update_menu()

    def on_exit(icon, item):
        detector.stop()
        global _log_viewer
        if _log_viewer:
            _log_viewer.stop()
        icon.stop()

    def toggle_label(item) -> str:
        return "暂停识曲" if detector.is_detecting else "继续识曲"

    def device_label(item) -> str:
        dn = detector.current_device_name
        if len(dn) > 30: dn = dn[:27] + "..."
        return f"监听设备: {dn}"

    return pystray.Menu(
        pystray.MenuItem(device_label, _build_device_submenu(detector)),
        pystray.MenuItem(toggle_label, on_toggle),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("显示日志窗口", on_show_log),
        pystray.MenuItem("清理日志",     on_clear_logs),
        pystray.MenuItem("查看日志文件", on_open_file),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("重新扫描设备", on_refresh),
        pystray.MenuItem("退出",         on_exit),
    )


# ═══════════════════════════════════════════════════════════
# 入口
# ═══════════════════════════════════════════════════════════
def main():
    if not _acquire_lock():
        sys.exit(0)

    try:
        detector = MusicDetector()
        detector.start()

        # 启动可视化窗口（主线程）
        global _log_viewer
        _log_viewer = LogViewer()
        # 初始加载已有结果
        global _result_manager
        if _result_manager:
            for entry in _result_manager.get_all():
                _gui_queue.put(("result", entry))

        # 短暂等待后获取设备名
        import time as _t; _t.sleep(0.3)
        dn = detector.current_device_name
        if len(dn) > 35: dn = dn[:32] + "..."

        # 托盘图标在独立线程
        icon = pystray.Icon(
            name="MusicDetector",
            icon=_create_icon(active=True),
            title=f"听歌识曲 · {dn}",
            menu=_build_menu(detector),
        )

        tray_thread = threading.Thread(target=icon.run, name="tray", daemon=True)
        tray_thread.start()

        # 主线程跑 GUI
        _log_viewer.run()

    finally:
        _release_lock()


if __name__ == "__main__":
    main()
