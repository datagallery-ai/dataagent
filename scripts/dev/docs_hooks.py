"""Preserve published routes and repository source links in MkDocs."""

import re
from html import escape
from pathlib import Path

from markdown.extensions import Extension
from markdown.preprocessors import Preprocessor
from mkdocs.structure.files import File
from mkdocs.utils import get_relative_url

PUBLISHED_PREFIXES = {
    "development/architecture/": "architecture/",
    "development/reference/": "reference/",
}

LEGACY_PREFIXES = {
    "guides/integrate/extensions/": "extensions/",
    "guides/compatibility/": "guides/",
}

LEGACY_PATHS = {
    "guides/integrate/overview.md": "python-guide.md",
    "guides/integrate/sdk.md": "guides/sdk.md",
    "guides/configuration.md": "guides/configuration.md",
    "guides/sessions-and-outputs.md": "guides/sessions-and-outputs.md",
    "guides/troubleshooting.md": "guides/troubleshooting.md",
    **{
        f"reference/{name}.md": f"reference/{name}.md"
        for name in (
            "a2a",
            "cli-and-environment",
            "configuration",
            "events",
            "extension-schema",
            "mcp-configuration",
            "python-api",
        )
    },
}

PUBLISHED_PATHS = {}
for language in ("en", "zh"):
    PUBLISHED_PREFIXES[f"{language}/concepts/"] = f"{language}/"
    PUBLISHED_PATHS[f"{language}/concepts/architecture.md"] = f"{language}/architecture/overview.md"
    for name, published_name in {
        "deploy-mirrors": "mirror-deployment",
        "deploy-packages": "dataagent-package",
        "deploy-source": "source-deployment",
        "inputs": "data-sources",
        "web": "web-workbench",
    }.items():
        PUBLISHED_PATHS[f"{language}/guides/{name}.md"] = f"{language}/guides/{published_name}.md"


_ANCHORED_HEADING = re.compile(
    r'^<a name="(?P<anchor>[\w-]+)"></a>\n\n(?P<heading>#{1,6}[ \t]+[^\n]+)$',
    re.MULTILINE,
)


class _HeadingAnchorPreprocessor(Preprocessor):
    def run(self, lines):
        return _ANCHORED_HEADING.sub(
            lambda match: f"{match['heading']} {{ #{match['anchor']} }}",
            "\n".join(lines),
        ).split("\n")


class _HeadingAnchorExtension(Extension):
    def extendMarkdown(self, md):
        # Run after fenced code is stashed and before raw HTML is extracted.
        md.preprocessors.register(_HeadingAnchorPreprocessor(md), "heading_anchor_ids", 21)


def on_config(config, **kwargs):
    """Preserve explicit heading IDs in MkDocs tables of contents."""
    config["markdown_extensions"].append(_HeadingAnchorExtension())


def mapped_path(source, paths, prefixes):
    if source in paths:
        return paths[source]
    for prefix, replacement in prefixes.items():
        if source.startswith(prefix):
            return replacement + source.removeprefix(prefix)
    return None


def redirect_html(target, language):
    target = escape(target, quote=True)
    title, label = (
        ("Page moved", "Open documentation") if language == "en" else ("文档已移动", "打开文档")
    )
    return f"""<!doctype html>
<html lang="{language}"><meta charset="utf-8">
<title>{title}</title>
<link rel="canonical" href="{target}">
<a id="document-link" href="{target}">{label}</a>
<script>
  const page = new URL(document.getElementById("document-link").href);
  page.search = location.search;
  page.hash = location.hash;
  location.replace(page);
</script></html>
"""


def chapter_path(source, chapters):
    chapter, _, filename = source.partition("/")
    if chapter not in chapters or "/" in filename:
        return source
    slug = re.sub(r"^\d+(?:\.\d+)*-", "", filename).lower()
    return f"{chapter}/{slug}"


def on_files(files, config, **kwargs):
    """Publish chapter URLs and preserve the old website and MkDocs addresses."""

    def output_for(path):
        return File(path, config["docs_dir"], config["site_dir"], config["use_directory_urls"])

    chapters = config["extra"]["chapter_directories"]
    published_paths = config["extra"]["published_page_paths"]
    redirects = {}
    destinations = {}

    # The old locale home showed the documentation guide. Its URL remains an entry point.
    for language in ("en", "zh"):
        if entry := files.get_file_from_path(f"{language}/index.md"):
            files.remove(entry)

    for file in list(files.documentation_pages()):
        language, _, relative = file.src_uri.partition("/")
        if language not in ("en", "zh"):
            continue
        canonical = chapter_path(relative, chapters)
        file.dest_uri = output_for(f"{language}/{canonical}").dest_uri
        if file.dest_uri in destinations:
            raise ValueError(
                f"{file.src_uri} and {destinations[file.dest_uri]} both publish to {file.dest_uri}"
            )
        destinations[file.dest_uri] = file.src_uri

    # Derive targets from the historical filenames too, so reordering a source file
    # within a chapter does not invalidate its redirects.
    for relative, former in published_paths.items():
        for language in ("en", "zh"):
            target = output_for(f"{language}/{chapter_path(relative, chapters)}")
            localized = f"{language}/{former}"
            if target.dest_uri not in destinations:
                raise ValueError(
                    f"Missing destination for /docs/{output_for(localized).url}: /docs/{target.url}"
                )
            previous = (
                former if language == "zh" and former.startswith("development/") else localized
            )
            mkdocs_path = mapped_path(previous, PUBLISHED_PATHS, PUBLISHED_PREFIXES) or previous
            aliases = [localized, mkdocs_path]
            if language == "zh" and (legacy := mapped_path(former, LEGACY_PATHS, LEGACY_PREFIXES)):
                aliases.append(legacy)
            for alias in aliases:
                old = output_for(alias)
                if old.dest_uri == target.dest_uri:
                    continue
                if (
                    old.dest_uri in destinations
                    or redirects.setdefault(old.dest_uri, target.url) != target.url
                ):
                    raise ValueError(f"Conflicting documentation redirect: {alias}")

    # The inventory comes from the old published site, independently of the redirect table.
    inventory = Path(config["docs_dir"]) / "legacy-page-paths.txt"
    missing = []
    for route in inventory.read_text(encoding="utf-8").splitlines():
        for language in ("en", "zh"):
            old = output_for(f"{language}/{route}.md")
            if old.dest_uri not in destinations and old.dest_uri not in redirects:
                missing.append(f"/docs/{old.url}")
    if missing:
        raise ValueError("Missing previously published documentation URLs:\n" + "\n".join(missing))

    for old_uri, target_url in redirects.items():
        old_url = output_for(old_uri).url
        target = get_relative_url(target_url, old_url)
        language = "en" if old_uri.startswith("en/") else "zh"
        files.append(File.generated(config, old_uri, content=redirect_html(target, language)))
    return files


def on_page_markdown(markdown, page, config, **kwargs):
    docs = Path(config["docs_dir"]).resolve()
    root = docs.parent
    source = Path(page.file.abs_src_path)
    source_tree_url = config["extra"]["source_tree_url"].rstrip("/")

    def replace(match):
        target, separator, anchor = match[1].partition("#")
        if not target or ":" in target or target.startswith("/"):
            return match[0]
        destination = (source.parent / target).resolve()
        if destination.is_relative_to(docs) or not destination.is_relative_to(root):
            return match[0]
        url = source_tree_url + "/" + destination.relative_to(root).as_posix()
        return "](" + url + separator + anchor + ")"

    return re.sub(r"\]\(([^)]+)\)", replace, markdown)
