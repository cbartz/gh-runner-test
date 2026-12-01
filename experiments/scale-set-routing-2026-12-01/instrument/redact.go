package main

import "bytes"

func redact(line []byte, secret string) []byte {
	return bytes.ReplaceAll(line, []byte(secret), []byte("[redacted]"))
}
