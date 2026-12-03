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
)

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
			raw, err := json.Marshal(site)
			if err != nil {
				t.Fatal(err)
			}
			path := filepath.Join(t.TempDir(), "site.json")
			if err := os.WriteFile(path, raw, 0o600); err != nil {
				t.Fatal(err)
			}
			loaded, err := loadSite(path)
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
