package main

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"net"
	"net/netip"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"tailscale.com/net/tsaddr"
)

// netDialer stands in for the tailnet with the host network stack.
type netDialer struct{}

func (netDialer) Dial(ctx context.Context, network, address string) (net.Conn, error) {
	var d net.Dialer
	return d.DialContext(ctx, network, address)
}

const testTimeout = 5 * time.Second

func TestForwardListSet(t *testing.T) {
	out := forwardList{allowAddr: true}
	for v, want := range map[string]string{
		"22122=100.77.137.55:22":          "127.0.0.1:22122",
		"127.0.0.3:61000=100.1.2.3:61000": "127.0.0.3:61000",
		"[::1]:22122=nexus-dev:22":        "[::1]:22122",
	} {
		out.items = nil
		if err := out.Set(v); err != nil {
			t.Fatalf("%q: %v", v, err)
		}
		if got := out.items[0].listen.String(); got != want {
			t.Errorf("%q: listen %s, want %s", v, got, want)
		}
	}
	for _, bad := range []string{"22122", "0=h:1", "70000=h:1", "x=h:1", "1=h", "192.168.1.5:22=h:1", "0.0.0.0:22=h:1"} {
		if err := out.Set(bad); err == nil {
			t.Errorf("outbound %q accepted", bad)
		}
	}
	expose := forwardList{}
	if err := expose.Set("22=127.0.0.1:22"); err != nil {
		t.Fatal(err)
	}
	if err := expose.Set("127.0.0.1:22=127.0.0.1:22"); err == nil {
		t.Error("expose with a listen address accepted")
	}
}

func TestReadAuthKey(t *testing.T) {
	dir := t.TempDir()
	c := config{dir: dir, authKeyFile: filepath.Join(dir, "key")}
	if _, err := readAuthKey(c); err == nil || !strings.Contains(err.Error(), "no identity") {
		t.Fatalf("no key, no state: got %v", err)
	}
	if err := os.WriteFile(c.authKeyFile, []byte("tskey-auth-a-b\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	if k, err := readAuthKey(c); err != nil || k != "tskey-auth-a-b" {
		t.Fatalf("key file: got %q, %v", k, err)
	}
	if err := os.Remove(c.authKeyFile); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, stateFileName), []byte("{}"), 0o600); err != nil {
		t.Fatal(err)
	}
	if k, err := readAuthKey(c); err != nil || k != "" {
		t.Fatalf("enrolled: got %q, %v", k, err)
	}
}

