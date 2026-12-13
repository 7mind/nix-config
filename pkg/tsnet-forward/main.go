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
// -https-origin serves plain HTTP on a loopback port and sends each request
// as HTTPS to a server name, over connections the node dials to a tailnet
// address; only processes of the account running the node may connect, as
// the node's identity is the credential. -allow-from limits an exposed TCP
// port to the given tailnet source addresses.
//
// The node identity persists in -dir. On first start it is created from the
// auth key in -auth-key-file; afterwards the key file is not needed. Without
// either the program exits instead of waiting for an interactive login.
package main

import (
	"bufio"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/binary"
	"errors"
	"flag"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/netip"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"runtime"
	"slices"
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

// readHeaderTimeout bounds how long an HTTPS-origin client may take to send
// its request headers. Responses have no deadline: model streams run long.
const readHeaderTimeout = 10 * time.Second

// tcpTimeWait is the state code of a TIME_WAIT socket in /proc/net/tcp; such
// a socket has no owner.
const tcpTimeWait = "06"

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
	addr, err := parseListen(listen, f.allowAddr)
	if err != nil {
		return fmt.Errorf("%q: %w", v, err)
	}
	if _, _, err := net.SplitHostPort(target); err != nil {
		return fmt.Errorf("%q: bad target: %w", v, err)
	}
	f.items = append(f.items, forward{listen: addr, target: target})
	return nil
}

// parseListen parses [ADDR:]PORT. ADDR must be a loopback address when
// allowAddr is set, and is not accepted otherwise; it defaults to 127.0.0.1.
func parseListen(listen string, allowAddr bool) (netip.AddrPort, error) {
	addr, port := defaultLoopback, listen
	if a, p, err := net.SplitHostPort(listen); err == nil {
		if !allowAddr {
			return netip.AddrPort{}, errors.New("only a port may be given")
		}
		parsed, err := netip.ParseAddr(a)
		if err != nil || !parsed.IsLoopback() {
			return netip.AddrPort{}, errors.New("listen address must be loopback")
		}
		addr, port = parsed, p
	}
	n, err := strconv.ParseUint(port, 10, 16)
	if err != nil || n == 0 {
		return netip.AddrPort{}, errors.New("bad listen port")
	}
	return netip.AddrPortFrom(addr, uint16(n)), nil
}

// httpsOrigin serves plain HTTP on a loopback address and sends every request
// as HTTPS to serverName, the certificate name and Host header, over TCP
// connections dialed through the tailnet to via, which must lead to
// serverName's HTTPS port.
type httpsOrigin struct {
	listen     netip.AddrPort
	serverName string
	via        string
}

// httpsOriginList parses [LOOPBACK:]PORT=SERVERNAME@TAILNETHOST:PORT.
type httpsOriginList struct {
	items []httpsOrigin
}

func (l *httpsOriginList) String() string { return fmt.Sprint(l.items) }

func (l *httpsOriginList) Set(v string) error {
	listen, rest, ok := strings.Cut(v, "=")
	if !ok {
		return fmt.Errorf("%q: want [LOOPBACK:]PORT=SERVERNAME@TAILNETHOST:PORT", v)
	}
	addr, err := parseListen(listen, true)
	if err != nil {
		return fmt.Errorf("%q: %w", v, err)
	}
	serverName, via, ok := strings.Cut(rest, "@")
	if !ok || !isHostName(serverName) {
		return fmt.Errorf("%q: want a host name before @", v)
	}
	if _, _, err := net.SplitHostPort(via); err != nil {
		return fmt.Errorf("%q: bad tailnet target: %w", v, err)
	}
	l.items = append(l.items, httpsOrigin{listen: addr, serverName: serverName, via: via})
	return nil
}

// isHostName reports whether s is a DNS name: dot-separated labels of
// letters, digits and hyphens.
func isHostName(s string) bool {
	if s == "" {
		return false
	}
	for _, label := range strings.Split(s, ".") {
		if label == "" || strings.HasPrefix(label, "-") || strings.HasSuffix(label, "-") {
			return false
		}
		for _, r := range label {
			if !(r >= 'a' && r <= 'z' || r >= 'A' && r <= 'Z' || r >= '0' && r <= '9' || r == '-') {
				return false
			}
		}
	}
	return true
}

