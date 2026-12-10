// tsnet-forward runs an unprivileged Tailscale node (tsnet, no TUN device, no
// daemon). It forwards loopback TCP and UDP ports to addresses on the tailnet
// (-tcp, -udp) and exposes chosen ports of the node to the tailnet, relaying
// them to addresses of the host (-expose-tcp, -expose-udp). With -exit-node it
// also offers itself as an exit node, relaying TCP and UDP flows (UDP through
// a patch to tsnet) to any address the host reaches, private and Tailscale
// ranges included with -exit-node-private-ranges (a patch to Tailscale); with
// -advertise-route it relays to the given subnets, which an exit node does
// not carry when they are private. ICMP is not relayed. The node answers
// nothing else.
//
// The node identity persists in -dir. On first start it is created from the
// auth key in -auth-key-file; afterwards the key file is not needed. Without
// either the program exits instead of waiting for an interactive login.
package main

import (
	"context"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/netip"
	"os"
	"os/signal"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"tailscale.com/envknob"
	"tailscale.com/ipn"
	"tailscale.com/net/netns"
	"tailscale.com/net/tsaddr"
	"tailscale.com/tsnet"
	"tailscale.com/types/nettype"
)

// exitNodePrivateRangesKnob is the setting that exit-node-private-ranges.patch
// adds to Tailscale: an exit node then keeps the RFC 1918 ranges and the
// Tailscale ranges (100.64.0.0/10, fd7a:115c:a1e0::/48, which other tailnets
// use too) in its default route instead of stripping them.
const exitNodePrivateRangesKnob = "TS_EXIT_NODE_PRIVATE_RANGES"

// stateFileName is where tsnet's default FileStore keeps the node identity.
const stateFileName = "tailscaled.state"

// udpIdleTimeout ends a UDP association after this long without traffic in
// either direction.
const udpIdleTimeout = 5 * time.Minute

const maxUDPDatagram = 65535

// dialer opens connections; *tsnet.Server dials the tailnet and hostDialer the
// host's network.
type dialer interface {
	Dial(ctx context.Context, network, address string) (net.Conn, error)
}

type hostDialer struct{}

func (hostDialer) Dial(ctx context.Context, network, address string) (net.Conn, error) {
	var d net.Dialer
	return d.DialContext(ctx, network, address)
}

var defaultLoopback = netip.MustParseAddr("127.0.0.1")

// forward maps a listening address to a target HOST:PORT.
type forward struct {
	listen netip.AddrPort
	target string
}

// forwardList parses [ADDR:]PORT=HOST:PORT. ADDR must be a loopback address
// when allowAddr is set, and is not accepted otherwise.
type forwardList struct {
	allowAddr bool
	items     []forward
}

func (f *forwardList) String() string { return fmt.Sprint(f.items) }

func (f *forwardList) Set(v string) error {
	listen, target, ok := strings.Cut(v, "=")
	if !ok {
		return fmt.Errorf("%q: want [ADDR:]PORT=HOST:PORT", v)
	}
	addr, port := defaultLoopback, listen
	if a, p, err := net.SplitHostPort(listen); err == nil {
		if !f.allowAddr {
			return fmt.Errorf("%q: only a port may be given", v)
		}
		parsed, err := netip.ParseAddr(a)
		if err != nil || !parsed.IsLoopback() {
			return fmt.Errorf("%q: listen address must be loopback", v)
		}
		addr, port = parsed, p
	}
	n, err := strconv.ParseUint(port, 10, 16)
	if err != nil || n == 0 {
		return fmt.Errorf("%q: bad listen port", v)
	}
	if _, _, err := net.SplitHostPort(target); err != nil {
		return fmt.Errorf("%q: bad target: %w", v, err)
	}
	f.items = append(f.items, forward{listen: netip.AddrPortFrom(addr, uint16(n)), target: target})
	return nil
}

// prefixList parses repeated CIDR prefixes.
type prefixList []netip.Prefix

func (p *prefixList) String() string { return fmt.Sprint(*p) }

func (p *prefixList) Set(v string) error {
	pfx, err := netip.ParsePrefix(v)
	if err != nil {
		return err
	}
	if pfx != pfx.Masked() {
		return fmt.Errorf("%q: host bits set; want %v", v, pfx.Masked())
	}
	if pfx.Bits() == 0 {
		return fmt.Errorf("%q: use -exit-node for a default route", v)
	}
	*p = append(*p, pfx)
	return nil
}

type config struct {
	dir         string
	hostname    string
	authKeyFile string
	tcp         forwardList
	udp         forwardList
	exposeTCP   forwardList
	exposeUDP   forwardList
	exitNode    bool
	exitPrivate bool
	subnets     prefixList
	verbose     bool
}