func TestTCPForwardHalfClose(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	// The target replies with what it read, after the client's EOF.
	target, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer target.Close()
	go func() {
		c, err := target.Accept()
		if err != nil {
			return
		}
		defer c.Close()
		b, _ := io.ReadAll(c)
		_, _ = c.Write(append([]byte("echo:"), b...))
	}()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	go func() { _ = serveTCP(ctx, netDialer{}, ln, target.Addr().String()) }()

	c, err := net.Dial("tcp", ln.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	_ = c.SetDeadline(time.Now().Add(testTimeout))
	if _, err := c.Write([]byte("ping")); err != nil {
		t.Fatal(err)
	}
	if err := c.(*net.TCPConn).CloseWrite(); err != nil {
		t.Fatal(err)
	}
	got, err := io.ReadAll(c)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != "echo:ping" {
		t.Fatalf("got %q", got)
	}
}

func udpEcho(t *testing.T) *net.UDPConn {
	t.Helper()
	pc, err := net.ListenUDP("udp", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	go func() {
		buf := make([]byte, maxUDPDatagram)
		for {
			n, from, err := pc.ReadFromUDP(buf)
			if err != nil {
				return
			}
			_, _ = pc.WriteToUDP(buf[:n], from)
		}
	}()
	return pc
}

func roundTrip(t *testing.T, c net.Conn, msg []byte) {
	t.Helper()
	_ = c.SetDeadline(time.Now().Add(testTimeout))
	if _, err := c.Write(msg); err != nil {
		t.Fatal(err)
	}
	buf := make([]byte, maxUDPDatagram)
	n, err := c.Read(buf)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(buf[:n], msg) {
		t.Fatalf("got %d bytes, want %d", n, len(msg))
	}
}

func TestUDPForwardKeepsClientsApartAndSurvivesIdle(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	target := udpEcho(t)
	defer target.Close()
	pc, err := net.ListenUDP("udp", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer pc.Close()
	const idle = 200 * time.Millisecond
	go func() { _ = serveUDP(ctx, netDialer{}, pc, target.LocalAddr().String(), idle) }()

	a, err := net.Dial("udp", pc.LocalAddr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer a.Close()
	b, err := net.Dial("udp", pc.LocalAddr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer b.Close()
	roundTrip(t, a, []byte("from a"))
	roundTrip(t, b, []byte("from b"))
	roundTrip(t, a, bytes.Repeat([]byte{7}, 1400))
	// After the association expires, a new datagram opens a new one.
	time.Sleep(3 * idle)
	roundTrip(t, a, []byte("after idle"))
}

// A target that stays silent while the client keeps sending must still be
// able to reply: client-to-target traffic alone keeps the association.
func TestUDPForwardOneWayTrafficKeepsAssociation(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	target, err := net.ListenUDP("udp", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer target.Close()
	pc, err := net.ListenUDP("udp", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer pc.Close()
	const idle = 200 * time.Millisecond
	go func() { _ = serveUDP(ctx, netDialer{}, pc, target.LocalAddr().String(), idle) }()

	c, err := net.Dial("udp", pc.LocalAddr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer c.Close()
	var relay *net.UDPAddr
	buf := make([]byte, maxUDPDatagram)
	for end := time.Now().Add(3 * idle); time.Now().Before(end); time.Sleep(idle / 4) {
		if _, err := c.Write([]byte("keepalive")); err != nil {
			t.Fatal(err)
		}
		_ = target.SetReadDeadline(time.Now().Add(testTimeout))
		_, from, err := target.ReadFromUDP(buf)
		if err != nil {
			t.Fatal(err)
		}
		if relay == nil {
			relay = from
		} else if from.String() != relay.String() {
			t.Fatalf("association replaced: %v then %v", relay, from)
		}
	}
	if _, err := target.WriteToUDP([]byte("late"), relay); err != nil {
		t.Fatal(err)
	}
	_ = c.SetReadDeadline(time.Now().Add(testTimeout))
	n, err := c.Read(buf)
	if err != nil {
		t.Fatal(err)
	}
	if string(buf[:n]) != "late" {
		t.Fatalf("got %q", buf[:n])
	}
}

func TestExitTCPHandler(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	self := []netip.Addr{netip.MustParseAddr("100.64.0.9"), netip.MustParseAddr("fd7a:115c:a1e0::9")}
	h := exitTCPHandler(ctx, netDialer{}, self)
	for _, ip := range self {
		if handler, intercept := h(netip.MustParseAddrPort("100.64.0.1:40000"), netip.AddrPortFrom(ip, 80)); intercept || handler != nil {
			t.Fatalf("flow to the node itself (%v) must be left to listeners", ip)
		}
	}

	// A flow to any other address is relayed there.
	target, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer target.Close()
	go func() {
		c, err := target.Accept()
		if err != nil {
			return
		}
		defer c.Close()
		b, _ := io.ReadAll(c)
		_, _ = c.Write(append([]byte("exit:"), b...))
	}()
	handler, intercept := h(netip.MustParseAddrPort("100.64.0.1:40000"), netip.MustParseAddrPort(target.Addr().String()))
	if !intercept || handler == nil {
		t.Fatal("foreign destination not handled")
	}
	// The relayed side is a real TCP connection, as netstack hands over.
	front, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer front.Close()
	go func() {
		c, err := front.Accept()
		if err != nil {
			return
		}
		handler(c)
	}()
	client, err := net.Dial("tcp", front.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	_ = client.SetDeadline(time.Now().Add(testTimeout))
	if _, err := client.Write([]byte("ping")); err != nil {
		t.Fatal(err)
	}
	if err := client.(*net.TCPConn).CloseWrite(); err != nil {
		t.Fatal(err)
	}
	got, err := io.ReadAll(client)
	if err != nil {
		t.Fatal(err)
	}
	if string(got) != "exit:ping" {
		t.Fatalf("got %q", got)
	}
}

func TestPrefixListSet(t *testing.T) {
	var p prefixList
	for _, v := range []string{"10.4.0.0/15", "10.224.1.100/32", "fd00::/8"} {
		if err := p.Set(v); err != nil {
			t.Fatalf("%s: %v", v, err)
		}
	}
	if len(p) != 3 || p[0] != netip.MustParsePrefix("10.4.0.0/15") {
		t.Fatalf("got %v", p)
	}
	for _, v := range []string{"10.4.0.1/15", "0.0.0.0/0", "::/0", "10.4.0.0", "nonsense"} {
		if err := p.Set(v); err == nil {
			t.Fatalf("%s accepted", v)
		}
	}
}

func TestAdvertisedRoutes(t *testing.T) {
	subnets := []netip.Prefix{netip.MustParsePrefix("10.4.0.0/15")}
	if got := advertisedRoutes(false, nil); len(got) != 0 {
		t.Fatalf("nothing to offer, got %v", got)
	}
	if got := advertisedRoutes(false, subnets); len(got) != 1 || got[0] != subnets[0] {
		t.Fatalf("subnets only, got %v", got)
	}
	got := advertisedRoutes(true, subnets)
	want := append(tsaddr.ExitRoutes(), subnets...)
	if fmt.Sprint(got) != fmt.Sprint(want) {
		t.Fatalf("got %v, want %v", got, want)
	}
}

// The patched Tailscale reads the knob that the flag sets.
func TestExitNodePrivateRangesKnobIsPatchedIn(t *testing.T) {
	src, err := os.ReadFile(filepath.Join("vendor", "tailscale.com", "ipn", "ipnlocal", "local.go"))
	if err != nil {
		t.Skipf("no vendored Tailscale here: %v", err)
	}
	if !strings.Contains(string(src), `envknob.RegisterBool("`+exitNodePrivateRangesKnob+`")`) {
		t.Fatal("exit-node-private-ranges.patch is not applied to the vendored Tailscale")
	}
}

func TestExitUDPHandler(t *testing.T) {
	self := []netip.Addr{netip.MustParseAddr("100.64.0.9"), netip.MustParseAddr("fd7a:115c:a1e0::9")}
	const idle = 200 * time.Millisecond
	h := exitUDPHandler(netDialer{}, self, idle)
	for _, ip := range self {
		if handler, intercept := h(netip.MustParseAddrPort("100.64.0.1:40000"), netip.AddrPortFrom(ip, 53)); intercept || handler != nil {
			t.Fatalf("flow to the node itself (%v) must be left to listeners", ip)
		}
	}

	// The target echoes with a prefix.
	target, err := net.ListenUDP("udp", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer target.Close()
	go func() {
		buf := make([]byte, maxUDPDatagram)
		for {
			n, from, err := target.ReadFrom(buf)
			if err != nil {
				return
			}
			_, _ = target.WriteTo(append([]byte("exit:"), buf[:n]...), from)
		}
	}()
	handler, intercept := h(netip.MustParseAddrPort("100.64.0.1:40000"), target.LocalAddr().(*net.UDPAddr).AddrPort())
	if !intercept || handler == nil {
		t.Fatal("foreign destination not handled")
	}

	// netstack hands over a UDP flow connected to the client; a connected
	// host socket stands in for it.
	client, err := net.ListenUDP("udp", &net.UDPAddr{IP: net.IPv4(127, 0, 0, 1)})
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	flow, err := net.DialUDP("udp", nil, client.LocalAddr().(*net.UDPAddr))
	if err != nil {
		t.Fatal(err)
	}
	done := make(chan struct{})
	go func() { handler(flow); close(done) }()

	_ = client.SetDeadline(time.Now().Add(testTimeout))
	buf := make([]byte, maxUDPDatagram)
	for _, msg := range []string{"one", "two"} {
		if _, err := client.WriteTo([]byte(msg), flow.LocalAddr()); err != nil {
			t.Fatal(err)
		}
		n, _, err := client.ReadFrom(buf)
		if err != nil {
			t.Fatal(err)
		}
		if got := string(buf[:n]); got != "exit:"+msg {
			t.Fatalf("got %q", got)
		}
	}

	// An idle flow ends and releases its sockets.
	select {
	case <-done:
	case <-time.After(testTimeout):
		t.Fatal("idle flow not closed")
	}
}
