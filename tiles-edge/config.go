package main

import (
	"fmt"
	"net/url"
	"os"
	"slices"
	"strconv"
	"strings"
	"time"
)

type config struct {
	addr      string
	adminAddr string
	upstream  *url.URL
	// nil: a rota V2 da API de tiles não é atendida aqui.
	tilesUpstream *url.URL
	layers        []string
	redisURL      string
	s3Endpoint    *url.URL
	s3Bucket      string
	s3AccessKey   string
	s3SecretKey   string
	cacheBytes    int64
	maxTileBytes  int64
	lookup        time.Duration
}

// Camadas cujas chaves de cache este serviço sabe montar.
var knownLayers = []string{"landsat", "s2_harmonized"}

func env(name, fallback string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return fallback
}

// secret aceita o valor direto ou, de preferência, NOME_FILE apontando para um segredo do Swarm.
func secret(name string) (string, error) {
	if path := os.Getenv(name + "_FILE"); path != "" {
		raw, err := os.ReadFile(path)
		if err != nil {
			return "", fmt.Errorf("%s_FILE: %w", name, err)
		}
		return strings.TrimRight(string(raw), "\r\n"), nil
	}
	return os.Getenv(name), nil
}

func httpURL(name, fallback string) (*url.URL, error) {
	u, err := url.Parse(env(name, fallback))
	if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
		return nil, fmt.Errorf("%s deve ser uma URL http(s)", name)
	}
	return u, nil
}

func positive(name string, fallback int64) (int64, error) {
	n, err := strconv.ParseInt(env(name, strconv.FormatInt(fallback, 10)), 10, 64)
	if err != nil || n <= 0 {
		return 0, fmt.Errorf("%s deve ser um inteiro positivo", name)
	}
	return n, nil
}

func duration(name string, fallback time.Duration) (time.Duration, error) {
	d, err := time.ParseDuration(env(name, fallback.String()))
	if err != nil || d <= 0 {
		return 0, fmt.Errorf("%s deve ser uma duração positiva, como 3s", name)
	}
	return d, nil
}

func splitList(value string) []string {
	var out []string
	for item := range strings.SplitSeq(value, ",") {
		if item = strings.TrimSpace(item); item != "" {
			out = append(out, item)
		}
	}
	return out
}

func loadConfig() (config, error) {
	c := config{
		addr:      env("EDGE_ADDR", ":8080"),
		adminAddr: env("EDGE_ADMIN_ADDR", ":9090"),
		layers:    knownLayers,
		redisURL:  env("REDIS_URL", "redis://tile-valkey:6379"),
		s3Bucket:  env("S3_BUCKET", "cache"),
	}
	if value, ok := os.LookupEnv("EDGE_LAYERS"); ok {
		c.layers = splitList(value)
	}
	for _, layer := range c.layers {
		if !slices.Contains(knownLayers, layer) {
			return c, fmt.Errorf("EDGE_LAYERS: camada desconhecida %q (aceitas: %s)",
				layer, strings.Join(knownLayers, ", "))
		}
	}
	var err error
	if c.upstream, err = httpURL("EDGE_UPSTREAM", "http://tvi-api:3000"); err != nil {
		return c, err
	}
	if os.Getenv("EDGE_TILES_UPSTREAM") != "" {
		if c.tilesUpstream, err = httpURL("EDGE_TILES_UPSTREAM", ""); err != nil {
			return c, err
		}
	}
	if c.s3Endpoint, err = httpURL("S3_ENDPOINT", "http://s3-tiles:8333"); err != nil {
		return c, err
	}
	if c.s3AccessKey, err = secret("S3_ACCESS_KEY"); err != nil {
		return c, err
	}
	if c.s3SecretKey, err = secret("S3_SECRET_KEY"); err != nil {
		return c, err
	}
	if len(c.layers) > 0 && (c.s3AccessKey == "" || c.s3SecretKey == "") {
		return c, fmt.Errorf("S3_ACCESS_KEY e S3_SECRET_KEY (ou *_FILE) são obrigatórias com EDGE_LAYERS")
	}
	if c.cacheBytes, err = positive("EDGE_CACHE_BYTES", 256<<20); err != nil {
		return c, err
	}
	if c.maxTileBytes, err = positive("CACHE_MAX_TILE_BYTES", 8<<20); err != nil {
		return c, err
	}
	c.lookup, err = duration("EDGE_LOOKUP_TIMEOUT", 3*time.Second)
	return c, err
}
