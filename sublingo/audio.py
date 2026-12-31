"""WASAPI 回环音频采集：独立线程持续读取系统播放的混合流。

关键点：
  1. soundcard 采集是阻塞的，必须放独立线程
  2. 采集到的原生格式重采样为 16k 单声道
  3. 静音时 soundcard 仍返回数据（回环特性），无需补帧；
     但读取异常时补静音帧，保证时间轴连续、VAD 不错乱
  4. 设备可按运行时配置切换：空 id = 自动跟随系统默认输出（回环），
     也可指定某个扬声器回环或物理麦克风
"""
import logging
import threading
from collections import deque
from itertools import islice

import numpy as np
import soundcard as sc

from . import config as C

log = logging.getLogger("sublingo.audio")


def _normalize_device_id(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _to_mono(block) -> np.ndarray:
    """把 soundcard 返回的二维帧块转为单声道 float32。"""
    data = np.asarray(block, dtype=np.float32)
    if data.ndim > 1:
        data = data.mean(axis=1)
    return data.astype(np.float32, copy=False)


def _resample(data: np.ndarray, src_sr: int) -> np.ndarray:
    """线性插值重采样到目标采样率并转单声道。"""
    mono = data.mean(axis=1) if data.ndim > 1 else data
    if src_sr == C.SAMPLE_RATE:
        return mono.astype(np.float32)
    n_out = int(len(mono) * C.SAMPLE_RATE / src_sr)
    if n_out == 0:
        return np.zeros(0, dtype=np.float32)
    x_in = np.linspace(0, len(mono) - 1, len(mono))
    x_out = np.linspace(0, len(mono) - 1, n_out)
    return np.interp(x_out, x_in, mono).astype(np.float32)


def list_capture_devices() -> list[dict]:
    """枚举可选采集设备，供控制台下拉与热切换使用。

    返回第一项固定为“自动”（id 为空，跟随系统默认输出回环）；
    其余为各扬声器的回环端点与物理麦克风输入。
    """
    devices = [{
        "id": "",
        "name": "自动（跟随系统默认输出）",
        "kind": "auto",
        "is_default": True,
    }]
    default_speaker_id = None
    try:
        default_speaker_id = str(sc.default_speaker().id)
    except Exception as e:
        log.warning("读取默认输出设备失败: %s", str(e)[:120])

    try:
        microphones = sc.all_microphones(include_loopback=True) or []
    except Exception as e:
        log.warning("枚举音频设备失败: %s", str(e)[:120])
        return devices

    seen = set()
    rows = []
    for mic in microphones:
        try:
            device_id = str(mic.id)
            if not device_id or device_id in seen:
                continue
            seen.add(device_id)
            is_loopback = bool(getattr(mic, "isloopback", False))
            rows.append({
                "id": device_id,
                "name": str(getattr(mic, "name", "") or device_id),
                "kind": "loopback" if is_loopback else "input",
                "is_default": bool(is_loopback and default_speaker_id
                                   and device_id == default_speaker_id),
            })
        except Exception:
            continue

    # 回环设备优先，默认输出回环置顶，其余按名称排序
    rows.sort(key=lambda d: (
        0 if d["kind"] == "loopback" else 1,
        0 if d["is_default"] else 1,
        d["name"].lower(),
    ))
    devices.extend(rows)
    return devices


class LoopbackCapture:
    """系统音频/麦克风采集器，后台线程持续写环形缓冲。"""

    def __init__(self, buffer_seconds: float = 12.0, device_id: str = ""):
        self.buffer = deque()
        self.buffer_max = int(C.SAMPLE_RATE * buffer_seconds)
        self.lock = threading.Lock()
        self.running = False
        self.thread = None
        self.device_id = _normalize_device_id(device_id)
        self.resolved_device_id = None
        self.device_name = None
        self.device_kind = "auto"       # auto / loopback / input
        self.is_loopback = None
        self._silence_frames = 0
        self.error = None
        self.on_chunk = None  # 可选回调：每次写入时调用
        self.on_state = None  # 可选回调：设备解析/失效时通知状态
        self._run_id = 0
        self._lifecycle_lock = threading.RLock()

    # ---- 状态 ----
    def state_snapshot(self) -> dict:
        """返回可供 API/控制台展示的采集状态快照。"""
        return {
            "device_id": self.device_id,
            "resolved_id": self.resolved_device_id,
            "device": self.device_name,
            "kind": self.device_kind,
            "is_loopback": self.is_loopback,
            "active": bool(self.running and self.device_name and not self.error),
            "error": self.error,
        }

    def _emit_state(self):
        cb = self.on_state
        if not cb:
            return
        try:
            cb(self.state_snapshot())
        except Exception as e:
            log.warning("采集状态回调异常: %s", str(e)[:120])

    def _resolve_input(self):
        """按 device_id 解析实际采集端点，返回 (mic, 名称, 类型, 是否回环)。"""
        target = self.device_id
        if not target:
            try:
                spk = sc.default_speaker()
                if spk is None:
                    raise RuntimeError("系统没有可用的默认输出设备")
                resolved_id = str(spk.id)
                mic = sc.get_microphone(id=resolved_id, include_loopback=True)
                if mic is None:
                    raise RuntimeError("未找到默认输出对应的回环端点")
            except Exception as e:
                raise RuntimeError(f"无法打开系统默认输出回环: {e}")
            name = str(getattr(mic, "name", "") or getattr(spk, "name", "")
                       or resolved_id)
            return mic, resolved_id, name, "loopback", True

        try:
            mic = sc.get_microphone(id=str(target), include_loopback=True)
            if mic is None:
                raise RuntimeError("未找到对应端点")
        except Exception as e:
            raise RuntimeError(
                f"无法打开音频设备（可能已断开）: {target}；{e}"
            )
        is_loopback = bool(getattr(mic, "isloopback", False))
        kind = "loopback" if is_loopback else "input"
        name = str(getattr(mic, "name", "") or target)
        return mic, str(target), name, kind, is_loopback

    def _set_resolved(self, run_id, resolved_id, name, kind, is_loopback):
        with self._lifecycle_lock:
            if run_id != self._run_id or not self.running:
                return False
            self.resolved_device_id = resolved_id
            self.device_name = name
            self.device_kind = kind
            self.is_loopback = is_loopback
            self.error = None
        self._emit_state()
        return True

    # ---- 采集主循环 ----
    def _run(self, run_id: int):
        try:
            mic, resolved_id, name, kind, is_loopback = self._resolve_input()
            if not self._set_resolved(run_id, resolved_id, name, kind, is_loopback):
                return
            try:
                channels = max(1, min(2, int(getattr(mic, "channels", 2) or 2)))
            except Exception:
                channels = 2
            with mic.recorder(samplerate=C.SAMPLE_RATE, channels=channels) as rec:
                log.info("采集启动[%s]: %s @ %dHz × %dch",
                         "系统声音" if is_loopback else "麦克风",
                         name, C.SAMPLE_RATE, channels)
                consecutive_errors = 0
                while self.running and run_id == self._run_id:
                    try:
                        block = rec.record(numframes=C.AUDIO_CHUNK_SAMPLES)
                        mono = _to_mono(block)
                        consecutive_errors = 0
                        self._silence_frames = 0
                    except Exception as e:
                        # 异常时补静音帧，维持时间轴；连续失败视为设备失效
                        consecutive_errors += 1
                        self._silence_frames += 1
                        if consecutive_errors <= 3:
                            log.warning("采集异常，补静音帧: %s", str(e)[:100])
                        mono = np.zeros(C.AUDIO_CHUNK_SAMPLES, dtype=np.float32)
                        if consecutive_errors >= 15:
                            raise RuntimeError(f"音频采集中断: {e}")

                    with self.lock:
                        self.buffer.extend(mono.tolist())
                        if len(self.buffer) > self.buffer_max:
                            # 丢弃最旧的数据，保留最新 buffer_seconds 秒
                            excess = len(self.buffer) - self.buffer_max
                            for _ in range(excess):
                                self.buffer.popleft()

                    if run_id != self._run_id:
                        break
                    cb = self.on_chunk
                    if cb:
                        try:
                            cb(mono)
                        except Exception as e:
                            log.warning("on_chunk 回调异常: %s", str(e)[:100])
        except Exception as e:
            with self._lifecycle_lock:
                current = (run_id == self._run_id)
                if current:
                    self.error = str(e)
                    self.running = False
            if current:
                log.error("采集线程致命错误: %s", e)
                self._emit_state()

    def start(self):
        with self._lifecycle_lock:
            if self.running:
                return
            self.running = True
            self.error = None
            self.device_name = None
            self.resolved_device_id = None
            self.device_kind = "auto"
            self.is_loopback = None
            self._run_id += 1
            run_id = self._run_id
            self.thread = threading.Thread(
                target=self._run, args=(run_id,),
                daemon=True, name="sublingo-audio",
            )
            self.thread.start()

    def stop(self):
        with self._lifecycle_lock:
            self.running = False
            self._run_id += 1
            thread = self.thread
            self.thread = None
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3)

    def set_device(self, device_id: str):
        """在采集停止时更换设备并清空缓冲。"""
        with self._lifecycle_lock:
            if self.running:
                raise RuntimeError("采集运行中，需先停止再更换设备")
            self.device_id = _normalize_device_id(device_id)
            self.resolved_device_id = None
            self.device_name = None
            self.device_kind = "auto"
            self.is_loopback = None
            self.error = None
            self._silence_frames = 0
            with self.lock:
                self.buffer.clear()

    # 兼容旧的设备自动探测入口
    def _detect_device(self):
        _, _, name, _, _ = self._resolve_input()
        return name

    # ---- 缓冲读取 ----
    def read(self, seconds: float) -> np.ndarray:
        """读取最近 seconds 秒的音频（返回副本）。"""
        n = int(C.SAMPLE_RATE * seconds)
        with self.lock:
            # deque 不支持切片，用 itertools.islice 取尾部
            if len(self.buffer) > n:
                tail = list(islice(self.buffer, len(self.buffer) - n, None))
            else:
                tail = list(self.buffer)
            data = np.array(tail, dtype=np.float32)
        if len(data) < n:
            data = np.concatenate([np.zeros(n - len(data), dtype=np.float32), data])
        return data

    def read_all(self) -> np.ndarray:
        with self.lock:
            return np.array(self.buffer, dtype=np.float32)

    def rms(self, seconds: float = 0.1) -> float:
        data = self.read(seconds)
        if not len(data):
            return 0.0
        return float(np.sqrt((data ** 2).mean()))

    def clear(self):
        with self.lock:
            self.buffer.clear()
