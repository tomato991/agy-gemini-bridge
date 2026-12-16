package main

import (
	"os"

	"github.com/tomato991/agy-gemini-bridge/go/internal/cli"
)

func main() { os.Exit(cli.Main(os.Args[1:])) }
