package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const testInternalSecret = "test-internal-secret"

type stubCatalog struct {
	destination instance
	backup      instance
	err         error
	disabled    bool
}

func (c stubCatalog) authorize(_ context.Context, tenantID, alias string) (access, error) {
	if c.err != nil {
		return access{}, c.err
	}
	if tenantID == "unknown" {
		return access{}, nil
	}
	status := "active"
	if c.disabled || tenantID == "disabled-tenant" {
		status = "disabled"
	}
	a := access{Tenant: tenantID, Status: status}
	if status == "active" && (alias == "" || alias == "public") {
		a.Models = []publication{{Alias: "public", Model: "internal", Revision: 2}}
	}
	return a, nil
}

func (c stubCatalog) targets(context.Context, publication) ([]instance, error) {
	if c.backup.BaseURL != "" {
		return []instance{c.destination, c.backup}, nil
	}
	return []instance{c.destination}, nil
}

type roundTrip func(*http.Request) (*http.Response, error)

func (f roundTrip) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func newInternalChatRequest(body, tenantID string) *http.Request {
	req := httptest.NewRequest("POST", "/internal/v1/chat/completions", strings.NewReader(body))
	req.Header.Set("X-Maas-Internal-Secret", testInternalSecret)
	req.Header.Set("X-Cogent-Tenant-ID", tenantID)
	return req
}

func TestExternalOpenAISDKRoutesAreRemoved(t *testing.T) {
	g := gateway{catalog: stubCatalog{}, internalSecret: testInternalSecret}
	for _, tc := range []struct {
		method, path string
	}{
		{"GET", "/v1/models"},
		{"POST", "/v1/chat/completions"},
	} {
		req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(`{}`))
		req.Header.Set("X-Maas-Internal-Secret", testInternalSecret)
		req.Header.Set("X-Cogent-Tenant-ID", "tenant-a")
		w := httptest.NewRecorder()
		g.handler().ServeHTTP(w, req)
		if w.Code != 404 {
			t.Fatalf("expected 404 for removed external route %s %s, got %d", tc.method, tc.path, w.Code)
		}
	}
}

func TestUpstreamBoundary(t *testing.T) {
	dir := t.TempDir()
	if err := os.WriteFile(filepath.Join(dir, "private"), []byte("upstream-token\n"), 0600); err != nil {
		t.Fatal(err)
	}
	rt := roundTrip(func(r *http.Request) (*http.Response, error) {
		if r.URL.String() != "https://fixture.example/v1/chat/completions" || r.Header.Get("Authorization") != "Bearer upstream-token" ||
			r.Header.Get("X-Authenticated-User") != "" || r.Header.Get("X-Maas-Internal-Secret") != "" || r.Header.Get("X-Request-ID") == "" {
			t.Fatal("incorrect upstream request or headers")
		}
		var body object
		if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
			t.Fatal(err)
		}
		if string(body["model"]) != `"internal"` || string(body["seed"]) != "9007199254740993" ||
			!strings.Contains(string(body["messages"]), `"tool_call_id":"call1"`) {
			t.Fatal("request fields lost")
		}
		return &http.Response{StatusCode: 200, Body: io.NopCloser(strings.NewReader(`{"model":"internal","choices":[],"usage":{"total_tokens":42}}`))}, nil
	})
	g := gateway{
		catalog:        stubCatalog{destination: instance{"https://fixture.example/v1/", "private"}},
		client:         &http.Client{Transport: rt},
		credentialDir:  dir,
		internalSecret: testInternalSecret,
	}
	req := newInternalChatRequest(`{"model":"public","seed":9007199254740993,"messages":[{"role":"tool","tool_call_id":"call1","content":"test"}]}`, "tenant-a")
	req.Header.Set("X-Authenticated-User", "ignore")
	w := httptest.NewRecorder()
	g.handler().ServeHTTP(w, req)
	if w.Code != 200 || !strings.Contains(w.Body.String(), `"model":"public"`) || !strings.Contains(w.Body.String(), `"total_tokens":42`) {
		t.Fatal(w.Body.String())
	}
}

