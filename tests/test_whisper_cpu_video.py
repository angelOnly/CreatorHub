"""隔离验证 Whisper CPU 视频转写和内存，不调用项目的转写服务。

依赖 ffmpeg、psutil 和 .analysis/whisper-cpp/Release 的 whisper.cpp v1.9.2。
whisper-control.mp4 是 Windows 中文语音合成的已知原文对照；
whisper-zh-sample.mp4 使用 sherpa-onnx 公开样本 test_wavs/0.wav。
两者均是语音配黑屏的视频，不代表普通视频场景的识别效果。
"""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import time
import unittest

import psutil


ROOT = Path(__file__).resolve().parents[1]
MODEL = ROOT / "models" / "whisper" / "ggml-tiny-q5_1.bin"
CLI = ROOT / ".analysis" / "whisper-cpp" / "Release" / "whisper-cli.exe"
FIXTURES = ROOT / "tests" / "fixtures"


class WhisperCpuVideoTest(unittest.TestCase):
    def test_control_video_recognizes_known_phrases(self):
        text = self._transcribe_video(FIXTURES / "whisper-control.mp4")
        self.assertIn("人工智能", text)
        self.assertIn("语音识别", text)

    def test_public_speech_video(self):
        self._transcribe_video(FIXTURES / "whisper-zh-sample.mp4")

    def _transcribe_video(self, video: Path):
        for path in (MODEL, CLI, video):
            self.assertTrue(path.is_file(), f"缺少测试文件：{path}")

        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "audio.wav"
            result = Path(tmp) / "transcript"
            subprocess.run(
                ["ffmpeg", "-v", "error", "-y", "-i", str(video), "-vn", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(wav)],
                check=True,
            )
            command = [str(CLI), "-m", str(MODEL), "-f", str(wav), "-l", "zh", "-t", "4", "-ng", "-otxt", "-of", str(result)]
            started = time.perf_counter()
            with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
                process = psutil.Process(proc.pid)
                peak_working_set = 0
                peak_private = 0
                cpu_seconds = 0.0
                # 定时采样识别进程；不把测试进程和音频提取进程算入模型内存。
                while proc.poll() is None:
                    try:
                        memory = process.memory_info()
                        peak_working_set = max(peak_working_set, memory.peak_wset)
                        peak_private = max(peak_private, memory.peak_pagefile)
                        cpu = process.cpu_times()
                        cpu_seconds = cpu.user + cpu.system
                    except (psutil.NoSuchProcess, psutil.AccessDenied):
                        pass
                    time.sleep(0.02)
                _, stderr = proc.communicate()
            elapsed = time.perf_counter() - started
            self.assertEqual(proc.returncode, 0, stderr.decode("utf-8", errors="replace"))
            text = result.with_suffix(".txt").read_text(encoding="utf-8").strip()
            self.assertTrue(text, "未识别出文字")
            self.assertGreater(peak_working_set, 0, "未采集到进程内存")
            print(f"\n视频：{video.name}\n识别文本：{text}\n耗时：{elapsed:.2f} 秒\nCPU 时间：{cpu_seconds:.2f} 秒\n平均 CPU：{cpu_seconds / elapsed * 100:.1f}%（单核为 100%）\n峰值工作集：{peak_working_set / 1024**2:.1f} MiB\n峰值提交量：{peak_private / 1024**2:.1f} MiB", flush=True)
            return text


if __name__ == "__main__":
    unittest.main()
