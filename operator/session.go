// Copyright (c) 2026 WISTRON, Inc.
// SPDX-License-Identifier: Apache-2.0

package main

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net"
	"net/http"
	"reflect"
	"strconv"
	"strings"
	"time"

	core "k8s.io/api/core/v1"
	network "k8s.io/api/networking/v1"
	api "k8s.io/apimachinery/pkg/api/errors"
	quantity "k8s.io/apimachinery/pkg/api/resource"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

const finalizer = "consolekit.io/runtime-cleanup"

var recheck = ctrl.Result{RequeueAfter: 3 * time.Second}
var errTargetHeld = errors.New("canonical target already held")

type SessionReconciler struct {
	client    client.Client
	namespace string
	site      Site
	http      *http.Client
}

func (r *SessionReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	if req.Namespace != r.namespace {
		return ctrl.Result{}, nil
	}
	obj := resource("ConsoleSession")
	if err := r.client.Get(ctx, req.NamespacedName, obj); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	spec, err := sessionSpec(obj)
	if err != nil {
		return ctrl.Result{}, err
	}
	phase, _, _ := unstructured.NestedString(obj.Object, "status", "phase")
	created := obj.GetCreationTimestamp().Time
	expires := created.Add(time.Duration(spec.Duration) * time.Second)
	if phase == "Closed" {
		if obj.GetDeletionTimestamp() != nil {
			return ctrl.Result{}, r.removeFinalizer(ctx, obj)
		}
		return ctrl.Result{}, nil
	}
	if spec.State == "Closed" || obj.GetDeletionTimestamp() != nil || phase == "Closing" ||
		time.Now().After(expires) || (phase != "Ready" && time.Since(created) > 45*time.Second) {
		return r.close(ctx, obj, spec, expires)
	}
	binding, backend, ok := r.site.lookup(spec)
	if !ok {
		return recheck, r.status(ctx, obj, expires, "Pending", "BindingDenied", nil)
	}
	secret, err := ownedSecret(ctx, r.client, obj, spec.Credentials)
	if api.IsNotFound(err) {
		return recheck, r.status(ctx, obj, expires, "Pending", "WaitingForCredentials", nil)
	}
	if err != nil {
		return recheck, r.status(ctx, obj, expires, "Pending", "CredentialsUnverified", nil)
	}
	if !contains(obj.GetFinalizers(), finalizer) {
		obj.SetFinalizers(append(obj.GetFinalizers(), finalizer))
		return recheck, r.client.Update(ctx, obj)
	}
	claim, err := r.claim(ctx, obj, spec.Target, true)
	if errors.Is(err, errTargetHeld) {
		return recheck, r.status(ctx, obj, expires, "Pending", "TargetHeld", nil)
	}
	if err != nil {
		return ctrl.Result{}, err
	}
	name := runtimeName(obj.GetUID())
	key := types.NamespacedName{Namespace: req.Namespace, Name: name}
	var pod core.Pod
	err = r.client.Get(ctx, key, &pod)
	if api.IsNotFound(err) && claim.Data["attempt"] == "" {
		if err := r.prepare(ctx, obj, binding, backend, secret, claim, expires); err != nil {
			return ctrl.Result{}, err
		}
		return recheck, r.status(ctx, obj, expires, "Starting", "RuntimeCreated", nil)
	}
	if api.IsNotFound(err) {
		return recheck, r.status(ctx, obj, expires, "Closing", "RuntimeMissingAfterAttempt", nil)
	}
	if err != nil {
		return ctrl.Result{}, err
	}
	if !ownedBy(&pod, obj) || (claim.Data["podUID"] != "" && claim.Data["podUID"] != string(pod.UID)) {
		return recheck, r.status(ctx, obj, expires, "Closing", "RuntimeIdentityMismatch", nil)
	}
	if pod.Status.Phase == core.PodFailed || pod.Status.Phase == core.PodSucceeded {
		return r.close(ctx, obj, spec, expires)
	}
	if claim.Data["podUID"] == "" {
		claim.Data["podUID"] = string(pod.UID)
		return recheck, r.client.Update(ctx, claim)
	}
	for _, condition := range pod.Status.Conditions {
		if condition.Type == core.PodReady && condition.Status == core.ConditionTrue {
			port, _, transport, reason := listener(binding)
			endpoint := map[string]any{
				"host": name + "." + req.Namespace + ".svc", "port": int64(port),
				"transport": transport, "podUID": string(pod.UID),
			}
			return recheck, r.status(ctx, obj, expires, "Ready", reason, endpoint)
		}
	}
	return recheck, r.status(ctx, obj, expires, "Starting", "WaitingForRuntime", nil)
}

