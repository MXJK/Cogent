package main

import (
	"crypto/sha256"
	"encoding/hex"
	"log/slog"
	"math/rand/v2"
	"net/url"
	"strings"
	"sync"
	"time"
)

const (
	policyP2C        = "p2c"
	policyRoundRobin = "round_robin"

	defaultEjectConsecutiveFailures = 3
	defaultEjectDuration            = 10 * time.Second
	defaultHalfOpenSuccesses        = 1
)

type healthStatus string

const (
	healthHealthy  healthStatus = "healthy"
	healthHalfOpen healthStatus = "half_open"
	healthEjected  healthStatus = "ejected"
)

type instanceOutcome int

const (
	outcomeNeutral instanceOutcome = iota
	outcomeSuccess
	outcomeFailure
)

type balancerConfig struct {
	Policy                   string
	EjectConsecutiveFailures int
	EjectDuration            time.Duration
	HalfOpenSuccesses        int
	Now                      func() time.Time
	Intn                     func(int) int
	Metrics                  *gatewayMetrics
}

func normalizeLBPolicy(raw string) string {
	switch strings.ToLower(strings.TrimSpace(raw)) {
	case "", "p2c", "least_request", "least-request":
		return policyP2C
	case "round_robin", "round-robin", "rr":
		return policyRoundRobin
	default:
		return policyP2C
	}
}

type instanceState struct {
	endpoint            string
	instanceID          string
	host                string
	inFlight            int64
	peakInFlight        int64
	status              healthStatus
	consecutiveFailures int
	halfOpenSuccesses   int
	probeInFlight       bool
	ejectedUntil        time.Time
}

type instanceSnapshot struct {
	Endpoint            string
	InstanceID          string
	Host                string
	InFlight            int64
	PeakInFlight        int64
	Status              healthStatus
	ConsecutiveFailures int
	ProbeInFlight       bool
}

type instanceBalancer struct {
	cfg      balancerConfig
	mu       sync.Mutex
	states   map[string]*instanceState
	rrCursor map[string]uint64
}

func newInstanceBalancer(cfg balancerConfig) *instanceBalancer {
	cfg.Policy = normalizeLBPolicy(cfg.Policy)
	if cfg.EjectConsecutiveFailures <= 0 {
		cfg.EjectConsecutiveFailures = defaultEjectConsecutiveFailures
	}
	if cfg.EjectDuration <= 0 {
		cfg.EjectDuration = defaultEjectDuration
	}
	if cfg.HalfOpenSuccesses <= 0 {
		cfg.HalfOpenSuccesses = defaultHalfOpenSuccesses
	}
	if cfg.Now == nil {
		cfg.Now = time.Now
	}
	if cfg.Intn == nil {
		cfg.Intn = rand.IntN
	}
	return &instanceBalancer{
		cfg:      cfg,
		states:   make(map[string]*instanceState),
		rrCursor: make(map[string]uint64),
	}
}

func instanceEndpointInfo(rawBaseURL string) (endpoint, instanceID, host string) {
	endpoint = strings.TrimRight(rawBaseURL, "/")
	digest := sha256.Sum256([]byte(endpoint))
	instanceID = hex.EncodeToString(digest[:12])
	if parsed, err := url.Parse(endpoint); err == nil {
		host = parsed.Host
	}
	return endpoint, instanceID, host
}

func (b *instanceBalancer) policy() string {
	if b == nil {
		return "sequential"
	}
	return b.cfg.Policy
}

func (b *instanceBalancer) getOrCreateLocked(endpoint string) *instanceState {
	st := b.states[endpoint]
	if st != nil {
		return st
	}
	ep, id, host := instanceEndpointInfo(endpoint)
	st = &instanceState{
		endpoint:   ep,
		instanceID: id,
		host:       host,
		status:     healthHealthy,
	}
	b.states[ep] = st
	b.cfg.Metrics.setInstanceGauges(st.instanceID, st.host, st.inFlight, st.peakInFlight, st.status)
	return st
}

func (b *instanceBalancer) refreshStatusLocked(st *instanceState, now time.Time) {
	if st.status == healthEjected && !now.Before(st.ejectedUntil) {
		st.status = healthHalfOpen
		st.halfOpenSuccesses = 0
		st.probeInFlight = false
		b.cfg.Metrics.setInstanceGauges(st.instanceID, st.host, st.inFlight, st.peakInFlight, st.status)
	}
}

