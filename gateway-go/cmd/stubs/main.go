// Command stubs runs instant fake backends for gateway benchmarks (workbook 5b).
//
//	stubs -asr :50061 -tts :50062 -nlu :8091
package main

import (
	"flag"
	"log"
	"net"
	"os"
	"os/signal"
	"syscall"

	"github.com/raikar8/speech-cloud-service/gateway-go/stubs"
)

func main() {
	asr := flag.String("asr", ":50061", "ASR gRPC address")
	tts := flag.String("tts", ":50062", "TTS gRPC address")
	nlu := flag.String("nlu", ":8091", "NLU HTTP address")
	flag.Parse()
	listen := func(a string) net.Listener {
		l, err := net.Listen("tcp", a)
		if err != nil {
			log.Fatal(err)
		}
		return l
	}
	stop := stubs.Start(listen(*asr), listen(*tts), listen(*nlu))
	log.Printf("stubs: asr %s tts %s nlu %s", *asr, *tts, *nlu)
	sig := make(chan os.Signal, 1)
	signal.Notify(sig, syscall.SIGTERM, syscall.SIGINT)
	<-sig
	stop()
}
