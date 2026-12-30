// nativeinspect is a private, read-only host utility. It is not a vise CLI
// subcommand, and it never invokes the installed judge or candidate commands.
package main

import (
	"encoding"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"reflect"
	"strconv"
	"strings"
	"unicode/utf8"

	"github.com/NakliTechie/vise/internal/vise"
)

type response struct {
	Version    int                       `json:"version"`
	Mode       string                    `json:"mode"`
	OK         bool                      `json:"ok"`
	Inspection *vise.HostInspection      `json:"inspection"`
	Error      *vise.HostInspectionError `json:"error"`
}

func run(args []string, stdout io.Writer) int {
	value := response{Version: 1, Mode: "invalid"}
	if len(args) != 2 || (args[0] != "inspect" && args[0] != "inspect-manifest") {
		value.Error = &vise.HostInspectionError{Code: "invocation", Detail: "usage: nativeinspect {inspect|inspect-manifest} ROOT"}
	} else {
		value.Mode = args[0]
		var err error
		value.Inspection, err = vise.InspectHostInputs(args[1], args[0] == "inspect-manifest")
		if err != nil {
			if !errors.As(err, &value.Error) {
				value.Error = &vise.HostInspectionError{Code: "inspection", Detail: "inspection failed"}
			}
		} else {
			value.OK = true
		}
	}
	return writeResponse(stdout, value)
}

func writeResponse(stdout io.Writer, value response) int {
	// json.Marshal (and json.Encoder) builds the whole encoding before writing.
	// Admit its exact size first, without copying strings or sorting map keys.
	// Reserve the framing LF. The response is private and immutable here.
	if !responseFits(value, vise.HostInspectionMaxOutputBytes-1) {
		value = response{Version: 1, Mode: value.Mode,
			Error: &vise.HostInspectionError{Code: "output-limit", Detail: "inspection response cannot fit the v1 output bound"}}
		if !responseFits(value, vise.HostInspectionMaxOutputBytes-1) {
			return 2
		}
	}
	data, err := json.Marshal(value)
	if err != nil || len(data)+1 > vise.HostInspectionMaxOutputBytes {
		return 2
	}
	data = append(data, '\n')
	if n, err := stdout.Write(data); err != nil || n != len(data) {
		return 2
	}
	if !value.OK {
		return 2
	}
	return 0
}

func responseFits(value response, limit int) bool {
	budget := jsonBudget{remaining: limit}
	return budget.value(reflect.ValueOf(value), 0)
}

// This is a size admission counter for the response's native JSON types, not
// a replacement encoder. Unsupported types/tags/custom encoders fail closed.
// Every visit consumes budget, so huge maps/slices stop before full traversal.
type jsonBudget struct{ remaining int }

func (b *jsonBudget) take(n int) bool {
	if n > b.remaining {
		return false
	}
	b.remaining -= n
	return true
}

// Match encoding/json's default string escaping, including HTML characters,
// invalid UTF-8 replacement and U+2028/U+2029. Never materialize escaped text.
func (b *jsonBudget) quoted(s string) bool {
	if !b.take(2) {
		return false
	}
	for i := 0; i < len(s); {
		n, width := 1, 1
		c := s[i]
		switch {
		case c == '"' || c == '\\' || c == '\b' || c == '\f' || c == '\n' || c == '\r' || c == '\t':
			n = 2
		case c < 0x20 || c == '<' || c == '>' || c == '&':
			n = 6
		case c >= utf8.RuneSelf:
			r, size := utf8.DecodeRuneInString(s[i:])
			width, n = size, size
			if (r == utf8.RuneError && size == 1) || r == '\u2028' || r == '\u2029' {
				n = 6
			}
		}
		if !b.take(n) {
			return false
		}
		i += width
	}
	return true
}

func (b *jsonBudget) value(v reflect.Value, depth int) bool {
	if depth > 64 {
		return false
	}
	if !v.IsValid() {
		return b.take(4)
	}
	t := v.Type()
	// A custom encoder can change both shape and size; none is part of v1.
	for _, iface := range []reflect.Type{reflect.TypeFor[json.Marshaler](), reflect.TypeFor[encoding.TextMarshaler]()} {
		if t.Implements(iface) || reflect.PointerTo(t).Implements(iface) {
			return false
		}
	}
	switch v.Kind() {
	case reflect.Pointer, reflect.Interface:
		if v.IsNil() {
			return b.take(4)
		}
		return b.value(v.Elem(), depth+1)
	case reflect.String:
		return b.quoted(v.String())
	case reflect.Bool:
		if v.Bool() {
			return b.take(4)
		}
		return b.take(5)
	case reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64:
		var buf [20]byte
		return b.take(len(strconv.AppendInt(buf[:0], v.Int(), 10)))
	case reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64:
		var buf [20]byte
		return b.take(len(strconv.AppendUint(buf[:0], v.Uint(), 10)))
	case reflect.Slice:
		// []byte uses base64, and is deliberately absent from the v1 response.
		if t.Elem().Kind() == reflect.Uint8 {
			return false
		}
		if v.IsNil() {
			return b.take(4)
		}
		if !b.take(2) {
			return false
		}
		for i := 0; i < v.Len(); i++ {
			if (i > 0 && !b.take(1)) || !b.value(v.Index(i), depth+1) {
				return false
			}
		}
		return true
	case reflect.Map:
		if t.Key() != reflect.TypeFor[string]() {
			return false
		}
		if v.IsNil() {
			return b.take(4)
		}
		if !b.take(2) {
			return false
		}
		iter, first := v.MapRange(), true
		for iter.Next() {
			if (!first && !b.take(1)) || !b.quoted(iter.Key().String()) || !b.take(1) || !b.value(iter.Value(), depth+1) {
				return false
			}
			first = false
		}
		return true
	case reflect.Struct:
		if !b.take(2) {
			return false
		}
		first := true
		for i := 0; i < t.NumField(); i++ {
			field := t.Field(i)
			if field.PkgPath != "" {
				continue
			}
			if field.Anonymous {
				return false
			}
			name, option, _ := strings.Cut(field.Tag.Get("json"), ",")
			if name == "-" {
				continue
			}
			if option != "" && option != "omitempty" {
				return false
			}
			item := v.Field(i)
			if option == "omitempty" && emptyJSONValue(item) {
				continue
			}
			if name == "" {
				name = field.Name
			}
			if (!first && !b.take(1)) || !b.quoted(name) || !b.take(1) || !b.value(item, depth+1) {
				return false
			}
			first = false
		}
		return true
	default:
		return false
	}
}

func emptyJSONValue(v reflect.Value) bool {
	switch v.Kind() {
	case reflect.Array, reflect.Map, reflect.Slice, reflect.String:
		return v.Len() == 0
	case reflect.Bool, reflect.Int, reflect.Int8, reflect.Int16, reflect.Int32, reflect.Int64,
		reflect.Uint, reflect.Uint8, reflect.Uint16, reflect.Uint32, reflect.Uint64,
		reflect.Float32, reflect.Float64, reflect.Interface, reflect.Pointer:
		return v.IsZero()
	}
	return false
}

func main() {
	if len(os.Args) == 0 {
		fmt.Fprintln(os.Stderr, "missing argv")
		os.Exit(2)
	}
	os.Exit(run(os.Args[1:], os.Stdout))
}
