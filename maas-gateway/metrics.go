package main

import (
	"fmt"
	"io"
	"math"
	"net/http"
	"sort"
	"strconv"
	"strings"
	"sync"
)

var defaultLatencyBuckets = []float64{
	0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0,
}

type metricLabel struct {
	name  string
	value string
}

func escapePromLabel(v string) string {
	var b strings.Builder
	b.Grow(len(v))
	for i := 0; i < len(v); i++ {
		switch v[i] {
		case '\\':
			b.WriteString(`\\`)
		case '"':
			b.WriteString(`\"`)
		case '\n':
			b.WriteString(`\n`)
		default:
			b.WriteByte(v[i])
		}
	}
	return b.String()
}

func formatLabelSet(labels ...metricLabel) string {
	if len(labels) == 0 {
		return ""
	}
	var b strings.Builder
	for i, lbl := range labels {
		if i > 0 {
			b.WriteByte(',')
		}
		b.WriteString(lbl.name)
		b.WriteString(`="`)
		b.WriteString(escapePromLabel(lbl.value))
		b.WriteByte('"')
	}
	return b.String()
}

type counterVec struct {
	name   string
	help   string
	mu     sync.RWMutex
	values map[string]uint64
}

func newCounterVec(name, help string) *counterVec {
	return &counterVec{name: name, help: help, values: make(map[string]uint64)}
}

func (c *counterVec) add(delta uint64, labels ...metricLabel) {
	if c == nil || delta == 0 {
		return
	}
	key := formatLabelSet(labels...)
	c.mu.Lock()
	c.values[key] += delta
	c.mu.Unlock()
}

