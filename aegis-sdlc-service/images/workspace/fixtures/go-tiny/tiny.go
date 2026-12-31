// Package tiny is one small module for the sandbox's end-to-end test.
package tiny

// Add returns a + b.
func Add(a, b int) int {
	return a + b
}

// Sub returns a - b.
func Sub(a, b int) int {
	return a - b
}

// Clamp limits value to the range low..high.
func Clamp(value, low, high int) int {
	return max(low, min(value, high))
}
