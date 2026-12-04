from __future__ import annotations

from pathlib import Path
import re
import shutil
import tempfile
import unittest

import streamlit

from scripts.brand_streamlit_shell import EXCEPTION_TEXT, brand_messages

PACKAGE = Path(streamlit.__file__).resolve().parent
ENGLISH = ("Streamlit server is not responding", "Is Streamlit still running", "Connecting to Streamlit server", "Unable to connect to Streamlit server",
           "Cannot connect to Streamlit (HTTP status: 403)", "Cannot load Streamlit frontend code", "showError(`Connection error`")


def bundle_text(package: Path) -> str:
    return "".join(path.read_text(encoding="utf-8") for path in (package / "static" / "static" / "js").glob("*.js"))


class BrandStreamlitMessagesTests(unittest.TestCase):
    def assert_branded(self, package: Path) -> None:
        text = bundle_text(package)
        for english in ENGLISH:
            self.assertNotIn(english, text)
        for korean in ("연결이 잠시 끊겼습니다", "TAP 서버와 다시 연결하고 있습니다", "TAP 서버에 연결하는 중",
                       "TAP 서버에 연결할 수 없습니다", "화면 파일을 불러오지 못했습니다", "HTTP 403"):
            self.assertIn(korean, text)
        self.assertIn(repr(EXCEPTION_TEXT), (package / "elements" / "exception.py").read_text(encoding="utf-8"))
        index = (package / "static" / "index.html").read_text(encoding="utf-8")
        for name in re.findall(r'static/js/([\w.-]+\.js)', index):
            self.assertTrue((package / "static" / "static" / "js" / name).is_file(), name)

    def test_rewrites_messages_and_renames_patched_bundles(self):
        if "TAP 서버와 다시 연결하고 있습니다" in bundle_text(PACKAGE):
            # CI brands the installed package before the tests; check that result instead.
            self.assert_branded(PACKAGE)
            return
        with tempfile.TemporaryDirectory() as tmp:
            package = Path(tmp) / "streamlit"
            shutil.copytree(PACKAGE / "static", package / "static")
            (package / "elements").mkdir()
            shutil.copy(PACKAGE / "elements" / "exception.py", package / "elements" / "exception.py")
            before = {path.name for path in (package / "static" / "static" / "js").glob("*.js")}
            renamed = brand_messages(package)
            self.assertEqual(len(renamed), 2)
            after = {path.name for path in (package / "static" / "static" / "js").glob("*.js")}
            self.assertEqual(len(before), len(after))
            self.assertTrue(set(renamed) <= after)
            self.assert_branded(package)
            compile((package / "elements" / "exception.py").read_text(encoding="utf-8"), "exception.py", "exec")
            with self.assertRaises(RuntimeError):
                brand_messages(package)


if __name__ == "__main__":
    unittest.main()
