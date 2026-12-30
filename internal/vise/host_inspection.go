package vise

// This is a private host input inspection API, not an execution or acceptance
// authority. The caller owns a frozen snapshot throughout all path-based native
// reads. No fingerprint command, probe, metric, Git process or writer runs here.

import (
	"crypto/sha256"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"reflect"
	"sort"
	"strings"
	"syscall"
)

const (
	HostInspectionMaxFileBytes   = 16 << 20
	HostInspectionMaxTotalBytes  = 256 << 20
	HostInspectionMaxFiles       = 10_000
	HostInspectionMaxEntries     = 20_000
	HostInspectionMaxChecks      = 10_000
	HostInspectionMaxOutputBytes = 1 << 20
)

type HostInspectionError struct {
	Code   string `json:"code"`
	Detail string `json:"detail"`
}

func (e *HostInspectionError) Error() string { return e.Code + ": " + e.Detail }

func hostInspectError(code string, err error) error {
	detail := err.Error()
	if len(detail) > 4096 {
		detail = detail[:4096]
	}
	return &HostInspectionError{Code: code, Detail: detail}
}

type HostPinExpectation struct {
	Exit   int               `json:"exit"`
	Stdout string            `json:"stdout"`
	Stderr string            `json:"stderr"`
	Files  map[string]string `json:"files"`
}

type HostInspectedProbe struct {
	ID           string              `json:"id"`
	RunHash      string              `json:"run_hash"`
	Dependencies map[string]string   `json:"dependencies"`
	Specs        map[string]string   `json:"specs"`
	Expectation  *HostPinExpectation `json:"expectation"`
}

type HostInspectedMetric struct {
	ID      string `json:"id"`
	RunHash string `json:"run_hash"`
}

type HostInspection struct {
	Validation          string                `json:"validation"`
	ManifestSHA256      string                `json:"manifest_sha256"`
	LockSHA256          *string               `json:"lock_sha256"`
	TamperHash          *string               `json:"tamper_hash"`
	SnapshotSHA256      string                `json:"snapshot_sha256"`
	Manifest            Manifest              `json:"manifest"`
	Probes              []HostInspectedProbe  `json:"probes"`
	Metrics             []HostInspectedMetric `json:"metrics"`
	RecordedFingerprint *Fingerprint          `json:"recorded_fingerprint"`
}

type hostInputEntry struct {
	Path      string `json:"path"`
	Directory bool   `json:"directory"`
	Mode      uint32 `json:"mode"`
	Size      int64  `json:"size"`
	Hash      string `json:"sha256"`
}

