"""回归测试：音频采集设备可枚举、可配置、可热切换。

覆盖：
  1) runtime_config 新增 capture_device，默认空（自动），持久化与非法值防护；
  2) list_capture_devices 返回自动项 + 回环/麦克风分类与稳定排序；
  3) LoopbackCapture 能按 device_id 打开回环或麦克风，并真实采集到数据；
  4) 指定设备不存在时报错并退出线程，不拖垮整个引擎；
  5) engine 收到 capture_device 变更时只重启采集线程，不重建 ASR。
"""
import atexit
import os
import shutil
import tempfile
import time
import unittest
from unittest import mock

import numpy as np

from sublingo import audio as A
from sublingo import runtime_config as RC
from sublingo import engine as ENGINE_MOD

_WORK = tempfile.mkdtemp(prefix="sublingo_audio_test_")
atexit.register(shutil.rmtree, _WORK, ignore_errors=True)

LOOP_ID = "{0.0.0.00000000}.{loopback-a}"
INPUT_ID = "{0.0.1.00000000}.{microphone-b}"


class _FakeRecorder:
    def __init__(self, mic, channels):
        self.mic = mic
        self.channels = channels

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def record(self, numframes):
        if self.mic.recorder_error:
            raise RuntimeError(self.mic.recorder_error)
        time.sleep(0.004)
        return np.full((numframes, self.channels), self.mic.level, dtype=np.float32)


class _FakeMic:
    def __init__(self, device_id, name, is_loopback, channels=2,
                 level=0.1, recorder_error=None):
        self.id = device_id
        self.name = name
        self.isloopback = is_loopback
        self.channels = channels
        self.level = level
        self.recorder_error = recorder_error
        self.opened = []

    def recorder(self, samplerate, channels):
        self.opened.append((samplerate, channels))
        return _FakeRecorder(self, channels)


class _FakeSpeaker:
    def __init__(self, device_id, name):
        self.id = device_id
        self.name = name


class AudioDeviceConfigTest(unittest.TestCase):
    def _fresh_config(self):
        path = os.path.join(_WORK, f"cfg_{time.time_ns()}.json")
        return RC.RuntimeConfig(path=path)

    def test_default_and_update_capture_device(self):
        cfg = self._fresh_config()
        self.assertEqual(cfg.get("capture_device"), "")
        cfg.update({"capture_device": "  " + LOOP_ID + "  "})
        self.assertEqual(cfg.get("capture_device"), LOOP_ID)
        raw = cfg.all()
        self.assertEqual(raw["capture_device"], LOOP_ID)
        # 重建实例应从磁盘读回
        cfg2 = RC.RuntimeConfig(path=cfg.path)
        self.assertEqual(cfg2.get("capture_device"), LOOP_ID)
        # 非法值不写坏配置
        cfg.update({"capture_device": 123})
        self.assertEqual(cfg.get("capture_device"), LOOP_ID)
        cfg.update({"capture_device": "x" * 600})
        self.assertEqual(cfg.get("capture_device"), LOOP_ID)
        cfg.update({"capture_device": None})
        self.assertEqual(cfg.get("capture_device"), "")
        print("  [ok] capture_device 默认值 / 去空格 / 持久化 / 非法值忽略")

    def test_unknown_key_still_ignored(self):
        cfg = self._fresh_config()
        cfg.update({"audio_device_fake": "x"})
        self.assertNotIn("audio_device_fake", cfg.all())
        print("  [ok] 未定义键仍被忽略")


