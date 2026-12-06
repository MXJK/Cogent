package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func threeInstanceCatalog() multiTenantCatalog {
	return multiTenantCatalog{
		tenants: map[string]access{
			"tenant-a": {
				Tenant: "tenant-a",
				Limits: tenantLimits{RPM: 1000, TPM: 1000000, Concurrency: 100},
				Models: []publication{{Alias: "demo", ModelID: "m1", Provider: "openai", Model: "internal", Revision: 1}},
			},
		},
		targetsList: []instance{
			{BaseURL: "http://inst-1:8081/v1"},
			{BaseURL: "http://inst-2:8081/v1"},
			{BaseURL: "http://inst-3:8081/v1"},
		},
	}
}

func okJSONResponse() *http.Response {
	return &http.Response{
		StatusCode: 200,
		Header:     http.Header{"Content-Type": {"application/json"}},
		Body:       io.NopCloser(strings.NewReader(`{"model":"internal","choices":[{"index":0,"message":{"role":"assistant","content":"ok"}}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15}}`)),
	}
}

func TestRoundRobinCyclesEvenlyAcrossHealthyInstances(t *testing.T) {
	cat := threeInstanceCatalog()
	metrics := newGatewayMetrics("gw-rr", policyRoundRobin)
	bal := newInstanceBalancer(balancerConfig{Policy: policyRoundRobin, Metrics: metrics})
	var hosts []string
	client := &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
		hosts = append(hosts, r.URL.Host)
		return okJSONResponse(), nil
	})}
	gw := &gateway{catalog: cat, client: client, balancer: bal, metrics: metrics, gatewayID: "gw-rr", internalSecret: testInternalSecret}

	for range 6 {
		req := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`, "tenant-a")
		w := httptest.NewRecorder()
		gw.handler().ServeHTTP(w, req)
		if w.Code != 200 || w.Header().Get("X-Maas-LB-Policy") != policyRoundRobin {
			t.Fatalf("unexpected response: %d headers=%v", w.Code, w.Header())
		}
	}
	want := "inst-1:8081,inst-2:8081,inst-3:8081,inst-1:8081,inst-2:8081,inst-3:8081"
	if got := strings.Join(hosts, ","); got != want {
		t.Fatalf("round robin order = %s, want %s", got, want)
	}
}

func TestP2CPrefersLowerInFlightInstance(t *testing.T) {
	cat := threeInstanceCatalog()
	metrics := newGatewayMetrics("gw-p2c", policyP2C)
	bal := newInstanceBalancer(balancerConfig{Policy: policyP2C, Metrics: metrics})

	// Hold 4 active requests directly on inst-3 via leases to simulate a slow instance.
	var held []*instanceLease
	for range 4 {
		lease, ok := bal.acquire("demo", []instance{{BaseURL: "http://inst-3:8081/v1"}}, nil)
		if !ok {
			t.Fatal("failed to acquire lease on inst-3")
		}
		held = append(held, lease)
	}

	counts := make(map[string]int)
	client := &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
		counts[r.URL.Host]++
		return okJSONResponse(), nil
	})}
	gw := &gateway{catalog: cat, client: client, balancer: bal, metrics: metrics, gatewayID: "gw-p2c", internalSecret: testInternalSecret}

	// With inst-3 at in_flight=4 and inst-1/inst-2 at in_flight=0, EVERY 2-choice sample
	// containing inst-3 picks the other instance, so inst-3 MUST receive 0 requests!
	for range 60 {
		req := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`, "tenant-a")
		w := httptest.NewRecorder()
		gw.handler().ServeHTTP(w, req)
		if w.Code != 200 || w.Header().Get("X-Maas-LB-Policy") != policyP2C {
			t.Fatalf("unexpected response: %d", w.Code)
		}
	}
	if counts["inst-3:8081"] != 0 {
		t.Fatalf("P2C should avoid heavily loaded inst-3, got counts=%v", counts)
	}
	if counts["inst-1:8081"] == 0 || counts["inst-2:8081"] == 0 {
		t.Fatalf("P2C should distribute across idle instances, got counts=%v", counts)
	}

	for _, lease := range held {
		lease.release(outcomeSuccess)
	}
	for _, st := range bal.snapshot() {
		if st.InFlight != 0 {
			t.Fatalf("in-flight leaked on %s: %d", st.Host, st.InFlight)
		}
		if st.Host == "inst-3:8081" && st.PeakInFlight != 4 {
			t.Fatalf("expected peak in-flight 4 on inst-3, got %d", st.PeakInFlight)
		}
	}
}

