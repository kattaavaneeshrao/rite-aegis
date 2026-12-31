package dev.aegis;

public final class Tiny {
    private Tiny() {}

    public static int add(int a, int b) {
        return a + b;
    }

    public static int sub(int a, int b) {
        return a - b;
    }

    public static int clamp(int value, int low, int high) {
        return Math.max(low, Math.min(value, high));
    }
}