type poolCandidate struct {
	target instance
	index  int // 1-based index in publication instances
	state  *instanceState
}

type instanceLease struct {
	balancer   *instanceBalancer
	state      *instanceState
	target     instance
	index      int
	endpoint   string
	instanceID string
	host       string
	isProbe    bool
	once       sync.Once
}

// acquire chooses the next upstream instance for an attempt using either P2C
// (Envoy Least Request over two random healthy candidates) or round robin,
// skipping excluded endpoints and currently ejected instances unless all
// candidates are ejected (panic fallback).
func (b *instanceBalancer) acquire(alias string, targets []instance, excluded map[string]bool) (*instanceLease, bool) {
	type rawCandidate struct {
		target   instance
		index    int
		endpoint string
	}
	dedup := make([]rawCandidate, 0, len(targets))
	seen := make(map[string]bool, len(targets))
	for i, t := range targets {
		ep := strings.TrimRight(t.BaseURL, "/")
		if ep == "" || seen[ep] {
			continue
		}
		seen[ep] = true
		if excluded != nil && excluded[ep] {
			continue
		}
		dedup = append(dedup, rawCandidate{target: t, index: i + 1, endpoint: ep})
	}
	if len(dedup) == 0 {
		return nil, false
	}

	now := b.cfg.Now()
	b.mu.Lock()
	defer b.mu.Unlock()

	all := make([]poolCandidate, 0, len(dedup))
	healthy := make([]poolCandidate, 0, len(dedup))
	dueProbes := make([]poolCandidate, 0, len(dedup))
	for _, rc := range dedup {
		st := b.getOrCreateLocked(rc.endpoint)
		b.refreshStatusLocked(st, now)
		cand := poolCandidate{target: rc.target, index: rc.index, state: st}
		all = append(all, cand)
		switch st.status {
		case healthHealthy:
			healthy = append(healthy, cand)
		case healthHalfOpen:
			if !st.probeInFlight {
				dueProbes = append(dueProbes, cand)
			}
		}
	}

	var chosen poolCandidate
	isProbe := false
	// On the initial attempt (no excluded endpoints yet), promptly send a single
	// half-open probe to an instance whose ejection cooldown has elapsed. If the
	// probe fails before first event, the caller fails over to a healthy instance.
	if len(excluded) == 0 && len(dueProbes) > 0 {
		if len(dueProbes) == 1 {
			chosen = dueProbes[0]
		} else {
			chosen = dueProbes[b.cfg.Intn(len(dueProbes))]
		}
		chosen.state.probeInFlight = true
		isProbe = true
	} else {
		pool := healthy
		if len(pool) == 0 && len(dueProbes) > 0 {
			pool = dueProbes
		}
		if len(pool) == 0 {
			// Panic fallback: never blackhole all traffic if every instance is ejected.
			pool = all
		}
		chosen = b.pickFromPoolLocked(alias, pool)
		if chosen.state.status == healthHalfOpen && !chosen.state.probeInFlight {
			chosen.state.probeInFlight = true
			isProbe = true
		}
	}

	chosen.state.inFlight++
	if chosen.state.inFlight > chosen.state.peakInFlight {
		chosen.state.peakInFlight = chosen.state.inFlight
	}
	b.cfg.Metrics.setInstanceGauges(
		chosen.state.instanceID,
		chosen.state.host,
		chosen.state.inFlight,
		chosen.state.peakInFlight,
		chosen.state.status,
	)

	return &instanceLease{
		balancer:   b,
		state:      chosen.state,
		target:     chosen.target,
		index:      chosen.index,
		endpoint:   chosen.state.endpoint,
		instanceID: chosen.state.instanceID,
		host:       chosen.state.host,
		isProbe:    isProbe,
	}, true
}

func (b *instanceBalancer) pickFromPoolLocked(alias string, pool []poolCandidate) poolCandidate {
	if len(pool) == 1 {
		return pool[0]
	}
	if b.cfg.Policy == policyRoundRobin {
		idx := b.rrCursor[alias]
		b.rrCursor[alias] = idx + 1
		return pool[idx%uint64(len(pool))]
	}
	// Power of Two Choices (Envoy Least Request): sample two distinct healthy
	// candidates uniformly at random and pick the one with fewer in-flight requests.
	i := b.cfg.Intn(len(pool))
	j := b.cfg.Intn(len(pool) - 1)
	if j >= i {
		j++
	}
	if pool[j].state.inFlight < pool[i].state.inFlight {
		return pool[j]
	}
	return pool[i]
}

