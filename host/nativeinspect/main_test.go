package main

import (
	"bytes"
	"encoding/json"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"

	"github.com/NakliTechie/vise/internal/vise"
)

func TestHostInspectionCommandFraming(t *testing.T) {
	root := t.TempDir()
	if err := os.WriteFile(filepath.Join(root, "vise.toml"), []byte("[vise]\nversion = 1\n[[probe]]\nid = 'p'\nrun = 'touch NEVER'\nexpect.exit = 0\n"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, args := range [][]string{{"inspect-manifest", root}, {"inspect", root}, {"record", root}, {"inspect-manifest", root, "extra"}} {
		var output bytes.Buffer
		exit := run(args, &output)
		var got response
		decoder := json.NewDecoder(&output)
		decoder.DisallowUnknownFields()
		if err := decoder.Decode(&got); err != nil {
			t.Fatal(err)
		}
		var extra any
		if err := decoder.Decode(&extra); err != io.EOF {
			t.Fatal("extra frame", err)
		}
		wantOK := len(args) == 2 && args[0] == "inspect-manifest"
		if got.Version != 1 || got.OK != wantOK || (exit == 0) != wantOK || (got.Error == nil) != wantOK {
			t.Fatalf("%v: exit=%d %#v", args, exit, got)
		}
	}
	if _, err := os.Stat(filepath.Join(root, "NEVER")); !os.IsNotExist(err) {
		t.Fatal("command executed")
	}
}

type shortWriter struct{}

func (shortWriter) Write(p []byte) (int, error) { return len(p) - 1, nil }

func TestHostInspectionCommandOutputBound(t *testing.T) {
	var output bytes.Buffer
	value := response{Version: 1, Mode: "inspect", OK: true, Inspection: &vise.HostInspection{ManifestSHA256: strings.Repeat("x", vise.HostInspectionMaxOutputBytes)}}
	if exit := writeResponse(&output, value); exit != 2 {
		t.Fatal(exit)
	}
	if output.Len() > vise.HostInspectionMaxOutputBytes || !bytes.Contains(output.Bytes(), []byte(`"code":"output-limit"`)) || bytes.Contains(output.Bytes(), []byte(`"ok":true`)) {
		t.Fatal("partial success or unbounded error")
	}
	if exit := writeResponse(shortWriter{}, response{Version: 1, OK: true}); exit != 2 {
		t.Fatal("short output returned success")
	}
}

// Authored for the final integrated boundary run; compare native encoding only
// on bounded fixtures, never use json.Marshal to test an oversized report.
func TestHostInspectionEncodingAdmissionExact(t *testing.T) {
	for _, s := range []string{"", "ascii", "\x00\x01\b\f\n\r\t\"\\<>&", "é雪\u2028\u2029", string([]byte{0xff, 0xc0, 0x80}), "\ufffd"} {
		value := response{Version: 1, Mode: "inspect", OK: true, Inspection: &vise.HostInspection{
			Manifest: vise.Manifest{Probes: []vise.Probe{{ID: s, Run: s, Timeout: 30,
				Deps: []string{s}, Env: map[string]string{s: s}, Expect: &vise.Expect{Exit: vise.IntPtr(0), Files: map[string]string{s: s}}}}},
			Probes: []vise.HostInspectedProbe{}, Metrics: []vise.HostInspectedMetric{},
		}}
		encoded, err := json.Marshal(value)
		if err != nil {
			t.Fatal(err)
		}
		if !responseFits(value, len(encoded)) || responseFits(value, len(encoded)-1) {
			t.Fatalf("encoded-size mismatch for %q", s)
		}
	}
	value := response{Version: 1, Mode: "inspect", OK: true, Inspection: &vise.HostInspection{}}
	base, err := json.Marshal(value)
	if err != nil {
		t.Fatal(err)
	}
	value.Inspection.ManifestSHA256 = strings.Repeat("x", vise.HostInspectionMaxOutputBytes-1-len(base))
	var output bytes.Buffer
	if !responseFits(value, vise.HostInspectionMaxOutputBytes-1) || writeResponse(&output, value) != 0 || output.Len() != vise.HostInspectionMaxOutputBytes {
		t.Fatal("exact frame boundary refused")
	}
	value.Inspection.ManifestSHA256 += "x"
	output.Reset()
	if responseFits(value, vise.HostInspectionMaxOutputBytes-1) || writeResponse(&output, value) != 2 || output.Len() > vise.HostInspectionMaxOutputBytes {
		t.Fatal("oversized frame admitted")
	}
	// HTML expansion must stop the scan by budget, without allocating an
	// escaped copy. Even a much larger normalized report uses the same bound.
	value.Inspection.ManifestSHA256 = strings.Repeat("<", 8*vise.HostInspectionMaxOutputBytes)
	budget := jsonBudget{remaining: 16}
	if budget.quoted(value.Inspection.ManifestSHA256) || budget.remaining != 2 {
		t.Fatal("escaped string did not stop at its first over-budget character")
	}
	if responseFits(value, vise.HostInspectionMaxOutputBytes-1) {
		t.Fatal("large escaped report admitted")
	}
	for _, unsupported := range []any{[]byte("base64"), map[int]string{1: "key"}, 1.5} {
		budget := jsonBudget{remaining: 100}
		if budget.value(reflect.ValueOf(unsupported), 0) {
			t.Fatal("unsupported encoding admitted")
		}
	}
}
