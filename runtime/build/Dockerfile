FROM python:3.14-slim

ARG FRAPPE_VERSION=v16.62.1

# 1. Install system dependencies and node components
RUN apt-get update && apt-get install -y --no-install-recommends \
    git curl unzip tar build-essential libffi-dev pkg-config cron default-libmysqlclient-dev \
    && curl -fsSL https://deb.nodesource.com/setup_24.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && npm install -g yarn \
    && yarn config set ignore-engines true \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /workspace

COPY runtime/build/export-runtime-assets.py /workspace/scripts/export-runtime-assets.py
COPY runtime/build/patch-sqlite-database.py /workspace/scripts/patch-sqlite-database.py

# 2. Pre-download pure-Python dependencies
RUN mkdir -p /workspace/dependencies
RUN pip download \
    --no-binary=:none: \
    --only-binary=:all: \
    --dest /workspace/dependencies \
    jinja2 werkzeug click markdown itsdangerous
RUN RAPIDFUZZ_BUILD_EXTENSION=0 pip wheel \
    --no-deps \
    --no-binary=rapidfuzz \
    --wheel-dir /workspace/dependencies \
    docopt==0.6.2 \
    num2words==0.5.14 \
    PyQRCode==1.2.1 \
    googlemaps==4.10.0 \
    rapidfuzz==3.14.3

# 3. Clone and clean Frappe Core
RUN git clone --branch ${FRAPPE_VERSION} --depth 1 https://github.com/frappe/frappe.git /workspace/frappe_src \
    && cd /workspace/frappe_src \
    && rm -rf .git .github tests playbooks cypress frappe/tests frappe/commands frappe/coverage frappe/docs \
    && find . -name "node_modules" -type d -prune -exec rm -rf '{}' + \
    && find . -name "*.pyc" -delete \
    && find . -name "__pycache__" -delete \
    && find . -name "*.md" -delete \
    && find . -name "*.json" -path "*/package.json" -delete

# 4. Assemble the flat runtime archive directory
RUN mkdir -p /workspace/archive_root \
    && cp -r /workspace/frappe_src/frappe /workspace/archive_root/ \
    && cp /workspace/dependencies/*.whl /workspace/archive_root/ 2>/dev/null || true \
    && cd /workspace/archive_root \
    && for wheel in *.whl; do unzip -q "$wheel" && rm "$wheel"; done \
    && rm -rf *.dist-info \
    && python /workspace/scripts/patch-sqlite-database.py /workspace/archive_root/frappe/database/sqlite/database.py

# 5. Boot a temporary bench and pre-bake the SQLite DB file
# Create uv wrapper
RUN pip install frappe-bench \
    && mv /usr/local/bin/uv /usr/local/bin/uv.real \
    && echo '#!/bin/bash' > /usr/local/bin/uv \
    && echo 'exec /usr/local/bin/uv.real "$@"' >> /usr/local/bin/uv \
    && chmod +x /usr/local/bin/uv
RUN useradd -ms /bin/bash frappe && chown -R frappe:frappe /workspace
USER frappe
RUN bench init --frappe-branch ${FRAPPE_VERSION} --skip-redis-config-generation  --python python3 test-bench \
    && python /workspace/scripts/patch-sqlite-database.py /workspace/test-bench/apps/frappe/frappe/database/sqlite/database.py \
    && cd test-bench \
    && bench new-site playground.local --db-type sqlite --admin-password admin \
    && bench --site playground.local set-config ignore_csrf 1 \
    && bench --site playground.local execute frappe.db.set_single_value --args "('System Settings', 'login_with_email_link', 0)"
COPY --chown=frappe:frappe runtime/build/build-app-catalog.py /workspace/scripts/build-app-catalog.py
COPY --chown=frappe:frappe runtime/apps/catalog.json /workspace/runtime/apps/catalog.json
RUN python /workspace/scripts/build-app-catalog.py \
    /workspace/runtime/apps/catalog.json \
    /workspace/test-bench \
    /workspace/app_artifacts
USER root
COPY runtime/build/package-core-runtime.py /workspace/scripts/package-core-runtime.py
# 6. Expose entry point compilation commands
CMD cp -r /workspace/test-bench/env/lib/python3.14/site-packages/pypika /workspace/archive_root/ && \
    cp -r /workspace/app_artifacts/apps /output/apps && \
    rm -rf /workspace/assets_export && \
    python /workspace/scripts/export-runtime-assets.py /workspace/test-bench/sites /workspace/assets_export && \
    if [ -f /workspace/assets_export/assets/frappe/studio/.vite/manifest.json ]; then \
        mkdir -p /workspace/archive_root/frappe/public/studio/.vite && \
        cp /workspace/assets_export/assets/frappe/studio/.vite/manifest.json /workspace/archive_root/frappe/public/studio/.vite/manifest.json; \
    fi && \
    python /workspace/scripts/package-core-runtime.py /workspace/archive_root /workspace/assets_export/assets /output/frappe_runtime.tar.gz && \
    find /workspace/test-bench/apps -name "node_modules" -type d -prune -exec rm -rf '{}' + && \
    tar -czhf /output/assets.tar.gz -C /workspace/assets_export assets && \
    cp /workspace/test-bench/sites/playground.local/db/*.db /output/site1.db && \
    if [ -n "${HOST_UID:-}" ] && [ -n "${HOST_GID:-}" ]; then \
        chown -R "${HOST_UID}:${HOST_GID}" /output; \
    fi && \
    echo "🎉 Compilation Complete! Assets copied out of container successfully."
