# Prism help site

User documentation for Prism, built with [MkDocs](https://www.mkdocs.org) and
the [Material](https://squidfunk.github.io/mkdocs-material/) theme. The pages
are plain Markdown files in `docs/`, and the menu is set in `mkdocs.yml`.
Served at [prism.uiocloud.no/help/](https://prism.uiocloud.no/help/) — see
`Dockerfile` (builds this into static HTML), `docker-compose.prism.yaml`'s
`prism_docs` service, and `docker/nginx/prism/locations.conf`'s `/help/`
location. Named "help" rather than "docs" so it doesn't collide with the
app's own "Documents" nav tab (the RFC/draft reading view).

## Preview while editing

From the repository root:

```bash
uvx --with mkdocs-material mkdocs serve -f docs-site/mkdocs.yml
```

Then open <http://127.0.0.1:8000>. The page reloads when you save a file.

## Build

```bash
uvx --with mkdocs-material mkdocs build --strict -f docs-site/mkdocs.yml
```

`--strict` fails the build on broken links between pages. The site is written
to `docs-site/site/`, which git ignores.

## Writing

- Write for someone using Prism for the first time. Use the exact names they
  see on screen, in **bold**.
- One task per page section, as numbered steps.
- Put screenshots in `docs/images/`.
- Mark anything still to check with `<!-- TODO(...) -->`. These comments don't
  appear on the site.
