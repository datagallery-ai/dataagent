# Documentation source

This directory in the [DataAgent repository on GitCode](https://gitcode.com/datagallery/dataagent) is the source for the [DataGallery online documentation](https://datagallery.cn/docs). MkDocs Material provides a local preview. For release artifacts and their source versions, see [package deployment](en/getting-started/3.4-deploy-packages.md#get-artifacts).

- Site home in [English](index.md) and [Chinese](zh/home.md)
- Use and integration in [English](en/getting-started/1.2-docs-guide.md) and [Chinese](zh/getting-started/1.2-docs-guide.md)
- Developer guides in [English](en/development/1.1-developer-guide.md) and [Chinese](zh/development/1.1-developer-guide.md)
- [Community](en/development/3.1-community.md) and [社区](zh/development/3.1-community.md)

Keep request fields, responses, and examples together in the [Python SDK](en/reference/1.2-python-sdk.md), [HTTP and AG-UI](en/reference/1.3-http-ag-ui.md), and [A2A](en/reference/1.4-a2a-integration.md) guides and their Chinese counterparts. Link directly to the relevant section from other pages. Keep compatibility redirects out of the navigation and search results.

## Documentation scope

The English and Chinese trees use the same five flat chapter directories: `getting-started/`, `data-analysis/`, `administration/`, `reference/`, and `development/`. Navigation pages use `group.article-name.md` in both languages. Group and article numbering restart in each chapter, so `getting-started/2.1-product-overview.md` starts the second group in Getting Started. Unnumbered files provide repository entry points and compatibility with earlier documentation.

Maintain navigation hierarchy, ordering, and section landing pages in this repository's [mkdocs.yml](../mkdocs.yml). Its `extra.navigation_labels` supplies localized navigation labels, while page headings provide the default translated page titles. The website reads this configuration with the document source and renders the sidebar, so navigation changes are maintained together with the documents.

Sidebar groups at every depth support folding. `extra.navigation.default_expanded_depth` controls their initial expansion; `1` opens the first level. The website keeps manual choices across pages and always reveals the current page's ancestors. Preview checks should also confirm group landing-page links still navigate.

## Maintenance rules

- Quick start owns the shortest path to a first reply. Scenarios own complete business tasks. Configuration guides own installing and using existing Skills, MCP services, and plugins; they must include a minimum configuration, evidence of success, and troubleshooting. Custom extension authoring belongs in `reference/`. Runtime implementation and verification belong in `development/`. Integration guides cover the public request and response fields, constraints, defaults, and errors for each interface.
- Keep the old page and section targets when splitting or consolidating published content. Link readers to the section that now owns the explanation.

- Product and Python technical guides share this documentation tree; link to the relevant guide rather than duplicating it.
- When adding or changing an external-facing page, update its counterpart in the other language, including examples and referenced section anchors.
- Document behavior that readers can use in the current checkout. Consult Git tags and history for earlier versions.
- Pages under `extra.chapter_directories` publish as `<language>/<chapter>/<lowercase-name>` with the numeric filename prefix removed. For example, `en/reference/2.5-Hooks.md` publishes at `en/reference/hooks`. Keep former addresses in `extra.published_page_paths` for redirects. Both builders check the generated routes against `legacy-page-paths.txt`, the frozen inventory of articles published before chapter routing. Adding an article requires no entry in either the inventory or the redirect table. The Docs PR workflow also compares the proposed build with the target branch. Website auto-deploy checks the new output against the currently served pages before replacing them.
- Example credentials must use placeholder values such as `replace-with-your-key`.
- Do not retain source-sensitive narrative.
- After doc changes, run `npm run docs:build` and `npm run smoke:docs`.

## Local preview

See [local preview](en/development/1.2-development-setup.md#preview-docs) for the MkDocs environment and commands.
