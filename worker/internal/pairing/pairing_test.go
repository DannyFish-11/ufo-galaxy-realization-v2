package pairing

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestClaimWaitsForTheClickThenBuildsTheBusAddress(t *testing.T) {
	calls := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		var body map[string]string
		_ = json.NewDecoder(r.Body).Decode(&body)
		if r.URL.Path != "/api/v1/pair/claim" || body["device_type"] != "worker" || body["code"] != "123456" {
			t.Errorf("asked %s with %v", r.URL.Path, body)
		}
		if calls++; calls == 1 {
			_, _ = w.Write([]byte(`{"success":false,"pending":true}`))
			return
		}
		_, _ = w.Write([]byte(`{"success":true,"bus":{"port":4222,"user":"w-1","password":"p"}}`))
	}))
	defer srv.Close()
	bus, err := Claim(srv.URL, "123456", "w-1")
	if err != nil || bus != "nats://w-1:p@127.0.0.1:4222" {
		t.Fatalf("%q %v", bus, err)
	}
}

func TestARefusalIsReported(t *testing.T) {
	for answer, want := range map[string]string{
		`{"success":false,"error":"no"}`:                "no",
		`{"success":true,"bus":{"error":"switch off"}}`: "switch off",
		`<html>`: "answered 200",
	} {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { _, _ = w.Write([]byte(answer)) }))
		if _, err := Claim(srv.URL, "1", "w"); err == nil || !strings.Contains(err.Error(), want) {
			t.Errorf("%s: %v", answer, err)
		}
		srv.Close()
	}
}

func TestTheStateIsPrivateAndSurvives(t *testing.T) {
	path := filepath.Join(t.TempDir(), "a", "worker.json")
	want := State{WorkerID: NewWorkerID(), NATSURL: (&url.URL{Scheme: "nats", Host: "h:1"}).String()}
	if err := Save(path, want); err != nil {
		t.Fatal(err)
	}
	if info, _ := os.Stat(path); info.Mode().Perm() != 0o600 {
		t.Fatalf("mode %v", info.Mode())
	}
	if Load(path) != want {
		t.Fatal("not the same")
	}
}