// InspectHostInputs reuses native parsers and definition checks against a
// controller-owned frozen snapshot. It does not assess environment freshness,
// historical pin transitions, reviewed digest authority or record outcome.
// manifestOnly reports native definitions/specs/dependencies without interpreting
// vise.lock, even if that file exists. Neither mode modifies the snapshot.
func InspectHostInputs(root string, manifestOnly bool) (*HostInspection, error) {
	root, err := filepath.EvalSymlinks(root)
	if err != nil {
		return nil, hostInspectError("snapshot", err)
	}
	root, err = filepath.Abs(root)
	if err != nil {
		return nil, hostInspectError("snapshot", err)
	}
	before, err := hostInputInventory(root)
	if err != nil {
		return nil, hostInspectError("snapshot", err)
	}
	manifest, manifestBytes, err := LoadManifest(root)
	if err != nil {
		return nil, hostInspectError("manifest", err)
	}
	if len(manifest.Probes)+len(manifest.Metrics) > HostInspectionMaxChecks {
		return nil, hostInspectError("limit", fmt.Errorf("too many declared checks"))
	}
	result := &HostInspection{
		Validation: "manifest-only", ManifestSHA256: HashBytes(manifestBytes), Manifest: manifest,
		Probes: []HostInspectedProbe{}, Metrics: []HostInspectedMetric{},
	}
	for _, probe := range manifest.Probes {
		runHash, err := ProbeRunHash(probe)
		if err != nil {
			return nil, hostInspectError("definition", err)
		}
		deps, err := HashDependencies(root, probe.Deps)
		if err != nil {
			return nil, hostInspectError("dependency", err)
		}
		entry := HostInspectedProbe{ID: probe.ID, RunHash: runHash, Dependencies: deps, Specs: map[string]string{}}
		if probe.IsPin() {
			expected, err := pinExpectation(root, probe, map[string][]byte{})
			if err != nil {
				return nil, hostInspectError("expectation", err)
			}
			entry.Specs = expected.Pin.Spec
			entry.Expectation = &HostPinExpectation{Exit: expected.Exit, Stdout: expected.Stdout,
				Stderr: expected.Stderr, Files: expected.Files}
		}
		result.Probes = append(result.Probes, entry)
	}
	for _, metric := range manifest.Metrics {
		runHash, err := MetricRunHash(metric)
		if err != nil {
			return nil, hostInspectError("definition", err)
		}
		result.Metrics = append(result.Metrics, HostInspectedMetric{ID: metric.ID, RunHash: runHash})
	}
	sort.Slice(result.Probes, func(i, j int) bool { return result.Probes[i].ID < result.Probes[j].ID })
	sort.Slice(result.Metrics, func(i, j int) bool { return result.Metrics[i].ID < result.Metrics[j].ID })
	if !manifestOnly {
		lock, lockBytes, err := LoadLockfile(root)
		if err != nil {
			return nil, hostInspectError("lock", err)
		}
		if len(lock.Probes)+len(lock.Metrics) > HostInspectionMaxChecks {
			return nil, hostInspectError("limit", fmt.Errorf("too many recorded checks"))
		}
		outcome := Outcome{Failures: map[string]Failure{}}
		validateProbeSet(&outcome, manifest, lock)
		validateMetricSet(&outcome, manifest, lock)
		for _, probe := range manifest.Probes {
			validateProbeEntry(root, &outcome, probe, lock)
			if expected, ok := lock.Probes[probe.ID]; ok {
				if len(expected.Files) != len(probe.Files) {
					return nil, hostInspectError("alignment", fmt.Errorf("%s: recorded artifact set differs", probe.ID))
				}
				for _, path := range probe.Files {
					if _, ok := expected.Files[filepath.ToSlash(filepath.Clean(path))]; !ok {
						return nil, hostInspectError("alignment", fmt.Errorf("%s: recorded artifact set differs", probe.ID))
					}
				}
				pinLarge := expected.StdoutLarge || expected.StderrLarge
				for path, large := range expected.FilesLarge {
					pinLarge = pinLarge || large
					if _, ok := expected.Files[path]; !ok {
						return nil, hostInspectError("alignment", fmt.Errorf("%s: undeclared artifact hash-only flag", probe.ID))
					}
				}
				if probe.IsPin() && pinLarge {
					return nil, hostInspectError("alignment", fmt.Errorf("%s: pin cannot use hash-only expectations", probe.ID))
				}
			}
		}
		if len(outcome.Failures) != 0 {
			id := sortedKeys(outcome.Failures)[0]
			return nil, hostInspectError("alignment", fmt.Errorf("%s: %s", id, outcome.Failures[id].Detail))
		}
		// Only declared fingerprint structure is checked. Values, OS and
		// architecture are reported, never measured or silently accepted as fresh.
		if manifest.Stubs != lock.Fingerprint.Stubs || len(manifest.Environment.Fingerprint) != len(lock.Fingerprint.Env) {
			return nil, hostInspectError("alignment", fmt.Errorf("fingerprint declaration differs"))
		}
		for _, command := range manifest.Environment.Fingerprint {
			if _, ok := lock.Fingerprint.Env[command]; !ok {
				return nil, hostInspectError("alignment", fmt.Errorf("fingerprint command is not recorded"))
			}
		}
		tamper, err := TamperHash(root, manifestBytes, lockBytes)
		if err != nil {
			return nil, hostInspectError("blobs", err)
		}
		lockHash := HashBytes(lockBytes)
		result.Validation, result.LockSHA256, result.TamperHash = "aligned", &lockHash, &tamper
		result.RecordedFingerprint = &lock.Fingerprint
	}
	after, err := hostInputInventory(root)
	if err != nil {
		return nil, hostInspectError("snapshot", err)
	}
	if !reflect.DeepEqual(before, after) {
		return nil, hostInspectError("snapshot", fmt.Errorf("input inventory changed during inspection"))
	}
	encoded, err := CanonicalJSON(before)
	if err != nil {
		return nil, hostInspectError("snapshot", err)
	}
	result.SnapshotSHA256 = HashBytes(encoded)
	return result, nil
}

