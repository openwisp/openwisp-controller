#!/bin/bash
# Install host and Python dependencies for the selected CI matrix row.
set -e

if [ "${CI_SYSTEM_DEPS_READY:-0}" != 1 ]; then
    sudo apt update
    sudo apt -qq -y install sqlite3 gdal-bin libproj-dev libgeos-dev \
        libspatialite-dev spatialite-bin libsqlite3-mod-spatialite
    if [ "${CI_SYSTEM_DEPS_ONLY:-0}" != 1 ]; then
        sudo npm install -g prettier
    fi
fi
if [ "${CI_SYSTEM_DEPS_ONLY:-0}" = 1 ]; then
    exit 0
fi
if [ "${CI_SYSTEM_DEPS_READY:-0}" = 1 ]; then
    npm install --global --ignore-scripts --prefix "$HOME/.local" prettier
fi

python -m pip install -U pip wheel setuptools
python -m pip install -U -r requirements-test.txt
python -m pip install -U -e .
python -m pip install "${DJANGO_VERSION:?Set DJANGO_VERSION to a CI matrix value}"
# TODO: remove once openwisp/openwisp-utils#866 is merged into the 1.4 branch.
python -m pip install --force-reinstall --no-deps \
    "openwisp-utils @ https://github.com/dee077/openwisp-utils/archive/refs/heads/issues/865-clear-filters-button.tar.gz"