func (r *SessionReconciler) claim(ctx context.Context, obj *unstructured.Unstructured, target Target, acquire bool) (*core.ConfigMap, error) {
	raw, _ := json.Marshal(target)
	digest := sha256.Sum256(raw)
	key := types.NamespacedName{Namespace: obj.GetNamespace(), Name: "ck-claim-" + hex.EncodeToString(digest[:24])}
	var claim core.ConfigMap
	err := r.client.Get(ctx, key, &claim)
	if api.IsNotFound(err) && acquire {
		claim = core.ConfigMap{
			ObjectMeta: meta.ObjectMeta{Name: key.Name, Namespace: key.Namespace,
				Labels: map[string]string{"consolekit.io/component": "claim"}},
			Data: map[string]string{"holder": string(obj.GetUID()), "session": obj.GetName()},
		}
		return &claim, r.client.Create(ctx, &claim)
	}
	if err != nil {
		return nil, err
	}
	if claim.Data["holder"] != string(obj.GetUID()) {
		return nil, errTargetHeld
	}
	return &claim, nil
}

func runtimeName(uid types.UID) string {
	sum := sha256.Sum256([]byte(uid))
	return "ck-run-" + hex.EncodeToString(sum[:16])
}

func childMeta(obj *unstructured.Unstructured, name string, labels map[string]string) meta.ObjectMeta {
	return meta.ObjectMeta{
		Name: name, Namespace: obj.GetNamespace(), Labels: labels,
		OwnerReferences: []meta.OwnerReference{*meta.NewControllerRef(obj, obj.GroupVersionKind())},
	}
}

func listener(b Binding) (int, string, string, string) {
	if consoleType(b.ConsoleType) == "Serial" {
		transport := "serial-gateway-v1"
		if b.Source.Kind == "ironic" {
			transport = "serial-raw"
		}
		return 5901, "serial", transport, "SerialListenerReady"
	}
	return 5900, "rfb", "rfb-3.8-none", "RFBListenerReady"
}

