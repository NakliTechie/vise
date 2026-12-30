//go:build linux && arm64

// Trusted fixed-profile bridge primitive. No caller-selectable Docker policy.
package main

import (
	"encoding/json"
	"fmt"
	"io"
	"os"
	"os/exec"
	"runtime"
	"strings"
	"syscall"
	"time"
	"unsafe"
)

type request struct {
	Version      int      `json:"version"`
	Argv         []string `json:"argv"`
	WallMS       int      `json:"wall_ms"`
	StdoutBytes  int      `json:"stdout_bytes"`
	StderrBytes  int      `json:"stderr_bytes"`
	OutputBytes  int      `json:"output_bytes"`
	OutputInodes int      `json:"output_inodes"`
	Artifacts    []string `json:"artifacts"`
}

var childMode bool

func require(ok bool) {
	if !ok {
		if childMode {
			syscall.Write(3, []byte{1})
		}
		os.Exit(125)
	}
}
func decode(s string) request {
	var r request
	d := json.NewDecoder(strings.NewReader(s))
	d.DisallowUnknownFields()
	require(d.Decode(&r) == nil && r.Version == 1)
	var extra any
	require(d.Decode(&extra) == io.EOF)
	require(len(r.Argv) > 0 && len(r.Argv) <= 32 && strings.HasPrefix(r.Argv[0], "/"))
	require(r.WallMS > 0 && r.WallMS <= 30000 && r.StdoutBytes > 0 && r.StdoutBytes <= 1048576)
	require(r.StderrBytes > 0 && r.StderrBytes <= 1048576 && r.OutputBytes > 0 && r.OutputBytes <= 16777216)
	require(r.OutputInodes > 0 && r.OutputInodes <= 1024 && len(r.Artifacts) <= r.OutputInodes)
	return r
}

func restrictChild() {
	runtime.LockOSThread()
	_, _, e := syscall.RawSyscall6(syscall.SYS_PRCTL, syscall.PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0, 0)
	require(e == 0)
	f := []syscall.SockFilter{
		{Code: 0x20, K: 4}, {Code: 0x15, Jt: 1, K: 0xc00000b7}, {Code: 0x06, K: 0x80000000},
		{Code: 0x20, K: 0}, {Code: 0x15, Jf: 6, K: syscall.SYS_PRLIMIT64},
		{Code: 0x20, K: 20}, {Code: 0x15, Jf: 3, K: 0}, {Code: 0x20, K: 16},
		{Code: 0x15, Jf: 1, K: 0}, {Code: 0x06, K: 0x7fff0000}, {Code: 0x06, K: 0x00050001},
	}
	for _, nr := range []uint32{syscall.SYS_PTRACE, syscall.SYS_PROCESS_VM_READV, syscall.SYS_PROCESS_VM_WRITEV, 438} {
		f = append(f, syscall.SockFilter{Code: 0x15, Jf: 1, K: nr}, syscall.SockFilter{Code: 0x06, K: 0x00050001})
	}
	f = append(f, syscall.SockFilter{Code: 0x06, K: 0x7fff0000})
	p := syscall.SockFprog{Len: uint16(len(f)), Filter: &f[0]}
	r, _, e := syscall.RawSyscall(syscall.SYS_SECCOMP, 1, 1, uintptr(unsafe.Pointer(&p)))
	require(e == 0 && r == 0)
}

type event struct {
	stream int
	data   []byte
	eof    bool
	failed bool
}

func supervise(r request, raw string) {
	require(os.Getpid() == 1)
	_, _, e := syscall.RawSyscall6(syscall.SYS_PRCTL, 4, 0, 0, 0, 0, 0)
	require(e == 0)
	start := time.Now()
	wall := time.Duration(r.WallMS) * time.Millisecond
	time.AfterFunc(wall+250*time.Millisecond, func() { os.Exit(124) })
	deadline := time.NewTimer(wall)
	limits := [2]int{r.StdoutBytes, r.StderrBytes}
	out := [2][]byte{make([]byte, 0, limits[0]), make([]byte, 0, limits[1])}
	finish := func(reason string, code int, child *int) {
		json.NewEncoder(os.Stdout).Encode(map[string]any{"version": 1, "reason": reason,
			"child_exit": child, "stdout": out[0], "stderr": out[1], "elapsed_ns": time.Since(start).Nanoseconds()})
		os.Exit(code)
	}
	self, err := os.Executable()
	require(err == nil)
	cmd := exec.Command(self, "child", raw)
	cmd.Env = []string{
		"PATH=/usr/bin:/bin", "HOME=/tmp", "LANG=C", "LC_ALL=C", "TZ=UTC",
		"VISE_SEED=1729", "SOURCE_DATE_EPOCH=0", "VISE=1", "PYTHONHASHSEED=0",
		"NO_COLOR=1", "TERM=dumb", "COLUMNS=80", "CI=1", "VISE_TMP=/tmp",
		"GOMAXPROCS=1", "GOTRACEBACK=none", "TMPDIR=/tmp",
	}
	cmd.Dir = "/src"
	launchRead, launchWrite, err := os.Pipe()
	require(err == nil)
	cmd.ExtraFiles = []*os.File{launchWrite} // Child FD3 closes atomically on successful candidate exec.
	reads, writes := [2]*os.File{}, [2]*os.File{}
	for i := range reads {
		reads[i], writes[i], err = os.Pipe()
		require(err == nil)
	}
	cmd.Stdout, cmd.Stderr = writes[0], writes[1]
	if err = cmd.Start(); err != nil {
		finish("launch", 125, nil)
	}
	launchWrite.Close()
	launched := make(chan bool, 1)
	go func() {
		defer launchRead.Close()
		var b [1]byte
		n, e := launchRead.Read(b[:])
		launched <- n == 0 && e == io.EOF
	}()
	for _, f := range writes {
		f.Close()
	}
	events := make(chan event, 8)
	for i, f := range reads {
		go func(index int, reader *os.File) {
			defer reader.Close()
			var buf [4096]byte
			for {
				n, err := reader.Read(buf[:])
				if n > 0 {
					events <- event{stream: index, data: append([]byte(nil), buf[:n]...)}
				}
				if err != nil {
					events <- event{stream: index, eof: true, failed: err != io.EOF}
					return
				}
			}
		}(i, f)
	}
	waited := make(chan int, 1)
	go func() { cmd.Wait(); waited <- cmd.ProcessState.ExitCode() }()
	eofs := 0
	var childExit *int
	launchOK := false
	for {
		if time.Since(start) >= wall {
			finish("deadline", 124, childExit)
		}
		select {
		case <-deadline.C:
			finish("deadline", 124, childExit)
		case ok := <-launched:
			if !ok {
				finish("launch", 125, childExit)
			}
			launchOK = true
			launched = nil
		case code := <-waited:
			childExit = &code
			waited = nil
		case ev := <-events:
			if ev.failed {
				finish("pipe-error", 125, childExit)
			}
			if ev.eof {
				eofs++
			} else {
				remaining := limits[ev.stream] - len(out[ev.stream])
				if len(ev.data) > remaining {
					out[ev.stream] = append(out[ev.stream], ev.data[:remaining]...)
					finish("stream-limit", 126, childExit)
				}
				out[ev.stream] = append(out[ev.stream], ev.data...)
			}
		}
		if launchOK && eofs == 2 && childExit != nil {
			finish("exited", 0, childExit)
		}
	}
}

