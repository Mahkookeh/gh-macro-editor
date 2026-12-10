#!/usr/bin/env python3
"""Builds both versions of the editor from src/:

  gh_macro_editor.py  desktop version (local Python server, full features)
  index.html          web app for GitHub Pages (runs entirely in the browser via sql.js)

Run:  python build.py
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"


def main():
    html = (SRC / "editor.html").read_text(encoding="utf-8")
    server = (SRC / "server.py").read_text(encoding="utf-8")
    web_js = (SRC / "web_backend.js").read_text(encoding="utf-8")
    assert server.count("__HTML__") == 1 and "'''" not in html

    desktop_html = html.replace("__MODE__", "server").replace("<!--__WEB_HEAD__-->", "")
    (ROOT / "gh_macro_editor.py").write_text(server.replace("__HTML__", desktop_html), encoding="utf-8", newline="\n")

    web_head = '<script src="vendor/sql-wasm.js"></script>\n<script>\n' + web_js + "\n</script>"
    web_html = (html.replace("__MODE__", "web").replace("__TOKEN__", "")
                .replace("__IS_WIN__", "false").replace("<!--__WEB_HEAD__-->", web_head))
    (ROOT / "index.html").write_text(web_html, encoding="utf-8", newline="\n")
    print("built gh_macro_editor.py and index.html")


if __name__ == "__main__":
    main()
