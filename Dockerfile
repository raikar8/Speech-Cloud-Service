# One image, four services (selected by command). Fine for a lab; in
# production each service gets its own image and release cadence.
#
# Layer order matters for build speed: dependencies (change rarely) are
# installed BEFORE the code (changes often) is copied, so a code change
# reuses the cached dependency layer. See workbook module 6a.
ARG BASE=python:3.12-slim
FROM ${BASE}

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MODELS_DIR=/models

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY vcl ./vcl
COPY clients ./clients
COPY loadtest ./loadtest
COPY sizing ./sizing

# Models are NOT baked in: mounted at /models (docker volume / hostPath / Azure Files).
# Trade-off: smaller image and faster builds vs. slower cold start - see docs.
RUN useradd --uid 10001 --create-home app
USER 10001

EXPOSE 8080 8081 50051 50052 9101 9102
# Exec form (JSON array): python is PID 1 and receives SIGTERM directly.
# Shell form (CMD python -m ...) would run under /bin/sh, which does not
# forward signals, so `docker stop` would wait 10 s and then SIGKILL.
CMD ["python", "-m", "vcl.gateway"]
