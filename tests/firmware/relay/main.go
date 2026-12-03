// Copyright (c) 2026 WISTRON, Inc.
// SPDX-License-Identifier: Apache-2.0

// The reference guest only exposes a loopback relay to the disposable host surrogate.
package main

import (
	"io"
	"log"
	"net"
	"time"
)

func main() {
	listener, err := net.Listen("tcp4", "127.0.0.1:5900")
	if err != nil {
		log.Fatal("could not bind the guest fixture relay")
	}
	defer listener.Close()
	for {
		client, err := listener.Accept()
		if err != nil {
			log.Fatal("could not accept the guest fixture connection")
		}
		relay(client)
	}
}

func relay(client net.Conn) {
	defer client.Close()
	remote, err := net.DialTimeout("tcp4", "10.0.2.2:15900", 3*time.Second)
	if err != nil {
		return
	}
	defer remote.Close()
	done := make(chan struct{}, 2)
	forward := func(dst, src net.Conn) {
		_, _ = io.Copy(dst, src)
		done <- struct{}{}
	}
	go forward(client, remote)
	go forward(remote, client)
	<-done
}
