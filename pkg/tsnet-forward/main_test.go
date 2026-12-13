package main

import (
	"bufio"
	"bytes"
	"context"
	"crypto/x509"
	"encoding/binary"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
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

func TestHTTPSOriginListSet(t *testing.T) {
	var l httpsOriginList
	for v, want := range map[string]httpsOrigin{
		"28080=api.example.test@100.64.0.10:443": {
			listen: netip.MustParseAddrPort("127.0.0.1:28080"), serverName: "api.example.test", via: "100.64.0.10:443",
		},
		"[::1]:28080=api.example.test@relay:443": {
			listen: netip.MustParseAddrPort("[::1]:28080"), serverName: "api.example.test", via: "relay:443",
		},
	} {
		l.items = nil
		if err := l.Set(v); err != nil {
			t.Fatalf("%q: %v", v, err)
		}
		if l.items[0] != want {
			t.Errorf("%q: got %+v, want %+v", v, l.items[0], want)
		}
	}
	for _, bad := range []string{
		"28080=api.example.test",             // no tailnet target
		"28080=@100.64.0.10:443",             // no server name
		"28080=api.example.test:443@h:443",   // server name with a port
		"28080=api_example@h:443",            // not a host name
		"28080=api.example.test@100.64.0.10", // target without a port
		"192.168.1.5:28080=api.example.test@h:443",
		"0=api.example.test@h:443",
	} {
		if err := l.Set(bad); err == nil {
			t.Errorf("%q accepted", bad)
		}
	}
}

func TestAllowFromValidation(t *testing.T) {
	c := config{dir: "d", hostname: "h", authKeyFile: "k", allowFrom: allowFromList{}}
	if err := c.exposeTCP.Set("443=192.0.2.1:443"); err != nil {
		t.Fatal(err)
	}
	for _, v := range []string{"443=100.64.0.9", "443=fd7a:115c:a1e0::9"} {
		if err := c.allowFrom.Set(v); err != nil {
			t.Fatalf("%q: %v", v, err)
		}
	}
	if err := c.validate(); err != nil {
		t.Fatalf("allow-from on an exposed port: %v", err)
	}
	if got := c.allowFrom[443]; len(got) != 2 {
		t.Fatalf("allow-from 443: %v", got)
	}
	for _, bad := range []string{"443", "x=100.64.0.9", "0=100.64.0.9", "443=relay"} {
		if err := c.allowFrom.Set(bad); err == nil {
			t.Errorf("%q accepted", bad)
		}
	}
	if err := c.allowFrom.Set("8443=100.64.0.9"); err != nil {
		t.Fatal(err)
	}
	if err := c.validate(); err == nil {
		t.Fatal("allow-from on a port that is not exposed accepted")
	}
}

// acceptOne reports whether ln hands over a connection from a client that
// dials it, or closes the client instead.
func acceptOne(t *testing.T, ln net.Listener) bool {
	t.Helper()
	accepted := make(chan net.Conn, 1)
	go func() {
		c, err := ln.Accept()
		if err == nil {
			accepted <- c
		}
	}()
	client, err := net.Dial("tcp", ln.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	defer client.Close()
	_ = client.SetReadDeadline(time.Now().Add(testTimeout))
	select {
	case c := <-accepted:
		c.Close()
		return true
	case <-time.After(500 * time.Millisecond):
	}
	// Refused: the listener closed the client's connection.
	if _, err := client.Read(make([]byte, 1)); err == nil {
		t.Fatal("refused connection still open")
	}
	return false
}

func TestSourceFilter(t *testing.T) {
	for allowed, want := range map[string]bool{"127.0.0.1": true, "127.0.0.2": false} {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		f := sourceFilter{Listener: ln, allowed: []netip.Addr{netip.MustParseAddr(allowed)}}
		if got := acceptOne(t, f); got != want {
			t.Errorf("allowed %s: accepted %v, want %v", allowed, got, want)
		}
		ln.Close()
	}
}

func TestOwnerFilter(t *testing.T) {
	for name, tc := range map[string]struct {
		owner func(peer, local netip.AddrPort) (uint32, error)
		want  bool
	}{
		"same account":    {func(netip.AddrPort, netip.AddrPort) (uint32, error) { return 1000, nil }, true},
		"another account": {func(netip.AddrPort, netip.AddrPort) (uint32, error) { return 1001, nil }, false},
		"unknown owner":   {func(netip.AddrPort, netip.AddrPort) (uint32, error) { return 0, errors.New("no socket") }, false},
	} {
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		if got := acceptOne(t, ownerFilter{Listener: ln, uid: 1000, owner: tc.owner}); got != tc.want {
			t.Errorf("%s: accepted %v, want %v", name, got, tc.want)
		}
		ln.Close()
	}
}

// The real lookup finds the owner of the connecting socket: this process.
func TestProcNetOwner(t *testing.T) {
	for _, loopback := range []string{"127.0.0.1", "::1"} {
		ln, err := net.Listen("tcp", net.JoinHostPort(loopback, "0"))
		if err != nil {
			t.Logf("%s: %v; skipped", loopback, err)
			continue
		}
		client, err := net.Dial("tcp", ln.Addr().String())
		if err != nil {
			t.Fatal(err)
		}
		server, err := ln.Accept()
		if err != nil {
			t.Fatal(err)
		}
		uid, err := connOwner(server, procNetOwner)
		if err != nil {
			t.Fatalf("%s: %v", loopback, err)
		}
		if uid != uint32(os.Getuid()) {
			t.Errorf("%s: owner %d, want %d", loopback, uid, os.Getuid())
		}
		client.Close()
		server.Close()
		ln.Close()
	}
}

func TestFindSocketOwner(t *testing.T) {
	if binary.NativeEndian.Uint16([]byte{1, 0}) != 1 {
		t.Skip("the table below is in little-endian host order")
	}
	peer, local := netip.MustParseAddrPort("127.0.0.1:40000"), netip.MustParseAddrPort("127.0.0.1:8080")
	if got := procAddr(peer); got != "0100007F:9C40" {
		t.Fatalf("procAddr: %s", got)
	}
	if got := procAddr(netip.MustParseAddrPort("[::1]:8080")); got != "00000000000000000000000001000000:1F90" {
		t.Fatalf("procAddr v6: %s", got)
	}
	const header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
	timeWait := "   1: 0100007F:9C40 0100007F:1F90 06 00000000:00000000 03:00001234 00000000     0        0 0 3 0000000000000000\n"
	established := "   2: 0100007F:9C40 0100007F:1F90 01 00000000:00000000 00:00000000 00000000  1000        0 12345 1 0000000000000000 20 4 30 10 -1\n"
	other := "   3: 0100007F:9C41 0100007F:1F90 01 00000000:00000000 00:00000000 00000000  1001        0 12346 1 0000000000000000 20 4 30 10 -1\n"
	uid, err := findSocketOwner(strings.NewReader(header+timeWait+other+established), peer, local)
	if err != nil || uid != 1000 {
		t.Fatalf("got %d, %v", uid, err)
	}
	// A socket in TIME_WAIT has no owner; it does not count.
	if _, err := findSocketOwner(strings.NewReader(header+timeWait+other), peer, local); err == nil {
		t.Fatal("TIME_WAIT socket or another connection taken as the peer")
	}
}

// startHTTPSOrigin serves an HTTPS origin for serverName on a loopback port,
// admitting this process only, and returns its base URL.
func startHTTPSOrigin(t *testing.T, upstream *httptest.Server, serverName string) string {
	t.Helper()
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	roots := x509.NewCertPool()
	roots.AddCert(upstream.Certificate())
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { ln.Close() })
	owned := ownerFilter{Listener: ln, uid: uint32(os.Getuid()), owner: procNetOwner}
	handler := newHTTPSOrigin(netDialer{}, serverName, upstream.Listener.Addr().String(), roots)
	go func() { _ = serveHTTPSOrigin(ctx, owned, handler) }()
	return "http://" + ln.Addr().String()
}

func TestHTTPSOriginRewritesToServerName(t *testing.T) {
	type seen struct{ host, serverName, path, query, forwardedFor, key string }
	got := make(chan seen, 1)
	upstream := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got <- seen{r.Host, r.TLS.ServerName, r.URL.Path, r.URL.RawQuery, r.Header.Get("X-Forwarded-For"), r.Header.Get("X-Api-Key")}
		_, _ = io.WriteString(w, "ok")
	}))
	upstream.EnableHTTP2 = true
	upstream.StartTLS()
	defer upstream.Close()
	// httptest's certificate is issued for example.com.
	base := startHTTPSOrigin(t, upstream, "example.com")

	req, err := http.NewRequest(http.MethodPost, base+"/anthropic/v1/messages?beta=true", strings.NewReader("{}"))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("X-Forwarded-For", "192.0.2.7")
	req.Header.Set("X-Api-Key", "placeholder")
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	body, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if resp.StatusCode != http.StatusOK || string(body) != "ok" {
		t.Fatalf("status %d, body %q", resp.StatusCode, body)
	}
	want := seen{"example.com", "example.com", "/anthropic/v1/messages", "beta=true", "", "placeholder"}
	if s := <-got; s != want {
		t.Fatalf("upstream saw %+v, want %+v", s, want)
	}
}

