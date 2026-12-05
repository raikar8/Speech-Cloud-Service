# One image, four services (selected by command). Fine for a lab; in
# production each service gets its own image and release cadence.
FROM python:3.12-slim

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
CMD ["python", "-m", "vcl.gateway"]
