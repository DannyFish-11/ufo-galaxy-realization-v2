package main

import (
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"testing"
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
