"""Tests that need a POSIX system: links, FIFOs and file names Windows cannot create, or a stand-in that is a shell script."""
import os
import unittest

posix_only = unittest.skipIf(os.name == "nt", "it needs a POSIX system: links, FIFOs, these names or a shell script")
