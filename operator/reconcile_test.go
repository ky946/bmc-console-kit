// Copyright (c) 2026 WISTRON, Inc.
// SPDX-License-Identifier: Apache-2.0

package main

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	core "k8s.io/api/core/v1"
	network "k8s.io/api/networking/v1"
	api "k8s.io/apimachinery/pkg/api/errors"
	quantity "k8s.io/apimachinery/pkg/api/resource"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
)

const testNamespace = "test"

func sessionFixture(t *testing.T, sourceKind string, created time.Time) (*unstructured.Unstructured, Site) {
	t.Helper()
	binding := Binding{
		Source:   Source{Kind: sourceKind, DeploymentID: "site", ResourceID: "node"},
		Target:   Target{AuthorityRef: "site", ID: "node"},
		Entry:    sourceKind,
		Backend:  "openbmc",
		Profile:  "openbmc-v1",
		Endpoint: Endpoint{Address: "192.0.2.10", Port: 443, Path: "/kvm"},
		Duration: 120,
	}
	spec := SessionSpec{
		Target: binding.Target, Source: binding.Source, Entry: binding.Entry,
		Profile: binding.Profile, Credentials: "session", Access: "ReadOnly", State: "Open", Duration: 120,
	}
	spec.Backend.Name = binding.Backend
	specMap, err := runtime.DefaultUnstructuredConverter.ToUnstructured(&spec)
	if err != nil {
		t.Fatal(err)
	}
	obj := resource("ConsoleSession")
	obj.SetName("session")
	obj.SetNamespace(testNamespace)
	obj.SetUID("session-uid")
	obj.SetGeneration(1)
	obj.SetCreationTimestamp(meta.NewTime(created))
	obj.Object["spec"] = specMap
	return obj, Site{
		Entries:  map[string]Entry{binding.Entry: {ServiceAccount: binding.Entry + "-adapter"}},
		Backends: map[string]Backend{binding.Backend: {Image: "runtime:test", Contract: "v1"}},
		Bindings: []Binding{binding},
	}
}

func sessionSecret(obj *unstructured.Unstructured) *core.Secret {
	return &core.Secret{
		ObjectMeta: childMeta(obj, obj.GetName(), map[string]string{"consolekit.io/session-secret": "true"}),
		Immutable:  ptr(true),
	}
}

func reconcileSession(t *testing.T, r *SessionReconciler, obj *unstructured.Unstructured) *unstructured.Unstructured {
	t.Helper()
	key := client.ObjectKeyFromObject(obj)
	ctx := context.Background()
	if _, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: key}); err != nil {
		t.Fatal(err)
	}
	current := resource("ConsoleSession")
	if err := r.client.Get(ctx, key, current); err != nil {
		t.Fatal(err)
	}
	return current
}

func reconcileState(t *testing.T, r *SessionReconciler, obj *unstructured.Unstructured, phase, reason string) *unstructured.Unstructured {
	t.Helper()
	current := reconcileSession(t, r, obj)
	actualPhase, _, _ := unstructured.NestedString(current.Object, "status", "phase")
	actualReason, _, _ := unstructured.NestedString(current.Object, "status", "reason")
	if actualPhase != phase || actualReason != reason {
		t.Fatalf("status = %s/%s, want %s/%s", actualPhase, actualReason, phase, reason)
	}
	return current
}

