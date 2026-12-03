// Copyright (c) 2026 WISTRON, Inc.
// SPDX-License-Identifier: Apache-2.0

package main

import (
	"encoding/json"
	"fmt"
	"net/netip"
	"os"
	"regexp"
	"strings"

	network "k8s.io/api/networking/v1"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
)

type Source struct {
	Kind         string `json:"kind"`
	DeploymentID string `json:"deploymentID"`
	ResourceID   string `json:"resourceID"`
}

type Target struct {
	AuthorityRef string `json:"authorityRef"`
	ID           string `json:"id"`
}

type Endpoint struct {
	Address    string  `json:"address"`
	Port       int     `json:"port"`
	Path       string  `json:"path"`
	ServerName *string `json:"server_name"`
}

type Binding struct {
	EndpointPeer   *network.NetworkPolicyPeer `json:"endpointPeer,omitempty"`
	ConsoleType    string                     `json:"consoleType,omitempty"`
	HistorySeconds int                        `json:"historySeconds,omitempty"`
	Source         Source                     `json:"sourceRef"`
	Target         Target                     `json:"targetRef"`
	Entry          string                     `json:"entryPointRef"`
	Backend        string                     `json:"backend"`
	Profile        string                     `json:"profileRef"`
	Endpoint       Endpoint                   `json:"endpoint"`
	Duration       int                        `json:"maxDurationSeconds"`
	ReadOnly       bool                       `json:"readOnly"`
	KeyPacing      int                        `json:"keyIntervalMs"`
}

type Backend struct {
	Image    string `json:"image"`
	Contract string `json:"contract"`
}

type Entry struct {
	ServiceAccountNamespace string                      `json:"serviceAccountNamespace,omitempty"`
	ServiceAccount          string                      `json:"serviceAccount"`
	Peers                   []network.NetworkPolicyPeer `json:"proxyPeers"`
}

type Site struct {
	Entries  map[string]Entry   `json:"entryPoints"`
	Backends map[string]Backend `json:"backends"`
	Bindings []Binding          `json:"bindings"`
}

type SessionSpec struct {
	ConsoleType string `json:"consoleType,omitempty"`
	Target      Target `json:"targetRef"`
	Source      Source `json:"sourceRef"`
	Entry       string `json:"entryPointRef"`
	Credentials string `json:"credentialsSecretRef"`
	Profile     string `json:"profileRef"`
	Access      string `json:"accessMode"`
	State       string `json:"desiredState"`
	Duration    int    `json:"maxDurationSeconds"`
	Backend     struct {
		Name string `json:"name"`
	} `json:"backendRef"`
}

var imageDigest = regexp.MustCompile(`^[A-Za-z0-9._:/-]+@sha256:[0-9a-f]{64}$`)
var kvmPath = regexp.MustCompile(`^/[A-Za-z0-9_/-]*$`)

func consoleType(value string) string {
	if value == "" {
		return "Graphical"
	}
	return value
}

