package main

// Pause only new fetches. Uploads, heartbeat and durable spool handling remain
// live so pressure can drain. Two cool heartbeat windows prevent oscillation.
func (a *Agent) updateCPUGate(cpu float64) {
	if cpu > 90 {
		a.CPUPaused.Store(true)
		a.cpuCoolWindows = 0
		return
	}
	if !a.CPUPaused.Load() {
		return
	}
	if cpu <= 85 {
		a.cpuCoolWindows++
		if a.cpuCoolWindows >= 2 {
			a.CPUPaused.Store(false)
			a.cpuCoolWindows = 0
			a.notifySlot()
		}
	} else {
		a.cpuCoolWindows = 0
	}
}
