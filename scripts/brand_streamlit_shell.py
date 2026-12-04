"""Brand the initial HTML shell in the disposable Docker/CI installation.

Streamlit 1.61.1 sends this shell before Python page configuration is available.
The dependency is pinned in requirements.txt; unexpected shell markup fails the
build instead of silently shipping the default tab branding.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
ICON = ROOT / "assets" / "kmatap-favicon.png"


def brand_static_shell(static_dir: Path) -> str:
    icon_bytes = ICON.read_bytes()
    if not icon_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("KMA TAP favicon must be a PNG")
    filename = "kmatap-favicon-" + hashlib.sha256(icon_bytes).hexdigest()[:12] + ".png"
    index_path = static_dir / "index.html"
    original = index_path.read_text(encoding="utf-8")
    branded, title_count = re.subn(r"<title>[^<]*</title>", "<title>KMA TAP</title>", original)
    # Use the standard rel=icon. In pinned Streamlit 1.61.1 the navigation
    # fallback only changes link[rel='shortcut icon']; it must not restore an
    # old, immutable-cached favicon.png while Python initializes the session.
    branded, icon_count = re.subn(
        r'<link\s+rel="(?:shortcut icon|icon)"[^>]*>',
        f'<link rel="icon" type="image/png" href="./{filename}" />',
        branded,
    )
    if title_count != 1 or icon_count != 1:
        raise RuntimeError("Unexpected Streamlit HTML shell; tab branding was not applied")
    (static_dir / filename).write_bytes(icon_bytes)
    (static_dir / "favicon.png").write_bytes(icon_bytes)
    index_path.write_text(branded, encoding="utf-8", newline="\n")
    return filename


# Messages the browser shows when the connection drops or a script file fails to load. Streamlit
# writes them with its own name ("Streamlit server is not responding"), which reads as if the
# service ran on Streamlit hosting. Each pattern must match exactly once in pinned 1.61.1.
RELOAD_HINT = "F5 또는 Ctrl+R(Mac은 Cmd+R)로 새로고침해 주세요. 계속되면 브라우저 캐시를 지운 뒤 다시 접속해 주세요."
BUNDLE_MESSAGES = (
    (re.escape("showError(`Connection error`,"), "showError(`연결이 잠시 끊겼습니다`,"),
    (re.escape("`Streamlit server is not responding. Are you connected to the internet?`"),
     "`TAP 서버와 다시 연결하고 있습니다. 잠시 기다려도 이어지지 않으면 페이지를 새로고침해 주세요.`"),
    # The same message on a localhost address (local previews).
    (re.escape("`Is Streamlit still running? If you accidentally stopped Streamlit, just restart it in your terminal:`,"
               "codeBlock:`streamlit run yourscript.py`"),
     "`TAP 서버와 다시 연결하고 있습니다. 잠시 기다려도 이어지지 않으면 페이지를 새로고침해 주세요.`"),
    (r"`Cannot connect to Streamlit \(HTTP status: 403\)\.[^`]*`",
     "`TAP 서버가 접속을 거부했습니다(HTTP 403). 페이지를 새로고침해 주세요.`"),
    (r"=`Connecting`,(\w+)=`Connecting to Streamlit server`", r"=`연결 중`,\1=`TAP 서버에 연결하는 중`"),
    (r",(\w+)=`Error`,(\w+)=`Unable to connect to Streamlit server`", r",\1=`연결 끊김`,\2=`TAP 서버에 연결할 수 없습니다`"),
    (r"name:`Network issue`,message:(\w+)\(`p`,\{children:\[`Cannot load Streamlit frontend code\..*?children:`here`\}\)\]",
     r"name:`연결 문제`,message:\1(`p`,{children:[`화면 파일을 불러오지 못했습니다.`,s(`br`,{}),`" + RELOAD_HINT + "`]"),
)
EXCEPTION_TEXT = "일시적인 오류가 생겼습니다. 페이지를 새로고침해 주세요. 계속되면 KMA 담당자에게 알려 주세요."


def brand_messages(package_dir: Path) -> list[str]:
    """Rewrite the connection and load-failure messages; patched bundles get new names so browsers
    holding the year-long cached originals fetch the new text. Returns the new file names."""
    static_dir = package_dir / "static"
    js_dir = static_dir / "static" / "js"
    sources = {path: path.read_text(encoding="utf-8") for path in sorted(js_dir.glob("*.js"))}
    patched = dict(sources)
    for pattern, replacement in BUNDLE_MESSAGES:
        hits = [path for path, text in patched.items() if len(re.findall(pattern, text, flags=re.DOTALL)) == 1]
        total = sum(len(re.findall(pattern, text, flags=re.DOTALL)) for text in patched.values())
        if len(hits) != 1 or total != 1:
            raise RuntimeError(f"Unexpected Streamlit bundle; message not rebranded: {pattern[:40]}")
        patched[hits[0]] = re.sub(pattern, replacement, patched[hits[0]], count=1, flags=re.DOTALL)
    renames = {}
    for path, text in patched.items():
        if text != sources[path]:
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
            renames[path.name] = f"{path.stem}.tap{digest}.js"
    texts = {path: path.read_text(encoding="utf-8") for path in static_dir.rglob("*")
             if path.suffix in {".js", ".html", ".json", ".css"} and path not in patched}
    texts.update(patched)
    for path, text in texts.items():
        for old, new in renames.items():
            text = text.replace(old, new)
        target = path.with_name(renames.get(path.name, path.name))
        if target != path:
            path.unlink()
        target.write_text(text, encoding="utf-8", newline="\n")

    exception_py = package_dir / "elements" / "exception.py"
    source = exception_py.read_text(encoding="utf-8")
    branded, count = re.subn(r'(_GENERIC_UNCAUGHT_EXCEPTION_TEXT: Final = )\((?:\s*"[^"]*")+\s*\)',
                             lambda m: m.group(1) + repr(EXCEPTION_TEXT), source)
    if count != 1:
        raise RuntimeError("Unexpected Streamlit exception module; error text not rebranded")
    exception_py.write_text(branded, encoding="utf-8", newline="\n")
    return sorted(renames.values())


def main() -> None:
    import streamlit
    package_dir = Path(streamlit.__file__).resolve().parent
    filename = brand_static_shell(package_dir / "static")
    print(f"KMA TAP browser shell ready: {filename}", flush=True)
    print("KMA TAP browser messages ready: " + ", ".join(brand_messages(package_dir)), flush=True)


if __name__ == "__main__":
    main()