func (r *SessionReconciler) prepare(ctx context.Context, obj *unstructured.Unstructured, binding Binding, backend Backend, secret *core.Secret, claim *core.ConfigMap, expires time.Time) error {
	spec, err := sessionSpec(obj)
	if err != nil {
		return err
	}
	name := runtimeName(obj.GetUID())
	labels := map[string]string{"consolekit.io/runtime": name}
	var token [32]byte
	if _, err := rand.Read(token[:]); err != nil {
		return err
	}
	port, portName, transport, _ := listener(binding)
	config := map[string]any{
		"backend": binding.Backend, "endpoint": binding.Endpoint, "accessMode": spec.Access,
		"expiresAt": expires.UTC().Format(time.RFC3339), "keyIntervalMs": binding.KeyPacing,
		"stopToken": hex.EncodeToString(token[:]),
	}
	var args []string
	if consoleType(spec.ConsoleType) == "Serial" {
		config["consoleType"] = "Serial"
		config["transport"] = transport
		config["historySeconds"] = binding.HistorySeconds
		args = []string{"--port", strconv.Itoa(port)}
	}
	settings, err := json.Marshal(config)
	if err != nil {
		return err
	}
	policy := network.NetworkPolicy{
		ObjectMeta: childMeta(obj, name, labels),
		Spec: network.NetworkPolicySpec{
			PodSelector: selector(labels),
			PolicyTypes: []network.PolicyType{network.PolicyTypeIngress, network.PolicyTypeEgress},
			Ingress: []network.NetworkPolicyIngressRule{
				{From: r.site.Entries[binding.Entry].Peers, Ports: []network.NetworkPolicyPort{
					{Port: portSelector(port)},
				}},
				{From: []network.NetworkPolicyPeer{{PodSelector: ptr(selector(map[string]string{
					"app.kubernetes.io/name": "consolekit-operator",
				}))}}, Ports: []network.NetworkPolicyPort{{Port: portSelector(8090)}}},
			},
			Egress: []network.NetworkPolicyEgressRule{{
				To:    []network.NetworkPolicyPeer{{IPBlock: &network.IPBlock{CIDR: binding.Endpoint.Address + "/32"}}},
				Ports: []network.NetworkPolicyPort{{Port: portSelector(binding.Endpoint.Port)}},
			}},
		},
	}
	if binding.EndpointPeer != nil {
		policy.Spec.Egress[0].To = []network.NetworkPolicyPeer{*binding.EndpointPeer}
	}
	if binding.Backend == "serial-ipmi" {
		policy.Spec.Egress[0].Ports[0].Protocol = ptr(core.ProtocolUDP)
	}
	cfg := core.ConfigMap{
		ObjectMeta: childMeta(obj, name, labels),
		Immutable:  ptr(true), Data: map[string]string{"runtime.json": string(settings)},
	}
	service := core.Service{
		ObjectMeta: childMeta(obj, name, labels),
		Spec: core.ServiceSpec{ClusterIP: core.ClusterIPNone, Selector: labels,
			Ports: []core.ServicePort{{Name: portName, Port: int32(port)}}},
	}
	for _, child := range []client.Object{&policy, &cfg, &service} {
		if err := createOnce(ctx, r.client, child, obj); err != nil {
			return err
		}
	}
	pod := core.Pod{
		ObjectMeta: childMeta(obj, name, labels),
		Spec: core.PodSpec{
			RestartPolicy: core.RestartPolicyNever, AutomountServiceAccountToken: ptr(false),
			EnableServiceLinks: ptr(false), TerminationGracePeriodSeconds: ptr(int64(15)),
			SecurityContext: &core.PodSecurityContext{
				RunAsNonRoot: ptr(true), RunAsUser: ptr(int64(65532)), RunAsGroup: ptr(int64(65532)),
				SeccompProfile: &core.SeccompProfile{Type: core.SeccompProfileTypeRuntimeDefault},
			},
			Containers: []core.Container{{
				Name: "runtime", Image: backend.Image, ImagePullPolicy: core.PullIfNotPresent,
				Command: []string{"consolekit-runtime"}, Args: args,
				Resources: core.ResourceRequirements{
					Requests: core.ResourceList{core.ResourceCPU: quantity.MustParse("50m"), core.ResourceMemory: quantity.MustParse("48Mi")},
					Limits:   core.ResourceList{core.ResourceCPU: quantity.MustParse("1"), core.ResourceMemory: quantity.MustParse("256Mi")},
				},
				Ports: []core.ContainerPort{{Name: portName, ContainerPort: int32(port)}},
				SecurityContext: &core.SecurityContext{
					AllowPrivilegeEscalation: ptr(false), ReadOnlyRootFilesystem: ptr(true),
					Capabilities: &core.Capabilities{Drop: []core.Capability{"ALL"}},
				},
				ReadinessProbe: &core.Probe{ProbeHandler: core.ProbeHandler{
					HTTPGet: &core.HTTPGetAction{Path: "/readyz", Port: intstr.FromInt(8090)}}, PeriodSeconds: 3},
				VolumeMounts: []core.VolumeMount{
					{Name: "settings", MountPath: "/etc/consolekit", ReadOnly: true},
					{Name: "credentials", MountPath: "/var/run/consolekit/credentials", ReadOnly: true},
				},
			}},
			Volumes: []core.Volume{
				{Name: "settings", VolumeSource: core.VolumeSource{ConfigMap: &core.ConfigMapVolumeSource{
					LocalObjectReference: core.LocalObjectReference{Name: cfg.Name},
				}}},
				{Name: "credentials", VolumeSource: core.VolumeSource{Secret: &core.SecretVolumeSource{
					SecretName: secret.Name,
				}}},
			},
		},
	}
	if consoleType(spec.ConsoleType) == "Graphical" {
		pod.Spec.Containers[0].ReadinessProbe.ProbeHandler = core.ProbeHandler{TCPSocket: &core.TCPSocketAction{Port: intstr.FromInt(5900)}}
	}
	// A lost Pod-create response must not permit another runtime attempt for this holder.
	claim.Data["attempt"] = pod.Name
	if err := r.client.Update(ctx, claim); err != nil {
		return err
	}
	if err := r.client.Create(ctx, &pod); err != nil {
		// These API responses reject this create before persisting the Pod.
		// Retain the attempt on timeouts, conflicts and other uncertain results.
		if api.IsForbidden(err) || api.IsInvalid(err) || api.IsBadRequest(err) || api.IsUnauthorized(err) {
			delete(claim.Data, "attempt")
			if updateErr := r.client.Update(ctx, claim); updateErr != nil {
				return errors.Join(err, updateErr)
			}
		}
		return err
	}
	claim.Data["podUID"] = string(pod.UID)
	return r.client.Update(ctx, claim)
}

