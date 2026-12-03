// Copyright (c) 2026 WISTRON, Inc.
// SPDX-License-Identifier: Apache-2.0

package main

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"testing"

	core "k8s.io/api/core/v1"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

type runtimeTransport func(*http.Request) (*http.Response, error)

func (f runtimeTransport) RoundTrip(req *http.Request) (*http.Response, error) { return f(req) }

func TestRequestStopUsesRuntimeSettings(t *testing.T) {
	key := types.NamespacedName{Namespace: testNamespace, Name: "runtime"}
	for _, tc := range []struct {
		address, settings string
		wantCall          bool
	}{
		{"192.0.2.10", `{"stopToken":"fixture-token"}`, true},
		{"", `{"stopToken":"fixture-token"}`, false},
		{"192.0.2.10", `{}`, false},
		{"192.0.2.10", `{`, false},
	} {
		cfg := &core.ConfigMap{ObjectMeta: meta.ObjectMeta{Name: key.Name, Namespace: key.Namespace}, Data: map[string]string{"runtime.json": tc.settings}}
		called := false
		r := SessionReconciler{client: fake.NewClientBuilder().WithObjects(cfg).Build(), http: &http.Client{
			Transport: runtimeTransport(func(req *http.Request) (*http.Response, error) {
				called = true
				if req.Method != http.MethodPost || req.URL.String() != "http://192.0.2.10:8090/stop" || req.Header.Get("Authorization") != "Bearer fixture-token" {
					t.Fatal("incorrect runtime stop request")
				}
				rec := httptest.NewRecorder()
				rec.WriteHeader(http.StatusAccepted)
				return rec.Result(), nil
			}),
		}}
		r.requestStop(context.Background(), key, tc.address)
		if called != tc.wantCall {
			t.Fatalf("issued stop=%t, want %t", called, tc.wantCall)
		}
	}
}

func TestAliasesShareClaim(t *testing.T) {
	kube := fake.NewClientBuilder().Build()
	r := SessionReconciler{client: kube}
	first, second := resource("ConsoleSession"), resource("ConsoleSession")
	first.SetNamespace("test")
	first.SetName("inventory-session")
	first.SetUID(types.UID("inventory-uid"))
	second.SetNamespace("test")
	second.SetName("ironic-session")
	second.SetUID(types.UID("ironic-uid"))
	target := Target{AuthorityRef: "inventory", ID: "node-one"}
	claim, err := r.claim(context.Background(), first, target, true)
	if err != nil || claim.Data["holder"] != "inventory-uid" {
		t.Fatalf("first claim failed: %v", err)
	}
	if _, err := r.claim(context.Background(), second, target, true); !errors.Is(err, errTargetHeld) {
		t.Fatalf("duplicate target should be held: %v", err)
	}
	if err := deleteKnown(context.Background(), kube, claim); err != nil {
		t.Fatal(err)
	}
	if _, err := r.claim(context.Background(), second, target, true); err != nil {
		t.Fatalf("next session could not claim target: %v", err)
	}
}

func TestRuntimeStopEvidence(t *testing.T) {
	pod := core.Pod{ObjectMeta: meta.ObjectMeta{Name: "runtime"}}
	if confirmedStop(pod) {
		t.Fatal("missing container state is not evidence")
	}
	pod.Status.ContainerStatuses = []core.ContainerStatus{{
		Name: "runtime",
		State: core.ContainerState{Terminated: &core.ContainerStateTerminated{
			ExitCode: 0, Message: "cleanup-confirmed",
		}},
	}}
	if !confirmedStop(pod) {
		t.Fatal("clean runtime exit should confirm stop")
	}
	pod.Status.ContainerStatuses[0].RestartCount = 1
	if confirmedStop(pod) {
		t.Fatal("restart means an earlier cleanup may be unconfirmed")
	}
}

func TestSiteDeniesWriteForReadOnlyBinding(t *testing.T) {
	binding := Binding{Source: Source{"inventory", "site", "alias"},
		Target: Target{"inventory", "node"}, Entry: "inventory", Backend: "demo", Profile: "demo-v1",
		Duration: 120, ReadOnly: true}
	site := Site{Bindings: []Binding{binding}}
	spec := SessionSpec{Target: binding.Target, Source: binding.Source, Entry: binding.Entry,
		Profile: binding.Profile, Duration: 60, Access: "ReadWrite"}
	spec.Backend.Name = binding.Backend
	if _, _, ok := site.lookup(spec); ok {
		t.Fatal("binding should deny writes")
	}
	spec.Access = "ReadOnly"
	if _, _, ok := site.lookup(spec); !ok {
		t.Fatal("binding should allow authorized read-only sessions")
	}
}
