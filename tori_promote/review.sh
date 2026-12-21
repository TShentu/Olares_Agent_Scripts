#!/bin/bash
set -eu
export HOME="${HERMES_HOME:-/opt/data}"
exec /opt/hermes/.venv/bin/python -B "$HOME/workspace/Olares_Agent_Scripts/tori_promote/skill_review.py"
