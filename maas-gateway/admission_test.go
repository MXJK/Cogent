package main

import (
	"bufio"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync"
	"testing"
	"time"
)

// memoryAdmitter mirrors the exact semantics of the Redis Lua admission scripts
// so multi-replica race tests run deterministically without an external daemon.
type memoryAdmitter struct {
	mu      sync.Mutex
	now     func() time.Time
	window  time.Duration
	lease   time.Duration
	offline bool
	reqs    map[string]map[string]time.Time // tenant -> reqID -> admittedAt
	tokens  map[string]map[string]int       // tenant -> reqID -> reservedOrActual
	leases  map[string]map[string]time.Time // tenant -> reqID -> expiresAt
}

func newMemoryAdmitter(window, lease time.Duration) *memoryAdmitter {
	return &memoryAdmitter{
		now:    time.Now,
		window: window,
		lease:  lease,
		reqs:   make(map[string]map[string]time.Time),
		tokens: make(map[string]map[string]int),
		leases: make(map[string]map[string]time.Time),
	}
}

func (m *memoryAdmitter) leaseTTL() time.Duration { return m.lease }

func (m *memoryAdmitter) pruneLocked(tenant string, now time.Time) {
	cutoff := now.Add(-m.window)
	for id, at := range m.reqs[tenant] {
		if !at.After(cutoff) {
			delete(m.reqs[tenant], id)
			delete(m.tokens[tenant], id)
		}
	}
	for id, exp := range m.leases[tenant] {
		if !exp.After(now) {
			delete(m.leases[tenant], id)
		}
	}
}

func (m *memoryAdmitter) admit(_ context.Context, req admissionRequest) (admissionDecision, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.offline {
		return admissionDecision{}, errAdmissionUnavailable
	}
	now := m.now()
	if m.reqs[req.Tenant] == nil {
		m.reqs[req.Tenant] = make(map[string]time.Time)
		m.tokens[req.Tenant] = make(map[string]int)
		m.leases[req.Tenant] = make(map[string]time.Time)
	}
	m.pruneLocked(req.Tenant, now)

	curRPM := len(m.reqs[req.Tenant])
	curTPM := 0
	for _, v := range m.tokens[req.Tenant] {
		curTPM += v
	}
	curConc := len(m.leases[req.Tenant])

	if req.Limits.Concurrency > 0 && curConc+1 > req.Limits.Concurrency {
		return admissionDecision{Allowed: false, Reason: "concurrency_limit_exceeded", RetryAfterMs: 1000, CurrentRPM: int64(curRPM), CurrentTPM: int64(curTPM), CurrentConc: int64(curConc)}, nil
	}
	if req.Limits.RPM > 0 && curRPM+1 > req.Limits.RPM {
		return admissionDecision{Allowed: false, Reason: "rpm_limit_exceeded", RetryAfterMs: 1000, CurrentRPM: int64(curRPM), CurrentTPM: int64(curTPM), CurrentConc: int64(curConc)}, nil
	}
	if req.Limits.TPM > 0 && curTPM+req.ReservedTokens > req.Limits.TPM {
		return admissionDecision{Allowed: false, Reason: "tpm_limit_exceeded", RetryAfterMs: 1000, CurrentRPM: int64(curRPM), CurrentTPM: int64(curTPM), CurrentConc: int64(curConc)}, nil
	}
	m.reqs[req.Tenant][req.RequestID] = now
	m.tokens[req.Tenant][req.RequestID] = req.ReservedTokens
	m.leases[req.Tenant][req.RequestID] = now.Add(m.lease)
	return admissionDecision{Allowed: true, Reason: "ok", CurrentRPM: int64(curRPM + 1), CurrentTPM: int64(curTPM + req.ReservedTokens), CurrentConc: int64(curConc + 1)}, nil
}

func (m *memoryAdmitter) renew(_ context.Context, tenant, requestID string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.offline {
		return errAdmissionUnavailable
	}
	if _, ok := m.leases[tenant][requestID]; ok {
		m.leases[tenant][requestID] = m.now().Add(m.lease)
	}
	return nil
}

func (m *memoryAdmitter) settle(_ context.Context, tenant, requestID string, usage *tokenUsage) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.offline {
		return errAdmissionUnavailable
	}
	delete(m.leases[tenant], requestID)
	if usage != nil {
		if _, ok := m.tokens[tenant][requestID]; ok {
			m.tokens[tenant][requestID] = usage.TotalTokens
		}
	}
	return nil
}