// A frozen snapshot is smaller than the live session namespace. Bound every
// regular file before native readers allocate, and never traverse child links.
// This check does not replace the controller's descriptor/ownership authority.
func hostInputInventory(root string) ([]hostInputEntry, error) {
	entries := []hostInputEntry{}
	files, total := 0, int64(0)
	var walk func(string, string, int) error
	walk = func(path, rel string, depth int) error {
		info, err := os.Lstat(path)
		if err != nil {
			return err
		}
		if len(rel) > 4096 || depth > 128 {
			return fmt.Errorf("snapshot path exceeds bound")
		}
		if info.Mode()&os.ModeSymlink != 0 {
			return fmt.Errorf("snapshot contains a symlink")
		}
		if info.Mode()&(os.ModeSetuid|os.ModeSetgid|os.ModeSticky) != 0 {
			return fmt.Errorf("snapshot contains unsupported permission bits")
		}
		if rel != "" {
			if len(entries) >= HostInspectionMaxEntries {
				return fmt.Errorf("too many snapshot entries")
			}
			entries = append(entries, hostInputEntry{Path: filepath.ToSlash(rel), Directory: info.IsDir(), Mode: uint32(info.Mode().Perm())})
		}
		if info.IsDir() {
			fd, err := syscall.Open(path, syscall.O_RDONLY|syscall.O_NOFOLLOW, 0)
			if err != nil {
				return err
			}
			dir := os.NewFile(uintptr(fd), path)
			defer dir.Close()
			actual, err := dir.Stat()
			if err != nil || !os.SameFile(info, actual) {
				return fmt.Errorf("snapshot directory changed")
			}
			for {
				batch, readErr := dir.ReadDir(128)
				for _, child := range batch {
					if err := walk(filepath.Join(path, child.Name()), filepath.Join(rel, child.Name()), depth+1); err != nil {
						return err
					}
				}
				if readErr == io.EOF {
					break
				}
				if readErr != nil {
					return readErr
				}
			}
			return nil
		}
		if rel == "" || !info.Mode().IsRegular() {
			return fmt.Errorf("snapshot requires directories and regular files")
		}
		stat, ok := info.Sys().(*syscall.Stat_t)
		if !ok || stat.Nlink != 1 {
			return fmt.Errorf("snapshot file has multiple links or unsupported metadata")
		}
		files++
		if files > HostInspectionMaxFiles || info.Size() > HostInspectionMaxFileBytes || info.Size() > HostInspectionMaxTotalBytes-total {
			return fmt.Errorf("snapshot byte or file limit exceeded")
		}
		fd, err := syscall.Open(path, syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
		if err != nil {
			return err
		}
		file := os.NewFile(uintptr(fd), path)
		defer file.Close()
		actual, err := file.Stat()
		if err != nil || !os.SameFile(info, actual) {
			return fmt.Errorf("snapshot file changed")
		}
		hash := sha256.New()
		n, err := io.Copy(hash, io.LimitReader(file, HostInspectionMaxFileBytes+1))
		if err != nil {
			return err
		}
		if n != info.Size() {
			return fmt.Errorf("snapshot file size changed")
		}
		total += n
		entries[len(entries)-1].Size = n
		entries[len(entries)-1].Hash = formatSHA256(hash.Sum(nil))
		return nil
	}
	if strings.TrimSpace(root) == "" {
		return nil, fmt.Errorf("snapshot root is missing")
	}
	if err := walk(root, "", 0); err != nil {
		return nil, err
	}
	sort.Slice(entries, func(i, j int) bool { return entries[i].Path < entries[j].Path })
	return entries, nil
}
