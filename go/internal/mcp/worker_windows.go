//go:build windows

package mcp

import "os"

func owned(os.FileInfo) bool { return true }
