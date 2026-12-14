"""主题桥接的浏览器往返缓存恢复回归，不访问真实宿主或账号。"""
import shutil
import subprocess
import unittest
from pathlib import Path

class ThemeTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "主题回归需要 Node.js")
    def test_theme_lifecycle(self):
        subprocess.run(["node", str(Path(__file__).with_name("theme.test.cjs"))], check=True)
