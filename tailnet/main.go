// Command galaxy-tailnet puts this computer into the owner's private network without installing
// Tailscale: tsnet runs WireGuard and TCP/IP inside this process, so it needs no administrator rights
// and no network adapter, and does not collide with a VPN that is already on.
//
// It listens on the private network only and hands every request to the gateway on this computer.
// The phone and the watch carry the same core on their side.
//
// Gateway → this process: environment GALAXY_TAILNET_DIR (node identity), GALAXY_TAILNET_CONTROL
// (Tailscale's own server or the owner's Headscale), GALAXY_TAILNET_NAME, GALAXY_TAILNET_UPSTREAM
// (http://127.0.0.1:9000) and either GALAXY_TAILNET_SIGN_IN=1, when a person can sign in with a browser,
// or, for the first join only, TS_AUTHKEY. Closing stdin stops it, so it never outlives the gateway.
// This process → gateway: one JSON object per line on stdout, {"state":"login","url":"https://…"},
// {"state":"ready","ip":"100.64.0.1"}, {"state":"peers","peers":[…]} (the other devices in the network, once
// after "ready" and whenever that changes) or {"state":"error","message":"…"}. When the gateway speaks TLS (an
// https upstream), so does this listener, with the same GALAXY_TLS_CERT and GALAXY_TLS_KEY.
package main

import (
	"context"
	"crypto/tls"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"os"
	"sort"
	"time"

	"tailscale.com/client/local"
	"tailscale.com/ipn"
	"tailscale.com/ipn/ipnstate"
	"tailscale.com/tsnet"
)

// upTimeout is how long the server may take to answer; a person signing in may take as long as they like.
const upTimeout = 90 * time.Second

func main() {
	log.SetOutput(os.Stderr)
	if err := run(); err != nil {
		emit(map[string]string{"state": "error", "message": err.Error()})
		os.Exit(1)
	}
}

func run() error {
	dir, control := os.Getenv("GALAXY_TAILNET_DIR"), os.Getenv("GALAXY_TAILNET_CONTROL")
	if dir == "" || control == "" {
		// Without a control address tsnet would quietly sign in to Tailscale's own servers.
		return errors.New("GALAXY_TAILNET_DIR and GALAXY_TAILNET_CONTROL are required")
	}
	upstream, err := loopbackURL(os.Getenv("GALAXY_TAILNET_UPSTREAM"))
	if err != nil {
		return err
	}
	os.Setenv("TS_NO_LOGS_NO_SUPPORT", "true") // tsnet uploads its logs to tailscale.com by default
	key := os.Getenv("TS_AUTHKEY")
	os.Unsetenv("TS_AUTHKEY")
	if key != "" {
		os.Setenv("TSNET_FORCE_LOGIN", "1") // the saved identity no longer works; tsnet would ignore the key for it
	}

	go func() {
		_, _ = io.Copy(io.Discard, os.Stdin)
		os.Exit(0) // the gateway went away
	}()

	node := &tsnet.Server{
		Dir: dir, Hostname: os.Getenv("GALAXY_TAILNET_NAME"), ControlURL: control, AuthKey: key,
		UserLogf: log.Printf, Logf: func(string, ...any) {},
	}
	defer node.Close()
	ctx, giveUp := context.WithCancelCause(context.Background())
	defer giveUp(nil)
	late := time.AfterFunc(upTimeout, func() { giveUp(errors.New("no answer from the server")) })
	lc, err := node.LocalClient()
	if err != nil {
		return err
	}
	go watch(ctx, lc, giveUp, func(url string) {
		if os.Getenv("GALAXY_TAILNET_SIGN_IN") == "" {
			giveUp(errors.New("the server no longer knows this computer"))
			return
		}
		late.Stop()
		emit(map[string]string{"state": "login", "url": url})
	})
	st, err := node.Up(ctx)
	if err != nil {
		if why := context.Cause(ctx); why != nil {
			err = why
		}
		return fmt.Errorf("could not join the private network: %w", err)
	}
	late.Stop()
	ln, err := node.Listen("tcp", ":"+upstream.Port())
	if err != nil {
		return err
	}
	emit(map[string]string{"state": "ready", "ip": st.TailscaleIPs[0].String()})
	go tellPeers(ctx, lc)
	go func() {
		if cert, key := os.Getenv("GALAXY_TLS_CERT"), os.Getenv("GALAXY_TLS_KEY"); upstream.Scheme == "https" {
			giveUp(http.ServeTLS(ln, forward(upstream), cert, key)) // addresses say wss when the gateway does
		} else {
			giveUp(http.Serve(ln, forward(upstream)))
		}
	}()
	<-ctx.Done()
	return context.Cause(ctx)
}