func (m *memoryAdmitter) snapshot(tenant string) (rpm, tpm, conc int) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.pruneLocked(tenant, m.now())
	for _, v := range m.tokens[tenant] {
		tpm += v
	}
	return len(m.reqs[tenant]), tpm, len(m.leases[tenant])
}

type memoryLedger struct {
	mu       sync.Mutex
	requests map[string]requestFinish
	attempts map[string]map[int]attemptRecord
}

func newMemoryLedger() *memoryLedger {
	return &memoryLedger{
		requests: make(map[string]requestFinish),
		attempts: make(map[string]map[int]attemptRecord),
	}
}

func (l *memoryLedger) startRequest(_ context.Context, req requestStart) error {
	l.mu.Lock()
	defer l.mu.Unlock()
	if _, exists := l.requests[req.RequestID]; !exists {
		l.requests[req.RequestID] = requestFinish{requestStart: req, Status: "in_flight"}
	}
	return nil
}

func (l *memoryLedger) finishRequest(_ context.Context, req requestFinish) error {
	l.mu.Lock()
	defer l.mu.Unlock()
	l.requests[req.RequestID] = req
	return nil
}

func (l *memoryLedger) recordAttempt(_ context.Context, att attemptRecord) error {
	l.mu.Lock()
	defer l.mu.Unlock()
	if l.attempts[att.RequestID] == nil {
		l.attempts[att.RequestID] = make(map[int]attemptRecord)
	}
	l.attempts[att.RequestID][att.Attempt] = att
	return nil
}

type multiTenantCatalog struct {
	tenants     map[string]access
	targetsList []instance
}

func (c multiTenantCatalog) authorize(_ context.Context, tenantID, alias string) (access, error) {
	a, ok := c.tenants[tenantID]
	if !ok {
		return access{}, nil
	}
	status := a.Status
	if status == "" {
		status = "active"
	}
	if alias == "" {
		a.Status = status
		return a, nil
	}
	out := access{Tenant: a.Tenant, Status: status, Limits: a.Limits}
	for _, m := range a.Models {
		if m.Alias == alias {
			out.Models = append(out.Models, m)
		}
	}
	return out, nil
}

func (c multiTenantCatalog) targets(context.Context, publication) ([]instance, error) {
	return c.targetsList, nil
}

func TestSharedQuotaAcrossTwoReplicasAndTenantIsolation(t *testing.T) {
	adm := newMemoryAdmitter(time.Minute, 15*time.Second)
	ledger := newMemoryLedger()
	cat := multiTenantCatalog{
		tenants: map[string]access{
			"tenant-a": {
				Tenant: "tenant-a",
				Limits: tenantLimits{RPM: 2, TPM: 500, Concurrency: 2},
				Models: []publication{{Alias: "demo", ModelID: "m1", Provider: "openai", Model: "internal", Revision: 1}},
			},
			"tenant-b": {
				Tenant: "tenant-b",
				Limits: tenantLimits{RPM: 5, TPM: 5000, Concurrency: 2},
				Models: []publication{{Alias: "demo", ModelID: "m1", Provider: "openai", Model: "internal", Revision: 1}},
			},
		},
		targetsList: []instance{{BaseURL: "http://fixture/v1"}},
	}
	client := &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
		return &http.Response{
			StatusCode: 200,
			Body:       io.NopCloser(strings.NewReader(`{"model":"internal","choices":[{"index":0,"message":{"role":"assistant","content":"ok"}}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}`)),
		}, nil
	})}
	gw1 := &gateway{catalog: cat, client: client, admitter: adm, ledger: ledger, gatewayID: "gw-1", internalSecret: testInternalSecret}
	gw2 := &gateway{catalog: cat, client: client, admitter: adm, ledger: ledger, gatewayID: "gw-2", internalSecret: testInternalSecret}

	post := func(gw *gateway, tenantID string, maxTokens int) *httptest.ResponseRecorder {
		body := fmt.Sprintf(`{"model":"demo","messages":[{"role":"user","content":"hi"}],"max_tokens":%d}`, maxTokens)
		req := newInternalChatRequest(body, tenantID)
		w := httptest.NewRecorder()
		gw.handler().ServeHTTP(w, req)
		return w
	}

	// Alternate across gw1 and gw2: first two succeed, third hits shared RPM=2.
	w1 := post(gw1, "tenant-a", 100)
	if w1.Code != 200 || w1.Header().Get("X-Maas-Gateway-ID") != "gw-1" {
		t.Fatalf("req1 failed: %d %s", w1.Code, w1.Body.String())
	}
	w2 := post(gw2, "tenant-a", 100)
	if w2.Code != 200 || w2.Header().Get("X-Maas-Gateway-ID") != "gw-2" {
		t.Fatalf("req2 failed: %d %s", w2.Code, w2.Body.String())
	}
	w3 := post(gw1, "tenant-a", 100)
	if w3.Code != 429 || w3.Header().Get("X-Maas-Limit-Reason") != "rpm_limit_exceeded" || w3.Header().Get("Retry-After") == "" {
		t.Fatalf("expected 429 rpm limit, got %d headers=%v body=%s", w3.Code, w3.Header(), w3.Body.String())
	}

	// Tenant B is unaffected and succeeds on both replicas.
	wb := post(gw2, "tenant-b", 100)
	if wb.Code != 200 {
		t.Fatalf("tenant B should not be affected: %d %s", wb.Code, wb.Body.String())
	}

	// Verify TPM was settled to actual (15 + 15 = 30), not left at reserved (~220).
	rpm, tpm, conc := adm.snapshot("tenant-a")
	if rpm != 2 || tpm != 30 || conc != 0 {
		t.Fatalf("unexpected tenant-a state: rpm=%d tpm=%d conc=%d", rpm, tpm, conc)
	}
}

