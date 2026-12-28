"""The runner CI uses on macOS and Windows: its parts together are every class, each one once."""
import unittest

import parallel


class Parts(unittest.TestCase):
    def test_every_class_is_in_exactly_one_part(self):
        for count in (1, 2, 7, 311):
            names = ["m.C%d" % i for i in range(count)]
            for of in (1, 2, 3, 5):
                with self.subTest(classes=count, parts=of):
                    dealt = [n for i in range(1, of + 1) for n in parallel.part_of(names, "%d/%d" % (i, of))]
                    self.assertEqual(sorted(dealt), sorted(names))
        self.assertEqual(parallel.part_of(names, None), names)

    def test_a_part_that_is_none_runs_nothing(self):
        for part in ("", "0/3", "4/3", "1", "1/0", "a/b", "1/3 ", "-1/3"):
            with self.subTest(part=part), self.assertRaises(SystemExit):
                parallel.part_of(["m.C"], part)


if __name__ == "__main__":
    unittest.main()
