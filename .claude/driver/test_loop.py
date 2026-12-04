#!/usr/bin/env python3
"""Offline self-test for the CDD loop driver and hook.

No API key, no network, no `claude` login: every model call is a stub.
The suites live in tests/, one file per component; this runs them all.

    python3 .claude/driver/test_loop.py             # all suites
    python3 .claude/driver/test_loop.py -v          # verbose
    python3 .claude/driver/test_loop.py -k stall    # by name

A passing test's output is swallowed (-b); a failing one prints it.
Not covered here: a real model session, a real GPU, a real push.
"""
import sys
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent / "tests"

if __name__ == "__main__":
    unittest.main(module=None, argv=[sys.argv[0], "discover", "-s",
                                     str(TESTS), "-t", str(TESTS), "-b",
                                     *sys.argv[1:]])
