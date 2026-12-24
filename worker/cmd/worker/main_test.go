package main

import (
	"context"
	"encoding/json"
	"sync"
	"testing"
	"time"

	"github.com/ufo-galaxy/agentic-os/worker/internal/executor"
)

type fakeRunner struct {
	mu   sync.Mutex
	runs []executor.CodePayload
	out  executor.ExecResult
}

func (f *fakeRunner) Execute(_ context.Context, code executor.CodePayload, _ executor.Limits) (*executor.ExecResult, error) {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.runs = append(f.runs, code)
	out := f.out
	return &out, nil
}

func setup(out executor.ExecResult) (*Worker, *fakeRunner, chan *executor.TaskResult) {
	sent := make(chan *executor.TaskResult, 10)
	run := &fakeRunner{out: out}
	return &Worker{id: "w-1", sandbox: run, slots: make(chan struct{}, 2), publish: func(_ string, d interface{}) error {
		sent <- d.(*executor.TaskResult)
		return nil
	}}, run, sent
}

func next(t *testing.T, sent chan *executor.TaskResult) *executor.TaskResult {
	t.Helper()
	select {
	case r := <-sent:
		return r
	case <-time.After(5 * time.Second):
		t.Fatal("no result was sent")
		return nil
	}
}

func assign(extra map[string]any) []byte {
	job := map[string]any{
		"task_id": "t1", "trace_id": "tr1", "action": "run_code", "timestamp": time.Now().UnixMilli(), "timeout_ms": 60000,
		"params": map[string]any{"language": "python", "code": "print(1)"},
	}
	for k, v := range extra {
		job[k] = v
	}
	raw, _ := json.Marshal(job)
	return raw
}

func TestAJobIsRunAndAnswered(t *testing.T) {
	w, run, sent := setup(executor.ExecResult{Stdout: "1\n"})
	w.take(context.Background(), assign(nil))
	if r := next(t, sent); r.Status != "running" {
		t.Fatalf("first message: %s", r.Status)
	}
	r := next(t, sent)
	if r.Status != "success" || r.ExecutionOutput.Stdout != "1\n" || r.Metadata["trace_id"] != "tr1" {
		t.Fatalf("got %+v", r)
	}
	if len(run.runs) != 1 || run.runs[0].Source != "print(1)" {
		t.Fatalf("ran %+v", run.runs)
	}
}

func TestAFailingProgramAndAnUnknownActionAreFailures(t *testing.T) {
	w, run, sent := setup(executor.ExecResult{ExitCode: 3})
	w.take(context.Background(), assign(nil))
	next(t, sent)
	if r := next(t, sent); r.Status != "failed" || r.ExecutionOutput.ExitCode != 3 {
		t.Fatalf("got %+v", r)
	}
	w.take(context.Background(), assign(map[string]any{"action": "open_door"}))
	next(t, sent)
	if r := next(t, sent); r.Status != "failed" || r.Error.Code != "UNSUPPORTED_ACTION" || len(run.runs) != 1 {
		t.Fatalf("got %+v", r)
	}
}

func TestAnExpiredJobIsNotRun(t *testing.T) {
	w, run, sent := setup(executor.ExecResult{})
	w.take(context.Background(), assign(map[string]any{"timestamp": time.Now().Add(-time.Hour).UnixMilli()}))
	select {
	case r := <-sent:
		t.Fatalf("answered %+v", r)
	case <-time.After(200 * time.Millisecond):
	}
	if len(run.runs) != 0 {
		t.Fatal("it was run")
	}
}