func (r *SessionReconciler) close(ctx context.Context, obj *unstructured.Unstructured, spec SessionSpec, expires time.Time) (ctrl.Result, error) {
	phase, _, _ := unstructured.NestedString(obj.Object, "status", "phase")
	if phase != "Closing" {
		if err := r.status(ctx, obj, expires, "Closing", "CloseRequested", nil); err != nil {
			return ctrl.Result{}, err
		}
	}
	claim, err := r.claim(ctx, obj, spec.Target, false)
	if err != nil && !api.IsNotFound(err) && !errors.Is(err, errTargetHeld) {
		return ctrl.Result{}, err
	}
	key := types.NamespacedName{Namespace: obj.GetNamespace(), Name: runtimeName(obj.GetUID())}
	var pod core.Pod
	podErr := r.client.Get(ctx, key, &pod)
	if podErr != nil && !api.IsNotFound(podErr) {
		return ctrl.Result{}, podErr
	}
	closedReason := "CleanupConfirmed"
	previousReason, _, _ := unstructured.NestedString(obj.Object, "status", "reason")
	if knownStartupFailure(previousReason) {
		closedReason = previousReason
	}
	if claim != nil && claim.Data["attempt"] != "" && claim.Data["cleanup"] != "confirmed" {
		if api.IsNotFound(podErr) || !ownedBy(&pod, obj) || claim.Data["attempt"] != pod.Name ||
			(claim.Data["podUID"] != "" && claim.Data["podUID"] != string(pod.UID)) {
			return ctrl.Result{RequeueAfter: time.Minute}, r.status(ctx, obj, expires, "Closing", "RuntimeCleanupUnknown", nil)
		}
		if claim.Data["podUID"] == "" {
			claim.Data["podUID"] = string(pod.UID)
			return recheck, r.client.Update(ctx, claim)
		}
		if pod.Status.Phase != core.PodSucceeded && pod.Status.Phase != core.PodFailed {
			r.requestStop(ctx, key, pod.Status.PodIP)
			return recheck, nil
		}
		if !confirmedStop(pod) {
			return ctrl.Result{RequeueAfter: time.Minute}, r.status(ctx, obj, expires, "Closing", "UpstreamCleanupUnknown", nil)
		}
		if failure := startupFailure(pod); failure != "" {
			closedReason = failure
			if err := r.status(ctx, obj, expires, "Closing", failure, nil); err != nil {
				return ctrl.Result{}, err
			}
		}
		claim.Data["cleanup"] = "confirmed"
		if err := r.client.Update(ctx, claim); err != nil {
			return ctrl.Result{}, err
		}
	}
	for _, child := range []client.Object{&core.Service{}, &pod, &network.NetworkPolicy{}, &core.ConfigMap{}} {
		if err := r.client.Get(ctx, key, child); client.IgnoreNotFound(err) != nil {
			return ctrl.Result{}, err
		} else if err == nil && ownedBy(child, obj) {
			if err := deleteKnown(ctx, r.client, child); err != nil {
				return ctrl.Result{}, err
			}
		}
	}
	secret, err := ownedSecret(ctx, r.client, obj, spec.Credentials)
	if client.IgnoreNotFound(err) != nil && !errors.Is(err, errUnverifiedSecret) {
		return ctrl.Result{}, err
	}
	if err == nil {
		if err := deleteKnown(ctx, r.client, secret); err != nil {
			return ctrl.Result{}, err
		}
	}
	if claim != nil {
		if err := deleteKnown(ctx, r.client, claim); err != nil {
			return ctrl.Result{}, err
		}
	}
	if err := r.status(ctx, obj, expires, "Closed", closedReason, nil); err != nil {
		return ctrl.Result{}, err
	}
	return ctrl.Result{}, r.removeFinalizer(ctx, obj)
}

