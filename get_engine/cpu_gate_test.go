package main

import "testing"

func TestCPUGateHysteresisDoesNotChangeSpoolOrLimit(t *testing.T) {
	a := &Agent{}
	a.Limit.Store(8192)
	a.pendingCount.Store(100)
	a.updateCPUGate(91)
	if !a.CPUPaused.Load() {
		t.Fatal("new work must pause above 90%")
	}
	a.updateCPUGate(84)
	if !a.CPUPaused.Load() {
		t.Fatal("one cool window is insufficient")
	}
	a.updateCPUGate(87)
	a.updateCPUGate(84)
	if !a.CPUPaused.Load() {
		t.Fatal("hysteresis must reset in the middle band")
	}
	a.updateCPUGate(84)
	if a.CPUPaused.Load() {
		t.Fatal("two cool windows must resume dispatch")
	}
	if a.pending() != 100 || a.Limit.Load() != 8192 {
		t.Fatal("CPU gate changed durable work or configured ceiling")
	}
}