func parseFlags() (config, error) {
	c := config{tcp: forwardList{allowAddr: true}, udp: forwardList{allowAddr: true}}
	flag.StringVar(&c.dir, "dir", "", "state directory (required)")
	flag.StringVar(&c.hostname, "hostname", "", "node name in the tailnet (required)")
	flag.StringVar(&c.authKeyFile, "auth-key-file", "", "auth key for the first login (required; may be absent once enrolled)")
	flag.Var(&c.tcp, "tcp", "TCP forward [LOOPBACK:]PORT=TAILNETHOST:PORT (repeatable; default address 127.0.0.1)")
	flag.Var(&c.udp, "udp", "UDP forward [LOOPBACK:]PORT=TAILNETHOST:PORT (repeatable; default address 127.0.0.1)")
	flag.Var(&c.exposeTCP, "expose-tcp", "expose tailnet TCP PORT=HOST:PORT (repeatable)")
	flag.Var(&c.exposeUDP, "expose-udp", "expose tailnet UDP PORT=HOST:PORT (repeatable)")
	flag.BoolVar(&c.exitNode, "exit-node", false, "offer this node as an exit node for TCP and UDP, to any address the host reaches")
	flag.BoolVar(&c.exitPrivate, "exit-node-private-ranges", false, "with -exit-node, carry the IPv4 private ranges (RFC 1918) and the Tailscale ranges of other tailnets too, except the host's own LANs")
	flag.Var(&c.subnets, "advertise-route", "advertise this subnet route and relay TCP and UDP to it (repeatable); exit nodes do not carry private ranges")
	flag.BoolVar(&c.verbose, "verbose", false, "log tsnet backend messages")
	flag.Parse()
	if c.dir == "" || c.hostname == "" || c.authKeyFile == "" {
		return c, errors.New("-dir, -hostname and -auth-key-file are required")
	}
	if c.exitPrivate && !c.exitNode {
		return c, errors.New("-exit-node-private-ranges needs -exit-node")
	}
	if flag.NArg() != 0 {
		return c, fmt.Errorf("unexpected arguments: %v", flag.Args())
	}
	return c, nil
}

// readAuthKey returns the key from the file, or "" when the node is already
// enrolled and the file is absent.
func readAuthKey(c config) (string, error) {
	b, err := os.ReadFile(c.authKeyFile)
	if err == nil {
		return strings.TrimSpace(string(b)), nil
	}
	if !errors.Is(err, os.ErrNotExist) {
		return "", err
	}
	if _, serr := os.Stat(filepath.Join(c.dir, stateFileName)); serr != nil {
		return "", fmt.Errorf("no identity in %s and no auth key at %s", c.dir, c.authKeyFile)
	}
	return "", nil
}

func main() {
	c, err := parseFlags()
	if err != nil {
		log.Fatal(err)
	}
	if err := run(c); err != nil {
		log.Fatal(err)
	}
}

