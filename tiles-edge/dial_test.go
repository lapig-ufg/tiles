package main

import (
	"context"
	"errors"
	"net"
	"syscall"
	"testing"
)

func TestConexaoRecusadaTentaOutraReplica(t *testing.T) {
	refused := &net.OpError{Op: "dial", Err: syscall.ECONNREFUSED}
	cases := map[string]struct {
		err          error
		failures     int
		wantAttempts int
		wantOK       bool
	}{
		"atendida":                    {nil, 0, 1, true},
		"duas réplicas ainda subindo": {refused, 2, 3, true},
		"todas fora":                  {refused, 99, dialAttempts, false},
		"outro erro":                  {errors.New("sem rota"), 99, 1, false},
	}
	for name, c := range cases {
		t.Run(name, func(t *testing.T) {
			attempts := 0
			_, err := retryRefused(func(context.Context, string, string) (net.Conn, error) {
				attempts++
				if attempts <= c.failures {
					return nil, c.err
				}
				return nil, nil
			})(context.Background(), "tcp", "tile:8080")
			if attempts != c.wantAttempts || (err == nil) != c.wantOK {
				t.Errorf("%d tentativas, erro %v", attempts, err)
			}
		})
	}
}
