// Package natsclient wraps the NATS connection for the Galaxy edge worker (JSON, snake_case).
package natsclient

import (
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"time"

	"github.com/nats-io/nats.go"
)

// Client manages the NATS connection and JetStream context.
type Client struct {
	nc *nats.Conn
	js nats.JetStreamContext
}

// New connects to the server. The center only lets a worker listen on its own reply subjects
// (core/nats_access.py), hence the inbox prefix. onReconnect runs each time a lost connection is back, onRefused
// when the server no longer accepts this worker: the owner removed it, and waiting will not bring it back.
func New(url, workerID string, onReconnect, onRefused func()) (*Client, error) {
	nc, err := nats.Connect(url,
		nats.Name("galaxy-worker "+workerID),
		nats.CustomInboxPrefix("_INBOX_"+workerID),
		nats.MaxReconnects(-1),
		nats.ReconnectWait(2*time.Second),
		nats.DisconnectErrHandler(func(_ *nats.Conn, err error) { log.Printf("[NATS] disconnected: %v", err) }),
		nats.ReconnectHandler(func(_ *nats.Conn) {
			log.Println("[NATS] reconnected")
			go onReconnect()
		}),
		nats.ClosedHandler(func(nc *nats.Conn) {
			if errors.Is(nc.LastError(), nats.ErrAuthorization) {
				onRefused()
			}
		}),
	)
	if err != nil {
		return nil, fmt.Errorf("nats connect: %w", err)
	}
	js, err := nc.JetStream()
	if err != nil {
		nc.Close()
		return nil, fmt.Errorf("jetstream init: %w", err)
	}
	return &Client{nc: nc, js: js}, nil
}

// Publish serializes data as JSON and publishes to a JetStream subject.
func (c *Client) Publish(subject string, data interface{}) error {
	payload, err := json.Marshal(data)
	if err != nil {
		return fmt.Errorf("marshal: %w", err)
	}
	_, err = c.js.Publish(subject, payload)
	return err
}

// Subscribe creates a durable subscription. The message is acknowledged once the handler has taken it over,
// not when the job is done: an unacknowledged message is delivered again after 30 seconds, and a job that
// takes longer than that would run twice.
func (c *Client) Subscribe(subject, durable string, handler func([]byte)) error {
	_, err := c.js.Subscribe(subject, func(msg *nats.Msg) {
		if err := msg.Ack(); err != nil {
			log.Printf("[NATS] could not acknowledge a message on %s: %v", subject, err)
		}
		handler(msg.Data)
	}, nats.Durable(durable), nats.ManualAck())
	if err != nil {
		return fmt.Errorf("subscribe %s: %w", subject, err)
	}
	return nil
}

// Drain gracefully drains and closes the connection.
func (c *Client) Drain() error { return c.nc.Drain() }

// IsConnected returns true if the connection is active.
func (c *Client) IsConnected() bool { return c.nc != nil && c.nc.IsConnected() }
