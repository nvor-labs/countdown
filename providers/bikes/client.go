package main

import (
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/netip"
	"syscall"
	"time"
)

// secretHeaders are the configured headers only the host they're configured for is sent.
var secretHeaders = []string{"app_key"}

var sharedAddressSpace = netip.MustParsePrefix("100.64.0.0/10")

// newHTTPClient is the client every feed is read with. control, where set, vets each address dialled.
func newHTTPClient(control func(network, address string, c syscall.RawConn) error) *http.Client {
	dialer := &net.Dialer{Timeout: 10 * time.Second, KeepAlive: 30 * time.Second, Control: control}
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.DialContext = dialer.DialContext
	return &http.Client{Timeout: 30 * time.Second, Transport: transport, CheckRedirect: checkRedirect}
}

// checkRedirect follows a redirect to https only, and keeps the secret headers on the host they were meant for.
func checkRedirect(req *http.Request, via []*http.Request) error {
	if len(via) >= 10 {
		return errors.New("stopped after 10 redirects")
	}
	if req.URL.Scheme != "https" {
		return fmt.Errorf("redirected to %s, which isn't https", req.URL.Redacted())
	}
	if req.URL.Host != via[0].URL.Host {
		for _, name := range secretHeaders {
			req.Header.Del(name)
		}
	}
	return nil
}

// publicOnly refuses to connect anywhere but the public internet: every feed is there.
func publicOnly(_, address string, _ syscall.RawConn) error {
	host, _, err := net.SplitHostPort(address)
	if err != nil {
		return err
	}
	ip, err := netip.ParseAddr(host)
	if err != nil {
		return err
	}
	ip = ip.Unmap()
	if !ip.IsGlobalUnicast() || ip.IsPrivate() || sharedAddressSpace.Contains(ip) {
		return fmt.Errorf("refusing to connect to %s, which isn't a public address", ip)
	}
	return nil
}
