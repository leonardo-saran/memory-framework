"""Expose failing test tracebacks in GitHub check annotations."""
import unittest

suite = unittest.defaultTestLoader.discover("tests")
result = unittest.TextTestRunner(verbosity=2).run(suite)
for test, trace in result.errors + result.failures:
    message = trace[-3000:].replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::error title={test.id()}::{message}")
raise SystemExit(not result.wasSuccessful())
