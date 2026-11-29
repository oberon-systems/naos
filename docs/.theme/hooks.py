"""MkDocs hooks: the README is the home page, links out of docs/ open on GitHub."""

import re
from pathlib import Path

from mkdocs.config.defaults import MkDocsConfig
from mkdocs.structure.files import File, Files
from mkdocs.structure.pages import Page

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
LINK = re.compile(r"\]\((?!https?://|mailto:|#)([^)]+)\)")


def _pointed(markdown: str, base: Path, config: MkDocsConfig) -> str:
    blob = (config.repo_url or "").rstrip("/") + "/blob/main/"

    def link(match: re.Match[str]) -> str:
        path, hash_, anchor = match.group(1).partition("#")
        target = (base / path).resolve()
        if not target.is_relative_to(DOCS):
            return f"]({blob}{target.relative_to(ROOT).as_posix()}{hash_}{anchor})"
        if base == ROOT:
            return f"]({target.relative_to(DOCS).as_posix()}{hash_}{anchor})"
        return match.group(0)

    return LINK.sub(link, markdown)


def on_page_markdown(markdown: str, page: Page, config: MkDocsConfig, files: Files) -> str:
    return _pointed(markdown, (DOCS / page.file.src_path).parent, config)


def on_files(files: Files, config: MkDocsConfig) -> Files:
    readme = _pointed((ROOT / "README.md").read_text(encoding="utf-8"), ROOT, config)
    home = File.generated(config, "index.md", content=f"---\ntitle: Home\n---\n\n{readme}")
    # edit_uri is relative to docs/, and "Edit on GitHub" has to open the README.
    home.edit_uri = "../README.md"
    files.append(home)
    return files
