package quality

import "testing"

func TestPercent(t *testing.T) {
	for input, want := range map[int]int{-1: 0, 0: 0, 80: 80, 100: 100, 101: 100} {
		if got := Percent(input); got != want {
			t.Errorf("Percent(%d) = %d, want %d", input, got, want)
		}
	}
}