func (l *instanceLease) release(outcome instanceOutcome) {
	if l == nil || l.balancer == nil || l.state == nil {
		return
	}
	l.once.Do(func() {
		b := l.balancer
		st := l.state
		now := b.cfg.Now()

		b.mu.Lock()
		if st.inFlight > 0 {
			st.inFlight--
		}
		if l.isProbe {
			st.probeInFlight = false
			switch outcome {
			case outcomeSuccess:
				st.halfOpenSuccesses++
				b.cfg.Metrics.recordProbe(st.instanceID, st.host, "success")
				if st.halfOpenSuccesses >= b.cfg.HalfOpenSuccesses {
					st.status = healthHealthy
					st.consecutiveFailures = 0
					st.halfOpenSuccesses = 0
					st.ejectedUntil = time.Time{}
					b.cfg.Metrics.recordRecovery(st.instanceID, st.host)
					slog.Info("maas upstream recovered",
						"instance_id", st.instanceID, "upstream_host", st.host)
				}
			case outcomeFailure:
				st.status = healthEjected
				st.consecutiveFailures++
				st.halfOpenSuccesses = 0
				st.ejectedUntil = now.Add(b.cfg.EjectDuration)
				b.cfg.Metrics.recordProbe(st.instanceID, st.host, "failure")
				b.cfg.Metrics.recordEjection(st.instanceID, st.host)
				slog.Warn("maas upstream half-open probe failed; re-ejected",
					"instance_id", st.instanceID, "upstream_host", st.host,
					"eject_duration", b.cfg.EjectDuration.String())
			case outcomeNeutral:
				// Neutral outcome (e.g. client 4xx or cancellation): leave in half_open
				// so the next request can perform an actual health probe.
			}
		} else {
			switch outcome {
			case outcomeSuccess:
				st.consecutiveFailures = 0
				if st.status != healthHealthy {
					st.status = healthHealthy
					st.halfOpenSuccesses = 0
					st.ejectedUntil = time.Time{}
					b.cfg.Metrics.recordRecovery(st.instanceID, st.host)
					slog.Info("maas upstream recovered",
						"instance_id", st.instanceID, "upstream_host", st.host)
				}
			case outcomeFailure:
				st.consecutiveFailures++
				if st.status == healthHealthy && st.consecutiveFailures >= b.cfg.EjectConsecutiveFailures {
					st.status = healthEjected
					st.halfOpenSuccesses = 0
					st.ejectedUntil = now.Add(b.cfg.EjectDuration)
					b.cfg.Metrics.recordEjection(st.instanceID, st.host)
					slog.Warn("maas upstream ejected",
						"instance_id", st.instanceID, "upstream_host", st.host,
						"consecutive_failures", st.consecutiveFailures,
						"eject_duration", b.cfg.EjectDuration.String())
				} else if st.status == healthEjected && !now.Before(st.ejectedUntil) {
					st.ejectedUntil = now.Add(b.cfg.EjectDuration)
				}
			case outcomeNeutral:
				// Do not alter health state for client errors or client cancellation.
			}
		}
		b.cfg.Metrics.setInstanceGauges(st.instanceID, st.host, st.inFlight, st.peakInFlight, st.status)
		b.mu.Unlock()
	})
}

func (b *instanceBalancer) syncMetrics(metrics *gatewayMetrics) {
	if b == nil || metrics == nil {
		return
	}
	now := b.cfg.Now()
	b.mu.Lock()
	defer b.mu.Unlock()
	for _, st := range b.states {
		b.refreshStatusLocked(st, now)
		metrics.setInstanceGauges(st.instanceID, st.host, st.inFlight, st.peakInFlight, st.status)
	}
}

func (b *instanceBalancer) snapshot() []instanceSnapshot {
	if b == nil {
		return nil
	}
	now := b.cfg.Now()
	b.mu.Lock()
	defer b.mu.Unlock()
	out := make([]instanceSnapshot, 0, len(b.states))
	for _, st := range b.states {
		b.refreshStatusLocked(st, now)
		out = append(out, instanceSnapshot{
			Endpoint:            st.endpoint,
			InstanceID:          st.instanceID,
			Host:                st.host,
			InFlight:            st.inFlight,
			PeakInFlight:        st.peakInFlight,
			Status:              st.status,
			ConsecutiveFailures: st.consecutiveFailures,
			ProbeInFlight:       st.probeInFlight,
		})
	}
	return out
}