class ListDevicesTest(unittest.TestCase):
    def test_list_groups_and_sorts(self):
        spk = _FakeSpeaker(LOOP_ID, "扬声器 A")
        loop = _FakeMic(LOOP_ID, "扬声器 A", True)
        other_loop = _FakeMic("{loop-z}", "扬声器 Z", True)
        mic = _FakeMic(INPUT_ID, "麦克风 B", False, channels=1)
        with mock.patch.object(A.sc, "default_speaker", return_value=spk), \
             mock.patch.object(A.sc, "all_microphones",
                               return_value=[mic, other_loop, loop, loop]):
            devices = A.list_capture_devices()
        self.assertEqual(devices[0]["kind"], "auto")
        self.assertEqual(devices[0]["id"], "")
        self.assertEqual([d["id"] for d in devices[1:]],
                         [LOOP_ID, "{loop-z}", INPUT_ID])
        self.assertEqual([d["kind"] for d in devices[1:]],
                         ["loopback", "loopback", "input"])
        self.assertTrue(devices[1]["is_default"])
        self.assertFalse(devices[2]["is_default"])
        self.assertEqual(len(devices), 4)  # 重复端点已去重
        print("  [ok] 设备列表：自动项 + 默认回环置顶 + 回环/麦克风分组 + 去重")

    def test_enumeration_failure_keeps_auto(self):
        with mock.patch.object(A.sc, "default_speaker", side_effect=RuntimeError("no")), \
             mock.patch.object(A.sc, "all_microphones", side_effect=RuntimeError("no")):
            devices = A.list_capture_devices()
        self.assertEqual(len(devices), 1)
        self.assertEqual(devices[0]["kind"], "auto")
        print("  [ok] 枚举异常时至少返回自动项")