func TestDeniedRequestsDoNotReachUpstream(t *testing.T) {
	validBody := `{"model":"public","messages":[{"role":"user","content":"hi"}]}`
	for _, tc := range []struct {
		name, secret, tenant, body string
		catalogError               error
		want                       int
	}{
		{"wrong_internal_secret", "forged", "tenant-a", validBody, nil, 401},
		{"missing_tenant", testInternalSecret, "", validBody, nil, 400},
		{"invalid_tenant_chars", testInternalSecret, "../bad", validBody, nil, 400},
		{"unknown_tenant", testInternalSecret, "unknown", validBody, nil, 403},
		{"disabled_tenant", testInternalSecret, "disabled-tenant", validBody, nil, 403},
		{"no_grant", testInternalSecret, "tenant-a", `{"model":"private","messages":[{"role":"user","content":"hi"}]}`, nil, 403},
		{"malformed", testInternalSecret, "tenant-a", validBody + " trailing", nil, 400},
		{"catalog_offline", testInternalSecret, "tenant-a", validBody, errors.New("unavailable"), 503},
		{"missing_credential", testInternalSecret, "tenant-a", validBody, nil, 503},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := gateway{
				catalog:        stubCatalog{err: tc.catalogError, destination: instance{"http://fixture/v1", "missing"}},
				internalSecret: testInternalSecret,
			}
			req := httptest.NewRequest("POST", "/internal/v1/chat/completions", strings.NewReader(tc.body))
			if tc.secret != "" {
				req.Header.Set("X-Maas-Internal-Secret", tc.secret)
			}
			if tc.tenant != "" {
				req.Header.Set("X-Cogent-Tenant-ID", tc.tenant)
			}
			w := httptest.NewRecorder()
			g.handler().ServeHTTP(w, req)
			if w.Code != tc.want || !strings.Contains(w.Body.String(), `"error"`) {
				t.Fatalf("got %d %s", w.Code, w.Body.String())
			}
		})
	}
}

func TestStreamEventFraming(t *testing.T) {
	w := httptest.NewRecorder()
	relayStream(w, strings.NewReader(": ping\r\n\r\ndata: {\"model\":\"private\",\r\ndata: \"choices\":[]}\r\n\r\ndata: [DONE]\r\n\r\n"), "public", false, nil)
	if !w.Flushed || w.Body.String() != "data: {\"choices\":[],\"model\":\"public\"}\n\ndata: [DONE]\n\n" {
		t.Fatal(w.Body.String())
	}
	w = httptest.NewRecorder()
	_, failure := relayStream(w, strings.NewReader("data: {"), "public", false, nil)
	if failure == nil || failure.status != 502 {
		t.Fatal(w.Code)
	}
}

func TestTruncatedCommittedStreamAborts(t *testing.T) {
	w := httptest.NewRecorder()
	outcome, failure := relayStream(w, strings.NewReader("data: {\"choices\":[]}\n\n"), "public", false, nil)
	if failure != nil || !outcome.aborted || strings.Contains(w.Body.String(), "[DONE]") {
		t.Fatalf("incomplete stream must abort: outcome=%+v failure=%+v body=%q", outcome, failure, w.Body.String())
	}
}

type flushRecorder struct {
	*httptest.ResponseRecorder
	first chan struct{}
}

func (w *flushRecorder) Flush() {
	w.ResponseRecorder.Flush()
	select {
	case w.first <- struct{}{}:
	default:
	}
}

func TestFirstEventFlushedWhileUpstreamIsOpen(t *testing.T) {
	reader, writer := io.Pipe()
	w := &flushRecorder{httptest.NewRecorder(), make(chan struct{}, 1)}
	finished := make(chan struct{})
	go func() {
		defer close(finished)
		defer reader.Close()
		relayStream(w, reader, "public", false, nil)
	}()
	_, err := io.WriteString(writer, "data: {\"choices\":[]}\n\n")
	if err != nil {
		t.Fatal(err)
	}
	select {
	case <-w.first:
	case <-time.After(3 * time.Second):
		t.Error("first event was buffered")
	}
	if _, err := io.WriteString(writer, "data: [DONE]\n\n"); err != nil {
		t.Fatal(err)
	}
	writer.Close()
	<-finished
}

