package dev.aegis;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.Test;

class TinyTest {
    @Test
    void add() {
        assertEquals(3, Tiny.add(1, 2));
    }

    @Test
    void sub() {
        assertEquals(2, Tiny.sub(5, 3));
    }

    @Test
    void clampInside() {
        assertEquals(5, Tiny.clamp(5, 0, 10));
    }

    @Test
    void clampOutside() {
        assertEquals(0, Tiny.clamp(-1, 0, 10));
        assertEquals(10, Tiny.clamp(11, 0, 10));
    }
}