func TestReconcileWaitsForCredentialsThenStartsOneRuntime(t *testing.T) {
	ctx := context.Background()
	obj, site := sessionFixture(t, "inventory", time.Now())
	backend := Backend{
		Image: "registry.example.test/transport@sha256:" + strings.Repeat("a", 64), Contract: "v1",
		Resources: core.ResourceRequirements{
			Requests: core.ResourceList{core.ResourceCPU: quantity.MustParse("250m")},
			Limits:   core.ResourceList{core.ResourceCPU: quantity.MustParse("2")},
		},
	}
	site.Backends["example"] = backend
	site.Entries["inventory"] = Entry{
		ServiceAccount: "inventory-adapter",
		Peers: []network.NetworkPolicyPeer{
			{PodSelector: ptr(selector(map[string]string{"app": "inventory-proxy"}))},
		},
	}
	site.Bindings[0].Backend = "example"
	site.Bindings[0].KeyPacing = 250
	site, err := loadSiteFixture(t, site)
	if err != nil {
		t.Fatal(err)
	}
	if err := unstructured.SetNestedField(obj.Object, "example", "spec", "backendRef", "name"); err != nil {
		t.Fatal(err)
	}
	kube := fake.NewClientBuilder().WithObjects(obj).
		WithStatusSubresource(resource("ConsoleSession")).
		WithInterceptorFuncs(interceptor.Funcs{
			Create: func(ctx context.Context, c client.WithWatch, object client.Object, opts ...client.CreateOption) error {
				if pod, ok := object.(*core.Pod); ok {
					pod.UID = "runtime-uid"
				}
				return c.Create(ctx, object, opts...)
			},
		}).Build()
	r := SessionReconciler{client: kube, namespace: testNamespace, site: site}
	reconcileState(t, &r, obj, "Pending", "WaitingForCredentials")
	if _, err := r.claim(ctx, obj, site.Bindings[0].Target, false); !api.IsNotFound(err) {
		t.Fatalf("claim before valid credentials: %v", err)
	}

	secret := sessionSecret(obj)
	secret.OwnerReferences[0].UID = "old-session"
	if err := kube.Create(ctx, secret); err != nil {
		t.Fatal(err)
	}
	reconcileState(t, &r, obj, "Pending", "CredentialsUnverified")
	if err := kube.Delete(ctx, secret); err != nil {
		t.Fatal(err)
	}
	if err := kube.Create(ctx, sessionSecret(obj)); err != nil {
		t.Fatal(err)
	}

	current := reconcileSession(t, &r, obj)
	if !contains(current.GetFinalizers(), finalizer) {
		t.Fatal("runtime allocation needs a cleanup finalizer")
	}
	reconcileState(t, &r, obj, "Starting", "RuntimeCreated")
	reconcileState(t, &r, obj, "Starting", "WaitingForRuntime")

	var pods core.PodList
	if err := kube.List(ctx, &pods, client.InNamespace(testNamespace)); err != nil {
		t.Fatal(err)
	}
	if len(pods.Items) != 1 || !ownedBy(&pods.Items[0], obj) {
		t.Fatalf("expected one runtime owned by the session, got %d", len(pods.Items))
	}
	pod := &pods.Items[0]
	if len(pod.Spec.Containers) == 0 || pod.Spec.Containers[0].Image != backend.Image {
		t.Fatalf("runtime should contain the selected image %q", backend.Image)
	}
	resources := pod.Spec.Containers[0].Resources
	if resources.Requests.Cpu().MilliValue() != 250 || resources.Limits.Cpu().MilliValue() != 2000 ||
		resources.Requests.Memory().Value() != 48<<20 || resources.Limits.Memory().Value() != 256<<20 {
		t.Fatalf("runtime should use the selected backend resources and default memory, got %+v", resources)
	}
	var config core.ConfigMap
	if err := kube.Get(ctx, client.ObjectKeyFromObject(pod), &config); err != nil {
		t.Fatal(err)
	}
	var settings struct {
		Backend       string `json:"backend"`
		KeyIntervalMs int    `json:"keyIntervalMs"`
	}
	if err := json.Unmarshal([]byte(config.Data["runtime.json"]), &settings); err != nil {
		t.Fatal(err)
	}
	if settings.Backend != "example" || settings.KeyIntervalMs != 250 {
		t.Fatalf("unexpected backend or pacing in runtime settings: %+v", settings)
	}
	pod.Status.Conditions = []core.PodCondition{{Type: core.PodReady, Status: core.ConditionTrue}}
	if err := kube.Status().Update(ctx, pod); err != nil {
		t.Fatal(err)
	}
	current = reconcileState(t, &r, obj, "Ready", "RFBListenerReady")
	host, _, _ := unstructured.NestedString(current.Object, "status", "endpoint", "host")
	uid, _, _ := unstructured.NestedString(current.Object, "status", "endpoint", "podUID")
	if host != pod.Name+"."+testNamespace+".svc" || uid != string(pod.UID) {
		t.Fatalf("endpoint resolved to %q with Pod UID %q", host, uid)
	}
}

