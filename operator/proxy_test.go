// Copyright (c) 2026 WISTRON, Inc.
// SPDX-License-Identifier: Apache-2.0

package main

import (
	"context"
	"reflect"
	"strings"
	"testing"

	apps "k8s.io/api/apps/v1"
	core "k8s.io/api/core/v1"
	api "k8s.io/apimachinery/pkg/api/errors"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

func proxyFixture(mode string) *unstructured.Unstructured {
	obj := resource("IronicConsoleProxy")
	obj.SetNamespace(testNamespace)
	obj.SetName("proxy")
	obj.SetUID("proxy-uid")
	obj.SetGeneration(1)
	obj.Object["spec"] = map[string]any{
		"mode": mode, "serviceName": "upstream-proxy", "port": int64(6080),
		"image": "ironic:test@sha256:" + strings.Repeat("a", 64), "configSecretName": "proxy-config",
	}
	return obj
}

func reconcileProxy(t *testing.T, r *ProxyReconciler, obj *unstructured.Unstructured, ready, reason string) {
	t.Helper()
	ctx := context.Background()
	key := client.ObjectKeyFromObject(obj)
	if _, err := r.Reconcile(ctx, ctrl.Request{NamespacedName: key}); err != nil {
		t.Fatal(err)
	}
	current := resource("IronicConsoleProxy")
	if err := r.client.Get(ctx, key, current); err != nil {
		t.Fatal(err)
	}
	status, _, _ := unstructured.NestedMap(current.Object, "status")
	if status["ready"] != ready || status["reason"] != reason {
		t.Fatalf("status = %v, want %s/%s", status, ready, reason)
	}
}

func TestExternalProxyObservesServiceWithoutChangingIt(t *testing.T) {
	ctx := context.Background()
	obj := proxyFixture("External")
	svc := &core.Service{
		ObjectMeta: meta.ObjectMeta{Name: "upstream-proxy", Namespace: testNamespace},
		Spec: core.ServiceSpec{
			Selector: map[string]string{"app": "existing-proxy"},
			Ports:    []core.ServicePort{{Port: 6080}},
		},
	}
	key := client.ObjectKeyFromObject(svc)
	kube := fake.NewClientBuilder().WithObjects(obj).
		WithStatusSubresource(resource("IronicConsoleProxy")).Build()
	r := ProxyReconciler{client: kube, namespace: testNamespace}
	reconcileProxy(t, &r, obj, "False", "ServiceMissing")
	if err := kube.Create(ctx, svc); err != nil {
		t.Fatal(err)
	}
	svc.Spec.Ports[0].Protocol = core.ProtocolUDP
	if err := kube.Update(ctx, svc); err != nil {
		t.Fatal(err)
	}
	reconcileProxy(t, &r, obj, "False", "ServicePortMissing")
	svc.Spec.Ports[0].Protocol = core.ProtocolTCP
	if err := kube.Update(ctx, svc); err != nil {
		t.Fatal(err)
	}
	reconcileProxy(t, &r, obj, "Unknown", "ServiceConfigured")
	var current core.Service
	if err := kube.Get(ctx, key, &current); err != nil {
		t.Fatal(err)
	}
	if current.ResourceVersion != svc.ResourceVersion || !reflect.DeepEqual(current.Spec, svc.Spec) {
		t.Fatal("external Service was modified")
	}
	var deployment apps.Deployment
	if err := kube.Get(ctx, key, &deployment); !api.IsNotFound(err) {
		t.Fatalf("unexpected external proxy Deployment: %v", err)
	}
}

func TestManagedProxyCreatesOwnedResourcesAndWaitsForAvailableReplica(t *testing.T) {
	ctx := context.Background()
	obj := proxyFixture("Managed")
	kube := fake.NewClientBuilder().WithObjects(obj).
		WithStatusSubresource(resource("IronicConsoleProxy")).Build()
	r := ProxyReconciler{client: kube, namespace: testNamespace}
	reconcileProxy(t, &r, obj, "False", "WaitingForProxy")

	key := types.NamespacedName{Namespace: testNamespace, Name: "upstream-proxy"}
	var deployment apps.Deployment
	var service core.Service
	for _, child := range []client.Object{&deployment, &service} {
		if err := kube.Get(ctx, key, child); err != nil {
			t.Fatal(err)
		}
		if !ownedBy(child, obj) {
			t.Fatalf("%T is missing proxy ownership", child)
		}
	}
	spec := deployment.Spec.Template.Spec
	if len(spec.Containers) != 1 || !reflect.DeepEqual(spec.Containers[0].Command, []string{"ironic-novncproxy"}) ||
		len(spec.Volumes) != 1 || spec.Volumes[0].Secret == nil || spec.Volumes[0].Secret.SecretName != "proxy-config" {
		t.Fatal("managed Deployment lacks the upstream proxy or its config mount")
	}
	if len(service.Spec.Ports) != 1 || service.Spec.Ports[0].Port != 6080 {
		t.Fatalf("Service ports = %v", service.Spec.Ports)
	}
	deployment.Status.ObservedGeneration = deployment.Generation
	deployment.Status.Replicas = 1
	deployment.Status.AvailableReplicas = 1
	if err := kube.Status().Update(ctx, &deployment); err != nil {
		t.Fatal(err)
	}
	reconcileProxy(t, &r, obj, "False", "WaitingForProxy")
	// During a rolling upgrade only the old pod may be available.
	deployment.Status.UpdatedReplicas = 1
	deployment.Status.Replicas = 2
	if err := kube.Status().Update(ctx, &deployment); err != nil {
		t.Fatal(err)
	}
	reconcileProxy(t, &r, obj, "False", "WaitingForProxy")
	deployment.Status.Replicas = 1
	if err := kube.Status().Update(ctx, &deployment); err != nil {
		t.Fatal(err)
	}
	reconcileProxy(t, &r, obj, "True", "ProxyListenerReady")
}

func TestManagedProxyLeavesExistingUnownedDeploymentIntact(t *testing.T) {
	ctx := context.Background()
	obj := proxyFixture("Managed")
	deployment := &apps.Deployment{
		ObjectMeta: meta.ObjectMeta{Name: "upstream-proxy", Namespace: testNamespace, UID: "existing-uid"},
	}
	kube := fake.NewClientBuilder().WithObjects(obj, deployment).
		WithStatusSubresource(resource("IronicConsoleProxy")).Build()
	r := ProxyReconciler{client: kube, namespace: testNamespace}
	reconcileProxy(t, &r, obj, "False", "ManagedProxyUnavailable")

	var current apps.Deployment
	key := client.ObjectKeyFromObject(deployment)
	if err := kube.Get(ctx, key, &current); err != nil {
		t.Fatal(err)
	}
	if current.UID != deployment.UID || ownedBy(&current, obj) || len(current.Spec.Template.Spec.Containers) != 0 {
		t.Fatal("unowned Deployment was changed")
	}
}
