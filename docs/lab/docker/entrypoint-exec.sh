#!/bin/sh
# module 6a.6: the fix. `exec` replaces the shell with Python, so Python is
# PID 1, receives SIGTERM, and shuts down gracefully (uvicorn drains).
echo "starting gateway"
exec python -m vcl.gateway
