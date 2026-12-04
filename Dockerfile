ARG BASE_TAG=latest
FROM sourcepole/qwc-uwsgi-base:alpine-$BASE_TAG

ARG UPDATE_DEPS=false

WORKDIR /srv/qwc_service

COPY pyproject.toml uv.lock ./

RUN \
    apk add --no-cache --update --virtual runtime-deps libpq && \
    apk add --no-cache --update --virtual build-deps libpq-dev gcc musl-dev python3-dev && \
    if [ "${UPDATE_DEPS}" = "true" ]; then \
        uv lock --upgrade; \
    fi && \
    uv sync --frozen && \
    uv cache clean && \
    apk del build-deps

COPY src /srv/qwc_service/
COPY schemas /srv/qwc_service/schemas/

ENV SERVICE_MOUNTPOINT=/qwc_admin

# download JSON schemas of the theme form
ENV JSON_SCHEMAS_PATH=/srv/qwc_service/schemas/
RUN mkdir -p $JSON_SCHEMAS_PATH && uv run /srv/qwc_service/download_json_schemas.py