func (r *SessionReconciler) requestStop(ctx context.Context, key types.NamespacedName, address string) {
	if net.ParseIP(address) == nil {
		return
	}
	var cfg core.ConfigMap
	if err := r.client.Get(ctx, key, &cfg); err != nil {
		return
	}
	var settings struct {
		StopToken string `json:"stopToken"`
	}
	if json.Unmarshal([]byte(cfg.Data["runtime.json"]), &settings) != nil || settings.StopToken == "" {
		return
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, "http://"+net.JoinHostPort(address, "8090")+"/stop", nil)
	if err != nil {
		return
	}
	request.Header.Set("Authorization", "Bearer "+settings.StopToken)
	response, err := r.http.Do(request)
	if err == nil {
		response.Body.Close()
	}
}

func confirmedStop(pod core.Pod) bool {
	if startupFailure(pod) != "" {
		return true
	}
	for _, status := range pod.Status.ContainerStatuses {
		if t := status.State.Terminated; status.Name == "runtime" && t != nil {
			return t.ExitCode == 0 && t.Message == "cleanup-confirmed" && status.RestartCount == 0
		}
	}
	return false
}

func startupFailure(pod core.Pod) string {
	for _, status := range pod.Status.ContainerStatuses {
		t := status.State.Terminated
		if status.Name == "runtime" && status.RestartCount == 0 && t != nil && t.ExitCode == 2 {
			if reason, ok := strings.CutPrefix(t.Message, "startup-failed:"); ok && knownStartupFailure(reason) {
				return reason
			}
		}
	}
	return ""
}

func knownStartupFailure(reason string) bool {
	switch reason {
	case "BackendUnavailable", "RuntimeConfigurationInvalid", "TLSValidationFailed":
		return true
	}
	return false
}

func (r *SessionReconciler) status(ctx context.Context, obj *unstructured.Unstructured, expires time.Time, phase, reason string, endpoint map[string]any) error {
	old, _, _ := unstructured.NestedMap(obj.Object, "status")
	spec, err := sessionSpec(obj)
	if err != nil {
		return err
	}
	contract := "v1"
	if spec.ConsoleType == "Serial" {
		contract = "serial-v1"
	}
	fresh := map[string]any{
		"phase": phase, "reason": reason, "expiresAt": expires.UTC().Format(time.RFC3339),
		"observedGeneration": obj.GetGeneration(), "sessionUID": string(obj.GetUID()),
		"backend": spec.Backend.Name, "profile": spec.Profile, "runtimeContract": contract,
	}
	if endpoint != nil {
		fresh["endpoint"] = endpoint
	}
	if reflect.DeepEqual(fresh, old) {
		return nil
	}
	obj.Object["status"] = fresh
	return r.client.Status().Update(ctx, obj)
}

func (r *SessionReconciler) removeFinalizer(ctx context.Context, obj *unstructured.Unstructured) error {
	var remaining []string
	for _, name := range obj.GetFinalizers() {
		if name != finalizer {
			remaining = append(remaining, name)
		}
	}
	if len(remaining) != len(obj.GetFinalizers()) {
		obj.SetFinalizers(remaining)
		return r.client.Update(ctx, obj)
	}
	return nil
}

func contains(values []string, value string) bool {
	for _, entry := range values {
		if entry == value {
			return true
		}
	}
	return false
}

func ptr[T any](value T) *T                     { return &value }
func portSelector(port int) *intstr.IntOrString { return ptr(intstr.Parse(strconv.Itoa(port))) }