func TestFailoverBoundary(t *testing.T) {
	role := "data: {\"choices\":[{\"delta\":{\"role\":\"assistant\"}}]}\n\n"
	tool := "data: {\"choices\":[{\"delta\":{\"tool_calls\":[{\"index\":0}]}}]}\n\n"
	for _, tc := range []struct {
		name     string
		status   int
		first    string
		attempts int
		abort    bool
	}{
		{"503", 503, "", 2, false}, {"connect", 0, "", 2, false}, {"empty", 200, "", 2, false},
		{"400", 400, "", 1, false}, {"bad_event", 200, "data: broken\n\n", 1, false},
		{"role_only", 200, role, 1, true}, {"tool_fragment", 200, tool, 1, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			calls := 0
			var ids []string
			client := &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
				calls++
				ids = append(ids, r.Header.Get("X-Request-ID"))
				if r.Header.Get("X-Cogent-Run-ID") != "run_demo" {
					t.Fatal("missing run correlation")
				}
				status, body := tc.status, tc.first
				if calls == 2 {
					if r.URL.Host != "backup" {
						t.Fatal("retried same instance")
					}
					status, body = 200, role+"data: [DONE]\n\n"
				}
				if status == 0 {
					return nil, io.ErrUnexpectedEOF
				}
				return &http.Response{StatusCode: status, Header: http.Header{"Content-Type": {"text/event-stream"}}, Body: io.NopCloser(strings.NewReader(body))}, nil
			})}
			g := gateway{
				catalog:        stubCatalog{destination: instance{BaseURL: "http://primary"}, backup: instance{BaseURL: "http://backup"}},
				client:         client,
				internalSecret: testInternalSecret,
			}
			w := httptest.NewRecorder()
			req := newInternalChatRequest(`{"model":"public","messages":[{}],"stream":true}`, "tenant-a")
			req.Header.Set("X-Cogent-Run-ID", "run_demo")
			func() {
				defer func() {
					if v := recover(); (tc.abort && v != http.ErrAbortHandler) || (!tc.abort && v != nil) {
						t.Fatalf("unexpected abort: %v", v)
					}
				}()
				g.handler().ServeHTTP(w, req)
			}()
			if calls != tc.attempts || ids[0] == "" || ids[calls-1] != ids[0] {
				t.Fatalf("unexpected attempts: %v", ids)
			}
			if calls == 2 && (w.Code != 200 || len(w.Header().Get("X-Maas-Instance-ID")) != 24 || w.Header().Get("X-Maas-Instance") != "2" || !strings.Contains(w.Body.String(), "[DONE]")) {
				t.Fatal(w.Result())
			}
			if tc.abort && strings.Contains(w.Body.String(), "[DONE]") {
				t.Fatal("truncated stream marked complete")
			}
		})
	}
}

func TestCancellingClientClosesSilentUpstream(t *testing.T) {
	started, closed := make(chan struct{}), make(chan struct{})
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		io.Copy(io.Discard, r.Body)
		close(started)
		select {
		case <-r.Context().Done():
			close(closed)
		case <-time.After(5 * time.Second):
		}
	}))
	defer upstream.Close()
	g := gateway{
		catalog:        stubCatalog{destination: instance{BaseURL: upstream.URL}},
		client:         upstream.Client(),
		internalSecret: testInternalSecret,
	}
	server := httptest.NewServer(g.handler())
	defer server.Close()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	req, _ := http.NewRequestWithContext(ctx, "POST", server.URL+"/internal/v1/chat/completions", strings.NewReader(`{"model":"public","messages":[{}],"stream":true}`))
	req.Header.Set("X-Maas-Internal-Secret", testInternalSecret)
	req.Header.Set("X-Cogent-Tenant-ID", "tenant-a")
	go func() {
		resp, _ := server.Client().Do(req)
		if resp != nil {
			resp.Body.Close()
		}
	}()
	select {
	case <-started:
	case <-time.After(3 * time.Second):
		t.Fatal("upstream never started")
	}
	cancel()
	select {
	case <-closed:
	case <-time.After(3 * time.Second):
		t.Fatal("upstream still connected")
	}
}
