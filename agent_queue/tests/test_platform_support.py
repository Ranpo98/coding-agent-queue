"""Platform helpers: file locks."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import platform_support  # noqa: E402


class LockTests(unittest.TestCase):
    def test_a_second_lock_on_the_same_file_is_refused_until_the_first_is_released(self):
        with tempfile.TemporaryDirectory(prefix='lock-test-') as folder:
            path = Path(folder) / 'x.lock'
            with path.open('a+b') as first, path.open('a+b') as second:
                platform_support.try_lock(first)
                with self.assertRaises(BlockingIOError):
                    platform_support.try_lock(second)
                platform_support.unlock(first)
                platform_support.try_lock(second)
                platform_support.unlock(second)


if __name__ == '__main__':
    unittest.main()