type artifact struct {
	Path       string `json:"path"`
	Data       []byte `json:"data"`
	Executable bool   `json:"executable"`
}

func export(r request) {
	allowed := map[string]bool{}
	dirs := map[string]bool{"": true}
	for _, path := range r.Artifacts {
		require(path != "" && !strings.HasPrefix(path, "/") && !strings.Contains(path, "\\"))
		parts := strings.Split(path, "/")
		for i, part := range parts {
			require(part != "" && part != "." && part != "..")
			if i > 0 {
				dirs[strings.Join(parts[:i], "/")] = true
			}
		}
		allowed[path] = true
	}
	root, err := syscall.Open("/out", syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW, 0)
	require(err == nil)
	defer syscall.Close(root)
	items := []artifact{}
	total, count := 0, 0
	var walk func(int, string)
	walk = func(fd int, prefix string) {
		dup, err := syscall.Dup(fd)
		require(err == nil)
		dir := os.NewFile(uintptr(dup), "export-directory")
		defer dir.Close()
		for {
			names, err := dir.Readdirnames(1)
			if err == io.EOF {
				break
			}
			require(err == nil && len(names) == 1)
			count++
			require(count <= r.OutputInodes)
			name := names[0]
			path := name
			if prefix != "" {
				path = prefix + "/" + name
			}
			probe, err := syscall.Openat(fd, name, 0x200000|syscall.O_NOFOLLOW, 0)
			require(err == nil) // O_PATH: no device/FIFO side effects
			var st syscall.Stat_t
			err = syscall.Fstat(probe, &st)
			syscall.Close(probe)
			require(err == nil)
			require(st.Uid == 10001 && st.Mode&07000 == 0)
			if st.Mode&syscall.S_IFMT == syscall.S_IFDIR {
				require(dirs[path])
				child, err := syscall.Openat(fd, name, syscall.O_RDONLY|syscall.O_DIRECTORY|syscall.O_NOFOLLOW, 0)
				require(err == nil)
				walk(child, path)
				syscall.Close(child)
			} else {
				require(st.Mode&syscall.S_IFMT == syscall.S_IFREG && st.Nlink == 1 && allowed[path])
				require(st.Size >= 0 && st.Size <= int64(r.OutputBytes-total))
				child, err := syscall.Openat(fd, name, syscall.O_RDONLY|syscall.O_NOFOLLOW|syscall.O_NONBLOCK, 0)
				require(err == nil)
				var after syscall.Stat_t
				require(syscall.Fstat(child, &after) == nil && after.Ino == st.Ino && after.Dev == st.Dev)
				file := os.NewFile(uintptr(child), "export-file")
				data, err := io.ReadAll(io.LimitReader(file, int64(r.OutputBytes-total+1)))
				file.Close()
				require(err == nil && len(data) == int(st.Size) && len(data) <= r.OutputBytes-total)
				total += len(data)
				items = append(items, artifact{path, data, st.Mode&0111 != 0})
			}
		}
	}
	walk(root, "")
	json.NewEncoder(os.Stdout).Encode(map[string]any{"version": 1, "artifacts": items})
}

func main() {
	runtime.GOMAXPROCS(1)
	childMode = len(os.Args) > 1 && os.Args[1] == "child"
	require(os.Getuid() == 10001 && len(os.Args) >= 2)
	if os.Args[1] == "holder" {
		require(len(os.Args) == 2 && os.Getpid() == 1)
		time.Sleep(180 * time.Second)
		return
	}
	require(len(os.Args) == 3)
	r := decode(os.Args[2])
	switch os.Args[1] {
	case "run":
		supervise(r, os.Args[2])
	case "child":
		restrictChild()
		require(os.Chdir("/src") == nil)
		syscall.CloseOnExec(3)
		if err := syscall.Exec(r.Argv[0], r.Argv, os.Environ()); err != nil {
			syscall.Write(3, []byte{1})
			fmt.Fprintln(os.Stderr, "candidate executable launch failed")
			os.Exit(125)
		}
	case "export":
		export(r)
	default:
		os.Exit(125)
	}
}
