"""逐字稿纠错只提交原文，失败时不伪装成已完成。"""
import json
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from app.agent.providers import Turn
from app.models import ContentRecord, ContentTranscript
from app.services.research_data import preparation_gap
from app.transcript.proofread import corrected_text, proofread_transcript


class ProofreadTest(IsolatedAsyncioTestCase):
    async def test_long_text_is_not_truncated(self):
        requests = []

        class FakeModel:
            def __init__(self, config, instruction, prompt, **kwargs):
                self.instruction = instruction
                self.prompt = prompt

            async def complete(self, tools):
                self.assertion()
                return Turn(text=json.loads(self.prompt)["语音识别原文"])

            def assertion(self):
                assert "简体中文" in self.instruction
                requests.append(json.loads(self.prompt)["语音识别原文"])

        text = "繁體測試。" * 900
        with patch("app.transcript.proofread.read_model_config", return_value=object()), \
             patch("app.transcript.proofread.resolve_model", return_value=SimpleNamespace(model="test")), \
             patch("app.transcript.proofread.ModelSession", FakeModel):
            result, _ = await proofread_transcript(text, "标题")
        self.assertEqual("".join(requests), text)
        self.assertEqual(result.replace("\n", ""), "繁体测试。" * 900)

    def test_ready_requires_successful_correction(self):
        row = ContentTranscript(raw_transcript="繁體", extract_source="asr_api", status="done")
        record = ContentRecord(download_status="done")
        self.assertEqual(preparation_gap(record, row), "pending_transcript")
        row.corrected_transcript = "繁体"
        self.assertEqual(corrected_text(row), "繁体")
        self.assertIsNone(preparation_gap(record, row))
        row.status = "failed"
        self.assertEqual(preparation_gap(record, row), "transcript_failed")
