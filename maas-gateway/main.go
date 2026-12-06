package main

import (
	"context"
	"database/sql"
	"log"
	"net"
	"net/http"
	"os"
	"strconv"
	"strings"
	"time"

	_ "github.com/lib/pq"
)

func envDuration(name string, fallback time.Duration) time.Duration {
	raw := os.Getenv(name)
	if raw == "" {
		return fallback
	}
	parsed, err := time.ParseDuration(raw)
	if err != nil || parsed <= 0 {
		return fallback
	}
	return parsed
}

func envInt(name string, fallback int) int {
	raw := os.Getenv(name)
	if raw == "" {
		return fallback
	}
	parsed, err := strconv.Atoi(raw)
	if err != nil || parsed <= 0 {
		return fallback
	}
	return parsed
}

func runHealthcheck(addr string) int {
	host, port, err := net.SplitHostPort(addr)
	if err != nil || port == "" {
		port = "8080"
	}
	if host == "" || host == "0.0.0.0" || host == "::" {
		host = "127.0.0.1"
	}
	client := &http.Client{Timeout: 2 * time.Second}
	resp, err := client.Get("http://" + net.JoinHostPort(host, port) + "/healthz")
	if err != nil {
		return 1
	}
	resp.Body.Close()
	if resp.StatusCode == http.StatusOK {
		return 0
	}
	return 1
}

func main() {
	addr := os.Getenv("MAAS_LISTEN")
	if addr == "" {
		addr = "127.0.0.1:8080"
	}
	if len(os.Args) > 1 && os.Args[1] == "-healthcheck" {
		os.Exit(runHealthcheck(addr))
	}

	internalSecret := strings.TrimSpace(os.Getenv("MAAS_INTERNAL_SECRET"))
	if internalSecret == "" {
		log.Fatal("MAAS_INTERNAL_SECRET is required")
	}

	db, err := sql.Open("postgres", os.Getenv("DATABASE_URL"))
	if err != nil {
		log.Fatal("invalid PostgreSQL configuration")
	}
	defer db.Close()
	db.SetMaxOpenConns(16)
	cfg := &pgCatalog{db: db}
	go func() {
		for {
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			err := cfg.refresh(ctx)
			cancel()
			if err != nil {
				log.Print("route snapshot refresh failed")
			}
			time.Sleep(5 * time.Second)
		}
	}()

	var rdb *redisClient
	if rawRedis := os.Getenv("REDIS_URL"); rawRedis != "" {
		rdb, err = newRedisClient(rawRedis)
		if err != nil {
			log.Printf("invalid REDIS_URL; admission will fail closed with 503: %v", err)
		} else {
			defer rdb.close()
		}
	} else {
		log.Print("REDIS_URL not set; admission will fail closed with 503")
	}
	window := envDuration("MAAS_ADMISSION_WINDOW", defaultAdmissionWindow)
	lease := envDuration("MAAS_LEASE_TTL", defaultLeaseTTL)
	adm := newRedisAdmitter(rdb, window, lease)

	gatewayID := os.Getenv("MAAS_GATEWAY_ID")
	if gatewayID == "" {
		if host, err := os.Hostname(); err == nil && host != "" {
			gatewayID = host
		} else {
			gatewayID = "maas-gateway"
		}
	}

	lbPolicy := normalizeLBPolicy(os.Getenv("MAAS_LB_POLICY"))
	ejectFailures := envInt("MAAS_EJECT_CONSECUTIVE_FAILURES", defaultEjectConsecutiveFailures)
	ejectDuration := envDuration("MAAS_EJECT_DURATION", defaultEjectDuration)
	halfOpenSuccesses := envInt("MAAS_HALF_OPEN_SUCCESSES", defaultHalfOpenSuccesses)

	metrics := newGatewayMetrics(gatewayID, lbPolicy)
	balancer := newInstanceBalancer(balancerConfig{
		Policy:                   lbPolicy,
		EjectConsecutiveFailures: ejectFailures,
		EjectDuration:            ejectDuration,
		HalfOpenSuccesses:        halfOpenSuccesses,
		Metrics:                  metrics,
	})

	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.ResponseHeaderTimeout = 60 * time.Second
	transport.MaxIdleConns = 256
	transport.MaxIdleConnsPerHost = 64
	client := &http.Client{Transport: transport, CheckRedirect: func(*http.Request, []*http.Request) error {
		return http.ErrUseLastResponse
	}}

	gw := &gateway{
		catalog:          cfg,
		client:           client,
		credentialDir:    os.Getenv("MAAS_CREDENTIAL_DIR"),
		internalSecret:   internalSecret,
		admitter:         adm,
		ledger:           &pgLedger{db: db},
		balancer:         balancer,
		metrics:          metrics,
		gatewayID:        gatewayID,
		defaultMaxOutput: envInt("MAAS_DEFAULT_MAX_OUTPUT_TOKENS", defaultMaxOutputReserve),
	}
	server := &http.Server{
		Addr:              addr,
		Handler:           gw.handler(),
		ReadHeaderTimeout: 10 * time.Second,
		ReadTimeout:       30 * time.Second,
		IdleTimeout:       90 * time.Second,
	}
	log.Fatal(server.ListenAndServe())
}
