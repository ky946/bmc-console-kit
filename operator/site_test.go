// Copyright (c) 2026 WISTRON, Inc.
// SPDX-License-Identifier: Apache-2.0

package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	network "k8s.io/api/networking/v1"
	quantity "k8s.io/apimachinery/pkg/api/resource"
)

func loadSiteFixture(t *testing.T, site Site) (Site, error) {
	t.Helper()
	raw, err := json.Marshal(site)
	if err != nil {
		t.Fatal(err)
	}
	path := filepath.Join(t.TempDir(), "site.json")
	if err := os.WriteFile(path, raw, 0o600); err != nil {
		t.Fatal(err)
	}
	return loadSite(path)
}

func TestSiteValidatesCanonicalTargetAndRuntimeContract(t *testing.T) {
	for _, tc := range []struct {
		name, wantError string
		change          func(*Site, *Binding)
	}{
		{"two-platform-aliases", "", nil},
		{"duplicate-platform-alias", "duplicate platform alias", func(site *Site, alias *Binding) {
			alias.Source = site.Bindings[0].Source
			alias.Entry = site.Bindings[0].Entry
		}},
		{"multiple-canonical-targets", "BMC address has multiple canonical targets", func(_ *Site, alias *Binding) {
			alias.Target.ID = "another-node"
		}},
		{"unsupported-runtime-contract", "unapproved runtime image or contract", func(site *Site, alias *Binding) {
			image := site.Backends[alias.Backend]
			image.Contract = "v2"
			site.Backends[alias.Backend] = image
		}},
		{"missing-proxy-peers", "missing authorized proxy peers", func(site *Site, alias *Binding) {
			entry := site.Entries[alias.Entry]
			entry.Peers = nil
			site.Entries[alias.Entry] = entry
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, site := sessionFixture(t, "inventory", time.Time{})
			site.Backends["openbmc"] = Backend{Image: "runtime@sha256:" + strings.Repeat("a", 64), Contract: "v1"}
			alias := site.Bindings[0]
			alias.Source = Source{Kind: "ironic", DeploymentID: "another-site", ResourceID: "node"}
			alias.Entry = "ironic"
			for _, entry := range []string{"inventory", "ironic"} {
				site.Entries[entry] = Entry{
					ServiceAccount: entry + "-adapter",
					Peers: []network.NetworkPolicyPeer{
						{PodSelector: ptr(selector(map[string]string{"app": entry + "-proxy"}))},
					},
				}
			}
			if tc.change != nil {
				tc.change(&site, &alias)
			}
			site.Bindings = append(site.Bindings, alias)
			loaded, err := loadSiteFixture(t, site)
			if tc.wantError != "" {
				if err == nil || !strings.Contains(err.Error(), tc.wantError) {
					t.Fatalf("loadSite error = %v, want %q", err, tc.wantError)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if len(loaded.Bindings) != 2 || loaded.Bindings[0].Target != loaded.Bindings[1].Target {
				t.Fatal("expected both platform aliases to share a canonical target")
			}
		})
	}
}

func TestSiteRuntimeResources(t *testing.T) {
	for _, tc := range []struct {
		name, configuration string
		wantCPURequest      string
		wantCPULimit        string
		wantMemoryRequest   string
		wantMemoryLimit     string
		wantError           string
	}{
		{
			name: "defaults", configuration: `{}`,
			wantCPURequest: "50m", wantCPULimit: "1", wantMemoryRequest: "48Mi", wantMemoryLimit: "256Mi",
		},
		{
			name: "partial-override", configuration: `{"resources":{"limits":{"cpu":"2000m"},"requests":{"memory":"64Mi"}}}`,
			wantCPURequest: "50m", wantCPULimit: "2", wantMemoryRequest: "64Mi", wantMemoryLimit: "256Mi",
		},
		{
			name: "request-above-default-limit", configuration: `{"resources":{"requests":{"cpu":"1500m"}}}`,
			wantError: `backend "example" resources: requests.cpu exceeds limits.cpu`,
		},
		{
			name: "limit-below-default-request", configuration: `{"resources":{"limits":{"memory":"32Mi"}}}`,
			wantError: `backend "example" resources: requests.memory exceeds limits.memory`,
		},
		{
			name: "zero-limit", configuration: `{"resources":{"limits":{"cpu":0}}}`,
			wantError: `backend "example" resources: limits.cpu must be greater than zero`,
		},
		{
			name: "negative-request", configuration: `{"resources":{"requests":{"memory":"-1Mi"}}}`,
			wantError: `backend "example" resources: requests.memory must be greater than zero`,
		},
		{
			name: "unsupported-resource", configuration: `{"resources":{"limits":{"example.org/device":1}}}`,
			wantError: `backend "example" resources: unsupported limits resource "example.org/device"`,
		},
		{
			name: "resource-claim", configuration: `{"resources":{"claims":[{"name":"device"}]}}`,
			wantError: `backend "example" resources: resource claims are unsupported`,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "site.json")
			raw := `{"backends":{"example":` + tc.configuration + `}}`
			if err := os.WriteFile(path, []byte(raw), 0o600); err != nil {
				t.Fatal(err)
			}
			site, err := loadSite(path)
			if tc.wantError != "" {
				if err == nil || err.Error() != tc.wantError {
					t.Fatalf("loadSite error = %v, want %q", err, tc.wantError)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			resources := site.Backends["example"].Resources
			for _, check := range []struct {
				name string
				got  *quantity.Quantity
				want string
			}{
				{"requests.cpu", resources.Requests.Cpu(), tc.wantCPURequest},
				{"limits.cpu", resources.Limits.Cpu(), tc.wantCPULimit},
				{"requests.memory", resources.Requests.Memory(), tc.wantMemoryRequest},
				{"limits.memory", resources.Limits.Memory(), tc.wantMemoryLimit},
			} {
				if check.got.Cmp(quantity.MustParse(check.want)) != 0 {
					t.Errorf("%s = %v, want %s", check.name, check.got, check.want)
				}
			}
		})
	}
}