func TestReconcileRecoversPodCreateWithoutDuplicatingAttempt(t *testing.T) {
	for _, committed := range []bool{true, false} {
		name := "not-persisted"
		if committed {
			name = "persisted"
		}
		t.Run(name, func(t *testing.T) {
			ctx := context.Background()
			obj, site := sessionFixture(t, "inventory", time.Now())
			obj.SetFinalizers([]string{finalizer})
			creates := 0
			kube := fake.NewClientBuilder().WithObjects(obj, sessionSecret(obj)).
				WithStatusSubresource(resource("ConsoleSession")).
				WithInterceptorFuncs(interceptor.Funcs{
					Create: func(ctx context.Context, c client.WithWatch, object client.Object, opts ...client.CreateOption) error {
						pod, ok := object.(*core.Pod)
						if !ok {
							return c.Create(ctx, object, opts...)
						}
						creates++
						if committed {
							pod.UID = "runtime-uid"
							if err := c.Create(ctx, object, opts...); err != nil {
								return err
							}
						}
						return api.NewTimeoutError("test Pod create response", 1)
					},
				}).Build()
			r := SessionReconciler{client: kube, namespace: testNamespace, site: site}
			request := ctrl.Request{NamespacedName: client.ObjectKeyFromObject(obj)}
			if _, err := r.Reconcile(ctx, request); !api.IsTimeout(err) {
				t.Fatalf("expected interrupted Pod create, got %v", err)
			}

			if committed {
				// The next reconcile recovers the observed Pod UID from Kubernetes.
				reconcileSession(t, &r, obj)
				reconcileState(t, &r, obj, "Starting", "WaitingForRuntime")
				claim, err := r.claim(ctx, obj, site.Bindings[0].Target, false)
				if err != nil || claim.Data["podUID"] != "runtime-uid" {
					t.Fatalf("runtime identity was not recovered: %v", err)
				}
			} else {
				reconcileState(t, &r, obj, "Closing", "RuntimeMissingAfterAttempt")
				reconcileState(t, &r, obj, "Closing", "RuntimeCleanupUnknown")
				target := site.Bindings[0].Target
				claim, err := r.claim(ctx, obj, target, false)
				if err != nil {
					t.Fatalf("uncertain create must retain the claim: %v", err)
				}
				claim.Data["cleanup"] = "confirmed"
				claim.Data["recoveryEvidence"] = "example-recovery"
				if err := kube.Update(ctx, claim); err != nil {
					t.Fatal(err)
				}
				reconcileState(t, &r, obj, "Closed", "CleanupConfirmed")
				next := obj.DeepCopy()
				next.SetName("next")
				next.SetUID("next-session")
				if _, err := r.claim(ctx, next, target, true); err != nil {
					t.Fatalf("verified recovery should allow a new session: %v", err)
				}
			}
			if creates != 1 {
				t.Fatalf("got %d Pod create calls, want 1", creates)
			}
		})
	}
}

func TestRetryAfterPodAdmissionRejectsCreate(t *testing.T) {
	ctx := context.Background()
	obj, site := sessionFixture(t, "inventory", time.Now())
	obj.SetFinalizers([]string{finalizer})
	creates := 0
	kube := fake.NewClientBuilder().WithObjects(obj, sessionSecret(obj)).
		WithStatusSubresource(resource("ConsoleSession")).
		WithInterceptorFuncs(interceptor.Funcs{
			Create: func(ctx context.Context, c client.WithWatch, item client.Object, opts ...client.CreateOption) error {
				if pod, ok := item.(*core.Pod); ok {
					creates++
					if creates == 1 {
						return api.NewForbidden(core.Resource("pods"), pod.Name, errors.New("quota exceeded"))
					}
					pod.UID = "accepted"
				}
				return c.Create(ctx, item, opts...)
			},
		}).Build()
	r := SessionReconciler{client: kube, namespace: testNamespace, site: site}
	if _, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: client.ObjectKeyFromObject(obj)}); !api.IsForbidden(err) {
		t.Fatalf("expected quota rejection, got %v", err)
	}
	reconcileState(t, &r, obj, "Starting", "RuntimeCreated")
	claim, err := r.claim(ctx, obj, site.Bindings[0].Target, false)
	if err != nil || creates != 2 || claim.Data["podUID"] != "accepted" {
		t.Fatalf("rejected create did not recover: creates=%d err=%v", creates, err)
	}
}