func TestInstanceEjectionHalfOpenProbeAndRecovery(t *testing.T) {
	now := time.Date(2026, 12, 2, 12, 0, 0, 0, time.UTC)
	var clockMu sync.Mutex
	clock := func() time.Time {
		clockMu.Lock()
		defer clockMu.Unlock()
		return now
	}
	advance := func(d time.Duration) {
		clockMu.Lock()
		now = now.Add(d)
		clockMu.Unlock()
	}

	cat := threeInstanceCatalog()
	metrics := newGatewayMetrics("gw-eject", policyRoundRobin)
	bal := newInstanceBalancer(balancerConfig{
		Policy:                   policyRoundRobin,
		EjectConsecutiveFailures: 2,
		EjectDuration:            10 * time.Second,
		HalfOpenSuccesses:        1,
		Now:                      clock,
		Metrics:                  metrics,
	})

	var inst3Broken atomic.Bool
	inst3Broken.Store(true)
	var inst3Calls atomic.Int64

	client := &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
		if r.URL.Host == "inst-3:8081" {
			inst3Calls.Add(1)
			if inst3Broken.Load() {
				return &http.Response{StatusCode: 503, Body: io.NopCloser(strings.NewReader(""))}, nil
			}
		}
		return okJSONResponse(), nil
	})}
	gw := &gateway{catalog: cat, client: client, balancer: bal, metrics: metrics, gatewayID: "gw-eject", internalSecret: testInternalSecret}

	send := func() *httptest.ResponseRecorder {
		req := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`, "tenant-a")
		w := httptest.NewRecorder()
		gw.handler().ServeHTTP(w, req)
		return w
	}

	// Send 6 requests with round-robin: inst-3 gets hit twice, fails with 503 each time
	// (client still gets 200 via failover!), and is ejected after 2 consecutive failures.
	for i := range 6 {
		w := send()
		if w.Code != 200 {
			t.Fatalf("req %d expected failover 200, got %d %s", i, w.Code, w.Body.String())
		}
	}
	if got := inst3Calls.Load(); got != 2 {
		t.Fatalf("expected 2 failures before ejection, got %d calls to inst-3", got)
	}

	// While ejected, 10 more requests must NEVER touch inst-3.
	for range 10 {
		w := send()
		if w.Code != 200 || w.Header().Get("X-Maas-Attempt") != "1" {
			t.Fatalf("expected clean attempt-1 on healthy pool while inst-3 ejected: code=%d attempt=%s", w.Code, w.Header().Get("X-Maas-Attempt"))
		}
	}
	if got := inst3Calls.Load(); got != 2 {
		t.Fatalf("ejected inst-3 received traffic during cooldown: calls=%d", got)
	}

	// Advance past cooldown while inst-3 is STILL broken -> half-open probe fails, re-ejects,
	// and request still succeeds via attempt-2 failover!
	advance(11 * time.Second)
	wProbeFail := send()
	if wProbeFail.Code != 200 || wProbeFail.Header().Get("X-Maas-Attempt") != "2" {
		t.Fatalf("failed half-open probe should fail over cleanly: code=%d attempt=%s", wProbeFail.Code, wProbeFail.Header().Get("X-Maas-Attempt"))
	}
	if got := inst3Calls.Load(); got != 3 {
		t.Fatalf("expected single half-open probe call (total 3), got %d", got)
	}
	// Immediately after failed probe, inst-3 is re-ejected and skipped again.
	for range 4 {
		w := send()
		if w.Code != 200 || w.Header().Get("X-Maas-Attempt") != "1" {
			t.Fatalf("expected inst-3 skipped after failed probe: code=%d attempt=%s", w.Code, w.Header().Get("X-Maas-Attempt"))
		}
	}
	if got := inst3Calls.Load(); got != 3 {
		t.Fatalf("re-ejected inst-3 should receive no traffic, got %d", got)
	}

	// Now fix inst-3 and advance past cooldown -> half-open probe succeeds and recovers inst-3!
	inst3Broken.Store(false)
	advance(11 * time.Second)
	wProbeOK := send()
	if wProbeOK.Code != 200 || wProbeOK.Header().Get("X-Maas-Instance") != "3" || wProbeOK.Header().Get("X-Maas-Attempt") != "1" {
		t.Fatalf("expected successful half-open probe on inst-3: code=%d headers=%v", wProbeOK.Code, wProbeOK.Header())
	}
	if got := inst3Calls.Load(); got != 4 {
		t.Fatalf("expected probe call 4, got %d", got)
	}

	// Verify inst-3 is healthy again and receives round-robin traffic.
	for range 3 {
		send()
	}
	if got := inst3Calls.Load(); got < 5 {
		t.Fatalf("expected recovered inst-3 to receive traffic again, got %d", got)
	}

	// Check metrics reflect 2 ejections, 1 failed probe, 1 successful probe, 1 recovery, healthy=1.
	mw := httptest.NewRecorder()
	gw.handler().ServeHTTP(mw, httptest.NewRequest("GET", "/metrics", nil))
	body := mw.Body.String()
	for _, want := range []string{
		`maas_upstream_ejections_total{gateway_id="gw-eject",instance_id="`,
		`upstream_host="inst-3:8081"} 2`,
		`upstream_host="inst-3:8081",result="failure"} 1`,
		`upstream_host="inst-3:8081",result="success"} 1`,
		`maas_upstream_recoveries_total{gateway_id="gw-eject",instance_id="`,
		`upstream_host="inst-3:8081",state="healthy"} 1`,
		`maas_upstream_retries_total{gateway_id="gw-eject",alias="demo",reason="upstream_503"} 3`,
	} {
		if !strings.Contains(body, want) {
			t.Fatalf("metrics missing %q:\n%s", want, body)
		}
	}
}

