// Publishes the cameras through the LiveKit Go SDK (pion), one reader track per camera socket.
//
// See "Publisher settings" in README.md for what this copies. No lksdk.WithPacer.
package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/binary"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"os/signal"
	"strings"
	"sync"
	"syscall"
	"time"

	"github.com/livekit/protocol/livekit"
	protologger "github.com/livekit/protocol/logger"
	lksdk "github.com/livekit/server-sdk-go/v2"
	"github.com/pion/rtcp"
	"github.com/pion/webrtc/v4"
)

// lazySocket dials on the first Read, so the camera only starts sending once the track is
// published and being read. A probe connection is opened and closed up front so an unreachable
// camera fails at startup, and the socket closes with ctx.
type lazySocket struct {
	ctx     context.Context
	cancel  context.CancelFunc
	address string
	tap     *frameTap

	mu     sync.Mutex
	conn   net.Conn
	closed bool
}

func newLazySocket(ctx context.Context, address string, tap *frameTap) (*lazySocket, error) {
	probe, err := net.Dial("tcp", address)
	if err != nil {
		return nil, err
	}
	_ = probe.Close()
	sockCtx, cancel := context.WithCancel(ctx)
	l := &lazySocket{ctx: sockCtx, cancel: cancel, address: address, tap: tap}
	context.AfterFunc(ctx, func() { _ = l.Close() })
	return l, nil
}

func (l *lazySocket) Read(p []byte) (int, error) {
	l.mu.Lock()
	if l.closed {
		l.mu.Unlock()
		return 0, net.ErrClosed
	}
	if l.conn == nil {
		conn, err := (&net.Dialer{}).DialContext(l.ctx, "tcp", l.address)
		if err != nil {
			l.mu.Unlock()
			return 0, err
		}
		l.conn = conn
	}
	conn := l.conn
	l.mu.Unlock()
	n, err := conn.Read(p)
	l.tap.feed(p[:n])
	return n, err
}

// Measurement only: records the frame id of every access unit the SDK reads from the camera
// socket, without touching the bytes it gets.
var (
	seiUUID  = []byte{0x3f, 0xa8, 0x5f, 0x64, 0x57, 0x17, 0x45, 0x62, 0xb3, 0xfc, 0x2c, 0x96, 0x3f, 0x66, 0xaf, 0xa6}
	inputsMu sync.Mutex
	inputs   *bufio.Writer
)

type frameTap struct {
	camera string
	buf    []byte
}

func (t *frameTap) feed(p []byte) {
	t.buf = append(t.buf, p...)
	pos := 0
	for len(t.buf)-pos >= 4 {
		size := int(binary.BigEndian.Uint32(t.buf[pos:]))
		if len(t.buf)-pos-4 < size {
			break
		}
		nal := t.buf[pos+4 : pos+4+size]
		pos += 4 + size
		if len(nal) < 2 || (nal[0]>>1)&0x3f != 39 {
			continue
		}
		at := bytes.Index(nal, seiUUID)
		if at < 0 || at+16+16 > len(nal) {
			continue
		}
		var id uint32
		for _, b := range nal[at+16+12 : at+16+16] {
			id = id<<8 | uint32(^b)
		}
		inputsMu.Lock()
		fmt.Fprintf(inputs, "%s,%d,%d\n", t.camera, id, time.Now().UnixMicro())
		inputsMu.Unlock()
	}
	t.buf = append(t.buf[:0], t.buf[pos:]...)
}

func (l *lazySocket) Close() error {
	l.cancel()
	l.mu.Lock()
	defer l.mu.Unlock()
	l.closed = true
	if l.conn == nil {
		return nil
	}
	return l.conn.Close()
}

var _ io.ReadCloser = (*lazySocket)(nil)

func main() {
	url := flag.String("url", "", "LiveKit URL")
	key := flag.String("api-key", "", "API key")
	secret := flag.String("api-secret", "", "API secret")
	room := flag.String("room", "", "room name")
	cameras := flag.String("cameras", "", "name=host:port,...")
	inputsPath := flag.String("inputs", "/results/inputs_go.csv", "log of the frames read from the cameras")
	flag.Parse()

	file, err := os.Create(*inputsPath)
	if err != nil {
		log.Fatal(err)
	}
	inputs = bufio.NewWriter(file)
	fmt.Fprintln(inputs, "camera,frame_id,read_us")
	defer func() {
		inputsMu.Lock()
		inputs.Flush()
		file.Close()
		inputsMu.Unlock()
	}()

	// LiveKit logs at info, pion at error.
	protologger.InitFromConfig(&protologger.Config{
		Level:           "info",
		ComponentLevels: map[string]string{"pion": "error"},
	}, "livekit-publisher")
	lksdk.SetLogger(protologger.GetLogger())

	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()

	r, err := lksdk.ConnectToRoom(*url, lksdk.ConnectInfo{
		APIKey:              *key,
		APISecret:           *secret,
		RoomName:            *room,
		ParticipantIdentity: "go",
		ParticipantMetadata: `{"type":"h26x_publisher"}`,
	}, &lksdk.RoomCallback{
		OnReconnecting: func() { log.Println("full reconnect to room") },
		OnDisconnected: func() { log.Println("disconnected from room") },
	}, lksdk.WithAutoSubscribe(false), lksdk.WithDisableRegionDiscovery())
	if err != nil {
		log.Fatal(err)
	}
	defer r.Disconnect()

	for _, camera := range strings.Split(*cameras, ",") {
		name, address, _ := strings.Cut(camera, "=")
		go publish(ctx, r, name, address)
	}

	stop := make(chan os.Signal, 1)
	signal.Notify(stop, syscall.SIGINT, syscall.SIGTERM)
	<-stop
}

func publish(ctx context.Context, r *lksdk.Room, name, address string) {
	socket, err := newLazySocket(ctx, address, &frameTap{camera: name})
	if err != nil {
		log.Fatalf("camera %s: %v", name, err)
	}
	track, err := lksdk.NewLocalReaderTrack(socket, webrtc.MimeTypeH265,
		lksdk.ReaderTrackWithOnWriteComplete(func() { log.Printf("track ended %s", name) }),
		lksdk.ReaderTrackWithRTCPHandler(func(packet rtcp.Packet) {
			if _, ok := packet.(*rtcp.PictureLossIndication); ok {
				log.Printf("received PLI %s", name) // logged only: the camera has no keyframe-request input
			}
		}),
		lksdk.ReaderTrackWithPacketTrailer(true),
		lksdk.ReaderTrackWithH265SingleSliceFlush(true),
		lksdk.ReaderTrackWithH26xStreamingFormat(lksdk.H26xStreamingFormatLengthPrefixed),
	)
	if err != nil {
		log.Fatal(err)
	}
	if _, err := r.LocalParticipant.PublishTrack(track, &lksdk.TrackPublicationOptions{
		Name:                name,
		Source:              livekit.TrackSource_CAMERA,
		AttachUserTimestamp: true,
		AttachFrameId:       true,
	}); err != nil {
		log.Fatalf("publish %s: %v", name, err)
	}
	log.Printf("published %s from %s", name, address)
}
