#!/bin/sh
# Generate Python gRPC code from ../proto into src/devices_mcp/gen.
set -eu
cd "$(dirname "$0")"
uv run python -m grpc_tools.protoc -I ../proto --python_out=src/devices_mcp/gen --pyi_out=src/devices_mcp/gen \
  --grpc_python_out=src/devices_mcp/gen ../proto/bfa/v1/bfa.proto
touch src/devices_mcp/gen/bfa/__init__.py src/devices_mcp/gen/bfa/v1/__init__.py
