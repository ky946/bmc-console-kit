// Copyright (c) 2026 WISTRON, Inc.
// SPDX-License-Identifier: Apache-2.0

package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"reflect"

	admission "k8s.io/api/admission/v1"
	core "k8s.io/api/core/v1"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"
)

type SessionAdmission struct {
	Client    client.Client
	Site      Site
	Namespace string
	Operator  string
}

func (a *SessionAdmission) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	r.Body = http.MaxBytesReader(w, r.Body, 2<<20)
	var review admission.AdmissionReview
	if r.Method != http.MethodPost || json.NewDecoder(r.Body).Decode(&review) != nil ||
		review.Request == nil {
		http.Error(w, "invalid admission request", http.StatusBadRequest)
		return
	}
	req := review.Request
	response := &admission.AdmissionResponse{UID: req.UID, Allowed: true}
	if err := a.validate(r.Context(), req); err != nil {
		response.Allowed = false
		response.Result = &meta.Status{Code: http.StatusForbidden, Message: err.Error()}
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(admission.AdmissionReview{
		TypeMeta: meta.TypeMeta{APIVersion: "admission.k8s.io/v1", Kind: "AdmissionReview"},
		Response: response,
	})
}

func (a *SessionAdmission) validate(ctx context.Context, req *admission.AdmissionRequest) error {
	if req.Namespace != a.Namespace {
		return fmt.Errorf("unapproved namespace")
	}
	if req.UserInfo.Username == a.Operator {
		return nil
	}
	switch req.Resource.Resource {
	case "consolesessions":
		return a.session(req)
	case "secrets":
		return a.secret(ctx, req)
	default:
		return fmt.Errorf("unapproved resource")
	}
}

func (a *SessionAdmission) producer(req *admission.AdmissionRequest, entry string) bool {
	policy, found := a.Site.Entries[entry]
	namespace := policy.ServiceAccountNamespace
	if namespace == "" {
		namespace = a.Namespace
	}
	return found && req.UserInfo.Username == "system:serviceaccount:"+namespace+":"+policy.ServiceAccount
}

func (a *SessionAdmission) session(req *admission.AdmissionRequest) error {
	newObj, oldObj := resource("ConsoleSession"), resource("ConsoleSession")
	switch req.Operation {
	case admission.Create:
		if err := json.Unmarshal(req.Object.Raw, newObj); err != nil {
			return fmt.Errorf("invalid session")
		}
	case admission.Update, admission.Delete:
		if err := json.Unmarshal(req.OldObject.Raw, oldObj); err != nil {
			return fmt.Errorf("invalid existing session")
		}
	default:
		return fmt.Errorf("unapproved session operation")
	}
	current := newObj
	if req.Operation != admission.Create {
		current = oldObj
	}
	spec, err := sessionSpec(current)
	if err != nil || !a.producer(req, spec.Entry) {
		return fmt.Errorf("session producer is unapproved")
	}
	switch req.Operation {
	case admission.Create:
		if _, _, found := a.Site.lookup(spec); !found || spec.State != "Open" ||
			len(newObj.GetFinalizers()) != 0 || len(newObj.GetOwnerReferences()) != 0 ||
			spec.Credentials != newObj.GetName() {
			return fmt.Errorf("session creation violates target or lifecycle policy")
		}
	case admission.Update:
		if json.Unmarshal(req.Object.Raw, newObj) != nil {
			return fmt.Errorf("invalid session update")
		}
		next, err := sessionSpec(newObj)
		nextState := next.State
		next.State = spec.State
		if err != nil || next != spec || nextState != "Closed" ||
			!reflect.DeepEqual(newObj.GetAnnotations(), oldObj.GetAnnotations()) ||
			!reflect.DeepEqual(newObj.GetLabels(), oldObj.GetLabels()) ||
			!reflect.DeepEqual(newObj.GetFinalizers(), oldObj.GetFinalizers()) ||
			!reflect.DeepEqual(newObj.GetOwnerReferences(), oldObj.GetOwnerReferences()) {
			return fmt.Errorf("only the close transition is allowed")
		}
	case admission.Delete:
		status, _ := oldObj.Object["status"].(map[string]any)
		if status["phase"] != "Closed" {
			return fmt.Errorf("wait for runtime cleanup before deleting a session")
		}
		if spec.Source.Kind != "ironic" {
			return fmt.Errorf("inventory sessions retain their idempotency record")
		}
	}
	return nil
}

func (a *SessionAdmission) secret(ctx context.Context, req *admission.AdmissionRequest) error {
	var secret core.Secret
	if req.Operation != admission.Create || json.Unmarshal(req.Object.Raw, &secret) != nil ||
		secret.Immutable == nil || !*secret.Immutable || len(secret.OwnerReferences) != 1 ||
		secret.Labels["consolekit.io/session-secret"] != "true" || len(secret.Finalizers) != 0 {
		return fmt.Errorf("credentials must be an immutable session Secret")
	}
	owner := secret.OwnerReferences[0]
	if owner.APIVersion != groupVersion.String() || owner.Kind != "ConsoleSession" {
		return fmt.Errorf("invalid credentials owner")
	}
	obj := resource("ConsoleSession")
	if err := a.Client.Get(ctx, types.NamespacedName{Namespace: req.Namespace, Name: owner.Name}, obj); err != nil {
		return fmt.Errorf("cannot verify credentials owner")
	}
	spec, err := sessionSpec(obj)
	if err != nil || obj.GetUID() != owner.UID || spec.Credentials != secret.Name ||
		!a.producer(req, spec.Entry) || obj.GetDeletionTimestamp() != nil || spec.State != "Open" {
		return fmt.Errorf("credentials owner is missing, closed, or unapproved")
	}
	if status, _ := obj.Object["status"].(map[string]any); status["phase"] == "Closing" || status["phase"] == "Closed" {
		return fmt.Errorf("credentials owner is closing")
	}
	for name := range secret.Data {
		if name != "username" && name != "password" && name != "ca.crt" && !(spec.ConsoleType == "Serial" && (name == "ssh-key" || name == "known_hosts")) {
			return fmt.Errorf("credentials contain an unsupported key")
		}
	}
	return nil
}