func TestClientErrorsAndCancellationsDoNotEjectInstance(t *testing.T) {
	cat := multiTenantCatalog{
		tenants:     threeInstanceCatalog().tenants,
		targetsList: []instance{{BaseURL: "http://inst-1:8081/v1"}},
	}
	metrics := newGatewayMetrics("gw-neutral", policyP2C)
	bal := newInstanceBalancer(balancerConfig{
		Policy:                   policyP2C,
		EjectConsecutiveFailures: 2,
		EjectDuration:            10 * time.Second,
		Metrics:                  metrics,
	})

	mode := "400"
	client := &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
		if mode == "400" {
			return &http.Response{StatusCode: 400, Body: io.NopCloser(strings.NewReader(`{"error":"bad"}`))}, nil
		}
		<-r.Context().Done()
		return nil, r.Context().Err()
	})}
	gw := &gateway{catalog: cat, client: client, balancer: bal, metrics: metrics, gatewayID: "gw-neutral", internalSecret: testInternalSecret}

	// 4 consecutive client 400 responses must NOT eject the instance.
	for range 4 {
		req := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"bad"}]}`, "tenant-a")
		w := httptest.NewRecorder()
		gw.handler().ServeHTTP(w, req)
		if w.Code != 400 {
			t.Fatalf("expected 400, got %d", w.Code)
		}
	}

	// 3 consecutive client cancellations must NOT eject the instance.
	mode = "cancel"
	for range 3 {
		ctx, cancel := context.WithCancel(context.Background())
		req := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"cancel"}]}`, "tenant-a").WithContext(ctx)
		go func() {
			time.Sleep(5 * time.Millisecond)
			cancel()
		}()
		w := httptest.NewRecorder()
		gw.handler().ServeHTTP(w, req)
	}

	snaps := bal.snapshot()
	if len(snaps) != 1 || snaps[0].Status != healthHealthy || snaps[0].ConsecutiveFailures != 0 || snaps[0].InFlight != 0 {
		t.Fatalf("4xx/cancel must not eject or leak in-flight: %+v", snaps)
	}
}

