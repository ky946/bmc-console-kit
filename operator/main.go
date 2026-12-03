// Copyright (c) 2026 WISTRON, Inc.
// SPDX-License-Identifier: Apache-2.0

package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"time"

	core "k8s.io/api/core/v1"
	api "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/healthz"
	"sigs.k8s.io/controller-runtime/pkg/log/zap"
	"sigs.k8s.io/controller-runtime/pkg/metrics/server"
	"sigs.k8s.io/controller-runtime/pkg/webhook"
)

var groupVersion = schema.GroupVersion{Group: "consolekit.io", Version: "v1alpha1"}
var errUnverifiedSecret = errors.New("invalid session credentials binding")

func resource(kind string) *unstructured.Unstructured {
	obj := &unstructured.Unstructured{}
	obj.SetGroupVersionKind(groupVersion.WithKind(kind))
	return obj
}

func sessionSpec(obj *unstructured.Unstructured) (SessionSpec, error) {
	var spec SessionSpec
	raw, err := json.Marshal(obj.Object["spec"])
	if err != nil {
		return spec, err
	}
	return spec, json.Unmarshal(raw, &spec)
}

func run() error {
	namespace := os.Getenv("POD_NAMESPACE")
	if namespace == "" {
		return fmt.Errorf("POD_NAMESPACE is required")
	}
	site, err := loadSite("/etc/consolekit/site.json")
	if err != nil {
		return err
	}
	cfg, err := ctrl.GetConfig()
	if err != nil {
		return err
	}
	ctrl.SetLogger(zap.New(zap.UseDevMode(false)))
	manager, err := ctrl.NewManager(cfg, ctrl.Options{
		HealthProbeBindAddress: ":8081",
		WebhookServer:          webhook.NewServer(webhook.Options{Port: 9443, CertDir: "/tls"}),
		Cache:                  cache.Options{DefaultNamespaces: map[string]cache.Config{namespace: {}}},
		Metrics:                server.Options{BindAddress: "0"},
	})
	if err != nil {
		return err
	}
	if err := manager.AddHealthzCheck("healthz", healthz.Ping); err != nil {
		return err
	}
	live, err := client.New(cfg, client.Options{Scheme: manager.GetScheme()})
	if err != nil {
		return err
	}
	r := &SessionReconciler{
		client: live, namespace: namespace, site: site,
		http: &http.Client{Timeout: 2 * time.Second, Transport: &http.Transport{},
			CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }},
	}
	manager.GetWebhookServer().Register("/validate", &SessionAdmission{
		Client: live, Site: site, Namespace: namespace,
		Operator: "system:serviceaccount:" + namespace + ":" + os.Getenv("SERVICE_ACCOUNT"),
	})
	if err := ctrl.NewControllerManagedBy(manager).For(resource("ConsoleSession")).Complete(r); err != nil {
		return err
	}
	p := &ProxyReconciler{client: live, namespace: namespace}
	if err := ctrl.NewControllerManagedBy(manager).For(resource("IronicConsoleProxy")).Complete(p); err != nil {
		return err
	}
	return manager.Start(ctrl.SetupSignalHandler())
}

func main() {
	checkSite := flag.String("check-site", "", "validate the rendered site JSON and exit")
	flag.Parse()
	if *checkSite != "" {
		if _, err := loadSite(*checkSite); err != nil {
			slog.Error("SiteConfigurationInvalid", "error", err)
			os.Exit(1)
		}
		fmt.Println("SiteConfigurationValid")
		return
	}
	if err := run(); err != nil {
		slog.Error("OperatorStopped", "error", err)
		os.Exit(1)
	}
}

func ownedBy(obj client.Object, session *unstructured.Unstructured) bool {
	for _, owner := range obj.GetOwnerReferences() {
		if owner.UID == session.GetUID() && owner.Name == session.GetName() &&
			owner.APIVersion == groupVersion.String() && owner.Kind == session.GetKind() {
			return true
		}
	}
	return false
}

func createOnce(ctx context.Context, c client.Client, obj client.Object, owner *unstructured.Unstructured) error {
	if err := c.Create(ctx, obj); !api.IsAlreadyExists(err) {
		return err
	}
	if err := c.Get(ctx, client.ObjectKeyFromObject(obj), obj); err != nil {
		return err
	}
	if !ownedBy(obj, owner) {
		return fmt.Errorf("resource ownership conflict")
	}
	return nil
}

func deleteKnown(ctx context.Context, c client.Client, obj client.Object) error {
	uid, version := obj.GetUID(), obj.GetResourceVersion()
	return client.IgnoreNotFound(c.Delete(ctx, obj,
		client.Preconditions{UID: &uid, ResourceVersion: &version}))
}

func ownedSecret(ctx context.Context, c client.Client, obj *unstructured.Unstructured, name string) (*core.Secret, error) {
	var secret core.Secret
	err := c.Get(ctx, types.NamespacedName{Namespace: obj.GetNamespace(), Name: name}, &secret)
	if err != nil {
		return nil, err
	}
	if !ownedBy(&secret, obj) || secret.Immutable == nil || !*secret.Immutable ||
		secret.Labels["consolekit.io/session-secret"] != "true" {
		return nil, errUnverifiedSecret
	}
	return &secret, nil
}
