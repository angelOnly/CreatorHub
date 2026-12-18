"""用本地模拟响应检查切片和语音转写的等待边界。"""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx

from app.transcript.asr import TranscriptAsrError, transcribe_audio_chunks
from app.transcript.media_prep import AudioChunk, _compute_cut_boundaries


class BenchmarkAsrTests(IsolatedAsyncioTestCase):
    def test_silence_cuts_cover_whole_recording(self):
        for duration, count in [(180, 1), (180.01, 2), (360, 2), (600, 4)]:
            spans = _compute_cut_boundaries(duration, [92, 152, 297, 465], max_seconds=180)
            self.assertEqual(len(spans), count)
            self.assertEqual((spans[0][0], spans[-1][1]), (0, duration))
            self.assertTrue(all(0 < end - start <= 180 for start, end in spans))
            self.assertEqual([a for a, _ in spans[1:]], [b for _, b in spans[:-1]])
        self.assertEqual(spans[0][1], 152)

    async def test_response_timeout_tracks_audio_and_reports_failed_piece(self):
        limits = []

        def respond(request):
            limits.append(request.extensions["timeout"])
            if len(limits) == 2:
                raise httpx.ReadTimeout("slow")
            return httpx.Response(200, json={"text": "正文", "segments": [
                {"start": 1, "end": 2, "text": "正"}, {"start": 2, "end": 3, "text": "文"}]})

        client = httpx.AsyncClient
        with TemporaryDirectory() as tmp, patch("app.transcript.asr.httpx.AsyncClient",
                side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)):
            path = Path(tmp) / "sample.mp3"
            path.write_bytes(b"sample")
            pieces = [AudioChunk(path, 0, 150, 6), AudioChunk(path, 150, 180, 6), AudioChunk(path, 330, 12, 6)]
            cfg = {"base_url": "http://127.0.0.1:18080/v1", "model": "tiny", "concurrency": 1,
                   "builtin_whisper": True, "timeout": 77}
            with self.assertRaisesRegex(TranscriptAsrError, "第 2/3 段.*210 秒未收到响应"):
                await transcribe_audio_chunks(pieces, cfg)
            self.assertEqual([(t["connect"], t["read"]) for t in limits], [(15, 180), (15, 210)])
            result = await transcribe_audio_chunks(pieces, {**cfg, "builtin_whisper": False})
            self.assertEqual([t["read"] for t in limits[2:]], [77] * 3)
            self.assertEqual([(s["start"], s["end"]) for s in result["segments"][::2]],
                             [(1, 2), (151, 152), (331, 332)])
