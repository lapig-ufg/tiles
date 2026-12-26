package main

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"slices"
	"sync/atomic"
	"time"
)

// catalog repete a validação de capacidades da API (ano, período e visparam ativos). Sem
// ele, um visparam desativado continuaria sendo servido enquanto o PNG estivesse no cache.
// Até a primeira leitura bem-sucedida nada é servido daqui; depois, vale a última lida, mesmo
// com a API fora do ar. Se a API responder recusando (rota fechada ou com login), nada mais é
// servido até ela voltar a publicar as capacidades.
type catalog struct {
	client  *http.Client
	url     string
	current atomic.Pointer[map[string]capability]
}

type capability struct {
	Name     string   `json:"name"`
	Year     []int    `json:"year"`
	Period   []string `json:"period"`
	Visparam []string `json:"visparam"`
}

func newCatalog(upstream *url.URL, client *http.Client) *catalog {
	return &catalog{client: client, url: upstream.JoinPath("/api/capabilities/").String()}
}

func (c *catalog) allows(t tile) bool {
	current := c.current.Load()
	if current == nil {
		return false
	}
	entry, ok := (*current)[t.layer]
	return ok && slices.Contains(entry.Year, t.year) && slices.Contains(entry.Period, t.period) &&
		slices.Contains(entry.Visparam, t.visparam)
}

func (c *catalog) refresh(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	request, err := http.NewRequestWithContext(ctx, http.MethodGet, c.url, nil)
	if err != nil {
		return err
	}
	response, err := c.client.Do(request)
	if err != nil {
		return err
	}
	defer response.Body.Close()
	if response.StatusCode != http.StatusOK {
		switch response.StatusCode {
		case http.StatusUnauthorized, http.StatusForbidden, http.StatusNotFound, http.StatusGone:
			c.current.Store(nil)
		}
		return fmt.Errorf("capacidades: status %d", response.StatusCode)
	}
	var body struct {
		Collections []capability `json:"collections"`
	}
	if err := json.NewDecoder(io.LimitReader(response.Body, 4<<20)).Decode(&body); err != nil {
		return fmt.Errorf("capacidades: %w", err)
	}
	if len(body.Collections) == 0 {
		return fmt.Errorf("capacidades: nenhuma coleção")
	}
	entries := make(map[string]capability, len(body.Collections))
	for _, entry := range body.Collections {
		entries[entry.Name] = entry
	}
	c.current.Store(&entries)
	return nil
}

func (c *catalog) run(ctx context.Context, every time.Duration, report func(error)) {
	for {
		err := c.refresh(ctx)
		if ctx.Err() != nil {
			return
		}
		report(err)
		wait := every
		if c.current.Load() == nil {
			wait = min(every, 2*time.Second)
		}
		select {
		case <-ctx.Done():
			return
		case <-time.After(wait):
		}
	}
}
