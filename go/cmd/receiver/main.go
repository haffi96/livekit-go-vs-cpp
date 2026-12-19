// Subscribes to every track and logs each RTP packet as it arrives.
//
// There is no jitter buffer, decoder or playout here on purpose: both publishers are judged on
// when their packets reach the far side of the SFU, not on how one client renders them.
// report.py turns the packet log into frames.
package main

import (
	"bufio"
	"encoding/hex"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"sync"
	"syscall"
	"time"

	"github.com/livekit/protocol/livekit"
	lksdk "github.com/livekit/server-sdk-go/v2"
	"github.com/pion/webrtc/v4"
)

func main() {
	url := flag.String("url", "", "LiveKit URL")
	key := flag.String("api-key", "", "API key")
	secret := flag.String("api-secret", "", "API secret")
	room := flag.String("room", "", "room name")
	out := flag.String("out", "/results/packets.csv", "packet log")
	flag.Parse()

	file, err := os.Create(*out)
	if err != nil {
		log.Fatal(err)
	}
	w := bufio.NewWriterSize(file, 1<<20)
	fmt.Fprintln(w, "publisher,camera,arrival_us,seq,timestamp,marker,bytes,head,tail")
	var mu sync.Mutex

	r, err := lksdk.ConnectToRoom(*url, lksdk.ConnectInfo{
		APIKey:              *key,
		APISecret:           *secret,
		RoomName:            *room,
		ParticipantIdentity: "receiver",
	}, &lksdk.RoomCallback{ParticipantCallback: lksdk.ParticipantCallback{
		OnTrackSubscribed: func(track *webrtc.TrackRemote, pub *lksdk.RemoteTrackPublication, rp *lksdk.RemoteParticipant) {
			log.Printf("subscribed %s/%s %s", rp.Identity(), pub.Name(), track.Codec().MimeType)
			for {
				packet, _, err := track.ReadRTP()
				if err != nil {
					return
				}
				now := time.Now().UnixMicro()
				payload := packet.Payload
				if len(payload) == 0 { // padding
					continue
				}
				marker := 0
				if packet.Marker {
					marker = 1
				}
				mu.Lock()
				fmt.Fprintf(w, "%s,%s,%d,%d,%d,%d,%d,%s,%s\n", rp.Identity(), pub.Name(), now,
					packet.SequenceNumber, packet.Timestamp, marker, len(payload),
					hex.EncodeToString(payload[:min(3, len(payload))]),
					hex.EncodeToString(payload[max(0, len(payload)-24):]))
				mu.Unlock()
			}
		},
	}}, // Without this capability the SFU strips the trailer that carries frame id + capture time.
		lksdk.WithCapabilities(livekit.ClientInfo_CAP_PACKET_TRAILER))
	if err != nil {
		log.Fatal(err)
	}

	stop := make(chan os.Signal, 1)
	signal.Notify(stop, syscall.SIGINT, syscall.SIGTERM)
	<-stop
	r.Disconnect()
	mu.Lock()
	defer mu.Unlock()
	if err := w.Flush(); err != nil {
		log.Fatal(err)
	}
}
