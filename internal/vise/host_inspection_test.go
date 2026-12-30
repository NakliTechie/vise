package vise

import (
	"fmt"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"syscall"
	"testing"
)

const hostInspectorManifest = `[vise]
version = 1
[env]
fingerprint = ["touch SHOULD_NOT_RUN; printf stable"]
[[probe]]
id = "pin"
run = "touch SHOULD_NOT_RUN"
deps = ["dep.bin"]
files = ["out/result"]
expect.stdout = "spec/stdout"
expect.files = { "out/result" = "spec/artifact" }
[[metric]]
id = "size"
run = "touch SHOULD_NOT_RUN"
version_cmd = "touch SHOULD_NOT_RUN"
direction = "down"
enforce = "no-regress"
`

// Author native fixture bytes directly; this never calls Record/WriteGeneration,
// Git, CaptureFingerprint, Runner or a shell.
func hostInspectorFixture(t *testing.T) (string, Manifest, Lockfile) {
	t.Helper()
	root := t.TempDir()
	writeTestFile(t, root, "vise.toml", hostInspectorManifest)
	writeTestFile(t, root, "dep.bin", "\x00\xffbinary")
	writeTestFile(t, root, "spec/stdout", "wanted\n")
	writeTestFile(t, root, "spec/artifact", "{}\n")
	manifest, _, err := LoadManifest(root)
	if err != nil {
		t.Fatal(err)
	}
	blobs := map[string][]byte{}
	pin, err := pinExpectation(root, manifest.Probes[0], blobs)
	if err != nil {
		t.Fatal(err)
	}
	pin.RunHash, err = ProbeRunHash(manifest.Probes[0])
	if err != nil {
		t.Fatal(err)
	}
	pin.Deps, err = HashDependencies(root, manifest.Probes[0].Deps)
	if err != nil {
		t.Fatal(err)
	}
	pin.RecordedCommit = strings.Repeat("a", 40)
	runHash, err := MetricRunHash(manifest.Metrics[0])
	if err != nil {
		t.Fatal(err)
	}
	lock := Lockfile{V: 1, Fingerprint: Fingerprint{OS: "fixture-os", Arch: "fixture-arch", Stubs: manifest.Stubs,
		Env: map[string]string{manifest.Environment.Fingerprint[0]: "unmeasured-value"}},
		Probes: map[string]ProbeLock{"pin": pin}, Metrics: map[string]MetricLock{"size": {RunHash: runHash, Value: 12, ToolVersion: "fixture"}}}
	for hash, data := range blobs {
		writeTestFile(t, root, ".vise/blobs/"+strings.TrimPrefix(hash, "sha256:"), string(data))
	}
	hostInspectorWriteLock(t, root, lock)
	return root, manifest, lock
}

func hostInspectorWriteLock(t *testing.T, root string, lock Lockfile) {
	t.Helper()
	data, err := CanonicalJSON(lock)
	if err != nil {
		t.Fatal(err)
	}
	writeTestFile(t, root, "vise.lock", string(data))
}

func TestHostInspectionNativePinReadOnly(t *testing.T) {
	root, manifest, lock := hostInspectorFixture(t)
	before, err := hostInputInventory(root)
	if err != nil {
		t.Fatal(err)
	}
	got, err := InspectHostInputs(root, false)
	if err != nil {
		t.Fatal(err)
	}
	manifestBytes, _ := os.ReadFile(filepath.Join(root, "vise.toml"))
	lockBytes, _ := os.ReadFile(filepath.Join(root, "vise.lock"))
	tamper, err := TamperHash(root, manifestBytes, lockBytes)
	if err != nil {
		t.Fatal(err)
	}
	if got.Validation != "aligned" || got.ManifestSHA256 != HashBytes(manifestBytes) || *got.LockSHA256 != HashBytes(lockBytes) || *got.TamperHash != tamper {
		t.Fatalf("identities: %#v", got)
	}
	if !reflect.DeepEqual(got.Manifest, manifest) || !reflect.DeepEqual(*got.RecordedFingerprint, lock.Fingerprint) {
		t.Fatal("native normalized definitions or unmeasured fingerprint changed")
	}
	if got.Probes[0].RunHash != lock.Probes["pin"].RunHash || got.Probes[0].Expectation.Stdout != lock.Probes["pin"].Stdout || got.Metrics[0].RunHash != lock.Metrics["size"].RunHash {
		t.Fatal("native projection differs")
	}
	after, err := hostInputInventory(root)
	if err != nil || !reflect.DeepEqual(before, after) {
		t.Fatal("inspection changed snapshot", err)
	}
	for _, path := range []string{"SHOULD_NOT_RUN", ".git", ".vise/run.lock", ".vise/journal.jsonl", ".vise/tmp"} {
		if _, err := os.Lstat(filepath.Join(root, path)); !os.IsNotExist(err) {
			t.Fatalf("unexpected write %s: %v", path, err)
		}
	}
}