func (c *counterVec) writeTo(w io.Writer) {
	if c == nil {
		return
	}
	c.mu.RLock()
	keys := make([]string, 0, len(c.values))
	for k := range c.values {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	vals := make([]uint64, len(keys))
	for i, k := range keys {
		vals[i] = c.values[k]
	}
	c.mu.RUnlock()

	fmt.Fprintf(w, "# HELP %s %s\n# TYPE %s counter\n", c.name, c.help, c.name)
	for i, k := range keys {
		if k == "" {
			fmt.Fprintf(w, "%s %d\n", c.name, vals[i])
		} else {
			fmt.Fprintf(w, "%s{%s} %d\n", c.name, k, vals[i])
		}
	}
}

type gaugeVec struct {
	name   string
	help   string
	mu     sync.RWMutex
	values map[string]float64
}

func newGaugeVec(name, help string) *gaugeVec {
	return &gaugeVec{name: name, help: help, values: make(map[string]float64)}
}

func (g *gaugeVec) set(value float64, labels ...metricLabel) {
	if g == nil {
		return
	}
	key := formatLabelSet(labels...)
	g.mu.Lock()
	g.values[key] = value
	g.mu.Unlock()
}

func (g *gaugeVec) writeTo(w io.Writer) {
	if g == nil {
		return
	}
	g.mu.RLock()
	keys := make([]string, 0, len(g.values))
	for k := range g.values {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	vals := make([]float64, len(keys))
	for i, k := range keys {
		vals[i] = g.values[k]
	}
	g.mu.RUnlock()

	fmt.Fprintf(w, "# HELP %s %s\n# TYPE %s gauge\n", g.name, g.help, g.name)
	for i, k := range keys {
		formatted := strconv.FormatFloat(vals[i], 'g', -1, 64)
		if k == "" {
			fmt.Fprintf(w, "%s %s\n", g.name, formatted)
		} else {
			fmt.Fprintf(w, "%s{%s} %s\n", g.name, k, formatted)
		}
	}
}

type histogramEntry struct {
	buckets []uint64
	count   uint64
	sum     float64
}

type histogramVec struct {
	name    string
	help    string
	bounds  []float64
	mu      sync.RWMutex
	entries map[string]*histogramEntry
}

func newHistogramVec(name, help string, bounds []float64) *histogramVec {
	copied := append([]float64(nil), bounds...)
	sort.Float64s(copied)
	return &histogramVec{
		name:    name,
		help:    help,
		bounds:  copied,
		entries: make(map[string]*histogramEntry),
	}
}

func (h *histogramVec) observe(value float64, labels ...metricLabel) {
	if h == nil || math.IsNaN(value) || math.IsInf(value, 0) {
		return
	}
	if value < 0 {
		value = 0
	}
	key := formatLabelSet(labels...)
	h.mu.Lock()
	entry := h.entries[key]
	if entry == nil {
		entry = &histogramEntry{buckets: make([]uint64, len(h.bounds))}
		h.entries[key] = entry
	}
	for i, bound := range h.bounds {
		if value <= bound {
			entry.buckets[i]++
		}
	}
	entry.count++
	entry.sum += value
	h.mu.Unlock()
}

func (h *histogramVec) writeTo(w io.Writer) {
	if h == nil {
		return
	}
	type snapshot struct {
		key     string
		buckets []uint64
		count   uint64
		sum     float64
	}
	h.mu.RLock()
	keys := make([]string, 0, len(h.entries))
	for k := range h.entries {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	snaps := make([]snapshot, 0, len(keys))
	for _, k := range keys {
		e := h.entries[k]
		snaps = append(snaps, snapshot{
			key:     k,
			buckets: append([]uint64(nil), e.buckets...),
			count:   e.count,
			sum:     e.sum,
		})
	}
	h.mu.RUnlock()

	fmt.Fprintf(w, "# HELP %s %s\n# TYPE %s histogram\n", h.name, h.help, h.name)
	for _, s := range snaps {
		prefix := ""
		if s.key != "" {
			prefix = s.key + ","
		}
		for i, bound := range h.bounds {
			le := strconv.FormatFloat(bound, 'g', -1, 64)
			fmt.Fprintf(w, "%s_bucket{%sle=\"%s\"} %d\n", h.name, prefix, le, s.buckets[i])
		}
		fmt.Fprintf(w, "%s_bucket{%sle=\"+Inf\"} %d\n", h.name, prefix, s.count)
		sumStr := strconv.FormatFloat(s.sum, 'g', -1, 64)
		if s.key == "" {
			fmt.Fprintf(w, "%s_sum %s\n%s_count %d\n", h.name, sumStr, h.name, s.count)
		} else {
			fmt.Fprintf(w, "%s_sum{%s} %s\n%s_count{%s} %d\n", h.name, s.key, sumStr, h.name, s.key, s.count)
		}
	}
}

type gatewayMetrics struct {
	gatewayID string
	policy    string

	info                *gaugeVec
	requests            *counterVec
	requestDuration     *histogramVec
	firstContentDelta   *histogramVec
	admissionDecisions  *counterVec
	usageTokens         *counterVec
	unknownUsage        *counterVec
	upstreamInFlight    *gaugeVec
	upstreamPeak        *gaugeVec
	upstreamRequests    *counterVec
	upstreamRetries     *counterVec
	upstreamAborts      *counterVec
	upstreamState       *gaugeVec
	upstreamEjections   *counterVec
	upstreamProbes      *counterVec
	upstreamRecoveries  *counterVec
}

func newGatewayMetrics(gatewayID, policy string) *gatewayMetrics {
	if gatewayID == "" {
		gatewayID = "maas-gateway"
	}
	if policy == "" {
		policy = policyP2C
	}
	m := &gatewayMetrics{
		gatewayID: gatewayID,
		policy:    policy,
		info: newGaugeVec(
			"maas_gateway_info",
			"Static metadata about this MaaS gateway replica.",
		),
		requests: newCounterVec(
			"maas_requests_total",
			"Total chat completion requests handled by this gateway replica.",
		),
		requestDuration: newHistogramVec(
			"maas_request_duration_seconds",
			"End-to-end duration of chat completion requests handled by this gateway replica.",
			defaultLatencyBuckets,
		),
		firstContentDelta: newHistogramVec(
			"maas_first_content_delta_seconds",
			"Time from request receipt to the first streamed content or tool-call delta.",
			defaultLatencyBuckets,
		),
		admissionDecisions: newCounterVec(
			"maas_admission_decisions_total",
			"Total Redis admission control decisions per tenant.",
		),
		usageTokens: newCounterVec(
			"maas_usage_tokens_total",
			"Actual token usage settled by this gateway replica.",
		),
		unknownUsage: newCounterVec(
			"maas_unknown_usage_requests_total",
			"Admitted inference requests that finished without actual upstream token usage.",
		),
		upstreamInFlight: newGaugeVec(
			"maas_upstream_in_flight",
			"Current in-flight upstream requests per inference instance on this gateway replica.",
		),
		upstreamPeak: newGaugeVec(
			"maas_upstream_in_flight_peak",
			"Peak in-flight upstream requests observed per inference instance on this gateway replica.",
		),
		upstreamRequests: newCounterVec(
			"maas_upstream_requests_total",
			"Total upstream inference attempts dispatched by this gateway replica.",
		),
		upstreamRetries: newCounterVec(
			"maas_upstream_retries_total",
			"Total pre-first-event failover retries across upstream instances.",
		),
		upstreamAborts: newCounterVec(
			"maas_upstream_stream_aborts_total",
			"Total committed SSE streams aborted due to upstream truncation or client cancellation.",
		),
		upstreamState: newGaugeVec(
			"maas_upstream_state",
			"Current health state of each upstream instance (1=active state, 0=inactive).",
		),
		upstreamEjections: newCounterVec(
			"maas_upstream_ejections_total",
			"Total times an upstream instance was ejected after consecutive failures or failed half-open probes.",
		),
		upstreamProbes: newCounterVec(
			"maas_upstream_probes_total",
			"Total half-open probe attempts sent to ejected upstream instances.",
		),
		upstreamRecoveries: newCounterVec(
			"maas_upstream_recoveries_total",
			"Total times an ejected upstream instance recovered to healthy state.",
		),
	}
	m.info.set(1, metricLabel{"gateway_id", gatewayID}, metricLabel{"lb_policy", policy})
	return m
}

func (m *gatewayMetrics) recordRequest(alias string, stream bool, status string, httpStatus int, durationSec float64) {
	if m == nil {
		return
	}
	m.requests.add(
		1,
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"alias", alias},
		metricLabel{"status", status},
		metricLabel{"http_status", strconv.Itoa(httpStatus)},
	)
	m.requestDuration.observe(
		durationSec,
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"alias", alias},
		metricLabel{"stream", strconv.FormatBool(stream)},
		metricLabel{"status", status},
	)
}

func (m *gatewayMetrics) recordFirstContentDelta(alias, instanceID, upstreamHost string, seconds float64) {
	if m == nil {
		return
	}
	m.firstContentDelta.observe(
		seconds,
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"alias", alias},
		metricLabel{"instance_id", instanceID},
		metricLabel{"upstream_host", upstreamHost},
	)
}

