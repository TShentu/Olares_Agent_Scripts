#!/bin/bash
set -eu
export HOME="${HERMES_HOME:-/opt/data}"
export PYTHONPATH=/opt/hermes
exec /opt/hermes/.venv/bin/python "$HOME/workspace/Olares_Agent_Scripts/tori_promote/tori.py" beat