func TestHostInspectionManifestOnlyWithoutLock(t *testing.T) {
	root, _, _ := hostInspectorFixture(t)
	if err := os.Remove(filepath.Join(root, "vise.lock")); err != nil {
		t.Fatal(err)
	}
	got, err := InspectHostInputs(root, true)
	if err != nil {
		t.Fatal(err)
	}
	if got.Validation != "manifest-only" || got.LockSHA256 != nil || got.TamperHash != nil || got.RecordedFingerprint != nil || len(got.Probes[0].Specs) != 2 {
		t.Fatalf("manifest-only authority: %#v", got)
	}
	if _, err := InspectHostInputs(root, false); err == nil {
		t.Fatal("full mode accepted missing lock")
	}
	writeTestFile(t, root, "vise.lock", "not JSON")
	if _, err := InspectHostInputs(root, true); err != nil {
		t.Fatal("manifest-only parsed the lock", err)
	}
}

func TestHostInspectionAlignmentRefusals(t *testing.T) {
	for _, change := range []string{"run", "spec", "dependency", "missing-probe", "extra-probe", "missing-metric", "metric-hash", "fingerprint-keys", "stubs", "artifact-set", "pin-large", "pin-expectation", "missing-blob", "wrong-blob", "version"} {
		t.Run(change, func(t *testing.T) {
			root, _, lock := hostInspectorFixture(t)
			pin := lock.Probes["pin"]
			switch change {
			case "run":
				pin.RunHash = HashBytes([]byte("wrong"))
				lock.Probes["pin"] = pin
			case "spec":
				writeTestFile(t, root, "spec/stdout", "changed")
			case "dependency":
				writeTestFile(t, root, "dep.bin", "changed")
			case "missing-probe":
				delete(lock.Probes, "pin")
			case "extra-probe":
				lock.Probes["extra"] = pin
			case "missing-metric":
				delete(lock.Metrics, "size")
			case "metric-hash":
				metric := lock.Metrics["size"]
				metric.RunHash = HashBytes([]byte("wrong"))
				lock.Metrics["size"] = metric
			case "fingerprint-keys":
				lock.Fingerprint.Env = map[string]string{"other": "unmeasured-value"}
			case "stubs":
				lock.Fingerprint.Stubs.Seed = "different"
			case "artifact-set":
				pin.Files["other"] = pin.Stdout
				lock.Probes["pin"] = pin
			case "pin-large":
				pin.StdoutLarge = true
				lock.Probes["pin"] = pin
			case "pin-expectation":
				pin.Exit = 1
				lock.Probes["pin"] = pin
			case "missing-blob":
				if err := os.Remove(filepath.Join(root, ".vise/blobs", strings.TrimPrefix(pin.Stdout, "sha256:"))); err != nil {
					t.Fatal(err)
				}
			case "wrong-blob":
				writeTestFile(t, root, ".vise/blobs/"+strings.TrimPrefix(pin.Stdout, "sha256:"), "wrong")
			case "version":
				lock.V = 2
			}
			hostInspectorWriteLock(t, root, lock)
			before, err := hostInputInventory(root)
			if err != nil {
				t.Fatal(err)
			}
			if got, err := InspectHostInputs(root, false); err == nil || got != nil {
				t.Fatalf("accepted %s", change)
			}
			after, err := hostInputInventory(root)
			if err != nil || !reflect.DeepEqual(before, after) {
				t.Fatal("refusal mutated input", err)
			}
		})
	}
}

func TestHostInspectionSnapshotBoundsAndTypes(t *testing.T) {
	for _, change := range []string{"oversize", "symlink", "hardlink", "fifo"} {
		t.Run(change, func(t *testing.T) {
			root, _, _ := hostInspectorFixture(t)
			path := filepath.Join(root, "unexpected")
			switch change {
			case "oversize":
				f, err := os.Create(path)
				if err != nil {
					t.Fatal(err)
				}
				if err = f.Truncate(HostInspectionMaxFileBytes + 1); err != nil {
					t.Fatal(err)
				}
				f.Close()
			case "symlink":
				if err := os.Symlink("dep.bin", path); err != nil {
					t.Fatal(err)
				}
			case "hardlink":
				if err := os.Link(filepath.Join(root, "dep.bin"), path); err != nil {
					t.Fatal(err)
				}
			case "fifo":
				if err := syscall.Mkfifo(path, 0600); err != nil {
					t.Fatal(err)
				}
			}
			if _, err := InspectHostInputs(root, false); err == nil {
				t.Fatalf("accepted %s", change)
			}
			if _, err := os.Lstat(path); err != nil {
				t.Fatal("removed refusal evidence", err)
			}
		})
	}
}

func TestHostInspectionDeclaredCountBound(t *testing.T) {
	root := t.TempDir()
	var manifest strings.Builder
	manifest.WriteString("[vise]\nversion=1\n")
	for i := 0; i <= HostInspectionMaxChecks; i++ {
		fmt.Fprintf(&manifest, "[[probe]]\nid='p%d'\nrun='never execute'\n", i)
	}
	writeTestFile(t, root, "vise.toml", manifest.String())
	_, err := InspectHostInputs(root, true)
	if inspectionError, ok := err.(*HostInspectionError); !ok || inspectionError.Code != "limit" {
		t.Fatalf("count bound was not enforced: %v", err)
	}
}
