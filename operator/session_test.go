package main

import (
	"context"
	"errors"
	"testing"

	core "k8s.io/api/core/v1"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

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
