// Copyright (c) 2026 WISTRON, Inc.
// SPDX-License-Identifier: Apache-2.0

package main

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	admission "k8s.io/api/admission/v1"
	auth "k8s.io/api/authentication/v1"
	meta "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
)

func TestAdmissionHTTPReview(t *testing.T) {
	obj, site := sessionFixture(t, "inventory", time.Time{})
	handler := SessionAdmission{Namespace: testNamespace, Site: site}
	for _, tc := range []struct {
		actor string
		allow bool
	}{
		{"inventory-adapter", true}, {"ironic-adapter", false},
	} {
		review := admission.AdmissionReview{Request: &admission.AdmissionRequest{
			UID: "request-uid", Namespace: testNamespace, Operation: admission.Create,
			Resource: meta.GroupVersionResource{Resource: "consolesessions"},
			UserInfo: auth.UserInfo{Username: "system:serviceaccount:" + testNamespace + ":" + tc.actor},
			Object:   rawObject(t, obj),
		}}
		body, err := json.Marshal(review)
		if err != nil {
			t.Fatal(err)
		}
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/validate", bytes.NewReader(body)))
		var reply admission.AdmissionReview
		if err := json.Unmarshal(rec.Body.Bytes(), &reply); err != nil {
			t.Fatal(err)
		}
		if rec.Code != http.StatusOK || reply.Response == nil || reply.Response.UID != review.Request.UID || reply.Response.Allowed != tc.allow {
			t.Fatalf("unexpected review for %s: %+v", tc.actor, reply.Response)
		}
		if !tc.allow && (reply.Response.Result == nil || reply.Response.Result.Code != http.StatusForbidden) {
			t.Fatal("missing admission denial")
		}
	}
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, httptest.NewRequest(http.MethodPost, "/validate", bytes.NewBufferString("{}")))
	if rec.Code != http.StatusBadRequest {
		t.Fatal("accepted review without request")
	}
}

func rawObject(t *testing.T, obj any) runtime.RawExtension {
	t.Helper()
	data, err := json.Marshal(obj)
	if err != nil {
		t.Fatal(err)
	}
	return runtime.RawExtension{Raw: data}
}

func TestSessionAdmissionAllowsCloseWithUnchangedBinding(t *testing.T) {
	old, site := sessionFixture(t, "ironic", time.Time{})
	policy := SessionAdmission{Site: site, Namespace: testNamespace}
	for _, tc := range []struct {
		name   string
		actor  string
		change func(*unstructured.Unstructured)
		allow  bool
	}{
		{"close", "ironic-adapter", func(*unstructured.Unstructured) {}, true},
		{"different-producer", "inventory-adapter", func(*unstructured.Unstructured) {}, false},
		{"changed-target", "ironic-adapter", func(obj *unstructured.Unstructured) {
			obj.Object["spec"].(map[string]any)["targetRef"].(map[string]any)["id"] = "another-node"
		}, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			next := old.DeepCopy()
			if err := unstructured.SetNestedField(next.Object, "Closed", "spec", "desiredState"); err != nil {
				t.Fatal(err)
			}
			tc.change(next)
			err := policy.validate(context.Background(), &admission.AdmissionRequest{
				Namespace: testNamespace,
				Resource:  meta.GroupVersionResource{Resource: "consolesessions"},
				UserInfo:  auth.UserInfo{Username: "system:serviceaccount:" + testNamespace + ":" + tc.actor},
				Operation: admission.Update,
				OldObject: rawObject(t, old),
				Object:    rawObject(t, next),
			})
			if (err == nil) != tc.allow {
				t.Fatalf("allow = %t, want %t (error: %v)", err == nil, tc.allow, err)
			}
		})
	}
}

func TestCredentialAdmissionRequiresLiveSessionUID(t *testing.T) {
	for _, tc := range []struct {
		name, phase, owner string
		allow              bool
	}{
		{"current", "Pending", "session-uid", true},
		{"replaced", "Pending", "old-session-uid", false},
		{"closing", "Closing", "session-uid", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			obj, site := sessionFixture(t, "inventory", time.Time{})
			obj.Object["status"] = map[string]any{"phase": tc.phase}
			secret := sessionSecret(obj)
			secret.OwnerReferences[0].UID = types.UID(tc.owner)
			policy := SessionAdmission{
				Client: fake.NewClientBuilder().WithObjects(obj).Build(),
				Site:   site, Namespace: testNamespace,
			}
			err := policy.validate(context.Background(), &admission.AdmissionRequest{
				Namespace: testNamespace,
				Resource:  meta.GroupVersionResource{Resource: "secrets"},
				UserInfo:  auth.UserInfo{Username: "system:serviceaccount:" + testNamespace + ":inventory-adapter"},
				Operation: admission.Create,
				Object:    rawObject(t, secret),
			})
			if (err == nil) != tc.allow {
				t.Fatalf("allow = %t, want %t (error: %v)", err == nil, tc.allow, err)
			}
		})
	}
}
