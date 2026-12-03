// Copyright (c) 2026 WISTRON, Inc.
// SPDX-License-Identifier: Apache-2.0

//go:build integration

package main

import (
	"context"
	"testing"
	"time"

	apps "k8s.io/api/apps/v1"
	core "k8s.io/api/core/v1"
	api "k8s.io/apimachinery/pkg/api/errors"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/envtest"
)

func TestCRDSchemas(t *testing.T) {
	server := &envtest.Environment{
		UseExistingCluster:    ptr(false),
		CRDDirectoryPaths:     []string{"../chart/bmc-console-kit-crds/crds"},
		ErrorIfCRDPathMissing: true,
	}
	cfg, err := server.Start()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		if err := server.Stop(); err != nil {
			t.Error(err)
		}
	})
	kube, err := client.New(cfg, client.Options{})
	if err != nil {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	if err := kube.Create(ctx, &core.Namespace{ObjectMeta: meta.ObjectMeta{Name: testNamespace}}); err != nil {
		t.Fatal(err)
	}

	t.Run("ConsoleSession", func(t *testing.T) {
		obj, _ := sessionFixture(t, "inventory", time.Time{})
		obj.SetUID("")
		obj.SetGeneration(0)
		if err := kube.Create(ctx, obj); err != nil {
			t.Fatal(err)
		}
		if obj.GetUID() == "" {
			t.Fatal("API server did not assign a session UID")
		}

		for _, tc := range []struct {
			field string
			value any
		}{
			{"accessMode", "Unsupported"},
			{"consoleType", "Unsupported"},
			{"maxDurationSeconds", int64(9)},
		} {
			bad, _ := sessionFixture(t, "inventory", time.Time{})
			bad.SetName("invalid-session")
			bad.SetUID("")
			bad.SetGeneration(0)
			bad.Object["spec"].(map[string]any)[tc.field] = tc.value
			if err := kube.Create(ctx, bad); !api.IsInvalid(err) {
				t.Fatalf("invalid %s: expected HTTP 422, got %v", tc.field, err)
			}
		}

		obj.Object["status"] = map[string]any{
			"phase": "Ready", "reason": "RFBListenerReady",
			"observedGeneration": obj.GetGeneration(), "sessionUID": string(obj.GetUID()),
			"runtimeContract": "v1",
			"endpoint": map[string]any{
				"host": "fixture.test.svc", "port": int64(5900),
				"transport": "rfb-3.8-none", "podUID": "fixture-pod",
			},
		}
		if err := kube.Status().Update(ctx, obj); err != nil {
			t.Fatalf("write session status: %v", err)
		}
		current := resource("ConsoleSession")
		if err := kube.Get(ctx, client.ObjectKeyFromObject(obj), current); err != nil {
			t.Fatal(err)
		}
		uid, _, _ := unstructured.NestedString(current.Object, "status", "sessionUID")
		phase, _, _ := unstructured.NestedString(current.Object, "status", "phase")
		if uid != string(obj.GetUID()) || phase != "Ready" {
			t.Fatalf("stored status = %s / %s", phase, uid)
		}

		kind, _, _ := unstructured.NestedString(current.Object, "spec", "consoleType")
		if kind != "Graphical" {
			t.Fatalf("legacy session type = %q", kind)
		}
		changed := current.DeepCopy()
		_ = unstructured.SetNestedField(changed.Object, "Serial", "spec", "consoleType")
		if err := kube.Update(ctx, changed); !api.IsInvalid(err) {
			t.Fatalf("changed console type: %v", err)
		}
		changed = current.DeepCopy()
		if err := unstructured.SetNestedField(changed.Object, "other-node", "spec", "targetRef", "id"); err != nil {
			t.Fatal(err)
		}
		if err := kube.Update(ctx, changed); !api.IsInvalid(err) {
			t.Fatalf("changed session identity: expected HTTP 422, got %v", err)
		}

		spec := current.Object["spec"].(map[string]any)
		spec["desiredState"] = "Closed"
		if err := kube.Update(ctx, current); err != nil {
			t.Fatalf("close session: %v", err)
		}
		current.Object["spec"].(map[string]any)["desiredState"] = "Open"
		if err := kube.Update(ctx, current); !api.IsInvalid(err) {
			t.Fatalf("reopened session: expected HTTP 422, got %v", err)
		}
	})

	t.Run("IronicConsoleProxy", func(t *testing.T) {
		external := proxyFixture("External")
		external.SetUID("")
		external.SetGeneration(0)
		unstructured.RemoveNestedField(external.Object, "spec", "image")
		unstructured.RemoveNestedField(external.Object, "spec", "configSecretName")
		if err := kube.Create(ctx, external); err != nil {
			t.Fatalf("create External proxy: %v", err)
		}
		external.Object["status"] = map[string]any{
			"ready": "Unknown", "reason": "ServiceConfigured", "observedGeneration": external.GetGeneration(),
		}
		if err := kube.Status().Update(ctx, external); err != nil {
			t.Fatalf("write proxy status: %v", err)
		}

		managed := proxyFixture("Managed")
		managed.SetName("managed")
		managed.SetUID("")
		managed.SetGeneration(0)
		missingConfig := managed.DeepCopy()
		unstructured.RemoveNestedField(missingConfig.Object, "spec", "configSecretName")
		if err := kube.Create(ctx, missingConfig); !api.IsInvalid(err) {
			t.Fatalf("Managed proxy missing config: expected HTTP 422, got %v", err)
		}
		if err := kube.Create(ctx, managed); err != nil {
			t.Fatalf("create Managed proxy: %v", err)
		}
		managed.Object["spec"].(map[string]any)["port"] = int64(6081)
		if err := kube.Update(ctx, managed); err != nil {
			t.Fatalf("update Managed proxy port: %v", err)
		}

		for field, value := range map[string]string{"mode": "External", "serviceName": "other-proxy"} {
			changed := managed.DeepCopy()
			changed.Object["spec"].(map[string]any)[field] = value
			if err := kube.Update(ctx, changed); !api.IsInvalid(err) {
				t.Fatalf("changed proxy %s: expected HTTP 422, got %v", field, err)
			}
		}
		t.Run("ManagedRollout", func(t *testing.T) {
			r := ProxyReconciler{client: kube, namespace: testNamespace}
			reconcileProxy(t, &r, managed, "False", "WaitingForProxy")
			var deployment apps.Deployment
			if err := kube.Get(ctx, client.ObjectKey{Namespace: testNamespace, Name: "upstream-proxy"}, &deployment); err != nil {
				t.Fatal(err)
			}
			// envtest supplies the API server. Supply the Deployment controller's status.
			deployment.Status = apps.DeploymentStatus{ObservedGeneration: deployment.Generation, Replicas: 1, UpdatedReplicas: 1, ReadyReplicas: 1, AvailableReplicas: 1}
			if err := kube.Status().Update(ctx, &deployment); err != nil {
				t.Fatal(err)
			}
			reconcileProxy(t, &r, managed, "True", "ProxyListenerReady")
			if err := kube.Get(ctx, client.ObjectKeyFromObject(managed), managed); err != nil {
				t.Fatal(err)
			}
			managed.Object["spec"].(map[string]any)["configSecretName"] = "replacement-config"
			if err := kube.Update(ctx, managed); err != nil {
				t.Fatal(err)
			}
			reconcileProxy(t, &r, managed, "False", "WaitingForProxy")
			if err := kube.Get(ctx, client.ObjectKeyFromObject(&deployment), &deployment); err != nil {
				t.Fatal(err)
			}
			deployment.Status.ObservedGeneration = deployment.Generation
			deployment.Status.Replicas = 2
			if err := kube.Status().Update(ctx, &deployment); err != nil {
				t.Fatal(err)
			}
			reconcileProxy(t, &r, managed, "False", "WaitingForProxy")
			deployment.Status.Replicas = 1
			if err := kube.Status().Update(ctx, &deployment); err != nil {
				t.Fatal(err)
			}
			reconcileProxy(t, &r, managed, "True", "ProxyListenerReady")
		})
	})
}