func TestStreamIncludeUsageAndSettlementAndTruncatedUnknownRetention(t *testing.T) {
	adm := newMemoryAdmitter(time.Minute, 15*time.Second)
	ledger := newMemoryLedger()
	cat := multiTenantCatalog{
		tenants: map[string]access{
			"tenant-a": {
				Tenant: "tenant-a",
				Limits: tenantLimits{RPM: 10, TPM: 350, Concurrency: 1},
				Models: []publication{{Alias: "demo", ModelID: "m1", Provider: "openai", Model: "internal", Revision: 3}},
			},
		},
		targetsList: []instance{{BaseURL: "http://fixture/v1"}},
	}

	var sawUpstreamIncludeUsage []bool
	mode := "complete"
	client := &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
		var body map[string]any
		_ = json.NewDecoder(r.Body).Decode(&body)
		opts, _ := body["stream_options"].(map[string]any)
		inc, _ := opts["include_usage"].(bool)
		sawUpstreamIncludeUsage = append(sawUpstreamIncludeUsage, inc)

		var payload string
		if mode == "complete" {
			payload = "data: {\"model\":\"internal\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hi\"},\"finish_reason\":null}]}\n\n" +
				"data: {\"model\":\"internal\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n" +
				"data: {\"model\":\"internal\",\"choices\":[],\"usage\":{\"prompt_tokens\":12,\"completion_tokens\":8,\"total_tokens\":20}}\n\n" +
				"data: [DONE]\n\n"
		} else {
			payload = "data: {\"model\":\"internal\",\"choices\":[{\"index\":0,\"delta\":{\"tool_calls\":[{\"index\":0,\"id\":\"c1\",\"function\":{\"name\":\"Glob\",\"arguments\":\"{\\\"p\\\"\"}}]}}]}\n\n"
		}
		return &http.Response{
			StatusCode: 200,
			Header:     http.Header{"Content-Type": {"text/event-stream"}},
			Body:       io.NopCloser(strings.NewReader(payload)),
		}, nil
	})}
	gw := &gateway{catalog: cat, client: client, admitter: adm, ledger: ledger, gatewayID: "gw-1", internalSecret: testInternalSecret}

	// 1. Client does NOT request include_usage -> upstream MUST receive include_usage=true,
	// downstream MUST NOT receive usage-only chunk, yet TPM MUST settle from ~215 down to 20.
	req1 := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"hi"}],"stream":true,"max_tokens":200}`, "tenant-a")
	w1 := httptest.NewRecorder()
	gw.handler().ServeHTTP(w1, req1)
	if w1.Code != 200 || strings.Contains(w1.Body.String(), `"usage"`) || !strings.Contains(w1.Body.String(), "[DONE]") {
		t.Fatalf("include_usage=false violated: code=%d body=%s", w1.Code, w1.Body.String())
	}
	if len(sawUpstreamIncludeUsage) != 1 || !sawUpstreamIncludeUsage[0] {
		t.Fatalf("gateway must request upstream include_usage: %v", sawUpstreamIncludeUsage)
	}
	_, tpmAfter1, concAfter1 := adm.snapshot("tenant-a")
	if tpmAfter1 != 20 || concAfter1 != 0 {
		t.Fatalf("expected settled tpm=20 conc=0, got tpm=%d conc=%d", tpmAfter1, concAfter1)
	}

	// 2. Client DOES request include_usage=true -> downstream receives usage chunk with public alias.
	req2 := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"hi"}],"stream":true,"stream_options":{"include_usage":true},"max_tokens":200}`, "tenant-a")
	req2.Header.Set("X-Cogent-Run-ID", "run_1")
	req2.Header.Set("X-Cogent-Session-ID", "sess_1")
	w2 := httptest.NewRecorder()
	gw.handler().ServeHTTP(w2, req2)
	if w2.Code != 200 || !strings.Contains(w2.Body.String(), `"total_tokens":20`) || !strings.Contains(w2.Body.String(), `"model":"demo"`) {
		t.Fatalf("include_usage=true violated: code=%d body=%s", w2.Code, w2.Body.String())
	}
	rec2 := ledger.requests[w2.Header().Get("X-Request-ID")]
	if rec2.RunID != "run_1" || rec2.SessionID != "sess_1" || rec2.Usage == nil || rec2.Usage.TotalTokens != 20 {
		t.Fatalf("unexpected ledger record: %+v", rec2)
	}

	// 3. Truncated stream after tool fragment: aborts, releases concurrency slot, keeps reserved TPM (~215), marks unknown.
	mode = "truncate"
	req3 := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"hi"}],"stream":true,"max_tokens":200}`, "tenant-a")
	w3 := httptest.NewRecorder()
	panicked := false
	func() {
		defer func() {
			if recover() == http.ErrAbortHandler {
				panicked = true
			}
		}()
		gw.handler().ServeHTTP(w3, req3)
	}()
	if !panicked {
		t.Fatal("truncated committed stream must abort")
	}
	rec3 := ledger.requests[w3.Header().Get("X-Request-ID")]
	if rec3.Status != "failed" || rec3.Usage != nil || rec3.ReservedTokens < 200 {
		t.Fatalf("truncated stream must record unknown usage with reservation: %+v", rec3)
	}
	_, tpmAfter3, concAfter3 := adm.snapshot("tenant-a")
	if concAfter3 != 0 || tpmAfter3 != 40+rec3.ReservedTokens {
		t.Fatalf("expected conc=0 and reserved TPM retained (40+%d), got conc=%d tpm=%d", rec3.ReservedTokens, concAfter3, tpmAfter3)
	}

	// 4. Because reserved TPM stayed in window (40 + ~215 = ~255 / 350), a request needing 150 tokens is rejected with 429!
	mode = "complete"
	req4 := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"hi"}],"stream":true,"max_tokens":150}`, "tenant-a")
	w4 := httptest.NewRecorder()
	gw.handler().ServeHTTP(w4, req4)
	if w4.Code != 429 || w4.Header().Get("X-Maas-Limit-Reason") != "tpm_limit_exceeded" {
		t.Fatalf("expected 429 tpm_limit_exceeded after unknown reservation retention, got %d %v", w4.Code, w4.Header())
	}
}

