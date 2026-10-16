// celcheck compiles every CEL expression of the ValidatingAdmissionPolicy
// objects found in the given manifests with the same compiler, environment and
// variable declarations the kube-apiserver uses (k8s.io/apiserver). It exits
// non-zero when any expression fails to compile, printing the apiserver error.
package main

import (
	"bytes"
	"errors"
	"fmt"
	"io"
	"os"

	v1 "k8s.io/api/admissionregistration/v1"
	utilyaml "k8s.io/apimachinery/pkg/util/yaml"
	plugincel "k8s.io/apiserver/pkg/admission/plugin/cel"
	"k8s.io/apiserver/pkg/admission/plugin/policy/validating"
	"k8s.io/apiserver/pkg/admission/plugin/webhook/matchconditions"
	"k8s.io/apiserver/pkg/cel/environment"
	sigsyaml "sigs.k8s.io/yaml"
)

func main() {
	if len(os.Args) < 2 {
		fmt.Fprintln(os.Stderr, "usage: celcheck <manifest.yaml>...")
		os.Exit(2)
	}
	failed := 0
	policies := 0
	for _, path := range os.Args[1:] {
		found, errs := checkFile(path)
		policies += found
		for _, err := range errs {
			failed++
			fmt.Fprintf(os.Stderr, "FAIL %s: %v\n", path, err)
		}
	}
	if policies == 0 {
		fmt.Fprintln(os.Stderr, "FAIL: no ValidatingAdmissionPolicy found")
		os.Exit(1)
	}
	if failed > 0 {
		fmt.Fprintf(os.Stderr, "%d expression(s) failed to compile\n", failed)
		os.Exit(1)
	}
	fmt.Printf("OK: %d policies compiled\n", policies)
}

func checkFile(path string) (int, []error) {
	raw, err := os.ReadFile(path)
	if err != nil {
		return 0, []error{err}
	}
	decoder := utilyaml.NewYAMLOrJSONDecoder(bytes.NewReader(raw), 4096)
	var errs []error
	found := 0
	for {
		var doc map[string]interface{}
		if err := decoder.Decode(&doc); err != nil {
			if errors.Is(err, io.EOF) {
				break
			}
			return found, append(errs, err)
		}
		if doc == nil || doc["kind"] != "ValidatingAdmissionPolicy" {
			continue
		}
		encoded, err := sigsyaml.Marshal(doc)
		if err != nil {
			return found, append(errs, err)
		}
		var policy v1.ValidatingAdmissionPolicy
		if err := sigsyaml.UnmarshalStrict(encoded, &policy); err != nil {
			return found, append(errs, fmt.Errorf("%v: %w", doc["metadata"], err))
		}
		found++
		errs = append(errs, compilePolicy(&policy)...)
	}
	return found, errs
}

// compilePolicy mirrors k8s.io/apiserver/pkg/admission/plugin/policy/validating.compilePolicy
// and the apiserver's write-time validation (NewExpressions mode).
func compilePolicy(policy *v1.ValidatingAdmissionPolicy) []error {
	var errs []error
	opts := plugincel.OptionalVariableDeclarations{HasParams: policy.Spec.ParamKind != nil, HasAuthorizer: true}
	for _, mode := range []environment.Type{environment.NewExpressions, environment.StoredExpressions} {
		compiler, err := plugincel.NewCompositedCompiler(environment.MustBaseEnvSet(environment.DefaultCompatibilityVersion()))
		if err != nil {
			return []error{err}
		}
		variables := make([]plugincel.NamedExpressionAccessor, 0, len(policy.Spec.Variables))
		for i := range policy.Spec.Variables {
			variables = append(variables, &validating.Variable{Name: policy.Spec.Variables[i].Name, Expression: policy.Spec.Variables[i].Expression})
		}
		compiler.CompileAndStoreVariables(variables, opts, mode)
		report := func(field string, result plugincel.CompilationResult) {
			if result.Error != nil {
				errs = append(errs, fmt.Errorf("%s %s (%v): %v", policy.Name, field, mode, result.Error))
				return
			}
			fmt.Printf("ok   %s %s (%v)\n", policy.Name, field, mode)
		}
		for i := range policy.Spec.MatchConditions {
			accessor := (*matchconditions.MatchCondition)(&policy.Spec.MatchConditions[i])
			report(fmt.Sprintf("spec.matchConditions[%d].expression", i), compiler.Compiler.CompileCELExpression(accessor, opts, mode))
		}
		for i, validation := range policy.Spec.Validations {
			accessor := &validating.ValidationCondition{Expression: validation.Expression, Message: validation.Message, Reason: validation.Reason}
			report(fmt.Sprintf("spec.validations[%d].expression", i), compiler.Compiler.CompileCELExpression(accessor, opts, mode))
			if validation.MessageExpression != "" {
				msg := &validating.MessageExpressionCondition{MessageExpression: validation.MessageExpression}
				report(fmt.Sprintf("spec.validations[%d].messageExpression", i), compiler.Compiler.CompileCELExpression(msg, plugincel.OptionalVariableDeclarations{HasParams: opts.HasParams}, mode))
			}
		}
		for i, annotation := range policy.Spec.AuditAnnotations {
			accessor := &validating.AuditAnnotationCondition{Key: annotation.Key, ValueExpression: annotation.ValueExpression}
			report(fmt.Sprintf("spec.auditAnnotations[%d].valueExpression", i), compiler.Compiler.CompileCELExpression(accessor, opts, mode))
		}
	}
	return errs
}