// allowFromList parses PORT=ADDR: a tailnet source address that an exposed
// TCP port accepts. A port with entries refuses every other source.
type allowFromList map[uint16][]netip.Addr

func (a allowFromList) String() string { return fmt.Sprint(map[uint16][]netip.Addr(a)) }

func (a allowFromList) Set(v string) error {
	port, addr, ok := strings.Cut(v, "=")
	if !ok {
		return fmt.Errorf("%q: want PORT=ADDR", v)
	}
	n, err := strconv.ParseUint(port, 10, 16)
	if err != nil || n == 0 {
		return fmt.Errorf("%q: bad port", v)
	}
	ip, err := netip.ParseAddr(addr)
	if err != nil {
		return fmt.Errorf("%q: bad address: %w", v, err)
	}
	a[uint16(n)] = append(a[uint16(n)], ip.Unmap())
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
	httpsOrigin httpsOriginList
	allowFrom   allowFromList
	exitNode    bool
	exitPrivate bool
	subnets     prefixList
	verbose     bool
}

func parseFlags() (config, error) {
	c := config{tcp: forwardList{allowAddr: true}, udp: forwardList{allowAddr: true}, allowFrom: allowFromList{}}
	flag.StringVar(&c.dir, "dir", "", "state directory (required)")
	flag.StringVar(&c.hostname, "hostname", "", "node name in the tailnet (required)")
	flag.StringVar(&c.authKeyFile, "auth-key-file", "", "auth key for the first login (required; may be absent once enrolled)")
	flag.Var(&c.tcp, "tcp", "TCP forward [LOOPBACK:]PORT=TAILNETHOST:PORT (repeatable; default address 127.0.0.1)")
	flag.Var(&c.udp, "udp", "UDP forward [LOOPBACK:]PORT=TAILNETHOST:PORT (repeatable; default address 127.0.0.1)")
	flag.Var(&c.exposeTCP, "expose-tcp", "expose tailnet TCP PORT=HOST:PORT (repeatable)")
	flag.Var(&c.exposeUDP, "expose-udp", "expose tailnet UDP PORT=HOST:PORT (repeatable)")
	flag.Var(&c.httpsOrigin, "https-origin", "serve HTTP on [LOOPBACK:]PORT, sent as HTTPS to SERVERNAME through TAILNETHOST:PORT, to this account only: [LOOPBACK:]PORT=SERVERNAME@TAILNETHOST:PORT (repeatable; Linux)")
	flag.Var(c.allowFrom, "allow-from", "accept an exposed TCP PORT only from tailnet ADDR: PORT=ADDR (repeatable)")
	flag.BoolVar(&c.exitNode, "exit-node", false, "offer this node as an exit node for TCP and UDP, to any address the host reaches")
	flag.BoolVar(&c.exitPrivate, "exit-node-private-ranges", false, "with -exit-node, carry the IPv4 private ranges (RFC 1918) and the Tailscale ranges of other tailnets too, except the host's own LANs")
	flag.Var(&c.subnets, "advertise-route", "advertise this subnet route and relay TCP and UDP to it (repeatable); exit nodes do not carry private ranges")
	flag.BoolVar(&c.verbose, "verbose", false, "log tsnet backend messages")
	flag.Parse()
	if flag.NArg() != 0 {
		return c, fmt.Errorf("unexpected arguments: %v", flag.Args())
	}
	return c, c.validate()
}

