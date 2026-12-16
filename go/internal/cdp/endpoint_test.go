package cdp

import (
	"context"
	"net"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestEndpointPolicy(t *testing.T) {
	for _, addr := range []string{"ws://example.org", "ws://127.0.0.1@192.0.2.1", "file://localhost", "http://[::2]"} {
		if _, err := DiscoverEndpoint(addr); err == nil {
			t.Fatal(addr)
		}
	}
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, "http://192.0.2.1", 302)
	}))
	defer s.Close()
	if _, err := DiscoverEndpoint(s.URL); err == nil {
		t.Fatal("redirect accepted")
	}
}

func TestProbeDoesNotCreateTarget(t *testing.T) {
	u := mock(t, "/devtools/browser/111", func(net.Conn, cmd) { t.Error("probe executed a command") })
	if err := ProbeEndpoint(context.Background(), u); err != nil {
		t.Fatal(err)
	}
}