func TestExpiredSessionReleasesClaimOnlyAfterConfirmedRuntimeCleanup(t *testing.T) {
	for _, tc := range []struct {
		name          string
		podUID        string
		message       string
		exitCode      int32
		phase, reason string
	}{
		{"confirmed", "runtime-uid", "cleanup-confirmed", 0, "Closed", "CleanupConfirmed"},
		{"expired before UID persisted", "runtime-uid", "cleanup-confirmed", 0, "Closed", "CleanupConfirmed"},
		{"uncertain", "runtime-uid", "cleanup-uncertain", 1, "Closing", "UpstreamCleanupUnknown"},
		{"replacement", "different-uid", "cleanup-confirmed", 0, "Closing", "RuntimeCleanupUnknown"},
		{"startup failure", "runtime-uid", "startup-failed:BackendUnavailable", 2, "Closed", "BackendUnavailable"},
		{"unknown startup message", "runtime-uid", "startup-failed:Other", 2, "Closing", "UpstreamCleanupUnknown"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			obj, site := sessionFixture(t, "inventory", time.Now().Add(-3*time.Minute))
			obj.SetFinalizers([]string{finalizer, "example.test/other-controller"})
			obj.Object["status"] = map[string]any{"phase": "Ready", "endpoint": map[string]any{"host": "old"}}
			pod := &core.Pod{ObjectMeta: childMeta(obj, runtimeName(obj.GetUID()), nil)}
			pod.UID = types.UID(tc.podUID)
			pod.Status.Phase = core.PodSucceeded
			if tc.exitCode != 0 {
				pod.Status.Phase = core.PodFailed
			}
			pod.Status.ContainerStatuses = []core.ContainerStatus{{
				Name: "runtime",
				State: core.ContainerState{Terminated: &core.ContainerStateTerminated{
					ExitCode: tc.exitCode, Message: tc.message,
				}},
			}}
			secret := sessionSecret(obj)
			interrupted := false
			stopBeforeSecretDeletion := tc.name == "startup failure"
			kube := fake.NewClientBuilder().WithObjects(obj, pod, secret).
				WithStatusSubresource(resource("ConsoleSession")).
				WithInterceptorFuncs(interceptor.Funcs{
					Delete: func(ctx context.Context, c client.WithWatch, obj client.Object, opts ...client.DeleteOption) error {
						if _, ok := obj.(*core.Secret); ok && stopBeforeSecretDeletion && !interrupted {
							interrupted = true
							return errors.New("interrupted cleanup")
						}
						return c.Delete(ctx, obj, opts...)
					},
				}).Build()
			r := SessionReconciler{client: kube, namespace: testNamespace, site: site}
			target := site.Bindings[0].Target
			claim, err := r.claim(ctx, obj, target, true)
			if err != nil {
				t.Fatal(err)
			}
			claim.Data["attempt"] = pod.Name
			if tc.name != "expired before UID persisted" {
				claim.Data["podUID"] = "runtime-uid"
			}
			if err := kube.Update(ctx, claim); err != nil {
				t.Fatal(err)
			}
			if tc.name == "expired before UID persisted" {
				reconcileSession(t, &r, obj)
				observed, err := r.claim(ctx, obj, target, false)
				if err != nil || observed.Data["podUID"] != string(pod.UID) {
					t.Fatalf("failed to recover the terminal Pod UID: %v", err)
				}
			}
			if stopBeforeSecretDeletion {
				key := client.ObjectKeyFromObject(obj)
				if _, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: key}); err == nil || !interrupted {
					t.Fatalf("expected interrupted cleanup, got %v", err)
				}
			}

			current := reconcileState(t, &r, obj, tc.phase, tc.reason)
			if _, exists, _ := unstructured.NestedFieldNoCopy(current.Object, "status", "endpoint"); exists {
				t.Fatal("expired session still advertises an endpoint")
			}
			closed := tc.phase == "Closed"
			for _, child := range []client.Object{pod, secret, claim} {
				err := kube.Get(ctx, client.ObjectKeyFromObject(child), child)
				if (closed && !api.IsNotFound(err)) || (!closed && err != nil) {
					t.Fatalf("unexpected child %s state after %s: %v", child.GetName(), tc.phase, err)
				}
			}
			finalizers := current.GetFinalizers()
			if contains(finalizers, finalizer) == closed || !contains(finalizers, "example.test/other-controller") {
				t.Fatalf("unexpected finalizers after %s: %v", tc.phase, finalizers)
			}
		})
	}
}

