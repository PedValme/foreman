"""pi's reviewer when pi exits with an error: a stand-in program that is a POSIX shell script, so this test is
skipped on Windows (a conditional skip is legitimate in a new test file)."""
import os
import unittest

import test_hosts_pi_reviewer as stand_in

from test_hosts_pi import PiCase


class PisFailedExit(PiCase):
    """A pi session that exited non-zero is no review, whatever its last message looks like."""

    # The stand-in for pi, borrowed without inheriting that file's tests (they would run twice).
    program = stand_in.PisFreshSession.program
    use = stand_in.PisFreshSession.use
    run_it = stand_in.PisFreshSession.run_it

    @unittest.skipIf(os.name == "nt", stand_in.POSIX_ONLY)  # fabrica:permitido: the stand-in is a POSIX script
    def test_a_failed_exit_is_no_review_even_with_a_valid_looking_message(self):
        env = self.program(stand_in._events(stand_in.SEALED), 1, "crashed")
        with self.assertRaises(RuntimeError) as caught:
            self.run_it(env)
        self.assertIn("exited with code 1", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
