package scan

// Dead returns false when liveness cannot be determined. Cleanup must retain
// resources whenever a worker could still be using them.
func Dead(pid int) bool { return probePID(pid) == dead }
