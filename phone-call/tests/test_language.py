import os
import sys
import unittest

import helpers  # noqa: F401
import gemini_live


class TestLanguageConfig(unittest.TestCase):
    JOB = {"owner": "依頼者", "questions": ["在庫と値段"]}

    def test_default_ja_jp(self):
        s = gemini_live.build_setup_message(self.JOB)["setup"]
        self.assertEqual(s["inputAudioTranscription"], {"languageCodes": ["ja-JP"]})
        self.assertEqual(s["outputAudioTranscription"], {"languageCodes": ["ja-JP"]})
        self.assertEqual(s["generationConfig"]["speechConfig"],
                         {"languageCode": "ja-JP"})

    def test_language_none_unspecified(self):
        s = gemini_live.build_setup_message(self.JOB, language=None)["setup"]
        self.assertEqual(s["inputAudioTranscription"], {})
        self.assertNotIn("speechConfig", s["generationConfig"])


if __name__ == "__main__":
    unittest.main()
