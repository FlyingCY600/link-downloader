package com.videodl.app

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Test

class TgLinkKeyTest {
    private fun waiting(url: String) = TgModel.linkKey(JSONObject().put("url", url))

    @Test fun sameCardBeforeAndAfterEngineStartup() {
        val publicPost = JSONObject().put("username", "Example").put("post", 45)
        assertEquals(TgModel.linkKey(publicPost), waiting("https://t.me/Example/45"))
        assertEquals(TgModel.linkKey(publicPost), waiting("https://telegram.me/s/example/45?single"))
        assertEquals(TgModel.linkKey(publicPost), waiting("t.me/example?post=45"))
        val privatePost = JSONObject().put("channel", 12345678901L).put("post", 12)
        assertEquals(TgModel.linkKey(privatePost), waiting("https://t.me/c/12345678901/7/12"))
        val invite = JSONObject().put("invite", "Code_abC")
        assertEquals(TgModel.linkKey(invite), waiting("https://t.me/+Code_abC"))
        assertEquals(TgModel.linkKey(invite), waiting("https://t.me/joinchat/Code_abC"))
        assertEquals(TgModel.linkKey(JSONObject().put("saved", true)), waiting("tg://saved"))
    }

    @Test fun keepDifferentMessagesAndInvitesSeparate() {
        assertNotEquals(waiting("t.me/example"), waiting("t.me/example/10"))
        assertNotEquals(waiting("t.me/example/10"), waiting("t.me/example/11"))
        assertNotEquals(waiting("t.me/c/456/7/1"), waiting("t.me/c/456/7/2"))
        assertNotEquals(waiting("t.me/c/456/10"), waiting("t.me/c/457/10"))
        assertNotEquals(waiting("t.me/+Code_abC"), waiting("t.me/+CODE_ABC"))
    }
}
