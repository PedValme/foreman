"""The guard on the commands that only the person may type: every spelling of them, and nothing else."""
import time
import unittest

import tests_support  # noqa: F401  (puts adapters/ on sys.path)
from foreman_hosts import core

ALL = (core._LIST_WORDS, core._ALLOW_WORDS, core._WRITE_WORDS, core._EACH_TURN_WORDS)


class PersonWords(unittest.TestCase):
    def test_every_spelling_of_a_command(self):
        for text in ("foreman:later 3", "foreman later 3", "foreman unfollow a/b", "foreman trials on", "foreman trials\n\n\n  off", "foreman trials --repo a/b on",
                     "foreman trials --repo=a/b off", 'foreman trials --repo "/a b" on', 'foreman trials --repo \\"/a b\\" on', "foreman trials --repo a/b \\\n on"):
            self.assertIsNotNone(core._LIST_WORDS.search(text), text)
        self.assertIsNotNone(core._ALLOW_WORDS.search("foreman        allow 3f2a"))
        self.assertIsNotNone(core._WRITE_WORDS.search('foreman" "merge'))

    def test_ordinary_words_are_none(self):
        for text in ("what does foreman trials do, based on the docs?", "read how foreman trials are listed and carry on",
                     "Review Foreman.\n\n- Allow long lines"):
            self.assertEqual([w.pattern for w in ALL if w.search(text)], [], text)

    def test_a_long_line_costs_little(self):
        for unit in ("foreman trials ", 'foreman trials --repo "', "foreman" + " " * 50, '"' * 50):
            began = time.monotonic()
            for words in ALL:
                words.search(unit * (100_000 // len(unit)))
            self.assertLess(time.monotonic() - began, 3, unit)


if __name__ == "__main__":
    unittest.main()
