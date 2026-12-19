package com.videodl.app

// 一条链接可能拆出多张卡。仍逐卡重试，提示按原链接计数。
internal fun submittedUrls(fresh: List<String>, again: List<String>) = (fresh + again).distinct().size

internal fun missingLinkMessage(hinted: Boolean, alive: Boolean, error: String, noLink: String): String =
    if (hinted && !alive) error.ifEmpty { "解析组件还没启动好，请稍后再试" } else noLink

internal fun websiteLoginSummary(sites: List<CookieSite>, states: Map<String, LoginState>): String {
    val groups = sites.groupBy { site ->
        when (states[site.site]?.state) {
            "bad" -> "登录已失效"
            "ok" -> "登录有效"
            else -> if (site.expired) "已过期" else "已保存，未确认"
        }
    }
    // 小屏只显示一部分时，优先让用户看到需要处理的网站。
    return listOf("登录已失效", "已过期", "已保存，未确认", "登录有效").mapNotNull { status ->
        groups[status]?.let { it.joinToString("、") { site -> site.name } + " " + status }
    }.joinToString(" · ")
}