func run(c config) error {
	authKey, err := readAuthKey(c)
	if err != nil {
		return err
	}
	if err := os.MkdirAll(c.dir, 0o700); err != nil {
		return err
	}
	// Tailscale pins its control, DERP and WireGuard sockets to the default
	// route's interface (SO_BINDTODEVICE) to keep them out of its own kernel
	// routes. A tsnet node installs no kernel routes, and since Linux allows
	// the option unprivileged, the pinning drops replies that arrive on another
	// interface, e.g. on a host with Ethernet and Wi-Fi in one subnet.
	netns.SetEnabled(false)
	if c.exitPrivate {
		// Read by the patched shrinkDefaultRoute when the filter is built.
		envknob.Setenv(exitNodePrivateRangesKnob, "true")
	}
	srv := &tsnet.Server{Dir: c.dir, Hostname: c.hostname, AuthKey: authKey}
	if c.verbose {
		srv.Logf = log.Printf
	}
	defer srv.Close()

	ctx, stop := signal.NotifyContext(context.Background(), syscall.SIGINT, syscall.SIGTERM)
	defer stop()

	st, err := srv.Up(ctx)
	if err != nil {
		if ctx.Err() != nil {
			// Stopped by a signal before the node came up.
			return nil
		}
		return err
	}
	log.Printf("up as %s %v", c.hostname, st.TailscaleIPs)

	if err := advertiseRoutes(ctx, srv, advertisedRoutes(c.exitNode, c.subnets)); err != nil {
		return err
	}
	if c.exitNode || len(c.subnets) > 0 {
		// Flows to the node's own addresses stay with the listeners (or are
		// refused); flows to any other address are exit or subnet traffic,
		// which netstack only hands over for advertised routes. The UDP hook
		// comes from tsnet-fallback-udp.patch.
		defer srv.RegisterFallbackTCPHandler(exitTCPHandler(ctx, hostDialer{}, st.TailscaleIPs))()
		defer srv.RegisterFallbackUDPHandler(exitUDPHandler(hostDialer{}, st.TailscaleIPs, udpIdleTimeout))()
	}
	if c.exitNode {
		log.Printf("offering exit node (TCP and UDP, private ranges: %v); the tailnet admin must approve its routes", c.exitPrivate)
	}
	if len(c.subnets) > 0 {
		log.Printf("advertising subnet routes %v (TCP and UDP); the tailnet admin must approve them", []netip.Prefix(c.subnets))
	}

	errc := make(chan error, len(c.tcp.items)+len(c.udp.items)+len(c.exposeTCP.items)+len(c.exposeUDP.items)*len(st.TailscaleIPs))
	for _, f := range c.tcp.items {
		ln, err := net.Listen("tcp", f.listen.String())
		if err != nil {
			return err
		}
		defer ln.Close()
		log.Printf("tcp %s -> tailnet %s", f.listen, f.target)
		go func() { errc <- serveTCP(ctx, srv, ln, f.target) }()
	}
	for _, f := range c.udp.items {
		pc, err := net.ListenUDP("udp", net.UDPAddrFromAddrPort(f.listen))
		if err != nil {
			return err
		}
		defer pc.Close()
		log.Printf("udp %s -> tailnet %s", f.listen, f.target)
		go func() { errc <- serveUDP(ctx, srv, pc, f.target, udpIdleTimeout) }()
	}
	for _, f := range c.exposeTCP.items {
		ln, err := srv.Listen("tcp", fmt.Sprintf(":%d", f.listen.Port()))
		if err != nil {
			return err
		}
		defer ln.Close()
		log.Printf("tailnet tcp :%d -> host %s", f.listen.Port(), f.target)
		go func() { errc <- serveTCP(ctx, hostDialer{}, ln, f.target) }()
	}
	for _, f := range c.exposeUDP.items {
		for _, ip := range st.TailscaleIPs {
			network := "udp4"
			if ip.Is6() {
				network = "udp6"
			}
			pc, err := srv.ListenPacket(network, netip.AddrPortFrom(ip, f.listen.Port()).String())
			if err != nil {
				return err
			}
			defer pc.Close()
			log.Printf("tailnet udp %s -> host %s", netip.AddrPortFrom(ip, f.listen.Port()), f.target)
			go func() { errc <- serveUDP(ctx, hostDialer{}, pc, f.target, udpIdleTimeout) }()
		}
	}

	select {
	case <-ctx.Done():
		return nil
	case err := <-errc:
		return err
	}
}

// advertisedRoutes lists the routes the node offers: the exit routes if it is
// an exit node, and the given subnets.
func advertisedRoutes(exitNode bool, subnets []netip.Prefix) []netip.Prefix {
	var routes []netip.Prefix
	if exitNode {
		routes = append(routes, tsaddr.ExitRoutes()...)
	}
	return append(routes, subnets...)
}

// advertiseRoutes replaces the advertised routes in the node's preferences,
// which persist; an empty list withdraws an earlier offer.
func advertiseRoutes(ctx context.Context, srv *tsnet.Server, routes []netip.Prefix) error {
	lc, err := srv.LocalClient()
	if err != nil {
		return err
	}
	_, err = lc.EditPrefs(ctx, &ipn.MaskedPrefs{
		AdvertiseRoutesSet: true,
		Prefs:              ipn.Prefs{AdvertiseRoutes: routes},
	})
	return err
}

// isSelf reports whether addr is one of the node's own addresses.
func isSelf(self []netip.Addr, addr netip.Addr) bool {
	for _, ip := range self {
		if addr == ip {
			return true
		}
	}
	return false
}

// exitTCPHandler relays TCP flows addressed to anything but the node itself
// through d.
func exitTCPHandler(ctx context.Context, d dialer, self []netip.Addr) tsnet.FallbackTCPHandler {
	return func(src, dst netip.AddrPort) (func(net.Conn), bool) {
		if isSelf(self, dst.Addr()) {
			return nil, false
		}
		return func(conn net.Conn) { relayTCP(ctx, d, conn, dst.String()) }, true
	}
}

// exitUDPHandler relays UDP flows addressed to anything but the node itself
// through d, one association per client address and destination.
func exitUDPHandler(d dialer, self []netip.Addr, idleTimeout time.Duration) tsnet.FallbackUDPHandler {
	return func(src, dst netip.AddrPort) (func(nettype.ConnPacketConn), bool) {
		if isSelf(self, dst.Addr()) {
			return nil, false
		}
		return func(conn nettype.ConnPacketConn) { relayUDPFlow(d, conn, dst.String(), idleTimeout) }, true
	}
}