func TestRedisUnavailableReturns503AndHealthzStillWorks(t *testing.T) {
	adm := newMemoryAdmitter(time.Minute, 15*time.Second)
	adm.offline = true
	cat := multiTenantCatalog{
		tenants: map[string]access{
			"tenant-a": {
				Tenant: "tenant-a",
				Models: []publication{{Alias: "demo", Model: "internal", Revision: 1}},
			},
		},
		targetsList: []instance{{BaseURL: "http://fixture/v1"}},
	}
	gw := &gateway{catalog: cat, admitter: adm, gatewayID: "gw-1", internalSecret: testInternalSecret}

	// GET /healthz does not require Redis admission.
	hReq := httptest.NewRequest("GET", "/healthz", nil)
	hw := httptest.NewRecorder()
	gw.handler().ServeHTTP(hw, hReq)
	if hw.Code != 200 {
		t.Fatalf("GET /healthz should still work: %d %s", hw.Code, hw.Body.String())
	}

	// POST /internal/v1/chat/completions MUST fail closed with 503 when Redis is unavailable.
	cReq := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`, "tenant-a")
	cw := httptest.NewRecorder()
	gw.handler().ServeHTTP(cw, cReq)
	if cw.Code != 503 || !strings.Contains(cw.Body.String(), "admission_unavailable") {
		t.Fatalf("expected 503 admission_unavailable, got %d %s", cw.Code, cw.Body.String())
	}
}

func TestConcurrencyLeaseExpiryRecoversAfterProcessLoss(t *testing.T) {
	now := time.Now()
	adm := newMemoryAdmitter(time.Minute, 5*time.Second)
	adm.now = func() time.Time { return now }

	// Simulate replica 1 admitting a request and then crashing (never calling settle/renew).
	dec1, err := adm.admit(context.Background(), admissionRequest{
		Tenant: "tenant-a", RequestID: "crashed-req", Limits: tenantLimits{Concurrency: 1}, ReservedTokens: 50,
	})
	if err != nil || !dec1.Allowed {
		t.Fatalf("initial admit failed: %+v %v", dec1, err)
	}
	// Before TTL expires, replica 2 sees the concurrency limit reached.
	dec2, err := adm.admit(context.Background(), admissionRequest{
		Tenant: "tenant-a", RequestID: "blocked-req", Limits: tenantLimits{Concurrency: 1}, ReservedTokens: 50,
	})
	if err != nil || dec2.Allowed || dec2.Reason != "concurrency_limit_exceeded" {
		t.Fatalf("expected concurrency rejection before lease expiry: %+v %v", dec2, err)
	}
	// After TTL elapses, replica 2 automatically reclaims the expired lease.
	now = now.Add(6 * time.Second)
	dec3, err := adm.admit(context.Background(), admissionRequest{
		Tenant: "tenant-a", RequestID: "recovered-req", Limits: tenantLimits{Concurrency: 1}, ReservedTokens: 50,
	})
	if err != nil || !dec3.Allowed {
		t.Fatalf("expected lease recovery after TTL expiry: %+v %v", dec3, err)
	}
}

func TestFailoverRecordsTwoAttemptsAndSingleRequest(t *testing.T) {
	adm := newMemoryAdmitter(time.Minute, 15*time.Second)
	ledger := newMemoryLedger()
	cat := multiTenantCatalog{
		tenants: map[string]access{
			"tenant-a": {
				Tenant: "tenant-a",
				Limits: tenantLimits{RPM: 10, TPM: 1000, Concurrency: 2},
				Models: []publication{{Alias: "demo", ModelID: "m1", Provider: "openai", Model: "internal", Revision: 1}},
			},
		},
		targetsList: []instance{{BaseURL: "http://primary/v1"}, {BaseURL: "http://backup/v1"}},
	}
	calls := 0
	client := &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
		calls++
		if calls == 1 {
			return &http.Response{StatusCode: 503, Body: io.NopCloser(strings.NewReader(""))}, nil
		}
		return &http.Response{
			StatusCode: 200,
			Body:       io.NopCloser(strings.NewReader(`{"model":"internal","choices":[{"index":0,"message":{"role":"assistant","content":"ok"}}],"usage":{"prompt_tokens":11,"completion_tokens":4,"total_tokens":15}}`)),
		}, nil
	})}
	gw := &gateway{catalog: cat, client: client, admitter: adm, ledger: ledger, gatewayID: "gw-1", internalSecret: testInternalSecret}
	req := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"hi"}],"max_tokens":50}`, "tenant-a")
	w := httptest.NewRecorder()
	gw.handler().ServeHTTP(w, req)
	if w.Code != 200 {
		t.Fatalf("expected failover success: %d %s", w.Code, w.Body.String())
	}
	reqID := w.Header().Get("X-Request-ID")
	if len(ledger.requests) != 1 || len(ledger.attempts[reqID]) != 2 {
		t.Fatalf("expected 1 request and 2 attempts, got requests=%d attempts=%d", len(ledger.requests), len(ledger.attempts[reqID]))
	}
	if ledger.attempts[reqID][1].Status != "failed" || ledger.attempts[reqID][1].HTTPStatus != 503 ||
		ledger.attempts[reqID][2].Status != "completed" || ledger.attempts[reqID][2].HTTPStatus != 200 {
		t.Fatalf("unexpected attempt statuses: %+v", ledger.attempts[reqID])
	}
	if ledger.requests[reqID].Usage == nil || ledger.requests[reqID].Usage.TotalTokens != 15 {
		t.Fatalf("unexpected request usage: %+v", ledger.requests[reqID])
	}
}

