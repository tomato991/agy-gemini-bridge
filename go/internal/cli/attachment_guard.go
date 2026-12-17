package cli

import (
	"strings"

	"github.com/tomato991/agy-gemini-bridge/go/internal/guard"
)

// The native runner has no attachment reader. Check explicit attachments
// before forwarding, and leave the final authorization to the Python reader.
func checkForwardAttachments(args []string) error {
	var project string
	var files []string
	takingFiles := false
	for i := 0; i < len(args); i++ {
		arg := args[i]
		if arg == "--" {
			break
		}
		key, value, inline := strings.Cut(arg, "=")
		switch key {
		case "--project":
			takingFiles = false
			if inline {
				project = value
			} else if i+1 < len(args) {
				i++
				project = args[i]
			}
		case "--files", "-f":
			takingFiles = !inline
			if inline {
				files = append(files, value)
			}
		default:
			if strings.HasPrefix(arg, "-") {
				takingFiles = false
			} else if takingFiles {
				files = append(files, arg)
			}
		}
	}
	for _, file := range files {
		if err := guard.CheckAttachment(file, project, true); err != nil {
			return err
		}
	}
	return nil
}