// Server-sent events reach the client as the upstream writes them.
func TestHTTPSOriginStreams(t *testing.T) {
	release := make(chan struct{})
	upstream := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		_, _ = io.WriteString(w, "data: one\n\n")
		w.(http.Flusher).Flush()
		<-release
		_, _ = io.WriteString(w, "data: two\n\n")
	}))
	upstream.EnableHTTP2 = true
	upstream.StartTLS()
	defer upstream.Close()
	base := startHTTPSOrigin(t, upstream, "example.com")

	resp, err := http.Get(base + "/events")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	lines := make(chan string)
	go func() {
		r := bufio.NewReader(resp.Body)
		for {
			line, err := r.ReadString('\n')
			if err != nil {
				close(lines)
				return
			}
			lines <- line
		}
	}()
	select {
	case line := <-lines:
		if line != "data: one\n" {
			t.Fatalf("first line %q", line)
		}
	case <-time.After(testTimeout):
		t.Fatal("first event held back until the upstream finished")
	}
	close(release)
	var rest []string
	for line := range lines {
		rest = append(rest, line)
	}
	if strings.Join(rest, "") != "\ndata: two\n\n" {
		t.Fatalf("rest %q", rest)
	}
}

func TestHTTPSOriginVerifiesServerName(t *testing.T) {
	upstream := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Error("request reached an upstream whose certificate does not match")
	}))
	defer upstream.Close()
	base := startHTTPSOrigin(t, upstream, "other.example")
	resp, err := http.Get(base + "/v1/models")
	if err != nil {
		t.Fatal(err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusBadGateway {
		t.Fatalf("status %d, want %d", resp.StatusCode, http.StatusBadGateway)
	}
}
