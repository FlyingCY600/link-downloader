package com.videodl.app

import org.json.JSONObject

internal fun coreInfoOf(o: JSONObject) =
    CoreInfo(o.optString("version"), o.optString("bundled"), o.optString("downloaded"), o.optBoolean("active"),
        o.optString("error"))

internal fun parseCookies(st: JSONObject): List<CookieSite> {
    val arr = st.optJSONArray("sites") ?: return emptyList()
    return List(arr.length()) { i ->
        arr.getJSONObject(i).let {
            CookieSite(it.getString("site"), it.optString("name"), it.optInt("count"), it.optInt("age_days"),
                it.optLong("expires"))
        }
    }
}

internal fun sheetOf(o: JSONObject): EpisodeSheet {
    val src = o.optJSONArray("sources")
    return EpisodeSheet(o.optString("kind", "播放列表"), o.optString("title"), o.optInt("current", -1),
        episodesOf(o.getJSONArray("entries")), o.optString("key"),
        List(src?.length() ?: 0) { i -> src!!.getJSONObject(i).let {
            EpisodeSource(it.optString("key"), it.optString("label"), it.optInt("count"))
        } }, o.optString("source"), o.optInt("episodes")).apply { posts = o.optJSONObject("posts") }
}

internal fun episodesOf(arr: org.json.JSONArray, offset: Int = 0) = List(arr.length()) { i -> arr.getJSONObject(i).let {
    Episode(i + offset, it.getString("url"), it.optString("title"), it.optDouble("duration", 0.0), it.optBoolean("invalid"),
        it.optString("group"), it.optInt("no"), it.optInt("p"), it.optJSONObject("playlet")?.toString().orEmpty())
} }

/** 片段的清晰度记成「1080P] [片段 1m23s-2m05s」（拼进文件名时两边正好各有一个方括号），显示时换成间隔点 */
internal fun showTag(tag: String) = tag.replace("] [", " · ")

internal fun parseRecords(arr: org.json.JSONArray, uriExists: (String) -> Boolean) = List(arr.length()) { i -> arr.getJSONObject(i).let {
    val uri = it.optString("filepath")
    HistoryRecord(it.getLong("id"), it.optString("title"), it.optString("platform"), showTag(it.optString("quality")),
        uri, it.optLong("size"), it.optDouble("ts"), it.optString("url"), uriExists(uri),
        if (it.isNull("section_id")) -1 else it.optLong("section_id", -1), it.optString("orig_title"))
} }

internal fun parseParses(arr: org.json.JSONArray) = List(arr.length()) { i -> arr.getJSONObject(i).let {
    ParseRecord(it.getLong("id"), it.optString("kind"), it.optString("title"), it.optString("orig_title"), it.optString("platform"),
        it.optString("url"), it.optString("info"), it.optDouble("ts"), if (it.isNull("section_id")) -1 else it.optLong("section_id", -1))
} }

internal fun qualityOptions(r: JSONObject): List<QualityOpt> {
    val arr = r.getJSONArray("options")
    return List(arr.length()) {
        val o = arr.getJSONObject(it)
        QualityOpt(o.getString("label"), o.getString("tag"), o.getString("kind"), o.optLong("size"),
            o.optInt("res"), o.optInt("streams", 1), o.optString("save"), o.getString("choice"), o.optBoolean("direct"),
            o.optBoolean("preview"))
    }
}

internal fun galleryImages(r: JSONObject): List<GalleryImage> = r.optJSONArray("images")?.let { a ->
    List(a.length()) { a.getJSONArray(it).let { g -> GalleryImage(g.getInt(0), g.getString(1), g.getBoolean(2), g.getString(3)) } }
} ?: emptyList()

internal fun subtitleNames(r: JSONObject): List<String> = r.optJSONArray("subs")?.let { a -> List(a.length()) { a.getString(it) } } ?: emptyList()

internal fun historyHits(r: JSONObject): List<HistoryHit> = r.optJSONArray("history")?.let { a ->
    List(a.length()) { a.getJSONObject(it).let { h -> HistoryHit(showTag(h.getString("quality")), h.getString("uri"), h.getDouble("ts")) } }
} ?: emptyList()

internal fun collectionInfo(r: JSONObject): CollectionInfo? = r.optJSONObject("collection")?.let {
    CollectionInfo(it.getString("kind"), it.optString("title"), it.optInt("current", -1), it.optInt("count", -1),
        it.optString("pos"))
}

internal fun historySections(a: org.json.JSONArray) = List(a.length()) { i -> a.getJSONObject(i).let {
    Section(it.getLong("id"), it.optString("name"), it.optString("icon"), it.optInt("builtin") == 1, it.optInt("count"),
        it.optString("kind", "video"), it.optInt("hidden") == 1)
} }

internal fun biliAccount(r: JSONObject) = BiliAccount(r.optBoolean("logged_in"), r.optString("name"), r.optString("vip_label"),
    r.optBoolean("expired"))