func loadSite(path string) (Site, error) {
	var site Site
	config, err := os.Open(path)
	if err != nil {
		return site, err
	}
	defer config.Close()
	decoder := json.NewDecoder(config)
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&site); err != nil {
		return site, err
	}
	type route struct {
		address  netip.Addr
		port     int
		instance string
	}
	byTarget := map[route]Target{}
	byAddress := map[Target]netip.Addr{}
	type alias struct {
		Source      Source
		Entry       string
		ConsoleType string
	}
	aliases := map[alias]bool{}
	for _, binding := range site.Bindings {
		address, err := netip.ParseAddr(binding.Endpoint.Address)
		if err != nil || !address.Is4() || address.IsLoopback() || address.IsLinkLocalUnicast() ||
			address.IsUnspecified() || address.IsMulticast() {
			return Site{}, fmt.Errorf("invalid approved BMC IPv4 address")
		}
		r := route{address: address}
		multiplex := binding.Backend == "nico-ssh" || binding.Backend == "serial-tcp" || binding.Backend == "serial-rfc2217"
		if multiplex {
			r.port = binding.Endpoint.Port
		}
		if binding.Backend == "nico-ssh" {
			r.instance = binding.Endpoint.Path
		}
		if previous, exists := byTarget[r]; exists && previous != binding.Target {
			return Site{}, fmt.Errorf("BMC address has multiple canonical targets")
		}
		if previous, exists := byAddress[binding.Target]; !multiplex && exists && previous != address {
			return Site{}, fmt.Errorf("canonical target has multiple BMC addresses")
		}
		byTarget[r] = binding.Target
		if !multiplex {
			byAddress[binding.Target] = address
		}
		kind := consoleType(binding.ConsoleType)
		if kind != "Graphical" && kind != "Serial" || binding.HistorySeconds < 0 || binding.HistorySeconds > 3600 || binding.HistorySeconds != 0 && (kind != "Serial" || binding.Source.Kind == "ironic") {
			return Site{}, fmt.Errorf("invalid console type or history policy")
		}
		key := alias{binding.Source, binding.Entry, kind}
		if aliases[key] {
			return Site{}, fmt.Errorf("duplicate platform alias")
		}
		aliases[key] = true
		if peer := binding.EndpointPeer; peer != nil {
			if peer.IPBlock != nil || peer.PodSelector == nil || len(peer.PodSelector.MatchLabels) == 0 || (peer.NamespaceSelector != nil && peer.NamespaceSelector.MatchLabels["kubernetes.io/metadata.name"] == "") {
				return Site{}, fmt.Errorf("endpoint peer must identify approved pods and namespace")
			}
		}
		entry, known := site.Entries[binding.Entry]
		if !known || entry.ServiceAccount == "" || len(entry.Peers) == 0 {
			return Site{}, fmt.Errorf("missing authorized proxy peers")
		}
		for _, peer := range entry.Peers {
			if peer.PodSelector == nil || len(peer.PodSelector.MatchLabels) == 0 || peer.IPBlock != nil {
				return Site{}, fmt.Errorf("proxy peer must select labeled pods")
			}
		}
		if binding.Target.AuthorityRef == "" || binding.Target.ID == "" ||
			binding.Profile == "" || binding.Endpoint.Port < 1 || binding.Endpoint.Port > 65535 ||
			(kind == "Graphical" && binding.Endpoint.Path == "/") || !kvmPath.MatchString(binding.Endpoint.Path) || strings.Contains(binding.Endpoint.Path, "//") ||
			binding.Duration < 10 || binding.Duration > 86400 ||
			binding.KeyPacing < 0 || binding.KeyPacing > 1000 {
			return Site{}, fmt.Errorf("invalid binding policy")
		}
		backend := site.Backends[binding.Backend]
		expectedContract := "v1"
		if kind == "Serial" {
			expectedContract = "serial-v1"
		}
		if backend.Contract != expectedContract || !imageDigest.MatchString(backend.Image) {
			return Site{}, fmt.Errorf("unapproved runtime image or contract")
		}
	}
	return site, nil
}

func (s Site) lookup(spec SessionSpec) (Binding, Backend, bool) {
	for _, b := range s.Bindings {
		if consoleType(b.ConsoleType) == consoleType(spec.ConsoleType) && b.Source == spec.Source && b.Target == spec.Target && b.Entry == spec.Entry &&
			b.Backend == spec.Backend.Name && b.Profile == spec.Profile &&
			spec.Duration >= 10 && spec.Duration <= b.Duration &&
			(spec.Access == "ReadOnly" || (spec.Access == "ReadWrite" && !b.ReadOnly)) {
			return b, s.Backends[b.Backend], true
		}
	}
	return Binding{}, Backend{}, false
}

func selector(labels map[string]string) meta.LabelSelector {
	return meta.LabelSelector{MatchLabels: labels}
}
