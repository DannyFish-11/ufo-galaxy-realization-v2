// Package pairing gets a worker onto the message bus: a one-time code from the agent, one click on the
// owner's computer, and the bus address plus this worker's own login come back. The same link every other device uses
// (core/routes/pairing.py); the answer is kept in a file only this user can read.
package pairing

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"
)

// waitForClick is how long to wait for the owner to approve (the server itself waits five minutes).
const waitForClick = 330 * time.Second

// State is what the worker remembers between runs.
type State struct {
	WorkerID string `json:"worker_id"`
	NATSURL  string `json:"nats_url"`
}

// Path is where the state lives.
func Path() string {
	if p := os.Getenv("GALAXY_WORKER_STATE"); p != "" {
		return p
	}
	home, err := os.UserHomeDir()
	if err != nil {
		home = "."
	}
	return filepath.Join(home, ".galaxy", "worker.json")
}

// Load reads the state; a missing or broken file is an empty state.
func Load(path string) State {
	var s State
	if raw, err := os.ReadFile(path); err == nil {
		_ = json.Unmarshal(raw, &s)
	}
	return s
}

// Save writes the state so that only this user can read it.
func Save(path string, s State) error {
	if err := os.MkdirAll(filepath.Dir(path), 0o700); err != nil {
		return err
	}
	raw, err := json.Marshal(s)
	if err != nil {
		return err
	}
	return os.WriteFile(path, raw, 0o600)
}

// NewWorkerID names this machine; it is kept in the state so a restart is not a new worker.
func NewWorkerID() string {
	host, _ := os.Hostname()
	clean := strings.Map(func(r rune) rune {
		if (r >= 'a' && r <= 'z') || (r >= '0' && r <= '9') || r == '-' {
			return r
		}
		return -1
	}, strings.ToLower(host))
	if clean == "" {
		clean = "machine"
	}
	return clean + "-" + uuid.NewString()[:6]
}

type claimAnswer struct {
	Success bool   `json:"success"`
	Pending bool   `json:"pending"`
	Error   string `json:"error"`
	Bus     struct {
		Port     int    `json:"port"`
		User     string `json:"user"`
		Password string `json:"password"`
		Error    string `json:"error"`
	} `json:"bus"`
}

// Claim trades the code for the bus address, login included.
func Claim(gateway, code, workerID string) (string, error) {
	base, err := url.Parse(strings.TrimRight(gateway, "/"))
	if err != nil || base.Hostname() == "" {
		return "", fmt.Errorf("--gateway is not an address: %q", gateway)
	}
	body, _ := json.Marshal(map[string]any{
		"code": code, "device_id": workerID, "name": workerID, "device_type": "worker",
	})
	client := &http.Client{Timeout: 60 * time.Second}
	deadline := time.Now().Add(waitForClick)
	for {
		resp, err := client.Post(base.String()+"/api/v1/pair/claim", "application/json", bytes.NewReader(body))
		if err != nil {
			return "", err
		}
		raw, _ := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
		resp.Body.Close()
		var answer claimAnswer
		if err := json.Unmarshal(raw, &answer); err != nil {
			return "", fmt.Errorf("%s answered %s", base.Host, resp.Status)
		}
		if answer.Pending && time.Now().Before(deadline) {
			continue
		}
		if !answer.Success {
			return "", errors.New(answer.Error)
		}
		if answer.Bus.Password == "" {
			return "", fmt.Errorf("paired, but the message bus is not available: %s", answer.Bus.Error)
		}
		bus := url.URL{
			Scheme: "nats", User: url.UserPassword(answer.Bus.User, answer.Bus.Password),
			Host: net.JoinHostPort(base.Hostname(), strconv.Itoa(answer.Bus.Port)),
		}
		return bus.String(), nil
	}
}
