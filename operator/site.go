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
	Source    Source   `json:"sourceRef"`
	Target    Target   `json:"targetRef"`
	Entry     string   `json:"entryPointRef"`
	Backend   string   `json:"backend"`
	Profile   string   `json:"profileRef"`
	Endpoint  Endpoint `json:"endpoint"`
	Duration  int      `json:"maxDurationSeconds"`
	ReadOnly  bool     `json:"readOnly"`
	KeyPacing int      `json:"keyIntervalMs"`
}

type Backend struct {
	Image    string `json:"image"`
	Contract string `json:"contract"`
}

type Entry struct {
	ServiceAccount string                      `json:"serviceAccount"`
	Peers          []network.NetworkPolicyPeer `json:"proxyPeers"`
}

type Site struct {
	Entries  map[string]Entry   `json:"entryPoints"`
	Backends map[string]Backend `json:"backends"`
	Bindings []Binding          `json:"bindings"`
}

type SessionSpec struct {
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
var kvmPath = regexp.MustCompile(`^/[A-Za-z0-9_/-]+$`)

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
	byTarget := map[netip.Addr]Target{}
	byAddress := map[Target]netip.Addr{}
	type alias struct {
		Source Source
		Entry  string
	}
	aliases := map[alias]bool{}
	for _, binding := range site.Bindings {
		address, err := netip.ParseAddr(binding.Endpoint.Address)
		if err != nil || !address.Is4() || address.IsLoopback() || address.IsLinkLocalUnicast() ||
			address.IsUnspecified() || address.IsMulticast() {
			return Site{}, fmt.Errorf("invalid approved BMC IPv4 address")
		}
		if previous, exists := byTarget[address]; exists && previous != binding.Target {
			return Site{}, fmt.Errorf("BMC address has multiple canonical targets")
		}
		if previous, exists := byAddress[binding.Target]; exists && previous != address {
			return Site{}, fmt.Errorf("canonical target has multiple BMC addresses")
		}
		byTarget[address] = binding.Target
		byAddress[binding.Target] = address
		key := alias{binding.Source, binding.Entry}
		if aliases[key] {
			return Site{}, fmt.Errorf("duplicate platform alias")
		}
		aliases[key] = true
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
			!kvmPath.MatchString(binding.Endpoint.Path) || strings.Contains(binding.Endpoint.Path, "//") ||
			binding.Duration < 10 || binding.Duration > 86400 ||
			binding.KeyPacing < 0 || binding.KeyPacing > 1000 {
			return Site{}, fmt.Errorf("invalid binding policy")
		}
		backend := site.Backends[binding.Backend]
		if backend.Contract != "v1" || !imageDigest.MatchString(backend.Image) {
			return Site{}, fmt.Errorf("unapproved runtime image or contract")
		}
	}
	return site, nil
}

func (s Site) lookup(spec SessionSpec) (Binding, Backend, bool) {
	for _, b := range s.Bindings {
		if b.Source == spec.Source && b.Target == spec.Target && b.Entry == spec.Entry &&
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