// validate checks the flags against each other.
func (c config) validate() error {
	if c.dir == "" || c.hostname == "" || c.authKeyFile == "" {
		return errors.New("-dir, -hostname and -auth-key-file are required")
	}
	if c.exitPrivate && !c.exitNode {
		return errors.New("-exit-node-private-ranges needs -exit-node")
	}
	for port := range c.allowFrom {
		if !slices.ContainsFunc(c.exposeTCP.items, func(f forward) bool { return f.listen.Port() == port }) {
			return fmt.Errorf("-allow-from %d: not an exposed TCP port", port)
		}
	}
	if len(c.httpsOrigin.items) > 0 && runtime.GOOS != "linux" {
		return errors.New("-https-origin needs Linux: it reads the owner of each connection from /proc/net")
	}
	return nil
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

	errc := make(chan error, len(c.tcp.items)+len(c.udp.items)+len(c.exposeTCP.items)+len(c.exposeUDP.items)*len(st.TailscaleIPs)+len(c.httpsOrigin.items))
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
		var accepted net.Listener = ln
		if allowed := c.allowFrom[f.listen.Port()]; len(allowed) > 0 {
			accepted = sourceFilter{Listener: ln, allowed: allowed}
			log.Printf("tailnet tcp :%d -> host %s, only from %v", f.listen.Port(), f.target, allowed)
		} else {
			log.Printf("tailnet tcp :%d -> host %s", f.listen.Port(), f.target)
		}
		go func() { errc <- serveTCP(ctx, hostDialer{}, accepted, f.target) }()
	}
	for _, o := range c.httpsOrigin.items {
		ln, err := net.Listen("tcp", o.listen.String())
		if err != nil {
			return err
		}
		defer ln.Close()
		uid := uint32(os.Getuid())
		log.Printf("https origin %s -> %s through tailnet %s, uid %d only", o.listen, o.serverName, o.via, uid)
		owned := ownerFilter{Listener: ln, uid: uid, owner: procNetOwner}
		go func() { errc <- serveHTTPSOrigin(ctx, owned, newHTTPSOrigin(srv, o.serverName, o.via, nil)) }()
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

// sourceFilter hands over connections from the allowed tailnet addresses only
// and closes the others.
type sourceFilter struct {
	net.Listener
	allowed []netip.Addr
}

func (l sourceFilter) Accept() (net.Conn, error) {
	for {
		conn, err := l.Listener.Accept()
		if err != nil {
			return nil, err
		}
		src, err := netip.ParseAddrPort(conn.RemoteAddr().String())
		if err == nil && slices.Contains(l.allowed, src.Addr().Unmap()) {
			return conn, nil
		}
		log.Printf("tailnet tcp %s: refused %s", conn.LocalAddr(), conn.RemoteAddr())
		conn.Close()
	}
}

// ownerFilter hands over a loopback connection only when the connecting
// socket belongs to uid, as owner reports it, and closes the others.
type ownerFilter struct {
	net.Listener
	uid   uint32
	owner func(peer, local netip.AddrPort) (uint32, error)
}

func (l ownerFilter) Accept() (net.Conn, error) {
	for {
		conn, err := l.Listener.Accept()
		if err != nil {
			return nil, err
		}
		uid, err := connOwner(conn, l.owner)
		if err == nil && uid == l.uid {
			return conn, nil
		}
		if err != nil {
			log.Printf("tcp %s: refused %s: %v", conn.LocalAddr(), conn.RemoteAddr(), err)
		} else {
			log.Printf("tcp %s: refused %s: uid %d", conn.LocalAddr(), conn.RemoteAddr(), uid)
		}
		conn.Close()
	}
}

// connOwner returns the owner of the socket at the other end of an accepted
// loopback connection.
func connOwner(conn net.Conn, owner func(peer, local netip.AddrPort) (uint32, error)) (uint32, error) {
	peer, err := netip.ParseAddrPort(conn.RemoteAddr().String())
	if err != nil {
		return 0, err
	}
	local, err := netip.ParseAddrPort(conn.LocalAddr().String())
	if err != nil {
		return 0, err
	}
	return owner(netip.AddrPortFrom(peer.Addr().Unmap(), peer.Port()), netip.AddrPortFrom(local.Addr().Unmap(), local.Port()))
}

// procNetOwner returns the owner of the TCP socket whose own address is peer
// and whose remote address is local, from /proc/net/tcp or /proc/net/tcp6.
func procNetOwner(peer, local netip.AddrPort) (uint32, error) {
	table := "/proc/net/tcp6"
	if peer.Addr().Is4() {
		table = "/proc/net/tcp"
	}
	f, err := os.Open(table)
	if err != nil {
		return 0, err
	}
	defer f.Close()
	return findSocketOwner(f, peer, local)
}

// findSocketOwner scans a table in the format of /proc/net/tcp for the socket
// with the given own and remote addresses and returns its uid. Sockets in
// TIME_WAIT have no owner and are skipped.
func findSocketOwner(table io.Reader, self, remote netip.AddrPort) (uint32, error) {
	wantSelf, wantRemote := procAddr(self), procAddr(remote)
	sc := bufio.NewScanner(table)
	for sc.Scan() {
		// sl local_address rem_address st tx_queue:rx_queue tr:tm->when retrnsmt uid ...
		f := strings.Fields(sc.Text())
		if len(f) < 8 || f[1] != wantSelf || f[2] != wantRemote || f[3] == tcpTimeWait {
			continue
		}
		uid, err := strconv.ParseUint(f[7], 10, 32)
		if err != nil {
			return 0, fmt.Errorf("uid %q: %w", f[7], err)
		}
		return uint32(uid), nil
	}
	if err := sc.Err(); err != nil {
		return 0, err
	}
	return 0, fmt.Errorf("no socket %s -> %s", self, remote)
}

// procAddr formats an address as /proc/net/tcp does: the address in 32-bit
// words as the kernel stores them, printed in host byte order, and the port.
func procAddr(ap netip.AddrPort) string {
	b := ap.Addr().AsSlice()
	var s strings.Builder
	for i := 0; i < len(b); i += 4 {
		fmt.Fprintf(&s, "%08X", binary.NativeEndian.Uint32(b[i:i+4]))
	}
	fmt.Fprintf(&s, ":%04X", ap.Port())
	return s.String()
}

// newHTTPSOrigin returns a handler that sends each request as HTTPS to
// serverName, over connections that d opens to via. Nil roots selects the
// system's certificate authorities. Forwarded-for headers are not added.
func newHTTPSOrigin(d dialer, serverName, via string, roots *x509.CertPool) http.Handler {
	upstream := &url.URL{Scheme: "https", Host: serverName}
	transport := &http.Transport{
		DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
			return d.Dial(ctx, "tcp", via)
		},
		TLSClientConfig:     &tls.Config{ServerName: serverName, RootCAs: roots, MinVersion: tls.VersionTLS12},
		ForceAttemptHTTP2:   true,
		TLSHandshakeTimeout: 10 * time.Second,
		IdleConnTimeout:     90 * time.Second,
	}
	proxy := &httputil.ReverseProxy{
		Rewrite: func(r *httputil.ProxyRequest) {
			r.SetURL(upstream)
			r.Out.Host = serverName
		},
		Transport:     transport,
		FlushInterval: -1,
	}
	return logRequests(proxy)
}