// relayUDPFlow copies datagrams between client, a connected UDP flow, and
// target until the flow has been idle for idleTimeout in both directions.
func relayUDPFlow(d dialer, client net.Conn, target string, idleTimeout time.Duration) {
	defer client.Close()
	up, err := d.Dial(context.Background(), "udp", target)
	if err != nil {
		log.Printf("udp %s: %v", target, err)
		return
	}
	s := &udpSession{up: up, idleTimeout: idleTimeout}
	s.touch()
	go func() {
		relayReplies(func(b []byte) error { _, err := client.Write(b); return err }, s)
		// Unblocks the read below once the target side is done.
		client.Close()
	}()
	defer up.Close()
	buf := make([]byte, maxUDPDatagram)
	for {
		_ = client.SetReadDeadline(time.Now().Add(idleTimeout))
		n, err := client.Read(buf)
		if err != nil {
			var ne net.Error
			if errors.As(err, &ne) && ne.Timeout() && !s.idle() {
				continue
			}
			return
		}
		s.touch()
		if _, err := up.Write(buf[:n]); err != nil {
			log.Printf("udp %s: %v", target, err)
		}
	}
}

func serveTCP(ctx context.Context, srv dialer, ln net.Listener, target string) error {
	for {
		conn, err := ln.Accept()
		if err != nil {
			if ctx.Err() != nil {
				return nil
			}
			return err
		}
		go relayTCP(ctx, srv, conn, target)
	}
}

// relayTCP connects conn to target through d and copies both ways.
func relayTCP(ctx context.Context, d dialer, conn net.Conn, target string) {
	defer conn.Close()
	up, err := d.Dial(ctx, "tcp", target)
	if err != nil {
		log.Printf("tcp %s: %v", target, err)
		return
	}
	defer up.Close()
	var wg sync.WaitGroup
	wg.Add(2)
	go func() { defer wg.Done(); pipe(up, conn) }()
	go func() { defer wg.Done(); pipe(conn, up) }()
	wg.Wait()
}

// pipe copies until EOF and then half-closes the destination so the other
// direction can still finish.
func pipe(dst, src net.Conn) {
	_, _ = io.Copy(dst, src)
	if cw, ok := dst.(interface{ CloseWrite() error }); ok {
		_ = cw.CloseWrite()
	} else {
		_ = dst.Close()
	}
}

// udpSession is one local client's association with the target.
type udpSession struct {
	up          net.Conn
	idleTimeout time.Duration
	lastSeen    atomic.Int64
}

func (s *udpSession) touch() { s.lastSeen.Store(time.Now().UnixNano()) }

func (s *udpSession) idle() bool {
	return time.Since(time.Unix(0, s.lastSeen.Load())) >= s.idleTimeout
}

func serveUDP(ctx context.Context, srv dialer, pc net.PacketConn, target string, idleTimeout time.Duration) error {
	var mu sync.Mutex
	// Keyed by the client address's string form: tsnet and the host stack
	// return different net.Addr types.
	sessions := map[string]*udpSession{}
	buf := make([]byte, maxUDPDatagram)
	for {
		n, client, err := pc.ReadFrom(buf)
		if err != nil {
			if ctx.Err() != nil {
				return nil
			}
			return err
		}
		mu.Lock()
		key := client.String()
		s := sessions[key]
		if s == nil {
			up, err := srv.Dial(ctx, "udp", target)
			if err != nil {
				mu.Unlock()
				log.Printf("udp %s: %v", target, err)
				continue
			}
			s = &udpSession{up: up, idleTimeout: idleTimeout}
			s.touch()
			sessions[key] = s
			go func() {
				relayReplies(func(b []byte) error { _, err := pc.WriteTo(b, client); return err }, s)
				mu.Lock()
				delete(sessions, key)
				mu.Unlock()
			}()
		}
		mu.Unlock()
		s.touch()
		if _, err := s.up.Write(buf[:n]); err != nil {
			log.Printf("udp %s: %v", target, err)
		}
	}
}

// relayReplies sends the target's datagrams back to the client through send
// until the association has been idle for its timeout or the connection fails.
func relayReplies(send func([]byte) error, s *udpSession) {
	defer s.up.Close()
	buf := make([]byte, maxUDPDatagram)
	for {
		_ = s.up.SetReadDeadline(time.Now().Add(s.idleTimeout))
		n, err := s.up.Read(buf)
		if err != nil {
			var ne net.Error
			if errors.As(err, &ne) && ne.Timeout() && !s.idle() {
				continue
			}
			return
		}
		s.touch()
		if err := send(buf[:n]); err != nil {
			return
		}
	}
}
