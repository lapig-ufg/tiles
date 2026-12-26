// tiles-edge entrega os tiles que já estão em cache e repassa o restante à API Python.
package main

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
)

func main() {
	slog.SetDefault(slog.New(slog.NewJSONHandler(os.Stderr, nil)))
	config, err := loadConfig()
	if err == nil {
		if len(os.Args) > 1 && os.Args[1] == "healthcheck" {
			err = healthcheck(config.adminAddr)
		} else {
			err = run(config)
		}
	}
	if err != nil {
		slog.Error("tiles-edge encerrado", "erro", err)
		os.Exit(1)
	}
}

func run(c config) error {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	m, log, transport := newMetrics(), &throttledLog{}, newTransport()
	e := &edge{
		layers: c.layers, origins: c.origins, lookup: c.lookup, metrics: m, log: log,
		catalog: newCatalog(c.upstream, &http.Client{Transport: transport}),
		proxy:   newProxy(c, transport, m, log),
	}
	if len(c.layers) > 0 {
		s, err := newStore(c)
		if err != nil {
			return err
		}
		defer s.redis.Close()
		e.store = s
		m.registry.MustRegister(prometheus.NewGaugeFunc(prometheus.GaugeOpts{
			Name: "tiles_edge_memory_cache_bytes", Help: "Bytes de tiles em memória.",
		}, func() float64 { return float64(s.local.bytes()) }))
		go e.catalog.run(ctx, c.catalogEvery, func(err error) {
			if err != nil {
				log.warn("catálogo da API não atualizado", err)
			}
		})
	}

	// Métricas e saúde ficam em outra porta, que não é publicada no Traefik.
	admin := http.NewServeMux()
	admin.HandleFunc("GET /health", func(w http.ResponseWriter, r *http.Request) { fmt.Fprintln(w, "ok") })
	admin.Handle("GET /metrics", promhttp.HandlerFor(m.registry, promhttp.HandlerOpts{}))

	servers := []*http.Server{
		{Addr: c.addr, Handler: e, ReadHeaderTimeout: 5 * time.Second, IdleTimeout: 2 * time.Minute},
		{Addr: c.adminAddr, Handler: admin, ReadHeaderTimeout: 5 * time.Second, IdleTimeout: 2 * time.Minute},
	}
	failed := make(chan error, len(servers))
	for _, server := range servers {
		go func() { failed <- server.ListenAndServe() }()
	}
	slog.Info("tiles-edge iniciado", "endereço", c.addr, "api", c.upstream.String(), "camadas", c.layers)

	var err error
	select {
	case err = <-failed:
	case <-ctx.Done():
	}
	shutdown, cancel := context.WithTimeout(context.Background(), 25*time.Second)
	defer cancel()
	for _, server := range servers {
		if e := server.Shutdown(shutdown); e != nil && err == nil {
			err = e
		}
	}
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}

// healthcheck serve ao Docker: a imagem final não tem shell nem curl.
func healthcheck(addr string) error {
	_, port, err := net.SplitHostPort(addr)
	if err != nil {
		return err
	}
	client := &http.Client{Timeout: 2 * time.Second}
	response, err := client.Get("http://" + net.JoinHostPort("127.0.0.1", port) + "/health")
	if err != nil {
		return err
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		return fmt.Errorf("status %d", response.StatusCode)
	}
	return nil
}