func TestLateCredentialsDoNotStartAnExpiredSession(t *testing.T) {
	ctx := context.Background()
	obj, site := sessionFixture(t, "inventory", time.Now().Add(-3*time.Minute))
	secret := sessionSecret(obj)
	kube := fake.NewClientBuilder().WithObjects(obj, secret).
		WithStatusSubresource(resource("ConsoleSession")).Build()
	r := SessionReconciler{client: kube, namespace: testNamespace, site: site}
	reconcileState(t, &r, obj, "Closed", "CleanupConfirmed")

	var pods core.PodList
	if err := kube.List(ctx, &pods, client.InNamespace(testNamespace)); err != nil {
		t.Fatal(err)
	}
	if len(pods.Items) != 0 {
		t.Fatal("late credentials started a runtime for an expired session")
	}
	if err := kube.Get(ctx, client.ObjectKeyFromObject(secret), secret); !api.IsNotFound(err) {
		t.Fatalf("expired credentials should be gone: %v", err)
	}
}

func TestSessionTransportContract(t *testing.T) {
	for _, tc := range []struct {
		name, source, kind, backend, transport string
		port                                   int32
	}{
		{"legacy-graphical", "inventory", "", "openbmc", "rfb-3.8-none", 5900},
		{"inventory-serial", "inventory", "Serial", "serial-ipmi", "serial-gateway-v1", 5901},
		{"ironic-serial", "ironic", "Serial", "openbmc-ssh", "serial-raw", 5901},
	} {
		t.Run(tc.name, func(t *testing.T) {
			ctx := context.Background()
			obj, site := sessionFixture(t, tc.source, time.Now())
			b := &site.Bindings[0]
			b.ConsoleType, b.Backend = tc.kind, tc.backend
			if tc.kind == "Serial" {
				if err := unstructured.SetNestedField(obj.Object, tc.kind, "spec", "consoleType"); err != nil {
					t.Fatal(err)
				}
			}
			if err := unstructured.SetNestedField(obj.Object, tc.backend, "spec", "backendRef", "name"); err != nil {
				t.Fatal(err)
			}
			contract := "v1"
			if tc.kind == "Serial" {
				contract = "serial-v1"
			}
			site.Backends[tc.backend] = Backend{Contract: contract, Image: "runtime:test"}
			kube := fake.NewClientBuilder().WithStatusSubresource(obj).WithObjects(obj, sessionSecret(obj)).Build()
			r := SessionReconciler{client: kube, namespace: testNamespace, site: site}
			reconcileSession(t, &r, obj)
			reconcileState(t, &r, obj, "Starting", "RuntimeCreated")
			key := client.ObjectKey{Namespace: testNamespace, Name: runtimeName(obj.GetUID())}
			var pod core.Pod
			var cfg core.ConfigMap
			if err := kube.Get(ctx, key, &pod); err != nil {
				t.Fatal(err)
			}
			if err := kube.Get(ctx, key, &cfg); err != nil {
				t.Fatal(err)
			}
			c := pod.Spec.Containers[0]
			var settings map[string]any
			if err := json.Unmarshal([]byte(cfg.Data["runtime.json"]), &settings); err != nil {
				t.Fatal(err)
			}
			if c.Ports[0].ContainerPort != tc.port {
				t.Fatalf("data port %d", c.Ports[0].ContainerPort)
			}
			if tc.kind == "Serial" {
				if c.ReadinessProbe.HTTPGet == nil || settings["transport"] != tc.transport || settings["consoleType"] != "Serial" {
					t.Fatal("serial contract mismatch")
				}
			} else if c.ReadinessProbe.TCPSocket == nil || len(c.Args) != 0 || settings["transport"] != nil || settings["consoleType"] != nil || settings["historySeconds"] != nil {
				t.Fatal("legacy graphical runtime configuration changed")
			}
		})
	}
}