func (m *gatewayMetrics) recordAdmission(tenant, decision, reason string) {
	if m == nil {
		return
	}
	m.admissionDecisions.add(
		1,
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"tenant", tenant},
		metricLabel{"decision", decision},
		metricLabel{"reason", reason},
	)
}

func (m *gatewayMetrics) recordUsage(tenant, alias string, usage *tokenUsage, rejected bool) {
	if m == nil || rejected {
		return
	}
	if usage == nil {
		m.unknownUsage.add(
			1,
			metricLabel{"gateway_id", m.gatewayID},
			metricLabel{"tenant", tenant},
			metricLabel{"alias", alias},
		)
		return
	}
	m.usageTokens.add(uint64(max(0, usage.PromptTokens)),
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"tenant", tenant},
		metricLabel{"alias", alias},
		metricLabel{"kind", "prompt"},
	)
	m.usageTokens.add(uint64(max(0, usage.CompletionTokens)),
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"tenant", tenant},
		metricLabel{"alias", alias},
		metricLabel{"kind", "completion"},
	)
	m.usageTokens.add(uint64(max(0, usage.TotalTokens)),
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"tenant", tenant},
		metricLabel{"alias", alias},
		metricLabel{"kind", "total"},
	)
}

func (m *gatewayMetrics) setInstanceGauges(instanceID, upstreamHost string, inFlight, peak int64, status healthStatus) {
	if m == nil {
		return
	}
	m.upstreamInFlight.set(
		float64(inFlight),
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"instance_id", instanceID},
		metricLabel{"upstream_host", upstreamHost},
	)
	m.upstreamPeak.set(
		float64(peak),
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"instance_id", instanceID},
		metricLabel{"upstream_host", upstreamHost},
	)
	for _, candidate := range []healthStatus{healthHealthy, healthHalfOpen, healthEjected} {
		val := 0.0
		if status == candidate {
			val = 1.0
		}
		m.upstreamState.set(
			val,
			metricLabel{"gateway_id", m.gatewayID},
			metricLabel{"instance_id", instanceID},
			metricLabel{"upstream_host", upstreamHost},
			metricLabel{"state", string(candidate)},
		)
	}
}