func TestMidStreamTruncationEjectsAfterThresholdAndReleasesInFlight(t *testing.T) {
	cat := threeInstanceCatalog()
	cat.targetsList = []instance{{BaseURL: "http://inst-1:8081/v1"}, {BaseURL: "http://inst-2:8081/v1"}}
	metrics := newGatewayMetrics("gw-trunc", policyRoundRobin)
	bal := newInstanceBalancer(balancerConfig{
		Policy:                   policyRoundRobin,
		EjectConsecutiveFailures: 2,
		EjectDuration:            30 * time.Second,
		Metrics:                  metrics,
	})

	client := &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
		if r.URL.Host == "inst-1:8081" {
			trunc := "data: {\"model\":\"internal\",\"choices\":[{\"index\":0,\"delta\":{\"tool_calls\":[{\"index\":0,\"id\":\"c1\",\"function\":{\"name\":\"Glob\",\"arguments\":\"{\\\"p\\\"\"}}]}}]}\n\n"
			return &http.Response{
				StatusCode: 200,
				Header:     http.Header{"Content-Type": {"text/event-stream"}},
				Body:       io.NopCloser(strings.NewReader(trunc)),
			}, nil
		}
		ok := "data: {\"model\":\"internal\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n"
		return &http.Response{
			StatusCode: 200,
			Header:     http.Header{"Content-Type": {"text/event-stream"}},
			Body:       io.NopCloser(strings.NewReader(ok)),
		}, nil
	})}
	gw := &gateway{catalog: cat, client: client, balancer: bal, metrics: metrics, gatewayID: "gw-trunc", internalSecret: testInternalSecret}

	aborts := 0
	for range 6 {
		req := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"hi"}],"stream":true}`, "tenant-a")
		w := httptest.NewRecorder()
		func() {
			defer func() {
				if recover() == http.ErrAbortHandler {
					aborts++
				}
			}()
			gw.handler().ServeHTTP(w, req)
		}()
	}
	if aborts != 2 {
		t.Fatalf("expected inst-1 to be ejected after 2 mid-stream aborts, got aborts=%d", aborts)
	}
	for _, st := range bal.snapshot() {
		if st.InFlight != 0 {
			t.Fatalf("in-flight leaked after abort panic on %s: %d", st.Host, st.InFlight)
		}
		if st.Host == "inst-1:8081" && st.Status != healthEjected {
			t.Fatalf("expected inst-1 ejected, got %s", st.Status)
		}
	}
}

func TestPanicFallbackWhenAllInstancesEjected(t *testing.T) {
	cat := multiTenantCatalog{
		tenants:     threeInstanceCatalog().tenants,
		targetsList: []instance{{BaseURL: "http://inst-1:8081/v1"}, {BaseURL: "http://inst-2:8081/v1"}},
	}
	bal := newInstanceBalancer(balancerConfig{
		Policy:                   policyRoundRobin,
		EjectConsecutiveFailures: 1,
		EjectDuration:            time.Hour,
	})
	down := true
	client := &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
		if down {
			return &http.Response{StatusCode: 503, Body: io.NopCloser(strings.NewReader(""))}, nil
		}
		return okJSONResponse(), nil
	})}
	gw := &gateway{catalog: cat, client: client, balancer: bal, gatewayID: "gw-panic", internalSecret: testInternalSecret}

	// First request fails on both inst-1 and inst-2 -> both ejected.
	req1 := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`, "tenant-a")
	w1 := httptest.NewRecorder()
	gw.handler().ServeHTTP(w1, req1)
	if w1.Code != 503 {
		t.Fatalf("expected 503 when all instances down, got %d", w1.Code)
	}

	// Bring instances back before cooldown expires -> panic fallback still routes and recovers!
	down = false
	req2 := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"hi"}]}`, "tenant-a")
	w2 := httptest.NewRecorder()
	gw.handler().ServeHTTP(w2, req2)
	if w2.Code != 200 {
		t.Fatalf("panic fallback should succeed when upstreams recover, got %d %s", w2.Code, w2.Body.String())
	}
}

func TestPrometheusMetricsAndFirstContentDeltaAndHealthz(t *testing.T) {
	adm := newMemoryAdmitter(time.Minute, 15*time.Second)
	metrics := newGatewayMetrics("gw-metrics", policyP2C)
	bal := newInstanceBalancer(balancerConfig{Policy: policyP2C, Metrics: metrics})
	cat := multiTenantCatalog{
		tenants:     threeInstanceCatalog().tenants,
		targetsList: []instance{{BaseURL: "http://inst-1:8081/v1"}},
	}

	client := &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
		pr, pw := io.Pipe()
		go func() {
			defer pw.Close()
			io.WriteString(pw, "data: {\"model\":\"internal\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\"},\"finish_reason\":null}]}\n\n")
			time.Sleep(15 * time.Millisecond)
			io.WriteString(pw, "data: {\"model\":\"internal\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello\"},\"finish_reason\":null}]}\n\n")
			io.WriteString(pw, "data: {\"model\":\"internal\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n")
			io.WriteString(pw, "data: {\"model\":\"internal\",\"choices\":[],\"usage\":{\"prompt_tokens\":7,\"completion_tokens\":3,\"total_tokens\":10}}\n\n")
			io.WriteString(pw, "data: [DONE]\n\n")
		}()
		return &http.Response{
			StatusCode: 200,
			Header:     http.Header{"Content-Type": {"text/event-stream"}},
			Body:       pr,
		}, nil
	})}
	gw := &gateway{catalog: cat, client: client, admitter: adm, balancer: bal, metrics: metrics, gatewayID: "gw-metrics", internalSecret: testInternalSecret}

	// Check /healthz exposes lb_policy.
	hw := httptest.NewRecorder()
	gw.handler().ServeHTTP(hw, httptest.NewRequest("GET", "/healthz", nil))
	var health map[string]string
	if err := json.Unmarshal(hw.Body.Bytes(), &health); err != nil {
		t.Fatal(err)
	}
	if health["gateway_id"] != "gw-metrics" || health["lb_policy"] != policyP2C {
		t.Fatalf("unexpected healthz payload: %v", health)
	}

	// Execute streaming request.
	req := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"hi"}],"stream":true}`, "tenant-a")
	w := httptest.NewRecorder()
	gw.handler().ServeHTTP(w, req)
	if w.Code != 200 {
		t.Fatalf("stream failed: %d %s", w.Code, w.Body.String())
	}

	mw := httptest.NewRecorder()
	gw.handler().ServeHTTP(mw, httptest.NewRequest("GET", "/metrics", nil))
	if mw.Code != 200 || !strings.Contains(mw.Header().Get("Content-Type"), "text/plain") {
		t.Fatalf("unexpected /metrics response: code=%d ct=%s", mw.Code, mw.Header().Get("Content-Type"))
	}
	body := mw.Body.String()
	for _, want := range []string{
		`# TYPE maas_gateway_info gauge`,
		`maas_gateway_info{gateway_id="gw-metrics",lb_policy="p2c"} 1`,
		`maas_requests_total{gateway_id="gw-metrics",alias="demo",status="completed",http_status="200"} 1`,
		`maas_admission_decisions_total{gateway_id="gw-metrics",tenant="tenant-a",decision="allowed",reason="ok"} 1`,
		`maas_usage_tokens_total{gateway_id="gw-metrics",tenant="tenant-a",alias="demo",kind="total"} 10`,
		`maas_first_content_delta_seconds_count{gateway_id="gw-metrics",alias="demo",instance_id="`,
		`upstream_host="inst-1:8081"} 1`,
		`maas_request_duration_seconds_bucket{gateway_id="gw-metrics",alias="demo",stream="true",status="completed",le="+Inf"} 1`,
		`maas_upstream_in_flight{gateway_id="gw-metrics",instance_id="`,
		`upstream_host="inst-1:8081"} 0`,
	} {
		if !strings.Contains(body, want) {
			t.Fatalf("missing metric line %q:\n%s", want, body)
		}
	}
}

