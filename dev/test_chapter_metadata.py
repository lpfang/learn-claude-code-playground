"""Validate chapter text rendered directly as React children."""
from pathlib import Path
import unittest

import yaml


class ChapterMetadataTest(unittest.TestCase):
    def test_prompts_and_observations_are_strings(self):
        path = Path(__file__).resolve().parents[1] / 'chapters' / 'chapters.yaml'
        chapters = yaml.safe_load(path.read_text())
        for chapter, metadata in chapters.items():
            for field in ('prompts', 'observe'):
                values = metadata.get(field, [])
                with self.subTest(chapter=chapter, field=field):
                    self.assertIsInstance(values, list)
                for index, value in enumerate(values):
                    with self.subTest(chapter=chapter, field=field, index=index):
                        self.assertIsInstance(value, str)


if __name__ == '__main__':
    unittest.main()
