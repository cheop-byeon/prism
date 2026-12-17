# Builds docs-site/ (MkDocs Material) into static HTML, then serves it
# with a plain nginx. Used by docker-compose.prism.yaml's prism_docs
# service; reached through docker/nginx/prism/locations.conf's /help/
# location, which strips the /help/ prefix before proxying here -- this
# container's docroot has no idea it's served from a subpath, same reason
# MkDocs's own generated links are relative rather than root-absolute.
FROM python:3.13-slim AS build
WORKDIR /site
COPY docs-site/ .
RUN pip install --no-cache-dir mkdocs-material==9.* \
 && mkdocs build --strict

FROM nginx:1.31.11@sha256:cacb487b866d9ff19a3c0080eff3cd5279eb9fdf7cb87a8d7b2a48670c558d05
COPY docs-site/nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /site/site /usr/share/nginx/html