func TestBalancerConcurrentRaceSafety(t *testing.T) {
	adm := newMemoryAdmitter(time.Minute, 15*time.Second)
	metrics := newGatewayMetrics("gw-race", policyP2C)
	bal := newInstanceBalancer(balancerConfig{
		Policy:                   policyP2C,
		EjectConsecutiveFailures: 3,
		EjectDuration:            50 * time.Millisecond,
		HalfOpenSuccesses:        1,
		Metrics:                  metrics,
	})
	cat := threeInstanceCatalog()
	var counter atomic.Int64
	client := &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
		n := counter.Add(1)
		if r.URL.Host == "inst-3:8081" && n%3 == 0 {
			return &http.Response{StatusCode: 503, Body: io.NopCloser(strings.NewReader(""))}, nil
		}
		if r.URL.Host == "inst-3:8081" {
			time.Sleep(5 * time.Millisecond)
		} else {
			time.Sleep(1 * time.Millisecond)
		}
		return okJSONResponse(), nil
	})}
	gw := &gateway{catalog: cat, client: client, admitter: adm, balancer: bal, metrics: metrics, gatewayID: "gw-race", internalSecret: testInternalSecret}

	var wg sync.WaitGroup
	for g := range 16 {
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			for range 10 {
				if id%4 == 0 {
					mw := httptest.NewRecorder()
					gw.handler().ServeHTTP(mw, httptest.NewRequest("GET", "/metrics", nil))
				}
				req := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"race"}]}`, "tenant-a")
				w := httptest.NewRecorder()
				gw.handler().ServeHTTP(w, req)
			}
		}(g)
	}
	wg.Wait()

	for _, st := range bal.snapshot() {
		if st.InFlight != 0 {
			t.Fatalf("in-flight leaked after concurrent load on %s: %d", st.Host, st.InFlight)
		}
	}
}

func TestHalfOpenAllowsOnlySingleConcurrentProbe(t *testing.T) {
	now := time.Date(2026, 12, 2, 12, 0, 0, 0, time.UTC)
	var clockMu sync.Mutex
	clock := func() time.Time {
		clockMu.Lock()
		defer clockMu.Unlock()
		return now
	}
	advance := func(d time.Duration) {
		clockMu.Lock()
		now = now.Add(d)
		clockMu.Unlock()
	}

	cat := threeInstanceCatalog()
	metrics := newGatewayMetrics("gw-probe", policyP2C)
	bal := newInstanceBalancer(balancerConfig{
		Policy:                   policyP2C,
		EjectConsecutiveFailures: 1,
		EjectDuration:            10 * time.Second,
		HalfOpenSuccesses:        1,
		Now:                      clock,
		Metrics:                  metrics,
	})

	// Eject inst-3 directly via one failed lease.
	lease, ok := bal.acquire("demo", []instance{{BaseURL: "http://inst-3:8081/v1"}}, nil)
	if !ok {
		t.Fatal("failed to acquire inst-3")
	}
	lease.release(outcomeFailure)

	advance(11 * time.Second) // inst-3 is now due for a single half-open probe.

	probeEntered := make(chan struct{})
	releaseProbe := make(chan struct{})
	var inst3Concurrent atomic.Int64
	var inst3MaxConcurrent atomic.Int64
	var inst3Total atomic.Int64

	client := &http.Client{Transport: roundTrip(func(r *http.Request) (*http.Response, error) {
		if r.URL.Host == "inst-3:8081" {
			cur := inst3Concurrent.Add(1)
			for {
				prev := inst3MaxConcurrent.Load()
				if cur <= prev || inst3MaxConcurrent.CompareAndSwap(prev, cur) {
					break
				}
			}
			if inst3Total.Add(1) == 1 {
				close(probeEntered)
				<-releaseProbe
			}
			inst3Concurrent.Add(-1)
		}
		return okJSONResponse(), nil
	})}
	gw := &gateway{catalog: cat, client: client, balancer: bal, metrics: metrics, gatewayID: "gw-probe", internalSecret: testInternalSecret}

	// Start the probe request in background.
	probeDone := make(chan int, 1)
	go func() {
		req := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"probe"}]}`, "tenant-a")
		w := httptest.NewRecorder()
		gw.handler().ServeHTTP(w, req)
		probeDone <- w.Code
	}()

	<-probeEntered

	// While probe is in-flight, 8 concurrent requests must bypass inst-3 completely.
	var wg sync.WaitGroup
	for range 8 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			req := newInternalChatRequest(`{"model":"demo","messages":[{"role":"user","content":"normal"}]}`, "tenant-a")
			w := httptest.NewRecorder()
			gw.handler().ServeHTTP(w, req)
			if w.Code != 200 {
				t.Errorf("concurrent request failed: %d", w.Code)
			}
		}()
	}
	wg.Wait()

	if inst3Total.Load() != 1 || inst3MaxConcurrent.Load() != 1 {
		t.Fatalf("expected exactly 1 concurrent probe on inst-3 while half-open, got total=%d max=%d",
			inst3Total.Load(), inst3MaxConcurrent.Load())
	}

	close(releaseProbe)
	if code := <-probeDone; code != 200 {
		t.Fatalf("probe failed: %d", code)
	}
}

