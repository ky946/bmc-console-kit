// Copyright (c) 2026 WISTRON, Inc.
// SPDX-License-Identifier: Apache-2.0

package main

import (
	"context"
	"fmt"
	"reflect"

	apps "k8s.io/api/apps/v1"
	core "k8s.io/api/core/v1"
	api "k8s.io/apimachinery/pkg/api/errors"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
)

type ProxyReconciler struct {
	client    client.Client
	namespace string
}

func (r *ProxyReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	if req.Namespace != r.namespace {
		return ctrl.Result{}, nil
	}
	obj := resource("IronicConsoleProxy")
	if err := r.client.Get(ctx, req.NamespacedName, obj); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	mode, _, _ := unstructured.NestedString(obj.Object, "spec", "mode")
	service, _, _ := unstructured.NestedString(obj.Object, "spec", "serviceName")
	port, _, _ := unstructured.NestedInt64(obj.Object, "spec", "port")
	if mode == "Managed" {
		if err := r.managed(ctx, obj, service, int32(port)); err != nil {
			return recheck, r.status(ctx, obj, "False", "ManagedProxyUnavailable")
		}
	}
	var svc core.Service
	err := r.client.Get(ctx, types.NamespacedName{Namespace: req.Namespace, Name: service}, &svc)
	if api.IsNotFound(err) {
		return recheck, r.status(ctx, obj, "False", "ServiceMissing")
	}
	if err != nil {
		return ctrl.Result{}, err
	}
	for _, exposed := range svc.Spec.Ports {
		if int64(exposed.Port) == port && (exposed.Protocol == "" || exposed.Protocol == core.ProtocolTCP) {
			if mode == "Managed" {
				var deployment apps.Deployment
				if err := r.client.Get(ctx, client.ObjectKeyFromObject(&svc), &deployment); err != nil {
					return ctrl.Result{}, err
				}
				// AvailableReplicas alone can refer to the old proxy during a rollout.
				status := deployment.Status
				if status.ObservedGeneration >= deployment.Generation &&
					status.UpdatedReplicas == 1 && status.Replicas == 1 && status.AvailableReplicas == 1 {
					return recheck, r.status(ctx, obj, "True", "ProxyListenerReady")
				}
				return recheck, r.status(ctx, obj, "False", "WaitingForProxy")
			}
			return recheck, r.status(ctx, obj, "Unknown", "ServiceConfigured")
		}
	}
	return recheck, r.status(ctx, obj, "False", "ServicePortMissing")
}

func (r *ProxyReconciler) managed(ctx context.Context, obj *unstructured.Unstructured, name string, port int32) error {
	image, _, _ := unstructured.NestedString(obj.Object, "spec", "image")
	config, _, _ := unstructured.NestedString(obj.Object, "spec", "configSecretName")
	if !imageDigest.MatchString(image) || config == "" {
		return fmt.Errorf("invalid upstream proxy configuration")
	}
	labels := map[string]string{"consolekit.io/proxy": obj.GetName()}
	deployment := &apps.Deployment{ObjectMeta: meta.ObjectMeta{Name: name, Namespace: obj.GetNamespace()}}
	_, err := controllerutil.CreateOrUpdate(ctx, r.client, deployment, func() error {
		if deployment.GetResourceVersion() != "" && !ownedBy(deployment, obj) {
			return fmt.Errorf("proxy deployment ownership conflict")
		}
		deployment.OwnerReferences = childMeta(obj, name, labels).OwnerReferences
		deployment.Spec.Replicas = ptr(int32(1))
		deployment.Spec.Selector = ptr(selector(labels))
		deployment.Spec.Template.Labels = labels
		deployment.Spec.Template.Spec.AutomountServiceAccountToken = ptr(false)
		deployment.Spec.Template.Spec.EnableServiceLinks = ptr(false)
		container := core.Container{Name: "proxy"}
		if existing := deployment.Spec.Template.Spec.Containers; len(existing) == 1 {
			container = existing[0]
		}
		container.Image = image
		container.Command = []string{"ironic-novncproxy"}
		container.Args = []string{"--config-file", "/etc/ironic/ironic.conf"}
		container.Ports = []core.ContainerPort{{Name: "novnc", ContainerPort: port, Protocol: core.ProtocolTCP}}
		if container.ReadinessProbe == nil {
			container.ReadinessProbe = &core.Probe{ProbeHandler: core.ProbeHandler{
				TCPSocket: &core.TCPSocketAction{Port: intstr.FromString("novnc")},
			}}
		}
		container.SecurityContext = &core.SecurityContext{
			AllowPrivilegeEscalation: ptr(false),
			Capabilities:             &core.Capabilities{Drop: []core.Capability{"ALL"}},
		}
		container.VolumeMounts = []core.VolumeMount{{Name: "config", MountPath: "/etc/ironic", ReadOnly: true}}
		deployment.Spec.Template.Spec.Containers = []core.Container{container}
		deployment.Spec.Template.Spec.Volumes = []core.Volume{{
			Name: "config", VolumeSource: core.VolumeSource{
				Secret: &core.SecretVolumeSource{SecretName: config, DefaultMode: ptr(int32(0644))},
			},
		}}
		return nil
	})
	if err != nil {
		return err
	}
	svc := &core.Service{ObjectMeta: meta.ObjectMeta{Name: name, Namespace: obj.GetNamespace()}}
	_, err = controllerutil.CreateOrUpdate(ctx, r.client, svc, func() error {
		if svc.GetResourceVersion() != "" && !ownedBy(svc, obj) {
			return fmt.Errorf("proxy service ownership conflict")
		}
		svc.OwnerReferences = childMeta(obj, name, labels).OwnerReferences
		svc.Spec.Selector = labels
		svc.Spec.Ports = []core.ServicePort{{
			Name: "novnc", Port: port, Protocol: core.ProtocolTCP, TargetPort: intstr.FromString("novnc"),
		}}
		return nil
	})
	return err
}

func (r *ProxyReconciler) status(ctx context.Context, obj *unstructured.Unstructured, ready, reason string) error {
	old, _, _ := unstructured.NestedMap(obj.Object, "status")
	fresh := map[string]any{"ready": ready, "reason": reason, "observedGeneration": obj.GetGeneration()}
	if reflect.DeepEqual(old, fresh) {
		return nil
	}
	obj.Object["status"] = fresh
	return r.client.Status().Update(ctx, obj)
}