func serveHTTPSOrigin(ctx context.Context, ln net.Listener, handler http.Handler) error {
	srv := &http.Server{Handler: handler, ReadHeaderTimeout: readHeaderTimeout}
	go func() {
		<-ctx.Done()
		_ = srv.Close()
	}()
	err := srv.Serve(ln)
	if ctx.Err() != nil || errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}

// logRequests logs the method, path, status, size and duration of each
// request; never headers or bodies.
func logRequests(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		start := time.Now()
		rec := &statusRecorder{ResponseWriter: w, status: http.StatusOK}
		next.ServeHTTP(rec, r)
		log.Printf("%s %s %d %dB %s", r.Method, r.URL.Path, rec.status, rec.bytes, time.Since(start).Round(time.Millisecond))
	})
}

// statusRecorder notes the status and size of a response. Unwrap lets the
// proxy flush the underlying writer.
type statusRecorder struct {
	http.ResponseWriter
	status int
	bytes  int64
}

func (r *statusRecorder) WriteHeader(code int) {
	r.status = code
	r.ResponseWriter.WriteHeader(code)
}

func (r *statusRecorder) Write(b []byte) (int, error) {
	n, err := r.ResponseWriter.Write(b)
	r.bytes += int64(n)
	return n, err
}

func (r *statusRecorder) Unwrap() http.ResponseWriter { return r.ResponseWriter }
