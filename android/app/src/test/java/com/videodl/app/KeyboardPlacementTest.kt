package com.videodl.app

import org.junit.Assert.*
import org.junit.Test

class KeyboardPlacementTest {
    @Test fun rightFloatingKeyboardLeavesRoomForButtons() {
        // 横屏 1920 宽，弹窗从 601 到 1416。右边的键盘从 1213 开始，底部占用为零。
        val x = keyboardOffset(1920, 815, 72, true, true, 0)
        assertTrue(601 + x >= 72)
        assertTrue(1416 + x < 1213)
        // 同一画面在真机的宽度是 2640。应用里的按钮右边界移到 1335。
        val deviceX = keyboardOffset(2640, 1121, 99, true, true, 0)
        assertEquals(-528, deviceX)
        assertTrue(1947 + deviceX < 1668)
    }

    @Test fun keepCenteredWhenDockedHiddenPortraitOrTooNarrow() {
        assertEquals(0, keyboardOffset(1920, 815, 72, true, true, 531))
        assertEquals(0, keyboardOffset(1920, 815, 72, true, false, 0))
        assertEquals(0, keyboardOffset(884, 815, 12, false, true, 0))
        assertEquals(0, keyboardOffset(880, 815, 72, true, true, 0))
        assertEquals(0, keyboardOffset(880, 0, 72, true, true, 0))
        assertEquals(-28, keyboardOffset(880, 680, 72, true, true, 0))
    }
}
