// Command galaxy-tailnet puts this computer into the owner's private network without installing
// Tailscale: tsnet runs WireGuard and TCP/IP inside this process, so it needs no administrator rights
// and no network adapter, and does not collide with a VPN that is already on.
//
// It listens on the private network only and hands every request to the gateway on this computer.
// The phone and the watch carry the same core on their side.
//
// Gateway → this process: environment GALAXY_TAILNET_DIR (node identity), GALAXY_TAILNET_CONTROL
// (the owner's Headscale), GALAXY_TAILNET_NAME, GALAXY_TAILNET_UPSTREAM (http://127.0.0.1:9000) and,
// for the first join only, TS_AUTHKEY. Closing stdin stops it, so it never outlives the gateway.
// This process → gateway: one JSON object per line on stdout, {"state":"ready","ip":"100.64.0.1"} or
// {"state":"error","message":"…"}. When the gateway speaks TLS (an https upstream), so does this listener,
// with the same GALAXY_TLS_CERT and GALAXY_TLS_KEY.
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
	"time"

	"tailscale.com/tsnet"
)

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
	ctx, cancel := context.WithTimeout(context.Background(), upTimeout)
	defer cancel()
	lc, err := node.LocalClient()
	if err != nil {
		return err
	}
	ctx, giveUp := context.WithCancelCause(ctx)
	defer giveUp(nil)
	if key == "" {
		go func() {
			for ctx.Err() == nil {
				if st, err := lc.StatusWithoutPeers(ctx); err == nil && st.AuthURL != "" {
					giveUp(errors.New("the server no longer knows this computer"))
				}
				time.Sleep(200 * time.Millisecond)
			}
		}()
	}
	st, err := node.Up(ctx)
	if err != nil {
		if why := context.Cause(ctx); why != nil {
			err = why
		}
		return fmt.Errorf("could not join the private network: %w", err)
	}
	giveUp(nil)
	ln, err := node.Listen("tcp", ":"+upstream.Port())
	if err != nil {
		return err
	}
	emit(map[string]string{"state": "ready", "ip": st.TailscaleIPs[0].String()})
	if cert, key := os.Getenv("GALAXY_TLS_CERT"), os.Getenv("GALAXY_TLS_KEY"); upstream.Scheme == "https" {
		return http.ServeTLS(ln, forward(upstream), cert, key) // addresses say wss when the gateway does
	}
	return http.Serve(ln, forward(upstream))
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

func emit(event map[string]string) {
	line, _ := json.Marshal(event)
	_, _ = os.Stdout.Write(append(line, '\n'))
}