class LoopbackCaptureDeviceTest(unittest.TestCase):
    def _wait(self, pred, timeout=2.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            time.sleep(0.01)
        return False

    def _patches(self, mics, default_spk):
        by_id = {m.id: m for m in mics}

        def _get_mic(id=None, include_loopback=True):
            if id not in by_id:
                raise RuntimeError("endpoint not found")
            return by_id[id]

        return (
            mock.patch.object(A.sc, "default_speaker", return_value=default_spk),
            mock.patch.object(A.sc, "get_microphone", side_effect=_get_mic),
        )

    def test_auto_then_switch_to_loopback_and_microphone(self):
        spk = _FakeSpeaker(LOOP_ID, "扬声器 A")
        loop = _FakeMic(LOOP_ID, "扬声器 A", True, level=0.2)
        mic = _FakeMic(INPUT_ID, "麦克风 B", False, channels=1, level=0.4)
        p1, p2 = self._patches([loop, mic], spk)
        states = []
        with p1, p2:
            cap = A.LoopbackCapture(buffer_seconds=1.0, device_id="")
            cap.on_state = states.append
            cap.start()
            self.assertTrue(self._wait(lambda: cap.device_name is not None))
            self.assertEqual(cap.device_kind, "loopback")
            self.assertTrue(cap.is_loopback)
            self.assertEqual(cap.resolved_device_id, LOOP_ID)
            self.assertEqual(cap.device_name, "扬声器 A")
            self.assertTrue(self._wait(lambda: len(cap.buffer) > 100))
            data = cap.read(0.05)
            self.assertEqual(data.shape, (800,))
            self.assertAlmostEqual(float(data.mean()), 0.2, places=2)
            snap = cap.state_snapshot()
            self.assertTrue(snap["active"])
            self.assertIsNone(snap["error"])
            self.assertGreaterEqual(len(states), 1)
            cap.stop()
            self.assertFalse(cap.running)

            # 切到物理麦克风：单声道设备按 1ch 打开
            cap.set_device(INPUT_ID)
            self.assertIsNone(cap.device_name)
            self.assertEqual(len(cap.buffer), 0)
            cap.start()
            self.assertTrue(self._wait(lambda: cap.device_name is not None))
            self.assertEqual(cap.device_kind, "input")
            self.assertFalse(cap.is_loopback)
            self.assertEqual(cap.device_name, "麦克风 B")
            self.assertTrue(self._wait(lambda: len(cap.buffer) > 100))
            self.assertAlmostEqual(float(cap.read(0.05).mean()), 0.4, places=2)
            self.assertIn((16000, 1), mic.opened)
            self.assertIn((16000, 2), loop.opened)
            cap.stop()

            # 切到另一个指定回环
            cap.set_device(LOOP_ID)
            cap.start()
            self.assertTrue(self._wait(lambda: cap.device_name == "扬声器 A"))
            self.assertEqual(cap.device_kind, "loopback")
            cap.stop()
        print("  [ok] 自动回环 → 单声道麦克风 → 指定回环：实际采集数据正确")

    def test_missing_device_reports_error_without_crashing(self):
        spk = _FakeSpeaker(LOOP_ID, "扬声器 A")
        loop = _FakeMic(LOOP_ID, "扬声器 A", True)
        p1, p2 = self._patches([loop], spk)
        with p1, p2:
            cap = A.LoopbackCapture(device_id="{missing-device}")
            cap.start()
            self.assertTrue(self._wait(lambda: cap.error is not None))
            self.assertFalse(cap.running)
            self.assertIn("无法打开音频设备", cap.error)
            self.assertIn("{missing-device}", cap.error)
            snap = cap.state_snapshot()
            self.assertFalse(snap["active"])
            self.assertTrue(snap["error"])
            cap.stop()
            # 可恢复：重设设备后再次启动
            cap.set_device("")
            self.assertIsNone(cap.error)
            cap.start()
            self.assertTrue(self._wait(lambda: cap.device_name == "扬声器 A"))
            cap.stop()
        print("  [ok] 设备不存在时记录明确错误，重选设备后可恢复")

    def test_recorder_failure_marks_capture_inactive(self):
        spk = _FakeSpeaker(LOOP_ID, "扬声器 A")
        bad = _FakeMic(LOOP_ID, "故障回环", True, recorder_error="device lost")
        p1, p2 = self._patches([bad], spk)
        with p1, p2:
            cap = A.LoopbackCapture(device_id=LOOP_ID)
            cap.start()
            self.assertTrue(self._wait(lambda: cap.error is not None, timeout=3.0))
            self.assertFalse(cap.running)
            self.assertIn("音频采集中断", cap.error)
            cap.stop()
        print("  [ok] 采集中断后自动退出并上报错误")


class EngineHotSwitchTest(unittest.TestCase):
    def test_capture_device_change_restarts_capture_only(self):
        cfg = RC.RuntimeConfig(path=os.path.join(_WORK, f"eng_{time.time_ns()}.json"))
        cfg.update({"translate_enabled": False}, notify=False)
        fake_cap = mock.MagicMock()
        fake_cap.device_id = ""
        fake_cap.device_name = "旧设备"
        events = []
        with mock.patch.object(ENGINE_MOD, "get_config", return_value=cfg), \
             mock.patch.object(ENGINE_MOD, "LoopbackCapture", return_value=fake_cap):
            eng = ENGINE_MOD.SubLingoEngine(emit=events.append)
        eng.running = True
        eng._sentence_pcm = [0.1, 0.2]
        eng._pending_full = np.ones(10, dtype=np.float32)

        eng._apply_config({"capture_device": "new-device-id"},
                          {"capture_device": "new-device-id", "source_lang": "en",
                           "translate_enabled": False})

        fake_cap.stop.assert_called_once_with()
        fake_cap.set_device.assert_called_once_with("new-device-id")
        fake_cap.start.assert_called_once_with()
        self.assertEqual(eng._sentence_pcm, [])
        self.assertIsNone(eng._pending_full)
        self.assertFalse(eng._sentence_event.is_set())
        self.assertIsNotNone(eng.vad)
        # 未触发 ASR 重建 / 翻译线程
        self.assertIsNone(eng.asr)
        print("  [ok] 配置变更只停采→换设备→重启采集，并清空跨设备句内状态")

    def test_switch_while_stopped_does_not_start_capture(self):
        cfg = RC.RuntimeConfig(path=os.path.join(_WORK, f"eng2_{time.time_ns()}.json"))
        cfg.update({"translate_enabled": False}, notify=False)
        fake_cap = mock.MagicMock()
        fake_cap.device_id = ""
        fake_cap.state_snapshot.return_value = {"device": None, "error": None, "active": False}
        events = []
        with mock.patch.object(ENGINE_MOD, "get_config", return_value=cfg), \
             mock.patch.object(ENGINE_MOD, "LoopbackCapture", return_value=fake_cap):
            eng = ENGINE_MOD.SubLingoEngine(emit=events.append)
        eng.running = False
        eng._apply_config({"capture_device": "new-id"},
                          {"capture_device": "new-id", "source_lang": "en",
                           "translate_enabled": False})
        fake_cap.stop.assert_not_called()
        fake_cap.set_device.assert_called_once_with("new-id")
        fake_cap.start.assert_not_called()
        self.assertTrue(any(e.get("type") == "status" for e in events))
        print("  [ok] 引擎停止时换设备只更新配置并广播状态，不启动采集")


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        shutil.rmtree(_WORK, ignore_errors=True)
