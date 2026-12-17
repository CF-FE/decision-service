#!/bin/sh
# Reuse the isolated application, SQLite ledger, provider and bank fixtures.
set -eu
cd "$(dirname "$0")/.."
exec .venv/bin/python -m pytest -q tests/test_v2_outcome_observations.py \
    tests/test_providers.py tests/test_guard_import.py \
    tests/test_service.py::test_evaluate_recovery_and_feedback_survive_restart
