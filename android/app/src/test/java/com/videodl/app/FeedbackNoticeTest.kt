package com.videodl.app

import org.junit.Assert.*
import org.junit.Test

class FeedbackNoticeTest {
    @Test fun retryCountsLinksNotCards() {
        assertEquals(1, submittedUrls(emptyList(), listOf("a", "a")))
        assertEquals(3, submittedUrls(listOf("n"), listOf("a", "a", "b")))
        assertEquals(0, submittedUrls(emptyList(), emptyList()))
    }

    @Test fun noLinksWhenEngineIsReady() {
        assertEquals("请检查分享链接是否完整", missingLinkMessage(true, true, "", "请检查分享链接是否完整"))
        assertEquals("没有识别到链接", missingLinkMessage(false, false, "故障", "没有识别到链接"))
        assertEquals("故障", missingLinkMessage(true, false, "故障", "没有识别到链接"))
        assertTrue(missingLinkMessage(true, false, "", "没有识别到链接").contains("启动"))
    }

    @Test fun savedIsNotVerified() {
        val site = CookieSite("a", "甲", 1, 2, 0)
        val revoked = CookieSite("b", "乙", 1, 2, Long.MAX_VALUE / 2000)
        val states = mapOf("a" to LoginState("ok", "登录有效"), "b" to LoginState("bad", "登录已失效"))
        val mixed = websiteLoginSummary(listOf(site, revoked), states)
        assertTrue(mixed.contains("乙") && mixed.contains("失效") && mixed.contains("甲"))
        assertFalse(websiteLoginSummary(listOf(site), emptyMap()).contains("已登录"))
        assertTrue(websiteLoginSummary(listOf(site), states).contains("登录有效"))
        assertTrue(websiteLoginSummary(listOf(site.copy(expires=1)), emptyMap()).contains("过期"))
        assertFalse(websiteLoginSummary(listOf(site), mapOf("a" to LoginState("saved", "未确认"))).contains("已登录"))
    }
}