func (m *gatewayMetrics) recordUpstreamAttempt(alias, instanceID, upstreamHost, policy, status string) {
	if m == nil {
		return
	}
	m.upstreamRequests.add(
		1,
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"alias", alias},
		metricLabel{"instance_id", instanceID},
		metricLabel{"upstream_host", upstreamHost},
		metricLabel{"policy", policy},
		metricLabel{"status", status},
	)
}

func (m *gatewayMetrics) recordRetry(alias, reason string) {
	if m == nil {
		return
	}
	m.upstreamRetries.add(
		1,
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"alias", alias},
		metricLabel{"reason", reason},
	)
}

func (m *gatewayMetrics) recordStreamAbort(alias, instanceID, upstreamHost, reason string) {
	if m == nil {
		return
	}
	m.upstreamAborts.add(
		1,
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"alias", alias},
		metricLabel{"instance_id", instanceID},
		metricLabel{"upstream_host", upstreamHost},
		metricLabel{"reason", reason},
	)
}

func (m *gatewayMetrics) recordEjection(instanceID, upstreamHost string) {
	if m == nil {
		return
	}
	m.upstreamEjections.add(
		1,
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"instance_id", instanceID},
		metricLabel{"upstream_host", upstreamHost},
	)
}

func (m *gatewayMetrics) recordProbe(instanceID, upstreamHost, result string) {
	if m == nil {
		return
	}
	m.upstreamProbes.add(
		1,
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"instance_id", instanceID},
		metricLabel{"upstream_host", upstreamHost},
		metricLabel{"result", result},
	)
}

func (m *gatewayMetrics) recordRecovery(instanceID, upstreamHost string) {
	if m == nil {
		return
	}
	m.upstreamRecoveries.add(
		1,
		metricLabel{"gateway_id", m.gatewayID},
		metricLabel{"instance_id", instanceID},
		metricLabel{"upstream_host", upstreamHost},
	)
}

func (m *gatewayMetrics) writePrometheus(w io.Writer) {
	if m == nil {
		return
	}
	m.info.writeTo(w)
	m.requests.writeTo(w)
	m.requestDuration.writeTo(w)
	m.firstContentDelta.writeTo(w)
	m.admissionDecisions.writeTo(w)
	m.usageTokens.writeTo(w)
	m.unknownUsage.writeTo(w)
	m.upstreamInFlight.writeTo(w)
	m.upstreamPeak.writeTo(w)
	m.upstreamRequests.writeTo(w)
	m.upstreamRetries.writeTo(w)
	m.upstreamAborts.writeTo(w)
	m.upstreamState.writeTo(w)
	m.upstreamEjections.writeTo(w)
	m.upstreamProbes.writeTo(w)
	m.upstreamRecoveries.writeTo(w)
}

func (g *gateway) serveMetrics(w http.ResponseWriter, _ *http.Request) {
	if g.balancer != nil && g.metrics != nil {
		g.balancer.syncMetrics(g.metrics)
	}
	w.Header().Set("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
	w.Header().Set("Cache-Control", "no-store")
	if g.metrics == nil {
		newGatewayMetrics(g.id(), g.lbPolicy()).writePrometheus(w)
		return
	}
	g.metrics.writePrometheus(w)
}
