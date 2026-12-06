# Go version of the voice gateway (workbook 5b). Same car protocol as vcl/gateway.py.
PROTO := ../proto/voice.proto
PKG   := github.com/raikar8/speech-cloud-service/gateway-go/voicepb

gen:  ## regenerate voicepb from ../proto/voice.proto (needs protoc, protoc-gen-go, protoc-gen-go-grpc)
	mkdir -p voicepb && protoc -I ../proto --go_out=voicepb --go_opt=paths=source_relative --go_opt=Mvoice.proto=$(PKG) \
	  --go-grpc_out=voicepb --go-grpc_opt=paths=source_relative --go-grpc_opt=Mvoice.proto=$(PKG) voice.proto

build:
	CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o bin/gateway . && \
	CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o bin/stubs ./cmd/stubs

test:
	go vet ./... && go test -race ./...
