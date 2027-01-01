package main

import (
	"io"
	"net/http"
	"net/http/httptest"
	"net/netip"
	"net/url"
	"reflect"
	"testing"
	"time"

	"tailscale.com/ipn/ipnstate"
	"tailscale.com/types/key"
)

func TestTheGatewaySeesWhoIsReallyAsking(t *testing.T) {
	gateway := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.WriteString(w, r.Header.Get("X-Forwarded-For")+" "+r.Host)
	}))
	defer gateway.Close()
	upstream, _ := url.Parse(gateway.URL)

	r := httptest.NewRequest("GET", "http://100.64.0.1:9000/x", nil)
	r.RemoteAddr = "100.64.0.7:1234"
	r.Header.Set("X-Forwarded-For", "127.0.0.1") // pretending to be this computer
	w := httptest.NewRecorder()
	forward(upstream).ServeHTTP(w, r)
	if got := w.Body.String(); got != "100.64.0.7 100.64.0.1:9000" {
		t.Fatalf("the gateway saw %q", got)
	}
}

func TestOnlyThisComputersGatewayCanBeTheUpstream(t *testing.T) {
	for _, s := range []string{"", "http://192.168.1.2:9000", "http://127.0.0.1", "http://localhost:9000", "http://example.com:80"} {
		if _, err := loopbackURL(s); err == nil {
			t.Errorf("%q was accepted", s)
		}
	}
	if _, err := loopbackURL("http://127.0.0.1:9000"); err != nil {
		t.Error(err)
	}
}

func TestThePeersAreTheOwnersOtherDevices(t *testing.T) {
	ip := func(s string) []netip.Addr { return []netip.Addr{netip.MustParseAddr(s)} }
	seen := time.Date(2026, 1, 2, 3, 4, 5, 0, time.UTC)
	st := &ipnstate.Status{Peer: map[key.NodePublic]*ipnstate.PeerStatus{
		key.NewNode().Public(): {ID: "b", HostName: "galaxy-watch-aa11bb", OS: "android", TailscaleIPs: ip("100.64.0.3"), LastSeen: seen},
		key.NewNode().Public(): {ID: "a", HostName: "galaxy-phone-cc22dd", OS: "android", TailscaleIPs: ip("100.64.0.2"), Online: true, CurAddr: "1.2.3.4:5", LastSeen: seen},
		key.NewNode().Public(): {ID: "c", HostName: "a-friends", TailscaleIPs: ip("100.64.0.9"), ShareeNode: true},
	}}
	want := []peer{
		{ID: "a", Name: "galaxy-phone-cc22dd", OS: "android", IPs: []string{"100.64.0.2"}, Online: true, Direct: true},
		{ID: "b", Name: "galaxy-watch-aa11bb", OS: "android", IPs: []string{"100.64.0.3"}, LastSeen: "2026-01-02T03:04:05Z"},
	}
	if got := peersOf(st); !reflect.DeepEqual(got, want) {
		t.Fatalf("got %+v", got)
	}
}