func TestRedisRESPClientEvalFallbackAndAuth(t *testing.T) {
	var seen []string
	var mu sync.Mutex
	var wg sync.WaitGroup

	client, err := newRedisClient("redis://:secret@127.0.0.1:6379/2")
	if err != nil {
		t.Fatal(err)
	}
	client.dialFn = func(context.Context) (net.Conn, error) {
		cConn, sConn := net.Pipe()
		wg.Add(1)
		go func() {
			defer wg.Done()
			defer sConn.Close()
			r := bufio.NewReader(sConn)
			for {
				val, err := readRESPValue(r)
				if err != nil {
					return
				}
				arr := val.([]any)
				cmd := strings.ToUpper(arr[0].(string))
				mu.Lock()
				seen = append(seen, cmd)
				mu.Unlock()
				switch cmd {
				case "AUTH":
					io.WriteString(sConn, "+OK\r\n")
				case "SELECT":
					io.WriteString(sConn, "+OK\r\n")
				case "EVALSHA":
					io.WriteString(sConn, "-NOSCRIPT No matching script\r\n")
				case "EVAL":
					io.WriteString(sConn, "*6\r\n:1\r\n$2\r\nok\r\n:0\r\n:1\r\n:50\r\n:1\r\n")
				default:
					io.WriteString(sConn, "-ERR unknown "+cmd+"\r\n")
				}
			}
		}()
		return cConn, nil
	}
	defer client.close()

	adm := newRedisAdmitter(client, time.Minute, 10*time.Second)
	dec, err := adm.admit(context.Background(), admissionRequest{
		Tenant: "t1", RequestID: "r1", Limits: tenantLimits{RPM: 5, TPM: 100, Concurrency: 1}, ReservedTokens: 50,
	})
	if err != nil || !dec.Allowed || dec.CurrentTPM != 50 || dec.CurrentConc != 1 {
		t.Fatalf("unexpected admit decision: %+v %v", dec, err)
	}
	client.close()
	wg.Wait()

	mu.Lock()
	got := strings.Join(seen, ",")
	mu.Unlock()
	if got != "AUTH,SELECT,EVALSHA,EVAL" {
		t.Fatalf("unexpected redis command sequence: %s", got)
	}

	// Verify dial failure fails closed.
	badClient, err := newRedisClient("redis://127.0.0.1:" + strconv.Itoa(1))
	if err != nil {
		t.Fatal(err)
	}
	badClient.dialFn = func(context.Context) (net.Conn, error) {
		return nil, errors.New("connection refused")
	}
	defer badClient.close()
	_, err = newRedisAdmitter(badClient, time.Minute, 10*time.Second).admit(context.Background(), admissionRequest{Tenant: "t1", RequestID: "r2", ReservedTokens: 10})
	if err == nil || errors.Is(err, errAdmissionUnavailable) {
		t.Fatalf("expected dial error on unreachable redis, got %v", err)
	}
}

func TestCombinedChunkUsageStrippedWhenIncludeUsageFalse(t *testing.T) {
	w := httptest.NewRecorder()
	var settled *tokenUsage
	stream := "data: {\"model\":\"internal\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":9,\"completion_tokens\":3,\"total_tokens\":12}}\n\ndata: [DONE]\n\n"
	outcome, failure := relayStream(w, strings.NewReader(stream), "public", false, func(u *tokenUsage) {
		settled = u
	})
	if failure != nil || outcome.aborted || settled == nil || settled.TotalTokens != 12 {
		t.Fatalf("expected settled usage 12, got outcome=%+v settled=%+v failure=%+v", outcome, settled, failure)
	}
	if strings.Contains(w.Body.String(), `"usage"`) || !strings.Contains(w.Body.String(), `"content":"ok"`) || !strings.Contains(w.Body.String(), `"model":"public"`) {
		t.Fatalf("combined chunk usage must be stripped while preserving content: %s", w.Body.String())
	}
}