// watch hands every sign-in link to login, and gives up when a node that was in has to sign in again (the
// sign-in expired, or the computer was removed): the gateway starts this program anew, which asks for it.
func watch(ctx context.Context, lc *local.Client, giveUp func(error), login func(url string)) {
	w, err := lc.WatchIPNBus(ctx, ipn.NotifyInitialState)
	if err != nil {
		giveUp(err)
		return
	}
	defer w.Close()
	in := false
	for {
		n, err := w.Next()
		if err != nil {
			giveUp(err)
			return
		}
		if n.State != nil && *n.State == ipn.Running {
			in = true
		} else if n.State != nil && *n.State == ipn.NeedsLogin && in {
			giveUp(errors.New("this computer has to sign in again"))
			return
		}
		if n.BrowseToURL != nil && *n.BrowseToURL != "" {
			login(*n.BrowseToURL)
		}
	}
}

// peer is one other device in the private network, as the panel lists it.
type peer struct {
	ID       string   `json:"id"`
	Name     string   `json:"name"`
	OS       string   `json:"os"`
	IPs      []string `json:"ips"`
	Online   bool     `json:"online"`
	LastSeen string   `json:"last_seen,omitempty"`
	Direct   bool     `json:"direct"` // traffic goes straight to it, not through a relay
}

const peersEvery = 10 * time.Second

// tellPeers reports the other devices, and again when something about them changed.
func tellPeers(ctx context.Context, lc *local.Client) {
	last := ""
	for {
		if st, err := lc.Status(ctx); err == nil {
			event := map[string]any{"state": "peers", "peers": peersOf(st)}
			if now, _ := json.Marshal(event); string(now) != last {
				last = string(now)
				emit(event)
			}
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(peersEvery):
		}
	}
}

func peersOf(st *ipnstate.Status) []peer {
	out := []peer{}
	for _, p := range st.Peer {
		if p.ShareeNode || p.HostName == "" || len(p.TailscaleIPs) == 0 {
			continue // somebody else's, or not a device
		}
		one := peer{ID: string(p.ID), Name: p.HostName, OS: p.OS, Online: p.Online, Direct: p.CurAddr != ""}
		for _, ip := range p.TailscaleIPs {
			one.IPs = append(one.IPs, ip.String())
		}
		if !p.Online && !p.LastSeen.IsZero() {
			one.LastSeen = p.LastSeen.UTC().Format(time.RFC3339)
		}
		out = append(out, one)
	}
	sort.Slice(out, func(i, j int) bool { return out[i].ID < out[j].ID })
	return out
}

// loopbackURL accepts only an address on this computer: this is the way to the gateway, not a proxy.
func loopbackURL(s string) (*url.URL, error) {
	u, err := url.Parse(s)
	if err != nil {
		return nil, err
	}
	if ip := net.ParseIP(u.Hostname()); ip == nil || !ip.IsLoopback() || u.Port() == "" {
		return nil, fmt.Errorf("GALAXY_TAILNET_UPSTREAM must be a loopback address with a port, got %q", s)
	}
	return u, nil
}

// forward passes requests and WebSockets on. The gateway must not take them for requests made on this
// computer (it trusts those more), so the caller's own address goes along as X-Forwarded-For; whatever
// the caller put there itself is dropped.
func forward(upstream *url.URL) http.Handler {
	return &httputil.ReverseProxy{
		Rewrite: func(r *httputil.ProxyRequest) {
			r.SetURL(upstream)
			r.Out.Host = r.In.Host
			r.SetXForwarded()
		},
		FlushInterval: -1,
		// The gateway's own certificate is for its public name; this hop never leaves the computer.
		Transport: &http.Transport{TLSClientConfig: &tls.Config{InsecureSkipVerify: true}},
	}
}

func emit(event any) {
	line, _ := json.Marshal(event)
	_, _ = os.Stdout.Write(append(line, '\n')) // one write a line: several goroutines report
}
