# Multi-stage build: compile in the Go image, ship one static binary on distroless.
# Build from the repo root:  docker build -f gateway-go/Dockerfile -t speech-gateway-go:dev .
FROM golang:1.24 AS build
WORKDIR /src
COPY gateway-go/go.mod gateway-go/go.sum ./
RUN go mod download
COPY gateway-go/ ./
RUN CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/gateway . \
 && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/stubs ./cmd/stubs

FROM gcr.io/distroless/static-debian12:nonroot
COPY --from=build /out/gateway /out/stubs /
USER 65532
EXPOSE 8080
ENTRYPOINT ["/gateway"]
